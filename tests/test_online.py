"""Online sources: OpenSubtitles.com and Podnapisi (SPEC §8; chunk 18).

OpenSubtitles answers come from tests/fixtures/opensubtitles, written in the
API's documented format; Podnapisi runs through subliminal's real provider
with its HTTP session replaced by tests/fixtures/podnapisi. Runs reuse the
fake MKV tracks and sync engines of test_search.
"""
import io
import json
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from subflux import candidates as C
from subflux import db, notify, online, tmdb, views
from subflux.names import parse_release
from subflux.online import Online, OpenSubtitles, Podnapisi, Response
from subflux.run import run_once
from subflux.tmdb import Movie
from test_run import CLOUD, fake_inspect
from test_search import Engines, _reset, cand_rows, files, greek_sub, movie, unit_row  # noqa: F401
from test_tmdb import Recorded

FIX = Path(__file__).parent / "fixtures"
CLOUD_MOVIE = Movie(1094556, "Cloud", "Cloud", 2024, "ja")
RELEASE = parse_release(CLOUD)


def fixture(name):
    return json.loads((FIX / "opensubtitles" / f"{name}.json").read_text(encoding="utf-8"))


class FakeOS:
    """The OpenSubtitles.com API as recorded. `remaining` is the day's
    downloads left; `fail` makes paths starting with it answer 503."""

    def __init__(self, login="login_vip", remaining=997, texts=None, fail=None):
        self.login = login
        self.remaining = remaining
        self.texts = texts or {}
        self.fail = fail
        self.calls = []

    def paths(self):
        return [c[1].split("/api/v1/")[-1] for c in self.calls if "/api/v1/" in c[1]]

    def __call__(self, method, url, headers=None, params=None, json=None):
        self.calls.append((method, url, dict(headers or {}), params, json))
        path = url.split("/api/v1/")[-1] if "/api/v1/" in url else None
        if path and self.fail and path.startswith(self.fail):
            return Response(503, b"", "Service Unavailable")
        if path == "login":
            status = 401 if self.login == "login_rejected" else 200
            return Response(status, _bytes(fixture(self.login)), "Unauthorized" if status == 401 else "OK")
        if path == "infos/user":
            data = fixture("infos_user")
            data["data"]["remaining_downloads"] = self.remaining
            data["data"]["vip"] = fixture(self.login)["user"]["vip"]
            return Response(200, _bytes(data))
        if path == "subtitles":
            return Response(200, _bytes(fixture("search")))
        if path == "download":
            if self.remaining <= 0:
                return Response(406, _bytes(fixture("download_limit")), "Not Acceptable")
            self.remaining -= 1
            data = fixture("download")
            data["remaining"] = self.remaining
            data["link"] = f"https://www.opensubtitles.com/download/0A1B2C/subfile/{json['file_id']}.srt"
            return Response(200, _bytes(data))
        if url.startswith("https://www.opensubtitles.com/download/"):
            file_id = int(url.rsplit("/", 1)[-1].split(".")[0])
            return Response(200, self.texts.get(file_id, greek_sub(f"f{file_id}")).encode("utf-8"))
        raise AssertionError(f"not recorded: {method} {url}")


def _bytes(data):
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def config(config):
    c = replace(config, tmdb_api_key="k", settle_minutes=0, opensubtitles_api_key="api-key",
                opensubtitles_user="me", opensubtitles_pass="pw")
    for d in c.status_dirs:
        (c.media_dir / d).mkdir()
    return c


@pytest.fixture
def conn(config):
    c = db.connect(config.db_path)
    yield c
    c.close()


def os_source(config, conn, **kw):
    fake = FakeOS(**kw)
    return OpenSubtitles(config, conn, http=fake), fake


# -- OpenSubtitles.com listing ------------------------------------------------------------

def test_listing_reads_flags_comments_and_leaves_out_multi_cd(config, conn):
    src, fake = os_source(config, conn)
    items = {i.id: i for i in src.search(RELEASE, [CLOUD_MOVIE])}
    assert set(items) == {"9001", "9002", "9003", "9004", "9006"}         # 9005 is two files
    assert items["9003"].machine_translated and items["9004"].machine_translated     # machine and AI
    assert not items["9001"].machine_translated
    assert items["9002"].listing["description"].startswith("SubRip")
    assert items["9006"].name == "Cloud GrpB.srt"                  # no folder part
    assert items["9002"].page_url.startswith("https://www.opensubtitles.com/")
    params = fake.calls[0][3]
    assert params == {"languages": "el", "page": 1, "tmdb_id": 1094556, "type": "movie"}
    assert list(params) == sorted(params)                                # the API wants them sorted
    assert fake.calls[0][2]["Api-Key"] == "api-key"


def test_machine_translated_are_never_downloaded(config, conn):
    src, fake = os_source(config, conn)
    on = Online(config, conn, [src])
    on.start()
    cands = on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)
    mt = [c for c in cands if c.machine_translated]
    assert {c.remote for c in mt} == {"opensubtitles:9003", "opensubtitles:9004"}
    assert all(c.prepared is None for c in mt)
    asked = {c[4]["file_id"] for c in fake.calls if c[4] and "file_id" in c[4]}
    assert asked == {90010, 90020, 90060}


def test_official_from_listing_and_from_content(config, conn):
    src, _ = os_source(config, conn, texts={90010: greek_sub("a").rstrip() + "\n\n99\n00:09:00,000 --> 00:09:02,000\nSubRip Antilop7\n"})
    on = Online(config, conn, [src])
    cands = {c.remote: c for c in on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)}
    assert cands["opensubtitles:9002"].cls == C.OFFICIAL
    assert cands["opensubtitles:9002"].signal.startswith("description")
    assert cands["opensubtitles:9001"].cls == C.OFFICIAL
    assert cands["opensubtitles:9001"].signal.startswith("content line")
    assert cands["opensubtitles:9006"].cls == C.UNKNOWN
    assert cands["opensubtitles:9006"].match_priority == 1               # same release group


# -- account -----------------------------------------------------------------------------

def test_vip_login_uses_the_vip_server_and_reads_downloads_left(config, conn):
    src, fake = os_source(config, conn)
    src.start()
    assert src.state == online.VIP and src.remaining == 997
    src.search(RELEASE, [CLOUD_MOVIE])
    method, url, headers, _, _ = fake.calls[-1]
    assert url.startswith("https://vip-api.opensubtitles.com/api/v1/subtitles")
    assert headers["Authorization"] == "Bearer token-vip"
    assert online._account_settings(config, conn) == {"state": "vip", "label": "VIP", "note": ""}


def test_vip_that_expired_shows_a_banner_and_keeps_going(config, conn):
    os_source(config, conn)[0].start()
    src, fake = os_source(config, conn, login="login_free")
    src.start()
    assert src.state == online.FREE
    row = conn.execute("SELECT * FROM notices WHERE key = ?", (notify.OPENSUBTITLES_VIP,)).fetchone()
    assert row["active"] and row["message"] == "OpenSubtitles.com VIP has expired"
    assert row["detail"] == "SubFlux continues with the free-account limit of about 20 downloads a day."
    assert src.search(RELEASE, [CLOUD_MOVIE])                            # never skipped for that
    assert online.settings(config, conn)["label"] == "Free account"
    os_source(config, conn)[0].start()                                   # renewed
    assert not notify.is_active(conn, notify.OPENSUBTITLES_VIP)


def test_vip_expired_is_notified_once_and_can_be_dismissed(config, conn):
    sent = []
    config = replace(config, notify_urls=("ntfy://topic",))
    notify.SENDER, saved = (lambda urls, title, body: sent.append(title)), notify.SENDER
    try:
        os_source(config, conn)[0].start()
        for _ in range(3):                                               # later runs, still free
            os_source(config, conn, login="login_free")[0].start()
        assert sent == ["SubFlux: OpenSubtitles VIP expired"]
        assert [b["dismiss"] for b in views.status(config, conn)["banners"]] == [notify.OPENSUBTITLES_VIP]
        assert not notify.dismiss(conn, notify.TMDB_KEY)                 # only this kind can be dismissed
        assert notify.dismiss(conn, notify.OPENSUBTITLES_VIP)
        os_source(config, conn, login="login_free")[0].start()
        assert not notify.is_active(conn, notify.OPENSUBTITLES_VIP)      # stays dismissed
        os_source(config, conn)[0].start()                               # renewed, then expired again
        os_source(config, conn, login="login_free")[0].start()
        assert len(sent) == 2 and notify.is_active(conn, notify.OPENSUBTITLES_VIP)
    finally:
        notify.SENDER = saved


def test_startup_check_sets_the_account_state(config, conn):
    assert online.check_account(config, conn, http=FakeOS()) == online.VIP
    assert online.settings(config, conn)["label"] == "VIP"
    assert online.check_account(config, conn, http=FakeOS(fail="login")) == online.UNREACHABLE
    assert online._account_settings(config, conn) == {
        "state": "unreachable", "label": "Couldn't check",
        "note": "OpenSubtitles.com didn't answer. SubFlux tries again at the next run."}
    online.check_account(config, conn, http=FakeOS(login="login_rejected"))
    assert notify.is_active(conn, notify.OPENSUBTITLES_LOGIN)


def test_free_account_that_was_never_vip_has_no_banner(config, conn):
    os_source(config, conn, login="login_free")[0].start()
    assert not notify.is_active(conn, notify.OPENSUBTITLES_VIP)


def test_login_rejected_searches_without_logging_in(config, conn, caplog):
    src, fake = os_source(config, conn, login="login_rejected")
    src.start()
    assert "401 Unauthorized: Error, invalid username/password" in caplog.text
    assert src.state == online.LOGIN_REJECTED
    assert notify.is_active(conn, notify.OPENSUBTITLES_LOGIN)
    assert src.search(RELEASE, [CLOUD_MOVIE])
    assert "Authorization" not in fake.calls[-1][2]
    assert online.settings(config, conn)["label"] == "Not logged in"
    os_source(config, conn)[0].start()
    assert not notify.is_active(conn, notify.OPENSUBTITLES_LOGIN)


def test_settings_without_credentials(config, conn):
    assert online.settings(replace(config, opensubtitles_api_key=None), conn)["label"] == "Not set up"
    anon = replace(config, opensubtitles_user=None, opensubtitles_pass=None)
    assert online._account_settings(anon, conn) == {"state": "anonymous", "label": "Not logged in",
                                           "note": "About 5 downloads a day. Add OPENSUBTITLES_USER and "
                                                   "OPENSUBTITLES_PASS for more."}
    assert online.settings(config, conn)["label"] == "Checking"        # before the startup check
    src, fake = os_source(anon, conn)
    src.start()
    assert fake.calls == [] and src.state == online.ANONYMOUS              # nothing to log in with


# -- the daily limit -----------------------------------------------------------------------

def test_quota_guard_downloads_only_official_early(config, conn):
    anon = replace(config, opensubtitles_user=None, opensubtitles_pass=None)
    src, fake = os_source(anon, conn, remaining=5)
    on = Online(anon, conn, [src])
    on.start()
    cands = {c.remote: c for c in on.search(RELEASE, [CLOUD_MOVIE], anon.work_dir, None)}
    assert cands["opensubtitles:9002"].prepared is not None              # listing says Official
    assert cands["opensubtitles:9001"].prepared is None
    assert cands["opensubtitles:9006"].prepared is None
    got = on.fetch(cands["opensubtitles:9006"], anon.work_dir, None)     # its turn
    assert len(got) == 1 and got[0].prepared.is_greek and got[0].path.name == "Cloud GrpB.srt"


def test_limit_reached_stops_downloads_until_the_next_run(config, conn):
    src, fake = os_source(config, conn, remaining=1)
    on = Online(config, conn, [src])
    on.start()
    cands = {c.remote: c for c in on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)}
    assert cands["opensubtitles:9002"].prepared is not None              # the last download today
    assert on.limit_reached
    assert on.fetch(cands["opensubtitles:9001"], config.work_dir, None) == []
    assert on.pending(cands["opensubtitles:9001"])
    downloads = [c for c in fake.calls if c[1].endswith("/download")]
    assert len(downloads) == 1                                           # never asked again


def test_limit_answer_from_the_server_counts_too(config, conn):
    src, fake = os_source(config, conn, remaining=0)
    src.remaining = 50                                                   # what the account said earlier
    item = src.search(RELEASE, [CLOUD_MOVIE])[0]
    with pytest.raises(online.LimitReached):
        src.download(item)
    assert src.limit_reached


# -- failing sources -------------------------------------------------------------------------

def test_a_failing_source_is_skipped_and_flagged_after_3_runs(config, conn):
    for n in (1, 2, 3):
        src, fake = os_source(config, conn, fail="subtitles")
        on = Online(config, conn, [src])
        on.start()
        assert on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None) == []
        on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)
        assert fake.paths().count("subtitles") == 1                       # not asked again this run
        on.finish()
        assert notify.is_active(conn, "source_opensubtitles") == (n == 3)
    row = conn.execute("SELECT * FROM notices WHERE key = 'source_opensubtitles'").fetchone()
    assert row["message"] == "OpenSubtitles.com isn't working"
    assert "failed 3 runs in a row" in row["detail"] and "503" in row["detail"]
    src, _ = os_source(config, conn)
    on = Online(config, conn, [src])
    on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)
    on.finish()
    assert not notify.is_active(conn, "source_opensubtitles")


def test_a_run_that_never_searched_online_leaves_the_count_alone(config, conn):
    for _ in range(2):
        src, _ = os_source(config, conn, fail="subtitles")
        on = Online(config, conn, [src])
        on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)
        on.finish()
    Online(config, conn, [os_source(config, conn)[0]]).finish()
    src, _ = os_source(config, conn, fail="subtitles")
    on = Online(config, conn, [src])
    on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)
    on.finish()
    assert notify.is_active(conn, "source_opensubtitles")


# -- Podnapisi through subliminal ---------------------------------------------------------------

class FakeSession:
    def __init__(self, zipped):
        self.zipped = zipped
        self.headers = {}
        self.urls = []

    def get(self, url, params=None, timeout=None):
        self.urls.append((url, params))
        if url.endswith("/search/advanced"):
            return _Resp((FIX / "podnapisi" / "search.json").read_bytes())
        return _Resp(self.zipped)

    def close(self):
        pass


class _Resp:
    def __init__(self, content):
        self.content = content
        self.text = content.decode("utf-8", "replace")

    def raise_for_status(self):
        pass


def podnapisi_source(zipped):
    from subliminal.providers.podnapisi import PodnapisiProvider
    session = FakeSession(zipped)

    class Provider(PodnapisiProvider):
        def initialize(self):
            self.session = session

    return Podnapisi(Provider), session


def zip_of(name, text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, text.encode("cp1253"))
    return buf.getvalue()


def test_podnapisi_lists_and_downloads_through_subliminal(config, conn):
    src, session = podnapisi_source(zip_of("Cloud.srt", greek_sub("p")))
    items = src.search(RELEASE, [CLOUD_MOVIE])
    assert [i.id for i in items] == ["aBc1"]                             # the 2009 movie is left out
    assert items[0].name == "Cloud.2024.1080p.WEB-DL.H264-PODGRP.srt"
    assert items[0].listing == {"release name": "Cloud.2024.1080p.WEB-DL.H264-PODGRP"}
    assert session.urls[0][1]["language"] == "el" and session.urls[0][1]["year"] == 2024
    on = Online(config, conn, [src])
    [cand] = on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)
    assert cand.prepared.is_greek and cand.prepared.encoding in ("cp1253", "iso-8859-7")


# -- whole runs ------------------------------------------------------------------------------

def run_with(config, conn, sources, engines=None):
    return run_once(config, conn, client=tmdb.Client("k", Recorded()), inspect=fake_inspect,
                    runner=engines or Engines(), online=Online(config, conn, sources))


def test_online_sub_passes_after_the_official_one_fails(config, conn):
    movie(config)
    src, _ = os_source(config, conn, texts={90020: greek_sub("w", wrong=True)})
    run_with(config, conn, [src])
    row = unit_row(conn)
    assert row["state"] == "to_review"
    cands = cand_rows(conn, row["id"])
    assert [(c["source"], c["original_name"], c["is_winner"]) for c in cands] == [
        ("opensubtitles", "Cloud.2024.720p.BluRay.x264-GrpA.srt", 0),       # Official from the listing
        ("opensubtitles", "Cloud GrpB.srt", 1),                       # same release group
    ]
    assert cands[0]["class"] == "official" and cands[0]["page_url"].startswith("https://www.opensubtitles.com/")
    folder = config.media_dir / config.review_dir / CLOUD
    assert {f"{CLOUD}.el.srt", "WINNER_Cloud GrpB.srt", "Cloud.2024.720p.BluRay.x264-GrpA.srt"} <= set(files(folder))
    assert not notify.is_active(conn, "source_opensubtitles")


def test_limit_reached_keeps_the_movie_for_the_next_run(config, conn):
    movie(config)
    anon = replace(config, opensubtitles_user=None, opensubtitles_pass=None)
    src, _ = os_source(anon, conn, remaining=1, texts={90020: greek_sub("w", wrong=True)})
    result = run_with(anon, conn, [src])
    row = unit_row(conn)
    assert row["state"] == "searching" and row["location"] == ""
    assert row["reason"] == "OpenSubtitles daily limit reached: 2 subs not tried yet"
    assert (anon.media_dir / CLOUD).is_dir()
    assert files(anon.media_dir / CLOUD) == [f"{CLOUD}.mkv"]              # nothing written
    [s] = views.searching(conn)
    assert s["why"] == "OpenSubtitles daily limit reached: 2 subs not tried yet"
    assert "OpenSubtitles daily limit reached; continues at the next run." in views.status(anon, conn)["sub"]
    summary = json.loads(conn.execute("SELECT summary FROM runs WHERE id = ?", (result.run_id,)).fetchone()[0])
    assert summary["opensubtitles_limit"] == "reached"


def test_status_line_has_no_limit_note_on_a_normal_run(config, conn):
    movie(config)
    run_with(config, conn, [os_source(config, conn)[0]])
    assert "daily limit" not in views.status(config, conn)["sub"]


def test_official_from_the_uploader_and_download_count(config, conn):
    """Lab round 6: the -OFFiCiAL- account on OpenSubtitles.com (Decisions log 2026-12-21)."""
    src, _ = os_source(config, conn)
    item = src._listing({"id": "77", "attributes": {
        "language": "el", "release": "Pretty.Woman.1990.1080p.MA.WEB-DL.DDP5.1.H.264-GRPJ",
        "comments": "", "uploader": {"name": "-official-", "rank": "Administrator"},
        "download_count": 1234, "files": [{"file_id": 5, "file_name": "pw.srt"}]}})
    assert item.listing["uploader"] == "-official-" and item.downloads == 1234
    cand = Online(config, conn, [src])._candidate(item, parse_release("Pretty.Woman.1990.1080p.WEBRip-GRPDD"))
    assert cand.cls == C.OFFICIAL and cand.signal == 'uploader "-official-"'
    assert cand.downloads == 1234 and cand.match_priority == 2           # WEB-DL and WEBRip: same type


def test_official_from_the_greek_comment():
    assert C.find_signal("✔️ ΕΠΙΣΗΜΟΙ ΥΠΟΤΙΤΛΟΙ ✔️", C.DEFAULT_SIGNALS) == "ΕΠΙΣΗΜΟΙ ΥΠΟΤΙΤΛΟΙ"
    assert C.find_signal("Επίσημοι υπότιτλοι", C.DEFAULT_SIGNALS) == "ΕΠΙΣΗΜΟΙ ΥΠΟΤΙΤΛΟΙ"


def test_download_over_5_mb_is_skipped_not_a_source_failure(config, conn):
    big = "x" * (online.MAX_DOWNLOAD + 10)
    src, _ = os_source(config, conn, texts={90010: big})
    on = Online(config, conn, [src])
    on.start()
    cands = on.search(RELEASE, [CLOUD_MOVIE], config.work_dir, None)
    c1 = next(c for c in cands if c.remote == "opensubtitles:9001")
    assert c1.prepared is None                       # not used
    assert not on.runs["opensubtitles"].failed       # the source still counts as working
