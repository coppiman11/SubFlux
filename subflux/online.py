"""Online subtitle sources: Subs4Free, OpenSubtitles.com and Podnapisi (SPEC §8, §5 Step 2).

Subs4Free is the Bazarr provider catalog's scraper (subflux/vendor/subs4free,
MIT licensed), unchanged, behind a small adapter: it solves the site's
Anubis bot check itself; SubFlux adds the pause between requests
(SUBS4FREE_DELAY_SEC).

OpenSubtitles.com is called through its REST API directly: subliminal's
provider does not expose the `ai_translated` flag, the comments (needed for
the Official signal), the remaining download count or the VIP state
(SPEC §5 Step 2 note). Podnapisi goes through subliminal's provider.

Per run:
- OpenSubtitles logs in once at the start (if a username and password are
  set) and checks the VIP state. A rejected login means searching without
  logging in; a VIP account that became a free one shows a banner.
- Searching costs nothing. Each source's listing becomes candidates;
  machine-translated ones are left out without downloading.
- Up to MAX_CANDIDATES_PER_SOURCE per source are downloaded before ranking
  (Subs4Free: the top 3, each download costs two slow requests), so their
  content can be checked for the Official signal. OpenSubtitles
  candidates are not downloaded early when fewer than 10 downloads are left
  (or the count is unknown): they wait for their turn.
- When OpenSubtitles reports no downloads left, it stops downloading until
  the next run. A movie whose OpenSubtitles candidates could not be tried
  stays in /unforged (Decisions log 2026-12-21).
- A source that fails (no answer, server error) is skipped for the rest of
  the run. After 3 failed runs in a row it gets a banner and a notification.
"""
from __future__ import annotations

import base64
import json
import logging
import random
import re
import sqlite3
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from subflux import __version__
from subflux import candidates as C
from subflux import notify, subtitles
from subflux.collection import same_source
from subflux.config import Config
from subflux.names import Release, parse_release, type_rank
from subflux.tmdb import Movie, normalize_title, title_keys

log = logging.getLogger("subflux.online")

OPENSUBTITLES = "opensubtitles"
PODNAPISI = "podnapisi"
SUBS4FREE = "subs4free"

OS_API = "https://api.opensubtitles.com/api/v1/"
USER_AGENT = f"SubFlux v{__version__}"
TIMEOUT = 30
MAX_DOWNLOAD = 5 * 1024 * 1024   # security audit 2026-12-27 (author: a sub over 5 MB is not a real sub)
QUOTA_GUARD = 10            # fewer downloads left than this: no early downloads (SPEC §5 Step 2)
MAX_PAGES = 5               # listing pages per search; a movie rarely has more than one

ACCOUNT_SETTING = "opensubtitles_account"
SOURCES_SETTING = "online_sources"      # last run of each source, for Settings

EARLY = {SUBS4FREE: 3}      # downloaded before ranking; default: the cap (Decisions log 2026-12-21)
S4F_TIMEOUT = 600           # longest one Subs4Free search or download may take, pauses included

# OpenSubtitles account states (Settings, SPEC §10)
NOT_SET_UP = "not_set_up"           # no API key: not used
ANONYMOUS = "anonymous"             # no username/password: about 5 a day
LOGIN_REJECTED = "login_rejected"   # searching without logging in
FREE = "free"
VIP = "vip"
CHECKING = "checking"               # the startup check is going (a few seconds)
UNREACHABLE = "unreachable"         # OpenSubtitles.com didn't answer the last check


class SourceFailed(Exception):
    """The source did not answer or answered with an error: skipped for this run."""


class LimitReached(Exception):
    """OpenSubtitles has no downloads left today."""


class LoginRejected(Exception):
    pass


@dataclass
class Listing:
    """One subtitle as a source lists it, before downloading."""
    source: str
    id: str
    name: str                                   # file name to give it
    listing: dict[str, str] = field(default_factory=dict)
    machine_translated: bool = False
    page_url: Optional[str] = None
    release: str = ""                           # for the match priority
    downloads: int = 0                          # as the source counts them (Subs4Free)
    extra: dict[str, Any] = field(default_factory=dict)


class Source(Protocol):
    name: str

    def start(self) -> None: ...

    def search(self, release: Release, movies: list[Movie]) -> list[Listing]: ...

    def download(self, item: Listing) -> bytes: ...


# -- HTTP (replaced in tests) ------------------------------------------------------

@dataclass
class Response:
    status: int
    body: bytes
    reason: str = ""

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise SourceFailed(f"unreadable answer ({exc})") from exc


Http = Callable[..., Response]      # (method, url, headers=, params=, json=) -> Response


def requests_http(method: str, url: str, headers: Optional[dict] = None, params: Optional[dict] = None,
                  json: Optional[dict] = None) -> Response:
    import requests
    try:
        with requests.request(method, url, headers=headers, params=params, json=json, timeout=TIMEOUT,
                              stream=True) as r:
            body = bytearray()
            for chunk in r.iter_content(64 * 1024):
                body += chunk
                if len(body) > MAX_DOWNLOAD:        # stop reading; the caller sees it is too big
                    break
            return Response(r.status_code, bytes(body), r.reason or "")
    except requests.RequestException as exc:
        raise SourceFailed(f"no answer ({exc.__class__.__name__}: {exc})") from exc


# -- OpenSubtitles.com ---------------------------------------------------------------

class OpenSubtitles:
    name = OPENSUBTITLES

    def __init__(self, config: Config, conn: sqlite3.Connection, http: Http = requests_http):
        self.config = config
        self.conn = conn
        self.http = http
        self.api = OS_API
        self.token: Optional[str] = None
        self.remaining: Optional[int] = None     # None: not known (not logged in, nothing downloaded)
        self.limit_reached = False
        self.state = CHECKING

    @property
    def enabled(self) -> bool:
        return bool(self.config.opensubtitles_api_key)

    def _headers(self) -> dict:
        h = {"Api-Key": self.config.opensubtitles_api_key or "", "User-Agent": USER_AGENT,
             "Accept": "application/json", "Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _call(self, method: str, path: str, params: Optional[dict] = None, body: Optional[dict] = None) -> Response:
        # The API wants parameters sorted and in lower case, else it redirects.
        if params:
            params = {k.lower(): (v.lower() if isinstance(v, str) else v) for k, v in sorted(params.items())}
        r = self.http(method, self.api + path, headers=self._headers(), params=params, json=body)
        if r.status in (429,) or r.status >= 500:
            raise SourceFailed(f"OpenSubtitles.com answered {r.status} {r.reason}".strip())
        return r

    # -- account ---------------------------------------------------------------------

    def start(self) -> None:
        """Log in and check the account (SPEC §8). Never stops the source:
        a rejected login means searching without logging in."""
        if not self.enabled:
            self.state = NOT_SET_UP
            save_account(self.conn, self.config, NOT_SET_UP)
            return
        if not (self.config.opensubtitles_user and self.config.opensubtitles_pass):
            self.state = ANONYMOUS
            save_account(self.conn, self.config, ANONYMOUS)
            notify.clear(self.conn, notify.OPENSUBTITLES_LOGIN)
            return
        try:
            user = self._login()
        except SourceFailed:
            self.state = UNREACHABLE
            save_account(self.conn, self.config, UNREACHABLE)
            raise
        except LoginRejected as exc:
            log.warning("OpenSubtitles.com rejected the login (%s); searching without logging in", exc)
            self.state = LOGIN_REJECTED
            save_account(self.conn, self.config, LOGIN_REJECTED)
            notify.opensubtitles_login_rejected(self.config, self.conn)
            return
        notify.clear(self.conn, notify.OPENSUBTITLES_LOGIN)
        try:
            info = self._call("GET", "infos/user")
            if info.status == 200:
                user = {**user, **(info.json().get("data") or {})}
        except SourceFailed as exc:
            log.info("OpenSubtitles.com account details not read (%s); using the login answer", exc)
        if user.get("remaining_downloads") is not None:
            self.remaining = int(user["remaining_downloads"])
        self.state = VIP if user.get("vip") else FREE
        before = account(self.conn)
        was_vip = before.get("was_vip_user") == self.config.opensubtitles_user
        save_account(self.conn, self.config, self.state)
        log.info("OpenSubtitles.com: logged in, %s account%s", "VIP" if self.state == VIP else "free",
                 "" if self.remaining is None else f", {self.remaining} downloads left")
        if self.state == VIP:
            notify.clear(self.conn, notify.OPENSUBTITLES_VIP)
        elif was_vip and not before.get("vip_expired_notified"):
            # Notified once; the banner stays until dismissed or VIP is renewed
            # (Decisions log 2026-12-21).
            notify.opensubtitles_vip_expired(self.config, self.conn)
            set_account(self.conn, vip_expired_notified=True)

    def _login(self) -> dict:
        r = self._call("POST", "login", body={"username": self.config.opensubtitles_user,
                                              "password": self.config.opensubtitles_pass})
        if r.status in (400, 401, 403):
            raise LoginRejected(f"{r.status} {r.reason}".strip() + _api_message(r))
        if r.status != 200:
            raise LoginRejected(f"unexpected answer {r.status}")
        data = r.json()
        self.token = data.get("token") or None
        if not self.token:
            raise LoginRejected("no token in the answer")
        base = data.get("base_url")
        if base and re.fullmatch(r"[a-z0-9.-]+\.opensubtitles\.com", base):
            self.api = f"https://{base}/api/v1/"      # VIP accounts get their own server
        return data.get("user") or {}

    # -- search and download ------------------------------------------------------------

    def search(self, release: Release, movies: list[Movie]) -> list[Listing]:
        out: list[Listing] = []
        seen: set[str] = set()
        for movie in movies:
            for page in range(1, MAX_PAGES + 1):
                r = self._call("GET", "subtitles", params={"tmdb_id": movie.tmdb_id, "languages": "el",
                                                           "type": "movie", "page": page})
                if r.status != 200:
                    raise SourceFailed(f"OpenSubtitles.com search answered {r.status} {r.reason}".strip())
                data = r.json()
                for item in data.get("data") or []:
                    listing = self._listing(item)
                    if listing and listing.id not in seen:
                        seen.add(listing.id)
                        out.append(listing)
                if page >= int(data.get("total_pages") or 1):
                    break
        return out

    def _listing(self, item: dict) -> Optional[Listing]:
        a = item.get("attributes") or {}
        files = a.get("files") or []
        if (a.get("language") or "el").lower() != "el" or len(files) != 1:
            return None         # multi-CD subtitles don't fit one MKV
        release = str(a.get("release") or "").strip()
        comments = str(a.get("comments") or "").strip()
        uploader = str((a.get("uploader") or {}).get("name") or "").strip()
        try:
            downloads = int(a.get("download_count") or 0)
        except (TypeError, ValueError):
            downloads = 0
        file_name = safe_name(str(files[0].get("file_name") or ""), f"opensubtitles-{item.get('id')}")
        return Listing(
            source=OPENSUBTITLES, id=str(item.get("id")), name=file_name,
            listing={k: v for k, v in (("release name", release), ("description", comments),
                                       ("uploader", uploader)) if v},
            machine_translated=bool(a.get("machine_translated")) or bool(a.get("ai_translated")),
            page_url=a.get("url"), release=release or file_name, downloads=downloads,
            extra={"file_id": files[0].get("file_id")},
        )

    @property
    def low_quota(self) -> bool:
        return self.limit_reached or self.remaining is None or self.remaining < QUOTA_GUARD

    def download(self, item: Listing) -> bytes:
        if self.limit_reached:
            raise LimitReached
        r = self._call("POST", "download", body={"file_id": item.extra["file_id"]})
        if r.status in (406, 407):
            self._limit()
            raise LimitReached
        if r.status != 200:
            raise SourceFailed(f"OpenSubtitles.com download answered {r.status} {r.reason}".strip())
        data = r.json()
        if data.get("remaining") is not None:
            self.remaining = int(data["remaining"])
        link = data.get("link")
        if not link:
            if self.remaining is not None and self.remaining <= 0:
                self._limit()
                raise LimitReached
            raise SourceFailed("OpenSubtitles.com gave no download link")
        f = self.http("GET", link, headers={"User-Agent": USER_AGENT})
        if f.status != 200 or not f.body:
            raise SourceFailed(f"OpenSubtitles.com file download answered {f.status}")
        if self.remaining is not None and self.remaining <= 0:
            self._limit()      # this one came through; the next would not
        return f.body

    def _limit(self) -> None:
        if not self.limit_reached:
            log.warning("OpenSubtitles.com daily download limit reached; continues at the next run")
        self.limit_reached = True
        self.remaining = 0


# -- Podnapisi (through subliminal) ----------------------------------------------------

class Podnapisi:
    name = PODNAPISI

    def __init__(self, provider_factory: Optional[Callable[[], Any]] = None):
        self._factory = provider_factory or _subliminal_podnapisi
        self._provider = None

    def start(self) -> None:
        pass

    def _get(self):
        if self._provider is None:
            self._provider = self._factory()
            self._provider.initialize()
        return self._provider

    def search(self, release: Release, movies: list[Movie]) -> list[Listing]:
        from babelfish import Language
        provider = self._get()
        greek = Language("ell")
        out: list[Listing] = []
        seen: set[str] = set()
        for movie in movies:
            wanted = set().union(*(title_keys(t) for t in movie.titles)) if movie.titles else set()
            for title in dict.fromkeys(t for t in (movie.title, movie.original_title) if t):
                try:
                    found = provider.query(greek, title, year=movie.year)
                except Exception as exc:     # subliminal raises requests' and its own errors
                    raise SourceFailed(f"Podnapisi search failed ({exc.__class__.__name__}: {exc})") from exc
                for sub in found:
                    if sub.subtitle_id in seen:
                        continue
                    if movie.year and sub.year and sub.year != movie.year:
                        continue
                    if wanted and sub.title and not (title_keys(sub.title) & wanted):
                        continue
                    seen.add(sub.subtitle_id)
                    releases = [r for r in (sub.releases or []) if r]
                    out.append(Listing(
                        source=PODNAPISI, id=sub.subtitle_id,
                        name=safe_name(f"{releases[0]}.srt" if releases else "", f"podnapisi-{sub.subtitle_id}"),
                        listing={"release name": " / ".join(releases)} if releases else {},
                        page_url=sub.page_link, release=releases[0] if releases else "",
                        extra={"subtitle": sub}))
        return out

    def download(self, item: Listing) -> bytes:
        provider = self._get()
        sub = item.extra["subtitle"]
        try:
            provider.download_subtitle(sub)
        except Exception as exc:
            raise SourceFailed(f"Podnapisi download failed ({exc.__class__.__name__}: {exc})") from exc
        if not sub.content:
            raise SourceFailed("Podnapisi download was empty")
        return sub.content

    def close(self) -> None:
        if self._provider is not None:
            try:
                self._provider.terminate()
            except Exception:
                pass
            self._provider = None


_MULTI_CD = re.compile(r"(?<![a-z0-9])(?:\d\s?cds?|cd\s?\d)(?![a-z0-9])", re.IGNORECASE)
S4F_PENALTY = ("Subs4Free is refusing downloads because of too many requests. "
               "Try a longer SUBS4FREE_DELAY_SEC.")


_YEAR_IN = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _names_movie(release: str, movie: Movie) -> bool:
    """A Subs4Free name is for this movie if it has the movie's year, or
    starts with one of its titles. The catalog's own check takes any name
    with every title word somewhere in it: for Blaze (2022) that let in
    "One Way {Blaze GR}", Blaze being a subtitler's tag (lab round 6)."""
    if movie.year and str(movie.year) in _YEAR_IN.findall(release):
        return True
    name = normalize_title(release)
    return any(name == key or name.startswith(key + " ")
               for t in movie.titles for key in title_keys(t))


class Subs4Free:
    """The catalog's Subs4Free provider, without Bazarr (SPEC §8)."""
    name = SUBS4FREE

    def __init__(self, config: Config, provider_factory: Optional[Callable[[], Any]] = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.delay = config.subs4free_delay_sec
        self._factory = provider_factory
        self._provider = None
        self._sleep = sleep
        self._module = None

    def start(self) -> None:
        pass

    def _get(self):
        if self._provider is None:
            from subflux.vendor.subs4free import provider as module
            self._module = module
            module._sleep = self._pause      # the catalog's pause is capped at 5 s: use ours
            self._provider = (self._factory or module.Subs4FreeProvider)()
        return self._provider

    def _pause(self, _config=None, deadline=None) -> None:
        """Before every request to the site (search page, subtitle page, download)."""
        seconds = random.uniform(*self.delay)
        if deadline is not None and seconds >= deadline - time.monotonic():
            raise self._module.ServiceUnavailable("subs4free ran out of time between requests")
        self._sleep(seconds)

    def _failed(self, what: str, exc: Exception) -> SourceFailed:
        if self._module and isinstance(exc, (self._module.APIThrottled, self._module.RateLimited)):
            return SourceFailed(S4F_PENALTY)
        return SourceFailed(f"Subs4Free {what} failed ({exc.__class__.__name__}: {exc})")

    def search(self, release: Release, movies: list[Movie]) -> list[Listing]:
        provider = self._get()
        out: list[Listing] = []
        seen: set[str] = set()
        for movie in movies:
            for title in dict.fromkeys(t for t in (movie.title, movie.original_title) if t):
                video = {"kind": "movie", "title": title, "year": movie.year}
                try:
                    found = provider.search(video, ["ell"], {"operation_timeout_seconds": S4F_TIMEOUT})
                except Exception as exc:     # a scraper can break in any way when the site changes
                    raise self._failed("search", exc) from exc
                for r in found:
                    name = r.get("release_info") or ""
                    if r["id"] in seen or _MULTI_CD.search(name) or not _names_movie(name, movie):
                        continue
                    seen.add(r["id"])
                    shown = r.get("display") or {}
                    out.append(Listing(
                        source=SUBS4FREE, id=r["id"], name=safe_name(f"{name}.srt", f"subs4free-{r['id']}"),
                        listing={"release name": name} if name else {}, page_url=r.get("page_link"),
                        release=name, downloads=int(shown.get("downloads") or 0),
                        extra={"payload": r["provider_payload"]}))
        return out

    def download(self, item: Listing) -> bytes:
        provider = self._get()
        try:
            got = provider.download(item.extra["payload"], "ell", {"operation_timeout_seconds": S4F_TIMEOUT})
            raw = base64.b64decode(got.get("archive_b64") or got.get("content_b64") or "")
        except Exception as exc:
            raise self._failed("download", exc) from exc
        if not raw:
            raise SourceFailed("Subs4Free download was empty")
        return raw


def _subliminal_podnapisi():
    from subliminal.providers.podnapisi import PodnapisiProvider
    return PodnapisiProvider(timeout=TIMEOUT)


# -- the online search used by search.Search ---------------------------------------------

@dataclass
class SourceRun:
    used: bool = False              # searched at least once this run
    failed: Optional[str] = None    # why it was dropped for the rest of the run


class Online:
    """All online sources for one run."""

    def __init__(self, config: Config, conn: sqlite3.Connection, sources: list[Source]):
        self.config = config
        self.conn = conn
        self.sources = {s.name: s for s in sources}
        self.runs = {s.name: SourceRun() for s in sources}
        self.keywords: list[str] = C.load_signals(config.config_dir)
        self._items: dict[str, Listing] = {}
        self._n = 0
        self.started = False

    @classmethod
    def from_config(cls, config: Config, conn: sqlite3.Connection) -> "Online":
        sources: list[Source] = []
        if config.opensubtitles_api_key:
            sources.append(OpenSubtitles(config, conn))
        else:
            save_account(conn, config, NOT_SET_UP)
        sources += [Subs4Free(config), Podnapisi()]
        return cls(config, conn, sources)

    @property
    def opensubtitles(self) -> Optional[OpenSubtitles]:
        s = self.sources.get(OPENSUBTITLES)
        return s if isinstance(s, OpenSubtitles) else None

    @property
    def limit_reached(self) -> bool:
        os_ = self.opensubtitles
        return bool(os_ and os_.limit_reached)

    def start(self) -> None:
        """At the start of the run: the OpenSubtitles login and VIP check."""
        self.started = True
        for name, s in self.sources.items():
            try:
                s.start()
            except SourceFailed as exc:
                self._fail(name, str(exc))

    def _fail(self, name: str, reason: str) -> None:
        """The full error goes to the log; Settings and the banner get a short one."""
        log.warning("%s: %s; skipped for the rest of this run", C.SOURCE_NAMES[name], reason)
        self.runs[name].failed = short_reason(name, reason)
        self.runs[name].used = True

    def search(self, release: Release, movies: list[Movie], work_dir: Path,
               fps: Optional[float]) -> list[C.Candidate]:
        """Every source's candidates for the movie, classified; within the cap
        per source they are downloaded first (content check for Official)."""
        if not self.started:
            self.start()
        out: list[C.Candidate] = []
        for name in (n for n in C.SOURCES if n in self.sources):
            if self.runs[name].failed:
                continue
            source = self.sources[name]
            self.runs[name].used = True
            try:
                items = source.search(release, movies)
            except SourceFailed as exc:
                self._fail(name, str(exc))
                continue
            log.info("%s: %d Greek %s listed", C.SOURCE_NAMES[name], len(items),
                     "subtitle" if len(items) == 1 else "subtitles")
            cands = [self._candidate(item, release) for item in items]
            cands.sort(key=lambda c: (c.machine_translated, c.rank_key))
            early = min(EARLY.get(name, self.config.max_candidates_per_source),
                        self.config.max_candidates_per_source)
            for i, cand in enumerate(cands):
                if i >= early or cand.machine_translated or self.runs[name].failed:
                    out.append(cand)
                    continue
                if name == OPENSUBTITLES and cand.cls != C.OFFICIAL and source.low_quota:
                    out.append(cand)        # quota guard: downloaded when its turn comes
                    continue
                out.extend(self._fetch(cand, work_dir, fps) or [cand])
        return out

    def fetch(self, cand: C.Candidate, work_dir: Path, fps: Optional[float]) -> list[C.Candidate]:
        """Download a candidate when its turn comes. [] when it could not be
        (limit reached, source failed, unreadable)."""
        return self._fetch(cand, work_dir, fps) or []

    def _fetch(self, cand: C.Candidate, work_dir: Path, fps: Optional[float]) -> Optional[list[C.Candidate]]:
        item = self._items.get(cand.remote or "")
        if item is None or self.runs[cand.source].failed:
            return None
        source = self.sources[cand.source]
        try:
            raw = source.download(item)
        except LimitReached:
            return None
        except SourceFailed as exc:
            self._fail(cand.source, str(exc))
            return None
        if len(raw) > MAX_DOWNLOAD:
            log.info("Skipping %s from %s: the download is over %d MB, too big for a subtitle",
                     item.name, C.SOURCE_NAMES[cand.source], MAX_DOWNLOAD // 2**20)
            return None
        self._n += 1
        folder = work_dir / "online" / str(self._n)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / with_suffix(item.name, raw)
        path.write_bytes(raw)
        try:
            prepared = subtitles.prepare(path, folder / "unpacked", fps)
        except (subtitles.NormalizeError, OSError) as exc:
            log.info("Skipping %s from %s: %s", item.name, C.SOURCE_NAMES[cand.source], exc)
            return None
        return [C.classify(replace(cand, prepared=p, name=p.name if p.archive_member else cand.name, path=path),
                           self.keywords) for p in prepared] or None

    def pending(self, cand: C.Candidate) -> bool:
        """Not downloaded because the OpenSubtitles limit was reached."""
        return cand.source == OPENSUBTITLES and cand.prepared is None and self.limit_reached

    def _candidate(self, item: Listing, release: Release) -> C.Candidate:
        key = f"{item.source}:{item.id}"
        self._items[key] = item
        sub = parse_release(item.release) if item.release else None
        cand = C.Candidate(source=item.source, name=item.name, listing=item.listing,
                           machine_translated=item.machine_translated, page_url=item.page_url,
                           match_priority=match_priority(release, item.release, sub), remote=key,
                           type_rank=type_rank(sub.source if sub else None), downloads=item.downloads)
        return C.classify(cand, self.keywords)

    def finish(self) -> None:
        """At the end of the run: failure streaks and banners (SPEC §8 All online sources)."""
        for name, r in self.runs.items():
            if not r.used:
                continue        # not needed this run: says nothing either way
            if r.failed:
                notify.source_failed(self.config, self.conn, name, C.SOURCE_NAMES[name], r.failed)
            else:
                notify.source_ok(self.conn, name)
            save_source_run(self.conn, name, r.failed)
        for s in self.sources.values():
            if hasattr(s, "close"):
                s.close()


class NoOnline:
    """No online sources (tests, and anything that should never go online)."""
    limit_reached = False

    def start(self) -> None:
        pass

    def search(self, release, movies, work_dir, fps) -> list[C.Candidate]:
        return []

    def fetch(self, cand, work_dir, fps) -> list[C.Candidate]:
        return []

    def pending(self, cand) -> bool:
        return False

    def finish(self) -> None:
        pass


# -- helpers ----------------------------------------------------------------------------

HOSTS = {OPENSUBTITLES: "api.opensubtitles.com", SUBS4FREE: "www.subs4free.info", PODNAPISI: "www.podnapisi.net"}
_NOT_FOUND = re.compile(r"Failed to resolve|Name or service not known|NameResolutionError|gaierror|"
                        r"nodename nor servname|getaddrinfo failed|No address associated", re.IGNORECASE)
_TIMEOUT = re.compile(r"timed? ?out|Timeout|budget_exhausted|ran out of time", re.IGNORECASE)
_NO_ANSWER = re.compile(r"no answer|ConnectionError|Connection refused|Connection reset|RemoteDisconnected|"
                        r"URLError|SSLError", re.IGNORECASE)
_STATUS = re.compile(r"answered (\d{3})|HTTP (\d{3})")


def short_reason(source: str, technical: str) -> str:
    """One sentence for Settings and the banner (Decisions log 2026-12-21)."""
    name = C.SOURCE_NAMES[source]
    if technical == S4F_PENALTY:
        return technical
    if _NOT_FOUND.search(technical):
        return f"{name} didn't answer: {HOSTS[source]} can't be found."
    if _TIMEOUT.search(technical):
        return f"{name} didn't answer in time."
    if "Anubis" in technical:
        return f"{name}'s bot check blocked SubFlux."
    status = _STATUS.search(technical)
    if status:
        return f"{name} answered with an error ({status.group(1) or status.group(2)})."
    if _NO_ANSWER.search(technical):
        return f"{name} didn't answer."
    return f"{name} failed unexpectedly. The log has the details."


def _api_message(r: Response) -> str:
    """The API's own explanation, e.g. ': Error, invalid username/password'."""
    try:
        message = r.json().get("message")
    except (ValueError, AttributeError):
        return ""
    return f": {str(message)[:200]}" if message else ""


def match_priority(folder: Release, release_name: str, sub: Optional[Release] = None) -> int:
    """SPEC §7 order for an online sub: same group 1, same type 2, else 3."""
    from subflux.collection import OTHER, SAME_GROUP, SAME_SOURCE
    if not release_name:
        return OTHER
    sub = sub or parse_release(release_name)
    if folder.group and sub.group and folder.group.casefold() == sub.group.casefold():
        return SAME_GROUP
    if same_source(folder.source, sub.source):
        return SAME_SOURCE
    return OTHER


_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_name(name: str, fallback: str) -> str:
    """A file name safe on Unraid and over SMB: no folders, no reserved characters."""
    name = _UNSAFE.sub("_", Path(name.replace("\\", "/")).name).strip(" .")
    return name[:180] if name else fallback + ".srt"


def with_suffix(name: str, raw: bytes) -> str:
    """The name with the extension its content needs (Podnapisi gives no file name)."""
    head = raw[:64]
    if head.startswith(b"PK\x03\x04"):
        kind = ".zip"
    elif head.startswith(b"Rar!\x1a\x07"):
        kind = ".rar"
    elif head.startswith(b"7z\xbc\xaf\x27\x1c"):
        kind = ".7z"
    elif head.lstrip(b"\xef\xbb\xbf").lstrip().startswith(b"[Script Info]"):
        kind = ".ass"
    elif head.lstrip(b"\xef\xbb\xbf").lstrip().startswith(b"WEBVTT"):
        kind = ".vtt"
    else:
        suffix = Path(name).suffix.lower()
        return name if suffix in subtitles.SUBTITLE_SUFFIXES else name + ".srt"
    return str(Path(name).with_suffix(kind)) if Path(name).suffix else name + kind


# -- account state for Settings -----------------------------------------------------------

def account(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (ACCOUNT_SETTING,)).fetchone()
    try:
        return json.loads(row["value"]) if row else {}
    except ValueError:
        return {}


def set_account(conn: sqlite3.Connection, **values) -> None:
    data = {**account(conn), **values}
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (ACCOUNT_SETTING, json.dumps(data)))


def save_account(conn: sqlite3.Connection, config: Config, state: str) -> None:
    if state == VIP:
        set_account(conn, state=state, was_vip_user=config.opensubtitles_user, vip_expired_notified=False)
    else:
        set_account(conn, state=state)


def check_account(config: Config, conn: sqlite3.Connection, http: Http = requests_http) -> str:
    """At startup (Decisions log 2026-12-21): credentials only change with a
    container restart, so Settings and the login banner are right from then on."""
    if not (config.opensubtitles_api_key and config.opensubtitles_user and config.opensubtitles_pass):
        return _account_settings(config, conn)["state"]
    set_account(conn, state=CHECKING)
    src = OpenSubtitles(config, conn, http)
    try:
        src.start()
    except SourceFailed as exc:
        log.warning("OpenSubtitles.com account not checked (%s); trying again at the next run", exc)
    except Exception:
        log.exception("Checking the OpenSubtitles.com account failed")
        set_account(conn, state=UNREACHABLE)
    return src.state


ACCOUNT_TEXT = {      # (badge, note) for Settings
    NOT_SET_UP: ("Not set up", "Add OPENSUBTITLES_API_KEY in the container settings to search OpenSubtitles.com."),
    ANONYMOUS: ("Not logged in", "About 5 downloads a day. Add OPENSUBTITLES_USER and OPENSUBTITLES_PASS for more."),
    LOGIN_REJECTED: ("Not logged in", "About 5 downloads a day: the login was rejected."),
    FREE: ("Free account", "About 20 downloads a day."),
    VIP: ("VIP", ""),
    CHECKING: ("Checking", "Logging in to OpenSubtitles.com."),
    UNREACHABLE: ("Couldn't check", "OpenSubtitles.com didn't answer. SubFlux tries again at the next run."),
}


def source_runs(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (SOURCES_SETTING,)).fetchone()
    try:
        return json.loads(row["value"]) if row else {}
    except ValueError:
        return {}


def save_source_run(conn: sqlite3.Connection, name: str, failed: Optional[str]) -> None:
    data = {**source_runs(conn), name: {"failed": failed}}
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (SOURCES_SETTING, json.dumps(data)))


# Settings rows for the sources with no account (Decisions log 2026-12-21)
NOT_USED, WORKING, FAILED_LAST, NOT_WORKING = "not_used", "working", "failed_last_run", "not_working"
SOURCE_LABEL = {NOT_USED: "Not used yet", WORKING: "Working", FAILED_LAST: "Failed last run",
                NOT_WORKING: "Not working"}


def source_state(conn: sqlite3.Connection, name: str) -> dict:
    last = source_runs(conn).get(name)
    if last is None:
        state, note = NOT_USED, "SubFlux uses it the first time a movie needs an online search."
    elif not last.get("failed"):
        state, note = WORKING, ""
    else:
        row = conn.execute("SELECT streak FROM notices WHERE key = ?",
                           (notify.SOURCE_PREFIX + name,)).fetchone()
        streak = row["streak"] if row else 1
        why = notify._sentence(last["failed"])
        if streak >= notify.SOURCE_FAILED_STREAK:
            state, note = NOT_WORKING, f"Failed {streak} runs in a row. Last error: {why}"
        else:
            state, note = FAILED_LAST, why
    return {"name": C.SOURCE_NAMES[name], "state": state, "label": SOURCE_LABEL[state], "note": note}


def settings(config: Config, conn: sqlite3.Connection) -> dict:
    """Settings' Online sources section: the OpenSubtitles.com account state,
    then the last run of Subs4Free and Podnapisi."""
    out = _account_settings(config, conn)
    out["sources"] = [source_state(conn, n) for n in (SUBS4FREE, PODNAPISI)]
    return out


def _account_settings(config: Config, conn: sqlite3.Connection) -> dict:
    if not config.opensubtitles_api_key:
        state = NOT_SET_UP
    elif not (config.opensubtitles_user and config.opensubtitles_pass):
        state = ANONYMOUS
    else:
        state = account(conn).get("state")
        if state not in (FREE, VIP, LOGIN_REJECTED, UNREACHABLE):
            state = CHECKING
    label, note = ACCOUNT_TEXT[state]
    return {"state": state, "label": label, "note": note}
