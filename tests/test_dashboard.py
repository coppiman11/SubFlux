"""The dashboard server: pages and API (SPEC §10; chunk 13)."""
import json
import urllib.error
import urllib.request

import pytest

from subflux import dashboard, scanner, views
from subflux.dashboard import Dashboard
from test_search import config, conn, _reset  # noqa: F401  (fixtures)


@pytest.fixture
def app(config, conn):
    calls = []

    def start_run():
        calls.append(1)
        return "started" if len(calls) == 1 else "busy"
    d = Dashboard(config, start_run, host="127.0.0.1", port=0).start()
    d.calls = calls
    yield d
    d.stop()


def get(app, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{app.port}{path}", timeout=5) as r:
        return r.status, r.headers.get("Content-Type"), r.read().decode("utf-8", errors="replace")


def post(app, path, data=None, headers=None):
    body = json.dumps(data or {}).encode()
    h = {"Content-Type": "application/json", "X-SubFlux": "1"}
    h.update(headers or {})
    h = {k: v for k, v in h.items() if v is not None}
    req = urllib.request.Request(f"http://127.0.0.1:{app.port}{path}", data=body, method="POST", headers=h)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


@pytest.mark.parametrize("path, text", [
    ("/", "Review helper"), ("/searching", "Still searching"), ("/settings", "Ignored folders")])
def test_pages(app, path, text):
    status, ctype, body = get(app, path)
    assert status == 200 and ctype.startswith("text/html")
    assert text in body and "<script>" in body


def test_state_api(app):
    status, ctype, body = get(app, "/api/state")
    data = json.loads(body)
    assert status == 200 and ctype.startswith("application/json")
    assert data["status"]["line"] == "Idle"
    assert [g["key"] for g in data["groups"]] == ["you", "attention", "to_review", "needs_dub", "ready"]


def test_unknown_unit_and_path(app):
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(app, "/api/unit/42")
    assert exc.value.code == 404
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(app, "/nothing")
    assert exc.value.code == 404


def test_run_now(app):
    assert post(app, "/api/run") == (202, {"result": "started"})
    assert post(app, "/api/run") == (409, {"result": "busy"})


def test_ignored_folders(app, config, conn):
    status, data = post(app, "/api/settings/ignored", {"folders": ["cross-seed", "tv-shows", "cross-seed"]})
    assert status == 200 and data["ignored"] == ["cross-seed", "tv-shows"]
    assert scanner.get_ignored_folders(conn, config) == ["cross-seed", "tv-shows"]
    status, data = post(app, "/api/settings/ignored", {"folders": ["a/b"]})
    assert status == 400 and "path" in data["error"]
    _, _, body = get(app, "/api/settings")
    assert json.loads(body) == {"ignored": ["cross-seed", "tv-shows"], "always": list(config.status_dirs),
                                "notifications": {"count": 0},
                                "online": {"state": "not_set_up", "label": "Not set up",
                                           "note": "Add OPENSUBTITLES_API_KEY in the container settings "
                                                   "to search OpenSubtitles.com.",
                                           "sources": [
                                               {"name": "Subs4Free", "state": "not_used", "label": "Not used yet",
                                                "note": "SubFlux uses it the first time a movie needs an online search."},
                                               {"name": "Podnapisi", "state": "not_used", "label": "Not used yet",
                                                "note": "SubFlux uses it the first time a movie needs an online search."}]}}


def test_test_notification_when_off(app):
    status, data = post(app, "/api/settings/test-notification", {})
    assert status == 200 and data["ok"] is False and "NOTIFY_URLS" in data["message"]


def test_searching_api(app):
    _, _, body = get(app, "/api/searching")
    assert json.loads(body) == {"rows": []}


def test_fonts_are_served(app):
    status, ctype, _ = get(app, "/fonts/ibm-plex-sans-greek-400-normal.woff2")
    assert status == 200 and ctype == "font/woff2"
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(app, "/fonts/../dashboard.py")
    assert exc.value.code == 404


def test_review_helper_download_has_the_share_filled_in(config, conn):
    from dataclasses import replace
    d = Dashboard(replace(config, smb_root="\\\\nas\\Kid's films"), lambda: "started",
                  host="127.0.0.1", port=0).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{d.port}/windows/install-review-helper.ps1", timeout=5) as r:
            disposition, raw = r.headers.get("Content-Disposition"), r.read()
    finally:
        d.stop()
    assert disposition == 'attachment; filename="install-review-helper.ps1"'
    assert raw.startswith(b"\xef\xbb\xbf")                     # BOM for Windows PowerShell 5.1
    text = raw.decode("utf-8-sig")
    assert "\n" not in text.replace("\r\n", "")                # Windows line endings only
    assert "__SMB_ROOT__" not in text
    assert text.count("$ShareRoot  = '\\\\nas\\Kid''s films'") == 1     # quote doubled for PowerShell
    assert text.count("$ShareRoot = '\\\\nas\\Kid''s films'") == 1      # and in the handler it writes


def test_dismiss_only_the_vip_banner(app, conn):
    from subflux import notify
    notify.opensubtitles_vip_expired(app.config, conn)
    notify.tmdb_key_problem(app.config, conn, missing=True)
    assert post(app, "/api/notices/tmdb_key/dismiss", {})[0] == 404
    assert post(app, "/api/notices/opensubtitles_vip/dismiss", {})[0] == 200
    assert not notify.is_active(conn, notify.OPENSUBTITLES_VIP) and notify.is_active(conn, notify.TMDB_KEY)


# -- security audit 2026-12-27 ----------------------------------------------------------

def test_post_without_mark_is_refused(app):
    status, data = post(app, "/api/run", headers={"X-SubFlux": None})
    assert status == 403 and "didn't come from the SubFlux dashboard" in data["error"]
    assert app.calls == []


def test_post_from_another_origin_is_refused(app):
    status, _ = post(app, "/api/run", headers={"Origin": "https://evil.example"})
    assert status == 403
    assert app.calls == []


def test_post_from_own_origin_is_accepted(app):
    status, _ = post(app, "/api/run", headers={"Origin": f"http://127.0.0.1:{app.port}"})
    assert status in (202, 409)


def test_unknown_host_gets_explanation_page(app):
    req = urllib.request.Request(f"http://127.0.0.1:{app.port}/", headers={"Host": "rebind.evil.example"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert exc.value.code == 421
    assert "DASHBOARD_HOSTS" in exc.value.read().decode()


@pytest.mark.parametrize("host, ok", [
    ("crucible:8687", True), ("192.168.1.10:8687", True), ("[::1]:8687", True), ("localhost", True),
    ("crucible.local", True), ("crucible.tail1234.ts.net:8687", True), ("subflux.example.com", False),
    ("evil.example", False), (None, True)])
def test_host_allowed(host, ok):
    assert dashboard.host_allowed(host) is ok


def test_host_allowed_extra_names():
    assert dashboard.host_allowed("SubFlux.Example.com:443", ("subflux.example.com",))


@pytest.mark.parametrize("url, out", [
    ("https://www.subs4free.info/x", "https://www.subs4free.info/x"), ("http://a.b/c", "http://a.b/c"),
    ("javascript:alert(1)", None), (" javascript:alert(1)", None), ("", None), (None, None)])
def test_web_link(url, out):
    assert views.web_link(url) == out
