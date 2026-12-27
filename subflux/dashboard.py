"""The dashboard (SPEC §10): a local web page on DASHBOARD_PORT.

Same structure as qbitpull's dashboard: one Python-served page per screen,
no build step, a JSON API polled every few seconds. The look follows shadcn's
dark theme, written as plain HTML and CSS (Decisions log 2026-12-18).

Pages: / (dashboard), /searching (Still searching), /settings.
API:   GET /api/state, /api/unit/<id>, /api/unit/<id>/cleanup, /api/unit/<id>/movies?q=,
           /api/searching, /api/settings
       POST /api/run, /api/settings/ignored, /api/settings/test-notification,
            /api/unit/<id>/(approve|retry|search-again|done|ignore|pick)  (chunk 14)
"""
from __future__ import annotations

import html
import ipaddress
import json
import logging
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional

from subflux import actions, copyqueue, db, notify, online, reconcile, scanner, schedule, tmdb, tracks, views
from subflux.config import Config
from subflux.fsops import FileOps

log = logging.getLogger("subflux.dashboard")

StartRun = Callable[[], str]        # returns "started" or "busy"
FONTS = Path(__file__).parent / "static" / "fonts"     # IBM Plex, SIL Open Font License
BUSY = "SubFlux is busy with a run. Try again when it ends."
# Security audit 2026-12-27: the dashboard's own requests carry this header. A web
# page on another site can't add it without the browser asking first (a preflight),
# which SubFlux never allows, so cross-site POSTs are refused.
MARK_HEADER = "X-SubFlux"


def host_allowed(host_header: Optional[str], extra: tuple[str, ...] = ()) -> bool:
    """True when the browser reached the dashboard by an address of this network:
    an IP, a name without a dot (crucible), localhost, *.local, *.ts.net, or a name
    in DASHBOARD_HOSTS. Refusing other names stops DNS rebinding."""
    if not host_header:
        return True                   # not a browser (browsers always send Host)
    host = host_header.strip().lower()
    if host.startswith("["):          # [::1]:8687
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    host = host.rstrip(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if "." not in host or host == "localhost" or host.endswith((".local", ".ts.net")):
        return True
    return host in {h.strip().lower().rstrip(".") for h in extra}


def wrong_host_page(host: str) -> str:
    return (HEAD.replace("__TITLE__", "Unknown address · SubFlux").replace("__FAVICON__", favicon())
            + '<div class="wrap"><section class="card" style="max-width:640px;display:flex;flex-direction:column;gap:8px">'
            + '<h1 style="font-size:20px;font-weight:600">SubFlux doesn\'t recognise this address</h1>'
            + '<p class="muted" style="margin:0">The dashboard only answers when it is opened by the server\'s name or IP, '
            + 'a <span class="mono">.local</span> or Tailscale name. This protects it from other websites.</p>'
            + '<p class="muted" style="margin:0">If you open it as <span class="mono">' + html.escape(host) + '</span> on purpose, '
            + 'add that name to <span class="mono">DASHBOARD_HOSTS</span> in the container settings and restart SubFlux.</p>'
            + '</section></div></body></html>')


def reconcile_on_open(config: Config) -> None:
    """The manual-move check, once per page open (Decisions log 2026-12-18).
    Skipped while a run holds the lock: the run does its own at the start."""
    conn = db.connect(config.db_path)
    lock = schedule.RunLock(config.config_dir, conn)
    try:
        if not lock.acquire():
            return
        try:
            reconcile.reconcile(config, conn, FileOps.from_config(config))
        except Exception:
            log.exception("Checking folders moved by hand failed; the next run tries again")
        finally:
            lock.release()
    finally:
        conn.close()


class Dashboard:
    def __init__(self, config: Config, start_run: StartRun, host: str = "0.0.0.0",
                 port: Optional[int] = None, reconcile_on_load: bool = True,
                 client: Optional[tmdb.Client] = None, inspect=tracks.inspect):
        self.config = config
        self.client = client
        self.inspect = inspect
        self.start_run = start_run
        self.reconcile_on_load = reconcile_on_load
        handler = type("Handler", (_Handler,), {"app": self})
        self.server = ThreadingHTTPServer((host, config.dashboard_port if port is None else port), handler)
        self.server.daemon_threads = True
        self.thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def start(self) -> "Dashboard":
        self.thread = threading.Thread(target=self.server.serve_forever, name="dashboard", daemon=True)
        self.thread.start()
        log.info("Dashboard on port %s", self.port)
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # -- data -----------------------------------------------------------------------

    def _with_conn(self, fn):
        conn = db.connect(self.config.db_path)
        try:
            return fn(conn)
        finally:
            conn.close()

    def state(self) -> dict:
        return self._with_conn(lambda c: {"status": views.status(self.config, c),
                                          "groups": views.entries(self.config, c)})

    def unit(self, unit_id: int) -> Optional[dict]:
        return self._with_conn(lambda c: views.details(self.config, c, unit_id))

    def searching(self) -> dict:
        return self._with_conn(lambda c: {"rows": views.searching(c)})

    def settings(self) -> dict:
        return self._with_conn(lambda c: {
            "ignored": scanner.get_ignored_folders(c, self.config),
            "always": list(self.config.status_dirs),
            "notifications": notify.settings(self.config),
            "online": online.settings(self.config, c),
        })

    def test_notification(self) -> dict:
        return self._with_conn(lambda c: notify.test(self.config, c))

    def save_ignored(self, values) -> dict:
        folders = views.clean_ignored(values)

        def save(c):
            scanner.set_ignored_folders(c, folders)
            log.info("Ignored folders changed in the dashboard: %s", ", ".join(folders) or "none")
            return {"ignored": scanner.get_ignored_folders(c, self.config)}
        return self._with_conn(save)


    # -- actions (chunk 14) ---------------------------------------------------------

    def _actions(self, conn) -> actions.Actions:
        return actions.Actions(self.config, conn, client=self.client, inspect=self.inspect)

    def act(self, unit_id: int, name: str, body: dict) -> tuple[int, dict]:
        """One button, under the run lock. 200 with the toast (or a question
        to confirm first), 409 with the message shown under the buttons."""
        conn = db.connect(self.config.db_path)
        lock = schedule.RunLock(self.config.config_dir, conn)
        try:
            if not lock.acquire():
                return 409, {"error": BUSY}
            try:
                a = self._actions(conn)
                if name == "approve":
                    r = a.approve(unit_id)
                elif name == "retry":
                    r = a.retry(unit_id)
                elif name == "search-again":
                    r = a.search_again(unit_id)
                elif name == "done":
                    r = a.done_dub(unit_id, confirmed=bool(body.get("confirm")))
                elif name == "ignore":
                    r = a.ignore(unit_id)
                else:
                    try:
                        tmdb_id = int(body.get("tmdb_id"))
                    except (TypeError, ValueError):
                        return 400, {"error": "No movie was picked."}
                    r = a.pick(unit_id, tmdb_id)
                return 200, {"message": r.message, "confirm": r.confirm, "dry_run": self.config.dry_run}
            except actions.ActionError as exc:
                return 409, {"error": str(exc)}
            finally:
                lock.release()
        finally:
            conn.close()

    # -- copy queue (chunk 15): no run lock, Copy to Movies works during runs ---------

    def copy_act(self, unit_id: int, name: str) -> tuple[int, dict]:
        def do(c):
            try:
                if name == "copy":
                    msg = copyqueue.add(self.config, c, unit_id)
                elif name == "copy-remove":
                    msg = copyqueue.remove(c, unit_id)
                else:
                    msg = copyqueue.retry(self.config, c, unit_id)
                return 200, {"message": msg, "dry_run": self.config.dry_run}
            except copyqueue.QueueError as exc:
                return 409, {"error": str(exc)}
        return self._with_conn(do)

    def queue(self) -> dict:
        return self._with_conn(lambda c: copyqueue.view(self.config, c))

    def pause_queue(self, paused: bool) -> dict:
        return self._with_conn(lambda c: {"message": copyqueue.set_paused(c, paused), "paused": paused})

    def cleanup(self, unit_id: int) -> tuple[int, dict]:
        conn = db.connect(self.config.db_path)
        lock = schedule.RunLock(self.config.config_dir, conn)
        try:
            if not lock.acquire():
                return 409, {"error": BUSY}
            try:
                return 200, self._actions(conn).cleanup_plan(unit_id)
            except actions.ActionError as exc:
                return 409, {"error": str(exc)}
            finally:
                lock.release()
        finally:
            conn.close()

    def movies(self, unit_id: int, query: str) -> tuple[int, dict]:
        def find(c):
            try:
                return 200, self._actions(c).movie_options(unit_id, query)
            except actions.ActionError as exc:
                return 409, {"error": str(exc)}
        return self._with_conn(find)


HELPER_NAME = "windows/install-review-helper.ps1"


def helper_script(config: Config) -> bytes:
    """The Review helper installer with SMB_ROOT filled in (SPEC §12): Windows
    line endings and a UTF-8 BOM, which Windows PowerShell 5.1 needs."""
    text = (Path(__file__).parent / "static" / HELPER_NAME).read_text(encoding="utf-8")
    text = text.replace("__SMB_ROOT__", config.smb_root.rstrip("\\").replace("'", "''"))
    return text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8-sig")


class _Handler(BaseHTTPRequestHandler):
    app: Dashboard
    server_version = "SubFlux"

    def _host_ok(self, path: str) -> bool:
        host = self.headers.get("Host")
        if host_allowed(host, self.app.config.dashboard_hosts):
            return True
        log.warning("Dashboard: refused a request for %s addressed to %r (not a known address; see DASHBOARD_HOSTS)",
                    path, host)
        if path.startswith("/api/"):
            self._json({"error": "Unknown address. Add it to DASHBOARD_HOSTS."}, 421)
        else:
            self._send(wrong_host_page(host or "").encode("utf-8"), "text/html; charset=utf-8", 421)
        return False

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if not self._host_ok(path):
            return
        try:
            if path == "/":
                if self.app.reconcile_on_load:
                    reconcile_on_open(self.app.config)
                return self._html(page("SubFlux", MAIN_BODY, MAIN_JS))
            if path == "/searching":
                return self._html(page("Still searching · SubFlux", SEARCHING_BODY, SEARCHING_JS))
            if path == "/settings":
                return self._html(page("Settings · SubFlux", SETTINGS_BODY, SETTINGS_JS))
            if path == "/api/state":
                return self._json(self.app.state())
            if path == "/" + HELPER_NAME:
                return self._send(helper_script(self.app.config), "application/octet-stream",
                                  headers={"Content-Disposition": f'attachment; filename="{HELPER_NAME.split("/")[-1]}"'})
            m = re.fullmatch(r"/fonts/([a-z0-9-]+\.woff2)", path)
            if m and (FONTS / m.group(1)).is_file():
                return self._send((FONTS / m.group(1)).read_bytes(), "font/woff2", cache="public, max-age=31536000")
            m = re.fullmatch(r"/api/unit/(\d+)/cleanup", path)
            if m:
                return self._json(*reversed(self.app.cleanup(int(m.group(1)))))
            m = re.fullmatch(r"/api/unit/(\d+)/movies", path)
            if m:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("q", [""])[0]
                return self._json(*reversed(self.app.movies(int(m.group(1)), query[:200])))
            m = re.fullmatch(r"/api/unit/(\d+)", path)
            if m:
                data = self.app.unit(int(m.group(1)))
                return self._json(data) if data else self._json({"error": "Not found"}, 404)
            if path == "/api/searching":
                return self._json(self.app.searching())
            if path == "/api/settings":
                return self._json(self.app.settings())
            if path == "/api/queue":
                return self._json(self.app.queue())
            self._json({"error": "Not found"}, 404)
        except Exception:
            log.exception("Dashboard request %s failed", path)
            self._json({"error": "Something went wrong. Details are in the log."}, 500)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not self._host_ok(path):
            return
        if self.headers.get(MARK_HEADER) != "1" or not self._same_origin():
            log.warning("Dashboard: refused %s without SubFlux's request mark (another website?)", path)
            return self._json({"error": "Refused: this request didn't come from the SubFlux dashboard."}, 403)
        try:
            if path == "/api/run":
                result = self.app.start_run()
                return self._json({"result": result}, 202 if result == "started" else 409)
            if path == "/api/settings/test-notification":
                return self._json(self.app.test_notification())
            if path == "/api/settings/ignored":
                body = self._body()
                try:
                    return self._json(self.app.save_ignored(body.get("folders")))
                except ValueError as exc:
                    return self._json({"error": str(exc)}, 400)
            m = re.fullmatch(r"/api/unit/(\d+)/(copy|copy-remove|copy-retry)", path)
            if m:
                return self._json(*reversed(self.app.copy_act(int(m.group(1)), m.group(2))))
            m = re.fullmatch(r"/api/notices/([a-z_]+)/dismiss", path)
            if m:
                ok = self.app._with_conn(lambda c: notify.dismiss(c, m.group(1)))
                return self._json({"ok": ok}, 200 if ok else 404)
            if path in ("/api/queue/pause", "/api/queue/resume"):
                return self._json(self.app.pause_queue(path.endswith("pause")))
            m = re.fullmatch(r"/api/unit/(\d+)/(approve|retry|search-again|done|ignore|pick)", path)
            if m:
                return self._json(*reversed(self.app.act(int(m.group(1)), m.group(2), self._body())))
            self._json({"error": "Not found"}, 404)
        except Exception:
            log.exception("Dashboard request %s failed", path)
            self._json({"error": "Something went wrong. Details are in the log."}, 500)

    def _same_origin(self) -> bool:
        """An Origin header, when the browser sends one, must name this host."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urllib.parse.urlsplit(origin).netloc.lower() == (self.headers.get("Host") or "").lower()

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length or length > 1_000_000:
            return {}
        try:
            data = json.loads(self.rfile.read(length))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _send(self, body: bytes, ctype: str, code: int = 200, cache: str = "no-store",
              headers: Optional[dict] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _html(self, text: str) -> None:
        self._send(text.encode("utf-8"), "text/html; charset=utf-8")

    def _json(self, data, code: int = 200) -> None:
        self._send(json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code)

    def log_message(self, format, *args):     # noqa: A002 (BaseHTTPRequestHandler's name)
        log.debug("dashboard: " + format, *args)


# -- pages ------------------------------------------------------------------------------

def favicon(color: str = "#9cb77a") -> str:
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
           + ICON_PATHS.replace('fill="#9cb77a"', f'fill="{color}"') + '</svg>')
    return "data:image/svg+xml," + urllib.parse.quote(svg)


def page(title: str, body: str, script: str) -> str:
    return (HEAD.replace("__TITLE__", title).replace("__FAVICON__", favicon()) + body + "<script>" + COMMON_JS + script + "</script></body></html>")


HEAD = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="icon" id="favicon" href="__FAVICON__">
<style>
@font-face{font-family:"IBM Plex Sans";font-weight:400;font-display:swap;src:url(/fonts/ibm-plex-sans-latin-400-normal.woff2) format("woff2");unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:"IBM Plex Sans";font-weight:500;font-display:swap;src:url(/fonts/ibm-plex-sans-latin-500-normal.woff2) format("woff2");unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:"IBM Plex Sans";font-weight:600;font-display:swap;src:url(/fonts/ibm-plex-sans-latin-600-normal.woff2) format("woff2");unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:"IBM Plex Sans";font-weight:400;font-display:swap;src:url(/fonts/ibm-plex-sans-latin-ext-400-normal.woff2) format("woff2");unicode-range:U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF}
@font-face{font-family:"IBM Plex Sans";font-weight:500;font-display:swap;src:url(/fonts/ibm-plex-sans-latin-ext-500-normal.woff2) format("woff2");unicode-range:U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF}
@font-face{font-family:"IBM Plex Sans";font-weight:600;font-display:swap;src:url(/fonts/ibm-plex-sans-latin-ext-600-normal.woff2) format("woff2");unicode-range:U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF}
@font-face{font-family:"IBM Plex Sans";font-weight:400;font-display:swap;src:url(/fonts/ibm-plex-sans-greek-400-normal.woff2) format("woff2");unicode-range:U+0370-0377,U+037A-037F,U+0384-038A,U+038C,U+038E-03A1,U+03A3-03FF}
@font-face{font-family:"IBM Plex Sans";font-weight:500;font-display:swap;src:url(/fonts/ibm-plex-sans-greek-500-normal.woff2) format("woff2");unicode-range:U+0370-0377,U+037A-037F,U+0384-038A,U+038C,U+038E-03A1,U+03A3-03FF}
@font-face{font-family:"IBM Plex Sans";font-weight:600;font-display:swap;src:url(/fonts/ibm-plex-sans-greek-600-normal.woff2) format("woff2");unicode-range:U+0370-0377,U+037A-037F,U+0384-038A,U+038C,U+038E-03A1,U+03A3-03FF}
@font-face{font-family:"IBM Plex Mono";font-weight:400;font-display:swap;src:url(/fonts/ibm-plex-mono-latin-400-normal.woff2) format("woff2");unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}
@font-face{font-family:"IBM Plex Mono";font-weight:400;font-display:swap;src:url(/fonts/ibm-plex-mono-latin-ext-400-normal.woff2) format("woff2");unicode-range:U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF}
/* Earthy "stone" theme (Decisions log 2026-12-19). The previous zinc set is logged there for a revert. */
:root{--bg:#0c0a09;--card:#1c1917;--inset:#141210;--hover:#262220;--border:#292524;--line:#35302c;
--fg:#fafaf9;--fg2:#d6d3d1;--fg3:#a8a29e;--on-fg:#1c1917;
--sage:#9cb77a;--sage-bar:#7d9a5a;--terra:#e48a6c;--terra-bar:#b4532f;--ochre:#dcae55;--ochre-text:#e8c27a;
--teal:#7fb0ac;--plum:#bf9ac2;--none-bar:#57534e}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.55 "IBM Plex Sans","Segoe UI",system-ui,sans-serif;-webkit-font-smoothing:antialiased}
a{color:var(--fg);text-underline-offset:3px}a:hover{color:var(--fg2)}
.wrap{max-width:1200px;margin:0 auto;padding:20px 24px 64px;display:flex;flex-direction:column;gap:20px}
.mono{font-family:"IBM Plex Mono",Consolas,ui-monospace,monospace}
.muted{color:var(--fg3)}
h1,h2,h3{margin:0;line-height:1.3}
.header{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;padding-bottom:16px;border-bottom:1px solid var(--border)}
.brand{display:flex;align-items:center;gap:10px}.brand h1{font-size:18px;font-weight:600}
.nav{display:flex;flex-wrap:wrap;gap:4px}
.btn{display:inline-flex;align-items:center;gap:8px;height:36px;padding:0 14px;border-radius:6px;font-size:14px;font-weight:500;line-height:1;font-family:inherit;cursor:pointer;white-space:nowrap;text-decoration:none;border:1px solid var(--line);background:transparent;color:var(--fg)}
.btn:hover{background:var(--hover);color:var(--fg)}
.btn:disabled{opacity:.45;cursor:not-allowed}.btn:disabled:hover{background:transparent}
.btn-p{background:var(--fg);color:var(--on-fg);border-color:var(--fg)}.btn-p:hover{background:#e7e5e4;color:var(--on-fg)}.btn-p:disabled:hover{background:var(--fg)}
.btn-g{border-color:transparent;color:var(--fg2)}
.btn-s{height:28px;padding:0 8px;font-size:13px}
.btn-i{width:32px;height:32px;padding:0;justify-content:center;border-color:transparent;color:var(--fg3)}
.bdg{display:inline-flex;align-items:center;gap:6px;min-height:22px;padding:0 8px;border-radius:6px;font-size:12px;font-weight:500;border:1px solid var(--line);color:var(--fg2);white-space:nowrap}
.t-red{background:#e48a6c1f;color:var(--terra);border-color:#e48a6c55}.t-amber{background:#dcae551f;color:var(--ochre);border-color:#dcae5555}
.t-blue{background:#7fb0ac1f;color:var(--teal);border-color:#7fb0ac55}.t-violet{background:#bf9ac21f;color:var(--plum);border-color:#bf9ac255}
.t-green{background:#9cb77a1f;color:var(--sage);border-color:#9cb77a55}.t-grey{background:#a8a29e1f;color:var(--fg3);border-color:#a8a29e55}
.t-white{background:#fafaf91f;color:var(--fg);border-color:#fafaf955}
.dot{width:8px;height:8px;border-radius:50%;flex:none;background:currentColor}
@keyframes pulse{50%{opacity:.35}}.pulse{animation:pulse 1.6s ease-in-out infinite}
@media (prefers-reduced-motion:reduce){.pulse{animation:none}}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:20px}
.banner{border:1px solid;border-radius:8px;padding:12px 16px;display:flex;gap:12px;align-items:flex-start}
.banner .bt{font-weight:500}.banner .bx{color:var(--fg2)}
.b-warning{border-color:#dcae5566;background:#dcae5514;color:var(--ochre)}.b-error{border-color:#e48a6c66;background:#e48a6c14;color:var(--terra)}
.empty{background:var(--card);border:1px dashed var(--line);border-radius:12px;padding:48px 24px;text-align:center;display:flex;flex-direction:column;gap:6px;align-items:center}
.skel{background:var(--card);border-radius:12px}
.t{width:100%;border-collapse:separate;border-spacing:0;font-size:13px}
.t th{text-align:left;font-weight:500;color:var(--fg3);padding:8px 12px;border-bottom:1px solid var(--line)}
.t td{padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}
.t tbody tr:last-child td{border-bottom:0}
.tablebox{overflow-x:auto;border:1px solid var(--line);border-radius:8px;background:var(--card)}
input.inp{height:36px;padding:0 12px;border-radius:6px;border:1px solid var(--line);background:var(--inset);color:var(--fg);font:inherit}
input.inp::placeholder{color:var(--fg3)}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
*:focus-visible{outline:2px solid var(--fg2);outline-offset:2px}
/* dashboard */
.status{display:flex;flex-direction:column;gap:16px}
.status-top{display:flex;flex-wrap:wrap;gap:16px;align-items:center;justify-content:space-between}
.status-line{display:flex;align-items:center;gap:8px;font-size:15px;font-weight:500;overflow-wrap:anywhere}
.queue{border-top:1px solid var(--line);padding-top:16px;display:flex;flex-wrap:wrap;gap:16px 24px;align-items:flex-end}
.bar{height:6px;border-radius:3px;background:var(--line);overflow:hidden}.bar>div{height:100%;background:var(--fg);border-radius:3px}
/* copy queue (chunk 15) */
.qbars{flex:1 1 320px;min-width:0;display:flex;flex-direction:column;gap:6px}
.qline{display:flex;flex-wrap:wrap;justify-content:space-between;gap:2px 12px;font-size:13px}.qline>span:first-child{overflow-wrap:anywhere;min-width:0}
.bar.paused>div{background:var(--fg3)}.bar.thin{height:4px}.bar.thin>div{background:var(--fg2)}
.qbtns{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.qsec{display:flex;flex-direction:column;gap:8px}.qsec h3{font-size:14px;font-weight:600}
.qitem{background:var(--inset);border:1px solid var(--line);border-radius:8px;padding:10px 12px;display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px}
.qitem>div{flex:1 1 240px;min-width:0;display:flex;flex-direction:column;gap:4px}
.count{background:var(--hover);border-color:var(--hover)}
.group{display:flex;flex-direction:column;gap:12px}
.ghead{display:flex;flex-wrap:wrap;align-items:center;gap:8px 10px}
.tip{position:relative;display:inline-flex}
.gtitle{all:unset;font-size:16px;font-weight:600;line-height:1.3;cursor:help;text-decoration:underline dotted var(--fg3);text-decoration-thickness:1px;text-underline-offset:5px}
.gtitle:focus-visible{outline:2px solid var(--fg2);outline-offset:3px;border-radius:2px}
.tip>[role=tooltip]{display:none;position:absolute;left:0;top:30px;z-index:20;width:max-content;max-width:300px;background:var(--fg);color:var(--on-fg);font-size:13px;font-weight:400;line-height:1.45;padding:8px 10px;border-radius:6px;box-shadow:0 8px 24px #0006}
.tip:hover>[role=tooltip],.tip:focus-within>[role=tooltip],.tip.show>[role=tooltip]{display:block}
.list{background:var(--card);border:1px solid var(--border);border-radius:12px;overflow:hidden}
.row+.row{border-top:1px solid var(--line)}
.rowmain{display:flex;gap:8px 12px;align-items:flex-start;padding:14px 16px}
.rowmain .btn-i{margin:-4px 0 0 -8px}
.rowmain .btn-i:hover{background:var(--hover)}
.chev{transition:transform .15s}.open .chev{transform:rotate(90deg)}
.rbody{flex:1;min-width:0;display:flex;flex-direction:column;gap:6px}
.rtitle{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px}
.rtitle a{font-size:15px;font-weight:500;text-decoration:none;overflow-wrap:anywhere}
.rtitle .plain{font-size:15px;font-weight:500;overflow-wrap:anywhere}
.folder{font-size:12px;color:var(--fg3);overflow-wrap:anywhere}
.reason{color:var(--fg2);overflow-wrap:anywhere}.reason.warn{color:var(--ochre-text)}
.picks{padding:0 16px 16px 16px;display:flex;flex-direction:column;gap:8px}
.pickgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:8px}
.pick{background:var(--inset);border:1px solid var(--line);border-radius:8px;padding:12px;display:flex;flex-direction:column;gap:2px}
.details{border-top:1px solid var(--line);padding:20px 16px 20px 44px;display:flex;flex-direction:column;gap:24px;background:var(--inset);box-shadow:inset 0 6px 8px -6px #0008}
.details .tablebox{background:var(--inset)}
.match{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;font-size:13px;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px 10px 14px}
.dgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:24px}
.dcol{display:flex;flex-direction:column;gap:10px;min-width:0}
.dcol h3,.details h3{font-size:14px;font-weight:600}
dl.facts{margin:0;display:grid;grid-template-columns:120px minmax(0,1fr);gap:8px 12px;font-size:13px}
dl.facts dt{color:var(--fg3)}dl.facts dd{margin:0;overflow-wrap:anywhere}
.sub2{display:block;color:var(--fg3);font-size:12px}
.change.large{color:var(--ochre)}
.fitbar{position:relative;display:flex;height:10px;gap:1px;border-radius:3px;overflow:hidden}
.fitbar.mini{height:6px;margin-top:6px}
.fitbar span{min-width:2px}.k-good{background:var(--sage-bar)}.k-poor{background:var(--terra-bar)}.k-none{background:var(--none-bar)}
.cut{position:absolute;top:0;bottom:0;width:2px;background:var(--fg)}
.axis{display:flex;justify-content:space-between;font-size:11px;color:var(--fg3)}
.legend{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:12px;color:var(--fg3)}
.legend span{display:inline-flex;align-items:center;gap:6px}.legend i{width:10px;height:10px;border-radius:2px;display:inline-block}
.poor{border:1px solid #b4532f88;background:#b4532f1f;border-radius:8px;padding:10px 12px;font-size:13px}
.history{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:8px;font-size:13px}
.history li{display:flex;gap:16px}.history li>span:last-child{min-width:0;overflow-wrap:anywhere}.history .when{color:var(--fg3);flex:none;width:150px;font-size:12px;padding-top:1px}
.old{background:#dcae550f}
.why{font-size:13px;color:var(--ochre-text);margin-top:4px}
.chip{font-size:13px;padding:4px 10px;border-radius:6px;background:var(--inset);border:1px solid var(--line);color:var(--fg2)}
dialog{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:12px;padding:24px;width:min(520px,calc(100vw - 32px));box-shadow:0 16px 48px #0008}
dialog::backdrop{background:#000b}
dialog .x{position:absolute;top:12px;right:12px}
/* actions (chunk 14) */
.rbody{flex:1 1 320px}
.rowmain{flex-wrap:wrap}
.actcol{flex:0 1 auto;display:flex;flex-direction:column;align-items:flex-end;gap:6px;max-width:100%;margin-left:auto}
.acts{display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end}
.acterr{font-size:13px;color:var(--terra);max-width:380px;text-align:right;overflow-wrap:anywhere}
.spin{width:14px;height:14px;border-radius:50%;border:2px solid currentColor;border-right-color:transparent;animation:spin .7s linear infinite;flex:none}
@keyframes spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.spin{animation:none;border-right-color:currentColor;opacity:.6}}
.toasts{position:fixed;right:16px;bottom:16px;z-index:50;display:flex;flex-direction:column;gap:8px;width:min(420px,calc(100vw - 32px))}
.toast{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 8px 12px 14px;display:flex;gap:10px;align-items:flex-start;box-shadow:0 8px 24px #0008;font-size:14px;color:var(--fg2)}
.toast>span{flex:1;min-width:0;padding-top:5px;overflow-wrap:anywhere}
.toast .ok{color:var(--sage);flex:none;margin-top:7px}.toast.dry .ok{color:var(--ochre)}
.plist{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:8px;max-height:min(420px,50vh);overflow-y:auto}
.plist .pick{flex-direction:row;flex-wrap:wrap;align-items:center;gap:8px 12px}
.plist .pick>div{flex:1 1 220px;min-width:0;display:flex;flex-direction:column;gap:2px}
.clist{margin:0;padding-left:18px;color:var(--fg2);display:flex;flex-direction:column;gap:6px}
.files{margin:4px 0 0;padding:0;list-style:none;font-size:12px;color:var(--fg3)}
.files li{overflow-wrap:anywhere}
@media (max-width:640px){.rbody{flex:1 1 0}.actcol{width:100%;align-items:flex-start;padding-left:32px}.acts{justify-content:flex-start}.acterr{text-align:left}}
@media (max-width:640px){.wrap{padding:16px 12px 48px}.details{padding:16px 12px}dl.facts{grid-template-columns:1fr;gap:2px 0}dl.facts dd{margin-bottom:8px}.history li{flex-direction:column;gap:0}}
</style></head><body>
"""

# The app icon (icon.svg at the repo root). The play shape's colour changes with
# each main-dashboard load (Decisions log 2026-12-27); sage until the script runs.
ICON_PATHS = ('<rect x="3" y="3" width="122" height="122" rx="26" fill="#1c1917" stroke="#35302c" stroke-width="2"/>'
              '<path class="logo-play" d="M35 26 Q28 22 28 33 V95 Q28 106 38 100 L98 70 Q108 64 98 58Z" fill="#9cb77a"/>'
              '<path d="M44 62 L59 77 L83 48" fill="none" stroke="#1c1917" stroke-width="10" stroke-linecap="round" '
              'stroke-linejoin="round"/>')
LOGO = '<svg width="28" height="28" viewBox="0 0 128 128" aria-hidden="true">' + ICON_PATHS + '</svg>'
BACK = ('<header class="header"><a class="btn" href="/"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="m15 18-6-6 6-6"></path></svg>Back to dashboard</a><span class="brand">' + LOGO +
        '<span style="font-weight:600">SubFlux</span></span></header>')

MAIN_BODY = r"""<div class="wrap">
<header class="header">
  <div class="brand">""" + LOGO + r"""<h1>SubFlux</h1><span id="state-badge" class="bdg t-grey"><span class="dot"></span>Loading</span></div>
  <nav class="nav" aria-label="Main">
    <button class="btn btn-g" id="open-helper"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><path d="M7 10l5 5 5-5"></path><path d="M12 15V3"></path></svg>Review helper</button>
    <a class="btn btn-g" href="/docs/" target="_blank" rel="noopener"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 4h6a4 4 0 0 1 4 4v13a3 3 0 0 0-3-3H2z"></path><path d="M22 4h-6a4 4 0 0 0-4 4v13a3 3 0 0 1 3-3h7z"></path></svg>Documentation</a>
    <a class="btn btn-g" href="/settings"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"></circle><path d="M12 2v3M12 19v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M2 12h3M19 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1"></path></svg>Settings</a>
  </nav>
</header>
<div id="banners" style="display:flex;flex-direction:column;gap:12px"></div>
<div id="main" aria-live="polite">
  <div style="display:flex;flex-direction:column;gap:12px" aria-busy="true" aria-label="Loading">
    <div class="skel pulse" style="height:110px"></div><div class="skel pulse" style="height:76px"></div><div class="skel pulse" style="height:76px"></div>
  </div>
</div>
</div>
<dialog id="helper" aria-labelledby="helper-title">
  <button class="btn btn-i x" aria-label="Close" data-close><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"></path></svg></button>
  <div style="display:flex;flex-direction:column;gap:14px">
    <h2 id="helper-title" style="font-size:18px;font-weight:600;padding-right:32px">Review helper for Windows</h2>
    <p style="margin:0" class="muted">Makes the Review button open a movie's .el.srt in Subtitle Edit, straight from the network share. Install it once per laptop.</p>
    <ol style="margin:0;padding-left:20px;line-height:1.7;color:var(--fg2)">
      <li>Download the installer.</li>
      <li>In your Downloads folder, right-click <span class="mono" style="font-size:13px">install-review-helper.ps1</span> and choose Run with PowerShell. If Windows warns about the file, choose Run once.</li>
      <li>Click Review on a movie. The first time, your browser asks to open the SubFlux link: tick Always allow, then Open.</li>
    </ol>
    <p style="margin:0;font-size:13px" class="muted">It only opens .srt files on the SubFlux share and installs for your Windows user only, with no admin rights. Run the installer again to update it (after changing SMB_ROOT) or remove it. If Windows has no app for .srt files yet, it asks once which one to use: pick Subtitle Edit.</p>
    <div style="display:flex;flex-wrap:wrap;justify-content:flex-end;gap:8px"><button class="btn" data-close>Close</button><a class="btn btn-p" href="/windows/install-review-helper.ps1" download>Download installer</a></div>
  </div>
</dialog>
<dialog id="confirm" aria-labelledby="confirm-title">
  <button class="btn btn-i x" aria-label="Close" data-close><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"></path></svg></button>
  <div style="display:flex;flex-direction:column;gap:14px">
    <h2 id="confirm-title" style="font-size:18px;font-weight:600;padding-right:32px"></h2>
    <div id="confirm-body" style="display:flex;flex-direction:column;gap:12px"></div>
    <div id="confirm-err" role="alert" style="color:var(--terra);font-size:13px"></div>
    <div style="display:flex;flex-wrap:wrap;justify-content:flex-end;gap:8px"><button class="btn" data-close>Cancel</button><button class="btn btn-p" id="confirm-ok"></button></div>
  </div>
</dialog>
<dialog id="picker" aria-labelledby="picker-title" style="width:min(640px,calc(100vw - 32px))">
  <button class="btn btn-i x" aria-label="Close" data-close><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"></path></svg></button>
  <div style="display:flex;flex-direction:column;gap:14px">
    <div style="display:flex;flex-direction:column;gap:4px;padding-right:32px">
      <h2 id="picker-title" style="font-size:18px;font-weight:600">Which movie is this?</h2>
      <div class="mono" id="picker-folder" style="font-size:12px;color:var(--fg3);overflow-wrap:anywhere"></div>
    </div>
    <p id="picker-effect" style="margin:0" class="muted"></p>
    <form id="picker-form" style="display:flex;flex-wrap:wrap;gap:8px" role="search">
      <label style="flex:1 1 260px;display:flex"><span class="sr">Search TMDB by title</span><input class="inp" type="search" id="picker-q" placeholder="Search TMDB by title" style="width:100%"></label>
      <button class="btn" type="submit">Search</button>
    </form>
    <div id="picker-list" aria-live="polite"></div>
    <div id="picker-err" role="alert" style="color:var(--terra);font-size:13px"></div>
  </div>
</dialog>
<dialog id="queue" aria-labelledby="queue-title" style="width:min(640px,calc(100vw - 32px))">
  <button class="btn btn-i x" aria-label="Close" data-close><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"></path></svg></button>
  <div style="display:flex;flex-direction:column;gap:18px">
    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;padding-right:40px">
      <h2 id="queue-title" style="font-size:18px;font-weight:600;flex:1 1 auto">Copy queue</h2><span id="queue-pause"></span>
    </div>
    <div id="queue-body" style="display:flex;flex-direction:column;gap:20px;max-height:min(560px,65vh);overflow-y:auto"></div>
    <div id="queue-err" role="alert" style="color:var(--terra);font-size:13px"></div>
  </div>
</dialog>
<div class="toasts" id="toasts" role="status" aria-live="polite"></div>
"""

SEARCHING_BODY = r"""<div class="wrap">""" + BACK + r"""
<div style="display:flex;flex-direction:column;gap:6px">
  <h1 style="font-size:24px;font-weight:600">Still searching <span class="muted" id="count" style="font-weight:400"></span></h1>
  <p style="margin:0" class="muted">Movies with no usable sub yet. They stay in /unforged and SubFlux tries again every run. Oldest first.</p>
</div>
<div id="tools" style="display:none;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between">
  <label style="position:relative;flex:0 1 360px;display:flex"><span class="sr">Filter by title</span>
    <input class="inp" type="search" id="q" placeholder="Filter by title" style="width:100%"></label>
  <span class="legend"><span><i style="background:#dcae5540;border:1px solid #dcae5599"></i>Searching for more than 6 months</span></span>
</div>
<div id="list" aria-live="polite"><div class="skel pulse" style="height:240px"></div></div>
</div>
"""

SETTINGS_BODY = r"""<div class="wrap">""" + BACK + r"""
<h1 style="font-size:24px;font-weight:600">Settings</h1>
<section class="card" style="max-width:720px;display:flex;flex-direction:column;gap:12px">
  <div><h2 style="font-size:16px;font-weight:600">Online sources</h2>
  <p style="margin:6px 0 0" class="muted">The OpenSubtitles.com account is set in OPENSUBTITLES_USER, OPENSUBTITLES_PASS and OPENSUBTITLES_API_KEY in the container settings. Subs4Free and Podnapisi need no account.</p></div>
  <div id="online"><div class="skel pulse" style="height:36px"></div></div>
</section>
<section class="card" style="max-width:720px;display:flex;flex-direction:column;gap:16px">
  <div><h2 style="font-size:16px;font-weight:600">Ignored folders</h2>
  <p style="margin:6px 0 0" class="muted">Folders in /unforged that SubFlux never touches. Use the folder name; <span class="mono">*</span> matches anything, so <span class="mono">cross-seed*</span> also covers cross-seed-old. Changes apply from the next run.</p></div>
  <div id="ignored"><div class="skel pulse" style="height:120px"></div></div>
  <form id="add" style="display:flex;flex-wrap:wrap;gap:8px">
    <label style="flex:1 1 260px;display:flex"><span class="sr">New ignored folder</span><input class="inp mono" id="draft" placeholder="Folder name, e.g. cross-seed" style="width:100%"></label>
    <button class="btn" type="submit">Add folder</button>
  </form>
  <div id="msg" role="status" style="font-size:13px"></div>
</section>
<section class="card" style="max-width:720px;display:flex;flex-direction:column;gap:12px">
  <h2 style="font-size:16px;font-weight:600">Always ignored</h2>
  <p style="margin:0" class="muted">SubFlux's own folders are always ignored and don't need to be added.</p>
  <div id="always" style="display:flex;flex-wrap:wrap;gap:8px"></div>
</section>
<section class="card" style="max-width:720px;display:flex;flex-direction:column;gap:12px">
  <div><h2 style="font-size:16px;font-weight:600">Notifications</h2>
  <p style="margin:6px 0 0" class="muted">SubFlux only notifies you about problems, such as a rejected TMDB key or a failed copy. The addresses are set in NOTIFY_URLS in the container settings.</p></div>
  <div id="notify"><div class="skel pulse" style="height:36px"></div></div>
  <div id="nmsg" role="status" style="font-size:13px"></div>
</section>
</div>
"""

COMMON_JS = r"""
// Logo colour (Decisions log 2026-12-27): sage, ochre, teal, terracotta.
const LOGO_COLORS=['#9cb77a','#dcae55','#7fb0ac','#e48a6c'];
const ICON_TPL='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'+(document.querySelector('.brand svg')||{innerHTML:''}).innerHTML+'</svg>';
function logoIdx(){try{const v=parseInt(localStorage.getItem('subflux.logo'),10);return v>=0&&v<4?v:0;}catch(e){return 0;}}
function setLogo(i){const c=LOGO_COLORS[i];document.querySelectorAll('.logo-play').forEach(p=>p.setAttribute('fill',c));
  const f=document.getElementById('favicon');if(f&&ICON_TPL.includes('logo-play'))f.href='data:image/svg+xml,'+encodeURIComponent(ICON_TPL.replace(/(class="logo-play"[^>]*fill=")[^"]*/,'$1'+c));}
function spinLogo(){const from=logoIdx(),to=(from+1)%4;try{localStorage.setItem('subflux.logo',String(to));}catch(e){}
  const p=document.querySelector('.logo-play');
  if(!p||!p.animate||matchMedia('(prefers-reduced-motion: reduce)').matches){setLogo(to);return;}
  setLogo(from);
  const a=p.animate([0,1,2,3,4,5].map(k=>({fill:LOGO_COLORS[(from+k)%4]})),{duration:1500,easing:'ease-in-out'});
  a.onfinish=()=>setLogo(to);}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function api(url,opts){opts=Object.assign({},opts);opts.headers=Object.assign({'X-SubFlux':'1'},opts.headers||{});const r=await fetch(url,opts);let d=null;try{d=await r.json();}catch(e){}if(!r.ok){const err=new Error((d&&d.error)||('HTTP '+r.status));err.status=r.status;err.data=d;throw err;}return d;}
function hhmm(){const d=new Date();return String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');}
const EXT='<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="color:var(--fg3)"><path d="M15 3h6v6M10 14 21 3M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path></svg>';
function titleLink(e,cls){const t=esc(e.title)+(e.year?' <span class="muted" style="font-weight:400">('+esc(e.year)+')</span>':'');
  if(!e.link)return '<span class="'+(cls||'plain')+'">'+t+'</span>';
  return '<a href="'+esc(e.link.url)+'" target="_blank" rel="noopener" title="Opens '+esc(e.link.site)+' in a new tab">'+t+' '+EXT+'<span class="sr"> (opens '+esc(e.link.site)+')</span></a>';}
"""

MAIN_JS = r"""
spinLogo();
const QS={open:false,data:null,err:'',busy:{},timer:null};
const S={qbusy:false,data:null,key:'',open:new Set(),det:{},detStamp:{},chg:new Set(),readyAll:false,readyOpen:false,offline:false,lastOk:null,timer:null,busy:{},err:{}};
const CHEV='<svg class="chev" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 18 6-6-6-6"></path></svg>';
const WARN='<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="flex:none;margin-top:2px"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"></path><path d="M12 9v4M12 17h.01"></path></svg>';
const TONE={red:'t-red',amber:'t-amber',blue:'t-blue',violet:'t-violet',green:'t-green'};
const GTONE={you:'t-red',attention:'t-amber',to_review:'t-blue',needs_dub:'t-violet',ready:'t-green'};
const READY_LIMIT=10;

function banner(level,title,text,dismiss){return '<div class="banner b-'+level+'" role="'+(level==='error'?'alert':'status')+'">'+WARN+'<div style="flex:1;min-width:0"><div class="bt">'+esc(title)+'</div>'+(text?'<div class="bx">'+esc(text)+'</div>':'')+'</div>'+
  (dismiss?'<button class="btn btn-i" aria-label="Dismiss: '+esc(title)+'" data-dismiss="'+esc(dismiss)+'" style="width:28px;height:28px;flex:none"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"></path></svg></button>':'')+'</div>';}
document.addEventListener('click',async ev=>{const b=ev.target.closest('[data-dismiss]');if(!b)return;b.disabled=true;
  try{await api('/api/notices/'+encodeURIComponent(b.dataset.dismiss)+'/dismiss',{method:'POST'});b.closest('.banner').remove();load();}
  catch(e){b.disabled=false;}});

function renderBanners(){const st=S.data?S.data.status:null;let h='';
  if(S.offline)h+=banner('warning',"Can't reach SubFlux",(S.lastOk?'Showing what was on screen at '+S.lastOk+'. ':'')+'Retrying every 5 seconds.');
  if(st)for(const b of st.banners)h+=banner(b.level,b.title,b.text,b.dismiss);
  document.getElementById('banners').innerHTML=h;
  const badge=document.getElementById('state-badge');
  if(S.offline){badge.className='bdg t-grey';badge.innerHTML='<span class="dot"></span>Offline';}
  else if(st&&st.running){badge.className='bdg t-amber';badge.innerHTML='<span class="dot pulse"></span>Running';}
  else if(st){badge.className='bdg t-green';badge.innerHTML='<span class="dot"></span>Idle';}}

function renderStatus(st){const running=st.running;
  const runTitle=running?esc(st.line)+'. Wait for the run to finish.':(S.offline?"Can't reach SubFlux":'');
  let h='<section class="card status" aria-label="Status"><div class="status-top"><div style="flex:1 1 360px;min-width:0;display:flex;flex-direction:column;gap:4px">';
  h+='<div class="status-line"><span class="dot'+(running?' pulse':'')+'" style="color:'+(running?'var(--ochre)':st.crashed?'var(--terra)':'var(--sage)')+'"></span>'+esc(st.line)+'</div>';
  h+='<div class="muted">'+esc(st.sub)+'</div>';
  if(st.crashed)h+='<div style="color:var(--terra)">'+esc(st.crashed)+'</div>';
  h+='</div><div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center">';
  h+='<a class="btn" href="/searching">Still searching <span class="bdg count">'+st.searching+'</span></a>';
  h+='<button class="btn btn-p" data-act="run"'+(running||S.offline?' disabled':'')+(runTitle?' title="'+runTitle+'"':'')+'><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7 4v16l13-8z"></path></svg>Run now</button>';
  h+='</div></div>';
  if(st.queue)h+=renderQueueStrip(st.queue);
  return h+'</section>';}

const PAUSE_I='<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="4" width="4" height="16" rx="1"></rect><rect x="14" y="4" width="4" height="16" rx="1"></rect></svg>';
const PLAY_I='<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7 4v16l13-8z"></path></svg>';
function pauseBtn(paused){const b=S.qbusy;return '<button class="btn" data-act="qpause" data-p="'+(paused?0:1)+'" data-focus="qpause"'+(S.offline||b?' disabled':'')+'>'+(b?SPIN+(paused?'Resuming…':'Pausing…'):(paused?PLAY_I+'Resume':PAUSE_I+'Pause'))+'</button>';}
function renderQueueStrip(q){let h='<div class="queue">';const c=q.current;
  if(c){let line;
    if(q.paused)line='Paused: '+esc(c.name);
    else if(q.dry_run)line='Dry run: copying is on hold. '+esc(c.name)+' is next';
    else line=(c.started?'Copying ':'Starting ')+esc(c.name);
    h+='<div class="qbars"><div class="qline"><span>'+line+'</span><span class="muted">'+esc(c.done)+' of '+esc(c.total)+' · '+c.percent+'%</span></div>';
    h+='<div class="bar'+(q.paused||q.dry_run?' paused':'')+'" role="progressbar" aria-label="Current movie" aria-valuenow="'+c.percent+'" aria-valuemin="0" aria-valuemax="100"><div style="width:'+c.percent+'%"></div></div>';
    const b=q.batch;if(b&&b.movies>1){h+='<div class="qline" style="margin-top:4px"><span class="muted">Movie '+Math.min(b.copied+1,b.movies)+' of '+b.movies+(q.waiting?' · '+q.waiting+' waiting':'')+'</span><span class="muted">'+esc(b.done)+' of '+esc(b.total)+'</span></div>';
      h+='<div class="bar thin" role="progressbar" aria-label="Whole queue" aria-valuenow="'+b.percent+'" aria-valuemin="0" aria-valuemax="100"><div style="width:'+b.percent+'%"></div></div>';}
    if(q.problems)h+='<div style="font-size:13px;color:var(--terra)">'+q.problems+(q.problems===1?' copy needs':' copies need')+' you. Open the queue to see why.</div>';
    h+='</div><div class="qbtns">'+(q.dry_run?'':pauseBtn(q.paused));}
  else{h+='<div class="qbars"><div class="qline"><span style="color:var(--terra)">'+q.problems+(q.problems===1?' copy to Movies needs':' copies to Movies need')+' you.</span></div></div><div class="qbtns">';}
  h+='<button class="btn" data-act="qview" data-focus="qview">View queue</button></div>';
  if(S.qerr)h+='<div class="acterr" role="alert" style="flex-basis:100%;text-align:left">'+esc(S.qerr)+'</div>';
  return h+'</div>';}

function flags(e){return e.flags.map(f=>'<span class="bdg '+(TONE[f.tone]||'')+'">'+esc(f.label)+'</span>').join('');}

function fitBar(fit,mini){if(!fit)return '<span class="muted" style="font-size:13px">'+(mini?'':'Not available for this sub.')+'</span>';
  let h='<div class="fitbar'+(mini?' mini':'')+'"'+(mini?' aria-hidden="true"':' role="img" aria-label="'+esc(fitSummary(fit))+'"')+'>';
  for(const p of fit.parts)h+='<span class="k-'+p.kind+'" style="flex:'+p.share+' 1 0" title="'+esc(p.title)+'"></span>';
  for(const c of fit.cuts)h+='<i class="cut" style="left:'+(c.share*100).toFixed(2)+'%" title="Split at '+esc(c.at)+'"></i>';
  return h+'</div>';}
function fitSummary(fit){const poor=fit.parts.filter(p=>p.kind==='poor').length;return poor?('Does not line up in '+poor+(poor===1?' stretch':' stretches')+'; see the list below.'):'Lines up for the whole movie.';}

function facts(c){const rows=[['Source',esc(c.source)],['Original file','<span class="mono" style="font-size:12px">'+esc(c.original_name)+'</span>']];
  if(c.collection_path)rows.push(['Path','<span class="mono" style="font-size:12px">'+esc(c.collection_path)+'</span>'+(c.windows_path?'<span class="mono sub2">'+esc(c.windows_path)+'</span>':'')]);
  if(c.page_url)rows.push(['Page','<a href="'+esc(c.page_url)+'" target="_blank" rel="noopener">Subtitle page '+EXT+'</a>'+(c.release_name?'<span class="sub2">'+esc(c.release_name)+'</span>':'')]);
  else if(c.release_name)rows.push(['Release',esc(c.release_name)]);
  rows.push(['Class',esc(c.class)+(c.signal?'<span class="sub2">Matched: '+esc(c.signal)+'</span>':'')]);
  if(c.name_in_folder)rows.push(['Name in folder','<span class="mono" style="font-size:12px">'+esc(c.name_in_folder)+'</span>']);
  if(c.method)rows.push(['Sync',esc(c.method)]);
  if(c.score)rows.push(['Score',esc(c.score)+(c.result?' · '+esc(c.result):'')]);
  return '<dl class="facts">'+rows.map(r=>'<dt>'+r[0]+'</dt><dd>'+r[1]+'</dd>').join('')+'</dl>';}

function details(id){const d=S.det[id];if(!d)return '<div class="details"><div class="skel pulse" style="height:120px"></div></div>';
  if(d.error)return '<div class="details"><div style="color:var(--terra)">'+esc(d.error)+'</div></div>';
  let h='<div class="details">';
  if(d.match)h+='<div class="match"><div style="flex:1 1 280px;min-width:0;display:flex;flex-wrap:wrap;align-items:center;gap:4px 12px"><span class="muted">TMDB match</span><span style="font-weight:500">'+esc(d.match.title)+(d.match.year?' ('+esc(d.match.year)+')':'')+'</span>'+(d.match.runtime?'<span class="muted">'+esc(d.match.runtime)+'</span>':'')+(d.match.picked_by_you?'<span class="muted">picked by you</span>':'')+'<a href="'+esc(d.match.url)+'" target="_blank" rel="noopener" class="muted">TMDB page '+EXT+'</a></div>'+(d.match.can_change?'<button class="btn btn-s" data-act="change" data-id="'+id+'"'+(locked()?' disabled title="'+esc(LOCKED)+'"':'')+'><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"></path><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"></path></svg>Change movie</button>':'')+'</div>';
  const c=d.chosen;
  if(c){const ch=c.changes,chOpen=S.chg.has(id);
    h+='<div class="dgrid"><div class="dcol"><h3>Chosen sub</h3>'+facts(c)+'</div><div class="dcol"><h3>What SubFlux changed</h3>';
    if(ch){h+='<div class="change'+(ch.large?' large':'')+'">'+esc(ch.headline)+'</div>';
      if(ch.details.length){h+='<button class="btn btn-g btn-s" style="align-self:flex-start;margin-left:-8px" data-act="chg" data-id="'+id+'" aria-expanded="'+chOpen+'">'+(chOpen?'Hide details':'Details')+'</button>';
        if(chOpen)h+='<ul style="margin:0;padding-left:18px;font-size:13px;color:var(--fg2)">'+ch.details.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>';}}
    else h+='<div class="muted">Not synced, so nothing was changed.</div>';
    h+='<h3 style="margin-top:12px">Where it fits</h3>'+fitBar(c.fit,false);
    if(c.fit){h+='<div class="axis mono"><span>0:00</span><span>'+esc(c.fit.length)+'</span></div>';
      h+='<div class="legend"><span><i class="k-good"></i>Lines up</span><span><i class="k-poor"></i>Doesn\'t line up</span><span><i class="k-none"></i>No lines to check</span>'+(c.fit.cuts.length?'<span><i style="width:2px;height:12px;background:var(--fg)"></i>Split point</span>':'')+'</div>';
      for(const p of c.fit.problems)h+='<div class="poor"><div style="display:flex;justify-content:space-between;gap:8px"><span style="font-weight:500">'+esc(p.range)+'</span><span style="color:var(--terra);font-weight:500">'+esc(p.score)+'</span></div><div style="color:var(--fg2)">'+esc(p.lines)+'</div></div>';}
    h+='</div></div>';}
  else h+='<div class="muted">No sub chosen'+(d.candidates.length?': none of the candidates below was used.':' yet.')+'</div>';
  if(d.candidates.length){h+='<div class="dcol"><h3>Candidates tried</h3><div class="tablebox"><table class="t" style="min-width:760px"><thead><tr><th scope="col" style="width:34%">Sub</th><th scope="col" style="width:16%">Source</th><th scope="col" style="width:13%">Class</th><th scope="col" style="width:8%">Score</th><th scope="col" style="width:16%">Where it fits</th><th scope="col" style="width:13%">Result</th></tr></thead><tbody>';
    for(const x of d.candidates)h+='<tr><td><span class="mono" style="font-size:12px;overflow-wrap:anywhere">'+esc(x.original_name)+'</span>'+(x.page_url?' <a href="'+esc(x.page_url)+'" target="_blank" rel="noopener" aria-label="Subtitle page">'+EXT+'</a>':'')+'</td><td>'+esc(x.source)+'</td><td style="color:var(--fg2)">'+esc(x.class)+'</td><td style="font-weight:500">'+esc(x.score||'–')+'</td><td>'+fitBar(x.fit,true)+'</td><td><span class="bdg '+(x.chosen?'t-white':x.passed?'t-green':'')+'">'+esc(x.chosen?'Chosen':(x.result||'–'))+'</span></td></tr>';
    h+='</tbody></table></div></div>';}
  if(d.history.length){h+='<div class="dcol"><h3>History</h3><ol class="history">'+d.history.map(x=>'<li><span class="when mono">'+esc(x.when)+'</span><span>'+esc(x.what)+'</span></li>').join('')+'</ol></div>';}
  return h+'</div>';}

const ACT={copy:['Copy to Movies',1,'Adding…'],copy_remove:['Remove from queue',0,'Removing…'],copy_retry:['Try again',1,'Adding…'],approve:['Approve',1,'Approving…'],retry:['Retry in 30 days',0,'Moving back…'],search_again:['Search again',1,'Moving back…'],done:['Done, move to !!!Ready',1,'Checking audio…'],ignore:['Ignore this folder',0,'Ignoring…']};
const LOCKED='A run is going. Wait for it to finish.';
const SPIN='<span class="spin" aria-hidden="true"></span>';
function locked(){return !!(S.offline||(S.data&&S.data.status.running));}
function retryLabel(){return 'Retry in '+(S.data?S.data.status.retry_days:30)+' days';}
function acts(e){if(!e.actions||!e.actions.length)return '';const busy=S.busy[e.id];ACT.retry[0]=retryLabel();
  let h='<div class="actcol"><div class="acts">';
  if(e.review&&WIN)h+='<a class="btn" href="'+esc(e.review.url)+'" data-act="review" data-id="'+e.id+'" data-focus="review-'+e.id+'" title="Opens the .el.srt in Subtitle Edit">Review</a>';
  for(const a of e.actions){const d=ACT[a],lk=a.startsWith('copy')?S.offline:locked();h+='<button class="btn'+(d[1]?' btn-p':'')+'" data-act="do" data-a="'+a+'" data-id="'+e.id+'" data-focus="do-'+a+'-'+e.id+'"'+(lk||busy?' disabled':'')+(lk?' title="'+esc(S.offline?"Can't reach SubFlux":LOCKED)+'"':'')+'>'+(busy===a?SPIN+d[2]:d[0])+'</button>';}
  h+='</div>';if(S.err[e.id])h+='<div class="acterr" role="alert">'+esc(S.err[e.id])+'</div>';
  return h+'</div>';}
// Review (SPEC §12). Hidden off Windows. A second click on the same movie
// within 20 s while the browser never lost focus means nothing opened, so
// the toast adds the install hint (Decisions log 2026-12-21).
const WIN=/Windows/i.test(navigator.userAgent);
const RV={id:null,at:0,blurred:false};
window.addEventListener('blur',()=>{RV.blurred=true;});
// One toast per movie: a repeat click replaces it instead of stacking.
const RVT={};
function reviewClicked(id){const e=entryById(id),now=Date.now();
  const again=RV.id===id&&now-RV.at<20000&&!RV.blurred;RV.id=id;RV.at=now;RV.blurred=false;
  const name=e?(e.title?e.title+(e.year?' ('+e.year+')':''):e.folder):'the subtitle';
  if(RVT[id])RVT[id].remove();
  RVT[id]=again?toast('',false,{title:"Subtitle Edit didn't open?",text:'The Review helper may not be installed on this PC.',link:'Install the Review helper'})
               :toast('Opening '+name+' in Subtitle Edit',false);}
function entryById(id){if(!S.data)return null;for(const g of S.data.groups)for(const e of g.entries)if(e.id===id)return e;return null;}

// warn: {title, text, link} shows a warning toast (amber icon) whose link opens the Review helper dialog.
function toast(msg,dry,warn){const box=document.getElementById('toasts'),t=document.createElement('div');t.className='toast'+(dry||warn?' dry':'');
  const icon=warn?'<svg class="ok" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"></path><path d="M12 9v4M12 17h.01"></path></svg>'
    :'<svg class="ok" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"></path></svg>';
  t.innerHTML=icon+'<span>'+(warn?'<span style="display:block;font-weight:500;color:var(--fg)">'+esc(warn.title)+'</span>'+esc(warn.text)+' <a href="#" data-hint>'+esc(warn.link)+'</a>':esc(msg))+'</span><button class="btn btn-i" aria-label="Dismiss" style="width:28px;height:28px"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"></path></svg></button>';
  t.querySelector('button').addEventListener('click',()=>t.remove());box.appendChild(t);
  const hl=t.querySelector('[data-hint]');if(hl)hl.addEventListener('click',ev=>{ev.preventDefault();t.remove();document.getElementById('helper').showModal();});
  let timer=setTimeout(()=>t.remove(),9000);t.addEventListener('mouseenter',()=>clearTimeout(timer));t.addEventListener('mouseleave',()=>{timer=setTimeout(()=>t.remove(),4000);});
  while(box.children.length>3)box.firstChild.remove();
  return t;}

const API_NAME={copy:'copy',copy_remove:'copy-remove',copy_retry:'copy-retry',approve:'approve',retry:'retry',search_again:'search-again',done:'done',ignore:'ignore',pick:'pick'};
async function runAction(id,a,body,busyKey){S.busy[id]=busyKey||a;delete S.err[id];render();
  try{const r=await api('/api/unit/'+id+'/'+API_NAME[a],{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
    delete S.busy[id];
    if(r.confirm){render();return r;}
    if(!a.startsWith('copy')){S.open.delete(id);delete S.det[id];}toast(r.message,r.dry_run);if(QS.open)loadQueue();return r;}
  catch(e){delete S.busy[id];S.err[id]=e.message;throw e;}
  finally{S.key='';load();}}

const CF={dlg:null,run:null};
function confirmDialog(title,body,okLabel,run){const d=document.getElementById('confirm');
  document.getElementById('confirm-title').textContent=title;document.getElementById('confirm-body').innerHTML=body;
  document.getElementById('confirm-err').textContent='';const ok=document.getElementById('confirm-ok');ok.textContent=okLabel;ok.disabled=!run;CF.run=run;CF.label=okLabel;
  if(!d.open)d.showModal();}
document.getElementById('confirm-ok').addEventListener('click',async ev=>{const ok=ev.currentTarget;if(!CF.run)return;ok.disabled=true;ok.innerHTML=SPIN+esc(CF.label);
  try{await CF.run();document.getElementById('confirm').close();}
  catch(e){document.getElementById('confirm-err').textContent=e.message;}
  finally{ok.disabled=false;ok.textContent=CF.label;}});

function fileList(names){const max=6;let h='<ul class="files mono">'+names.slice(0,max).map(n=>'<li>'+esc(n)+'</li>').join('');
  if(names.length>max)h+='<li style="font-family:inherit">and '+(names.length-max)+' more</li>';return h+'</ul>';}
async function askReset(id,a){const e=entryById(id),retry=a==='retry',name=e&&e.title?e.title+(e.year?' ('+e.year+')':''):(e?e.folder:'this movie');
  const title=retry?'Retry '+name+' in '+(S.data?S.data.status.retry_days:30)+' days?':'Search again for '+name+'?',label=retry?retryLabel():'Search again';
  confirmDialog(title,'<div class="skel pulse" style="height:96px;background:var(--inset)"></div>',label,null);
  let p;try{p=await api('/api/unit/'+id+'/cleanup');}catch(err){document.getElementById('confirm-body').innerHTML='';document.getElementById('confirm-err').textContent=err.message;return;}
  let h='';
  if(p.edited)h+=banner('error','You edited this .el.srt','Your changes are deleted with it. To keep them, copy the file somewhere else first.');
  h+='<ul class="clist">';
  h+=p.delete.length?'<li>Deletes '+(p.delete.length===1?'the file':p.delete.length+' files')+' SubFlux added:'+fileList(p.delete)+'</li>':'<li>No files to delete: SubFlux\'s files are no longer in the folder.</li>';
  for(const r of p.rename)h+='<li>Renames <span class="mono" style="font-size:12px;overflow-wrap:anywhere">'+esc(r[0])+'</span> back to <span class="mono" style="font-size:12px;overflow-wrap:anywhere">'+esc(r[1])+'</span>. It came with the release, so it stays.</li>';
  if(p.reject)h+='<li>Rejects '+(p.reject===1?'the sub':'the '+p.reject+' subs')+' tried for this movie. SubFlux never tries '+(p.reject===1?'it':'them')+' again.</li>';
  h+='<li>Moves the folder back to /unforged. '+(retry?'SubFlux searches again on '+esc(p.retry_on)+'.':'The next run searches again.')+'</li></ul>';
  if(p.dry_run)h+='<p style="margin:0;font-size:13px;color:var(--ochre)">Dry run: nothing is deleted or moved. SubFlux only reports what it would do.</p>';
  confirmDialog(title,h,label,()=>runAction(id,a));}

const PK={id:null,data:null,loading:false,err:'',busy:null};
function renderPicker(){const list=document.getElementById('picker-list');document.getElementById('picker-err').textContent=PK.err;
  if(PK.loading){list.innerHTML='<div style="display:flex;flex-direction:column;gap:8px" aria-busy="true" aria-label="Searching TMDB"><div class="skel pulse" style="height:64px;background:var(--inset)"></div><div class="skel pulse" style="height:64px;background:var(--inset)"></div></div>';return;}
  const d=PK.data;if(!d){list.innerHTML='';return;}
  document.getElementById('picker-effect').textContent=d.effect;
  if(!d.options.length){list.innerHTML='<div class="empty" style="padding:24px;background:var(--inset)"><div class="muted">No movies found'+(d.query?' for “'+esc(d.query)+'”':'')+'. Try another spelling or the original title.</div></div>';return;}
  const lk=locked();
  list.innerHTML='<ul class="plist">'+d.options.map(o=>{const cur=o.tmdb_id===d.current;
    return '<li class="pick"><div><span style="font-weight:500;overflow-wrap:anywhere">'+esc(o.title)+(o.year?' <span class="muted" style="font-weight:400">('+esc(o.year)+')</span>':'')+'</span>'+
    '<span class="muted" style="font-size:13px">'+[o.runtime,o.original_title?'Original title: '+o.original_title:''].filter(Boolean).map(esc).join(' · ')+(o.animation?' <span class="bdg t-violet" style="min-height:18px;margin-left:4px">Animation</span>':'')+'</span>'+
    '<a href="'+esc(o.url)+'" target="_blank" rel="noopener" class="muted" style="font-size:13px">TMDB page '+EXT+'</a></div>'+
    (cur?'<span class="bdg t-white">Current match</span>':'<button class="btn btn-p btn-s" data-pk="'+o.tmdb_id+'"'+(lk||PK.busy?' disabled':'')+(lk?' title="'+esc(LOCKED)+'"':'')+'>'+(PK.busy===o.tmdb_id?SPIN+'Saving…':'Use this movie')+'</button>')+'</li>';}).join('')+'</ul>';}
async function pickerSearch(q){PK.loading=true;PK.err='';renderPicker();
  try{PK.data=await api('/api/unit/'+PK.id+'/movies'+(q?'?q='+encodeURIComponent(q):''));if(!q&&PK.data.query)document.getElementById('picker-q').value=PK.data.query;}
  catch(e){PK.err=e.message;PK.data=null;}
  PK.loading=false;renderPicker();}
function openPicker(id){const e=entryById(id);PK.id=id;PK.data=null;PK.err='';PK.busy=null;
  document.getElementById('picker-folder').textContent=e?e.folder:'';document.getElementById('picker-effect').textContent='';document.getElementById('picker-q').value='';
  document.getElementById('picker').showModal();pickerSearch('');}
document.getElementById('picker-form').addEventListener('submit',ev=>{ev.preventDefault();pickerSearch(document.getElementById('picker-q').value.trim());});
document.getElementById('picker-list').addEventListener('click',async ev=>{const b=ev.target.closest('[data-pk]');if(!b)return;PK.busy=Number(b.dataset.pk);PK.err='';renderPicker();
  try{await runAction(PK.id,'pick',{tmdb_id:PK.busy});document.getElementById('picker').close();}
  catch(e){PK.err=e.message;delete S.err[PK.id];}
  PK.busy=null;renderPicker();});

function qname(x){return '<span style="font-weight:500;overflow-wrap:anywhere">'+esc(x.name)+'</span><span class="mono" style="font-size:12px;color:var(--fg3);overflow-wrap:anywhere">'+esc(x.folder)+'</span>';}
function qbtn(x,a,cls){const d=ACT[a],b=QS.busy[x.unit_id];return '<button class="btn btn-s '+cls+'" data-q="'+a+'" data-id="'+x.unit_id+'"'+(b||S.offline?' disabled':'')+'>'+(b===a?SPIN+d[2]:(a==='copy_remove'?'Remove':d[0]))+'</button>';}
function renderQueue(){const body=document.getElementById('queue-body'),d=QS.data;document.getElementById('queue-err').textContent=QS.err;
  if(!d){body.innerHTML='<div class="skel pulse" style="height:120px;background:var(--inset)"></div>';document.getElementById('queue-pause').innerHTML='';return;}
  document.getElementById('queue-pause').innerHTML=(!d.dry_run&&(d.paused||d.current||d.waiting.length))?pauseBtn(d.paused):'';
  let h='';
  if(d.dry_run)h+='<p style="margin:0;font-size:13px;color:var(--ochre)">Dry run: nothing is copied while DRY_RUN is on.</p>';
  else if(d.paused)h+='<p style="margin:0;font-size:13px;color:var(--ochre)">The queue is paused. What\'s copied so far is kept; Resume continues from there.</p>';
  if(!d.current&&!d.waiting.length&&!d.problems.length)h+='<div class="empty" style="padding:28px;background:var(--inset)"><div style="font-weight:500">Nothing in the copy queue</div><div class="muted">Use Copy to Movies on a Ready movie.</div></div>';
  if(d.current){const c=d.current;h+='<section class="qsec"><h3>Copying now</h3><div class="qitem"><div>'+qname(c)+
    '<div class="bar'+(d.paused?' paused':'')+'" role="progressbar" aria-label="Copy progress" aria-valuenow="'+c.percent+'" aria-valuemin="0" aria-valuemax="100" style="margin-top:4px"><div style="width:'+c.percent+'%"></div></div>'+
    '<span class="muted" style="font-size:13px">'+esc(c.done)+' of '+esc(c.total)+' · '+c.percent+'%'+(d.paused?' · paused':'')+'</span></div></div>'+
    (d.paused?'':'<span class="muted" style="font-size:12px">A copy that has started can\'t be removed. Pause the queue to stop it for now.</span>')+'</section>';}
  if(d.waiting.length){h+='<section class="qsec"><h3>Waiting ('+d.waiting.length+')</h3>';
    d.waiting.forEach((x,i)=>{h+='<div class="qitem"><div>'+qname(x)+'<span class="muted" style="font-size:13px">'+esc(x.total)+'</span></div>'+qbtn(x,'copy_remove','')+'</div>';});
    h+='</section>';}
  if(d.problems.length){h+='<section class="qsec"><h3>Problems ('+d.problems.length+')</h3>';
    for(const x of d.problems)h+='<div class="qitem" style="border-color:#b4532f88"><div>'+qname(x)+'<span style="font-size:13px;color:var(--terra);overflow-wrap:anywhere">'+(x.status==='collision'?'Not copied: ':'Failed: ')+esc(x.error)+'</span></div><div style="flex:0 0 auto;display:flex;gap:8px;flex-direction:row">'+qbtn(x,'copy_retry','btn-p')+qbtn(x,'copy_remove','btn-g')+'</div></div>';
    h+='</section>';}
  if(d.recent.length){h+='<section class="qsec"><h3>Recently copied</h3>';
    for(const x of d.recent)h+='<div class="qitem"><div>'+qname(x)+'<span class="muted" style="font-size:13px">'+esc(x.total)+(x.finished?' · '+esc(new Date(x.finished).toLocaleString([], {weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})):'')+'</span></div><span class="bdg t-green">Copied</span></div>';
    h+='</section>';}
  body.innerHTML=h;}
async function loadQueue(){clearTimeout(QS.timer);if(!QS.open)return;
  try{QS.data=await api('/api/queue');QS.err='';}catch(e){QS.err="Can't load the queue: "+e.message;}
  renderQueue();QS.timer=setTimeout(loadQueue,2000);}
function openQueue(){QS.open=true;QS.data=null;QS.err='';QS.busy={};renderQueue();document.getElementById('queue').showModal();loadQueue();}
document.getElementById('queue').addEventListener('close',()=>{QS.open=false;clearTimeout(QS.timer);});
document.getElementById('queue-body').addEventListener('click',async ev=>{const b=ev.target.closest('[data-q]');if(!b)return;const id=Number(b.dataset.id),a=b.dataset.q;
  QS.busy[id]=a;QS.err='';renderQueue();
  try{const r=await api('/api/unit/'+id+'/'+API_NAME[a],{method:'POST'});toast(r.message,r.dry_run);}
  catch(e){QS.err=e.message;}
  delete QS.busy[id];S.key='';load();loadQueue();});
async function setPaused(p){S.qbusy=true;S.qerr='';render();renderQueue();
  try{const r=await api('/api/queue/'+(p?'pause':'resume'),{method:'POST'});toast(r.message,false);}
  catch(e){S.qerr="Couldn't "+(p?'pause':'resume')+' the queue: '+e.message;if(QS.open)QS.err=S.qerr;}
  S.qbusy=false;S.key='';load();if(QS.open)loadQueue();}
document.getElementById('queue-pause').addEventListener('click',ev=>{const b=ev.target.closest('[data-act="qpause"]');if(b){ev.stopPropagation();setPaused(b.dataset.p==='1');}});

function row(e,inYou){const open=S.open.has(e.id);let h='<article class="row'+(open?' open':'')+'"><div class="rowmain">';
  if(e.has_details)h+='<button class="btn btn-i" data-act="open" data-id="'+e.id+'" aria-expanded="'+open+'" aria-label="'+(open?'Hide details':'Show details')+(e.title?' for '+esc(e.title):'')+'">'+CHEV+'</button>';
  else h+='<span style="width:24px;flex:none"></span>';
  h+='<div class="rbody"><div class="rtitle">'+(e.title?titleLink(e):'')+flags(e)+'</div>';
  h+='<div class="folder mono">'+esc(e.folder)+(inYou&&e.location!=='/unforged'?' <span style="font-family:inherit">· in '+esc(e.location)+'</span>':'')+'</div>';
  if(e.reason)h+='<div class="reason'+(e.warn?' warn':'')+'">'+esc(e.reason)+'</div>';
  h+='</div>'+acts(e)+'</div>';
  if(e.options){h+='<div class="picks"><div style="font-weight:500">Which movie is this? <span class="muted" style="font-weight:400">TMDB found several movies for this folder.</span></div><div class="pickgrid">';
    const dis=locked()||S.busy[e.id];
    for(const o of e.options)h+='<div class="pick"><span style="font-weight:500">'+esc(o.title)+(o.year?' ('+esc(o.year)+')':'')+'</span><span class="muted" style="font-size:13px">'+[o.runtime,o.original_title?'Original title: '+o.original_title:''].filter(Boolean).map(esc).join(' · ')+'</span><a href="'+esc(o.url)+'" target="_blank" rel="noopener" class="muted" style="font-size:13px">TMDB page '+EXT+'</a>'+
      '<button class="btn btn-p btn-s" style="align-self:flex-start;margin-top:8px" data-act="pick" data-id="'+e.id+'" data-tmdb="'+o.tmdb_id+'" data-focus="pick-'+e.id+'-'+o.tmdb_id+'"'+(dis?' disabled':'')+(locked()?' title="'+esc(LOCKED)+'"':'')+'>'+(S.busy[e.id]==='pick-'+o.tmdb_id?SPIN+'Saving…':'Use this movie')+'</button></div>';
    h+='</div><div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;font-size:13px"><span class="muted">Not listed?</span><button class="btn btn-g btn-s" data-act="change" data-id="'+e.id+'"'+(dis?' disabled':'')+'>Search TMDB</button></div>';
    if(S.err[e.id])h+='<div class="acterr" role="alert" style="text-align:left">'+esc(S.err[e.id])+'</div>';
    h+='</div>';}
  if(open)h+=details(e.id);
  return h+'</article>';}

function render(){const d=S.data;renderBanners();if(!d)return;
  const focus=document.activeElement&&document.activeElement.dataset?document.activeElement.dataset.focus:null;
  let h='<div style="display:flex;flex-direction:column;gap:28px">'+renderStatus(d.status);
  const any=d.groups.some(g=>g.entries.length);
  if(!any)h+='<div class="empty"><div style="font-size:16px;font-weight:500">Nothing here yet</div><div class="muted" style="max-width:460px">SubFlux checks /unforged at every run. Movies show up here once it has worked on them. Press Run now to check sooner.</div></div>';
  for(const g of d.groups){if(!g.entries.length)continue;
    const isReady=g.key==='ready',collapsed=isReady&&g.collapsed&&!S.readyOpen;
    h+='<section class="group" aria-labelledby="g-'+g.key+'"><div class="ghead"><h2 class="tip"><button type="button" class="gtitle" id="g-'+g.key+'" aria-describedby="tip-'+g.key+'" data-act="tip" data-focus="tip-'+g.key+'">'+esc(g.title)+'</button><span role="tooltip" id="tip-'+g.key+'">'+esc(g.desc)+'</span></h2><span class="bdg '+GTONE[g.key]+'">'+g.entries.length+'</span>';
    if(isReady&&g.collapsed)h+='<span style="flex:1"></span><button class="btn btn-g btn-s" data-act="readyopen" aria-expanded="'+!collapsed+'" data-focus="readyopen">'+(collapsed?'Show all copied':'Hide')+'</button>';
    h+='</div>';
    if(!collapsed){const list=isReady&&!S.readyAll?g.entries.slice(0,READY_LIMIT):g.entries;
      h+='<div class="list">'+list.map(e=>row(e,g.key==='you')).join('')+'</div>';
      if(isReady&&!S.readyAll&&g.entries.length>READY_LIMIT)h+='<div style="text-align:center"><button class="btn" data-act="more" data-focus="more">Show more ('+(g.entries.length-READY_LIMIT)+' more)</button></div>';}
    h+='</section>';}
  document.getElementById('main').innerHTML=h+'</div>';
  if(focus){const el=document.querySelector('[data-focus="'+focus+'"]');if(el)el.focus();}}

async function loadDetails(id){try{S.det[id]=await api('/api/unit/'+id);}catch(e){S.det[id]={error:"Couldn't load the details: "+e.message};}render();}

async function load(){clearTimeout(S.timer);
  try{const d=await api('/api/state');S.offline=false;S.lastOk=hhmm();const key=JSON.stringify(d);
    const stamps={};for(const g of d.groups)for(const e of g.entries)stamps[e.id]=e.updated;
    if(key!==S.key){S.key=key;S.data=d;render();}else renderBanners();
    for(const id of S.open){if(stamps[id]===undefined){S.open.delete(id);continue;}if(S.detStamp[id]!==stamps[id]){S.detStamp[id]=stamps[id];loadDetails(id);}}}
  catch(e){const was=S.offline;S.offline=true;if(!was){if(S.data)render();else{renderBanners();document.getElementById('main').innerHTML='';}}}
  const q=S.data&&S.data.status.queue,copying=q&&q.current&&!q.paused&&!q.dry_run;
  S.timer=setTimeout(load,S.data&&(S.data.status.running||copying)&&!S.offline?2000:5000);}

document.addEventListener('click',async ev=>{const t=ev.target.closest('[data-act]');if(!t)return;const act=t.dataset.act,id=Number(t.dataset.id);
  if(act==='open'){if(S.open.has(id))S.open.delete(id);else{S.open.add(id);if(!S.det[id])loadDetails(id);S.detStamp[id]=S.detStamp[id]||null;}t.dataset.focus='open-'+id;render();const b=document.querySelector('[data-act="open"][data-id="'+id+'"]');if(b)b.focus();}
  else if(act==='chg'){S.chg.has(id)?S.chg.delete(id):S.chg.add(id);render();const b=document.querySelector('[data-act="chg"][data-id="'+id+'"]');if(b)b.focus();}
  else if(act==='review')reviewClicked(id);
  else if(act==='tip'){t.parentElement.classList.toggle('show');}
  else if(act==='readyopen'){S.readyOpen=!S.readyOpen;render();}
  else if(act==='more'){S.readyAll=true;render();}
  else if(act==='run'){t.disabled=true;try{await api('/api/run',{method:'POST'});}catch(e){}load();}
  else if(act==='change')openPicker(id);
  else if(act==='qview')openQueue();
  else if(act==='qpause'){if(!t.closest('#queue'))setPaused(t.dataset.p==='1');}
  else if(act==='pick'){try{await runAction(id,'pick',{tmdb_id:Number(t.dataset.tmdb)},'pick-'+t.dataset.tmdb);}catch(e){}}
  else if(act==='do'){const a=t.dataset.a;
    if(a==='retry'||a==='search_again')askReset(id,a);
    else if(a==='done'){try{const r=await runAction(id,'done');
        if(r&&r.confirm)confirmDialog('No Greek dub found','<p style="margin:0;color:var(--fg2)">'+esc(r.confirm)+'</p>','Move anyway',()=>runAction(id,'done',{confirm:true}));}catch(e){}}
    else{try{await runAction(id,a);}catch(e){}}}});
document.addEventListener('keydown',ev=>{if(ev.key==='Escape')document.querySelectorAll('.tip.show').forEach(x=>x.classList.remove('show'));});
document.getElementById('open-helper').addEventListener('click',()=>document.getElementById('helper').showModal());
for(const dlg of document.querySelectorAll('dialog'))dlg.addEventListener('click',ev=>{if(ev.target===dlg||ev.target.closest('[data-close]'))dlg.close();});
load();
"""

SEARCHING_JS = r"""
setLogo(logoIdx());
let ROWS=null;
function render(){const box=document.getElementById('list'),tools=document.getElementById('tools');
  document.getElementById('count').textContent=ROWS?'('+ROWS.length+')':'';
  if(!ROWS.length){tools.style.display='none';box.innerHTML='<div class="empty"><div style="font-size:16px;font-weight:500">Nothing to search for</div><div class="muted">Every movie has subs or is waiting in a folder.</div></div>';return;}
  tools.style.display='flex';
  const q=document.getElementById('q').value.trim().toLowerCase();
  const rows=ROWS.filter(r=>!q||String(r.title).toLowerCase().includes(q));
  if(!rows.length){box.innerHTML='<div class="empty"><div class="muted">No movie title matches “'+esc(q)+'”.</div></div>';return;}
  let h='<div class="tablebox" style="border-radius:12px"><table class="t" style="min-width:720px;font-size:14px"><thead><tr><th scope="col" style="width:46%">Movie</th><th scope="col" style="width:20%">Searching since</th><th scope="col" style="width:10%">Attempts</th><th scope="col" style="width:24%">Last try</th></tr></thead><tbody>';
  for(const r of rows){h+='<tr'+(r.old?' class="old"':'')+'><td>'+titleLink(r)+(r.unsure?' <a class="bdg t-red" href="/" style="text-decoration:none">TMDB unsure: pick on the dashboard</a>':'')+
    '<div class="mono" style="font-size:12px;color:var(--fg3);overflow-wrap:anywhere;margin-top:2px">'+esc(r.folder)+'</div>'+(r.why?'<div class="why">'+esc(r.why)+'</div>':'')+
    '</td><td>'+esc(r.since)+(r.old?' <span class="bdg t-amber" style="margin-left:6px">'+esc(r.age)+'</span>':'')+'</td><td>'+esc(r.attempts)+'</td><td style="color:var(--fg2)">'+esc(r.last)+'</td></tr>';}
  box.innerHTML=h+'</tbody></table></div>';}
async function load(){try{ROWS=(await api('/api/searching')).rows;render();}
  catch(e){document.getElementById('list').innerHTML='<div class="banner b-warning" role="alert">'+"<div><div class='bt'>Can't reach SubFlux</div><div class='bx'>Retrying in 30 seconds.</div></div></div>";}
  setTimeout(load,30000);}
document.getElementById('q').addEventListener('input',()=>ROWS&&render());
load();
"""

SETTINGS_JS = r"""
setLogo(logoIdx());
let LIST=[],EDIT=null;
function msg(text,bad){const m=document.getElementById('msg');m.textContent=text;m.style.color=bad?'var(--terra)':'var(--fg3)';}
function render(){const box=document.getElementById('ignored');
  if(!LIST.length){box.innerHTML='<div class="empty" style="padding:20px"><div class="muted">No ignored folders. SubFlux checks every folder in /unforged.</div></div>';return;}
  box.innerHTML='<ul style="margin:0;padding:0;list-style:none;border:1px solid var(--border);border-radius:8px">'+LIST.map((n,i)=>{
    const top=i?'border-top:1px solid var(--border);':'';
    if(EDIT===i)return '<li style="'+top+'display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px"><label style="flex:1 1 240px;display:flex"><span class="sr">Folder name</span><input class="inp mono" id="edit" value="'+esc(n)+'" style="width:100%"></label><button class="btn btn-p" data-act="save" data-i="'+i+'">Save</button><button class="btn btn-g" data-act="cancel">Cancel</button></li>';
    return '<li style="'+top+'display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 8px 8px 14px"><span class="mono" style="flex:1 1 240px;min-width:0;overflow-wrap:anywhere">'+esc(n)+'</span><button class="btn btn-g" data-act="edit" data-i="'+i+'" aria-label="Edit '+esc(n)+'">Edit</button><button class="btn btn-g" data-act="remove" data-i="'+i+'" aria-label="Remove '+esc(n)+'">Remove</button></li>';}).join('')+'</ul>';
  if(EDIT!==null){const e=document.getElementById('edit');e.focus();e.select();}}
async function save(list,done){try{const d=await api('/api/settings/ignored',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({folders:list})});LIST=d.ignored;EDIT=null;render();msg(done+' Changes apply from the next run.');return true;}
  catch(e){msg(e.message,true);return false;}}
function renderNotify(n){const box=document.getElementById('notify');
  if(!n.count){box.innerHTML='<div class="empty" style="padding:20px"><div class="muted">Notifications are off. Problems only show on the dashboard. To turn them on, set NOTIFY_URLS in the container settings.</div></div>';return;}
  box.innerHTML='<div style="display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between"><span><span class="bdg t-green"><span class="dot"></span>On</span> <span class="muted">'+n.count+' '+(n.count===1?'address':'addresses')+'</span></span><button class="btn" id="test">Send test notification</button></div>';}
function onlineRow(name,tone,label,note){return '<div style="display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center"><span style="font-weight:500">'+esc(name)+'</span><span class="bdg '+tone+'"><span class="dot"></span>'+esc(label)+'</span>'+(note?'<span class="muted" style="flex:1 1 100%;overflow-wrap:anywhere">'+esc(note)+'</span>':'')+'</div>';}
function renderOnline(o){let h=onlineRow('OpenSubtitles.com',o.state==='vip'?'t-green':'t-grey',o.label,o.note);
  for(const x of o.sources||[])h+=onlineRow(x.name,x.state==='not_working'?'t-amber':'t-grey',x.label,x.note);
  const el=document.getElementById('online');el.style.cssText='display:flex;flex-direction:column;gap:16px';el.innerHTML=h;}
function nmsg(text,bad){const m=document.getElementById('nmsg');m.textContent=text;m.style.color=bad?'var(--terra)':'var(--fg3)';}
async function load(){try{const d=await api('/api/settings');LIST=d.ignored;render();renderNotify(d.notifications);renderOnline(d.online);
  document.getElementById('always').innerHTML=d.always.map(n=>'<span class="mono chip">'+esc(n)+'</span>').join('');}
  catch(e){document.getElementById('ignored').innerHTML='';document.getElementById('notify').innerHTML='';document.getElementById('online').innerHTML='';msg("Can't reach SubFlux. Reload the page to try again.",true);}}
document.addEventListener('click',async ev=>{const b=ev.target.closest('#test');if(!b)return;
  b.disabled=true;b.textContent='Sending…';nmsg('');
  try{const d=await api('/api/settings/test-notification',{method:'POST'});nmsg(d.message,!d.ok);}
  catch(e){nmsg(e.status?e.message:"Can't reach SubFlux. Try again in a moment.",true);}
  b.disabled=false;b.textContent='Send test notification';});
document.addEventListener('click',ev=>{const t=ev.target.closest('[data-act]');if(!t)return;const i=Number(t.dataset.i);
  if(t.dataset.act==='edit'){EDIT=i;render();}
  else if(t.dataset.act==='cancel'){EDIT=null;render();}
  else if(t.dataset.act==='save'){const v=document.getElementById('edit').value.trim();if(!v){msg('Enter a folder name, or use Remove.',true);return;}const l=LIST.slice();l[i]=v;save(l,'Saved.');}
  else if(t.dataset.act==='remove'){const n=LIST[i];save(LIST.filter((_,j)=>j!==i),'Removed '+n+'.');}});
document.addEventListener('keydown',ev=>{if(EDIT!==null&&ev.target.id==='edit'){if(ev.key==='Enter'){ev.preventDefault();document.querySelector('[data-act="save"]').click();}if(ev.key==='Escape'){EDIT=null;render();}}});
document.getElementById('add').addEventListener('submit',async ev=>{ev.preventDefault();const inp=document.getElementById('draft'),v=inp.value.trim();if(!v)return;
  if(LIST.some(x=>x.toLowerCase()===v.toLowerCase())){msg(v+' is already in the list.',true);return;}
  if(await save(LIST.concat([v]),'Added '+v+'.'))inp.value='';});
load();
"""
