"""TMDB lookup (SPEC §5 Step 0, §7, §9).

One lookup per release folder: title and year parsed from the folder name,
searched on TMDB, matched strictly, cached in the database. The result says
whether the movie is animation, its original language, whether it is a silent
film, its IMDb id and its alternate titles.

Outcomes:
- match: one confident match (or the author's pick, which always wins)
- ambiguous: several confident matches nothing could separate; the
  candidates are kept so the search can cover all of them
- none: no confident match

A wrong match is worse than none (a wrongly Greek movie goes to !!!Ready with
no subs), so the rules only accept what they can be sure of.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

log = logging.getLogger("subflux.tmdb")

API = "https://api.themoviedb.org/3"
ANIMATION_GENRE = 16
SILENT_KEYWORD = "silent film"
DETAILS_APPEND = "alternative_titles,keywords,external_ids"
MAX_RESULTS = 8                 # search results considered per search (TMDB ranks by relevance)
YEAR_TOLERANCE = 1              # festival and release years often differ by one
RUNTIME_TOLERANCE_MIN = 10
ANY_YEAR_RUNTIME_MIN = 5        # stricter, when the folder's year is wrong (Decisions log 2026-12-14)
CACHE_DAYS = 183                # about 6 months

MATCH = "match"
AMBIGUOUS = "ambiguous"
NONE = "none"

# (path, params) -> (HTTP status, parsed JSON body)
Transport = Callable[[str, dict], tuple[int, object]]


class TmdbError(Exception):
    """Base class."""


class TmdbKeyRejected(TmdbError):
    """The key is missing or TMDB refuses it. Runs must not start (SPEC §9)."""


class TmdbUnavailable(TmdbError):
    """TMDB could not be reached or kept failing. Leave the folder for next run."""


# -- data ---------------------------------------------------------------------

@dataclass(frozen=True)
class Movie:
    tmdb_id: int
    title: str
    original_title: str
    year: Optional[int]
    original_language: Optional[str]
    genre_ids: tuple[int, ...] = ()
    runtime: Optional[int] = None           # minutes; None when TMDB has none
    imdb_id: Optional[str] = None
    is_silent: bool = False                 # "silent film" keyword
    alternative_titles: tuple[str, ...] = ()

    @property
    def is_animation(self) -> bool:
        return ANIMATION_GENRE in self.genre_ids

    @property
    def titles(self) -> list[str]:
        """Every title the movie is known by, for matching (SPEC §7)."""
        seen, out = set(), []
        for t in (self.title, self.original_title, *self.alternative_titles):
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        return out

    @property
    def tmdb_url(self) -> str:
        return f"https://www.themoviedb.org/movie/{self.tmdb_id}"

    @property
    def link(self) -> str:
        """IMDb page, or the TMDB page when there is no IMDb id (SPEC §10)."""
        return f"https://www.imdb.com/title/{self.imdb_id}/" if self.imdb_id else self.tmdb_url

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Movie":
        return cls(**{**d, "genre_ids": tuple(d.get("genre_ids", ())),
                      "alternative_titles": tuple(d.get("alternative_titles", ()))})

    @classmethod
    def from_details(cls, d: dict) -> "Movie":
        """Build from a /movie/{id} response with DETAILS_APPEND."""
        keywords = (d.get("keywords") or {}).get("keywords") or []
        alt = (d.get("alternative_titles") or {}).get("titles") or []
        imdb = d.get("imdb_id") or (d.get("external_ids") or {}).get("imdb_id")
        return cls(
            tmdb_id=int(d["id"]),
            title=(d.get("title") or "").strip(),
            original_title=(d.get("original_title") or "").strip(),
            year=_year(d.get("release_date")),
            original_language=d.get("original_language") or None,
            genre_ids=tuple(g["id"] for g in d.get("genres") or []),
            runtime=d.get("runtime") or None,   # TMDB uses 0 for unknown
            imdb_id=imdb or None,
            is_silent=any((k.get("name") or "").casefold() == SILENT_KEYWORD for k in keywords),
            alternative_titles=tuple((a.get("title") or "").strip() for a in alt if a.get("title")),
        )


@dataclass(frozen=True)
class Lookup:
    status: str                                 # MATCH, AMBIGUOUS, NONE
    movie: Optional[Movie] = None               # set when MATCH
    candidates: tuple[Movie, ...] = ()          # set when AMBIGUOUS
    picked_by_author: bool = False
    decided_by: Optional[str] = None            # title, year, runtime, author, cache

    @property
    def is_animation(self) -> Optional[bool]:
        """True, False, or None for unknown (routing treats None as not animation)."""
        return self.movie.is_animation if self.movie else None

    @property
    def original_language(self) -> Optional[str]:
        return self.movie.original_language if self.movie else None

    @property
    def is_silent(self) -> bool:
        return bool(self.movie and self.movie.is_silent)

    @property
    def search_movies(self) -> list[Movie]:
        """Movies the subtitle search should cover: the match, or every candidate."""
        if self.movie:
            return [self.movie]
        return list(self.candidates)

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "movie": self.movie.to_dict() if self.movie else None,
            "candidates": [c.to_dict() for c in self.candidates],
            "picked_by_author": self.picked_by_author,
            "decided_by": self.decided_by,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Lookup":
        return cls(
            status=d["status"],
            movie=Movie.from_dict(d["movie"]) if d.get("movie") else None,
            candidates=tuple(Movie.from_dict(c) for c in d.get("candidates", [])),
            picked_by_author=bool(d.get("picked_by_author")),
            decided_by=d.get("decided_by"),
        )


# -- titles -------------------------------------------------------------------

# Letters NFKD does not split into a base letter and an accent
_LETTERS = str.maketrans({"ł": "l", "Ł": "l", "ø": "o", "Ø": "o", "đ": "d", "Đ": "d",
                          "ð": "d", "þ": "th", "ß": "ss", "æ": "ae", "Æ": "ae",
                          "œ": "oe", "Œ": "oe", "ı": "i"})
_APOSTROPHES = "'’‘`´"


def normalize_title(title: str, drop_apostrophes: bool = False) -> str:
    """Compare titles ignoring case, accents and punctuation.
    'Costa Brava, Lebanon' == 'costa brava lebanon'; 'Ástin' == 'astin';
    'Aniołów' == 'aniolow'. Letters of any script are kept (Greek, Cyrillic,
    Japanese...)."""
    text = unicodedata.normalize("NFKD", title.translate(_LETTERS))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.casefold().replace("&", " and ")
    if drop_apostrophes:
        text = "".join(c for c in text if c not in _APOSTROPHES)
    text = "".join(c if c.isalnum() else " " for c in text)
    return " ".join(text.split())


def title_keys(title: str) -> set[str]:
    """Release names write apostrophes either as a separator ("You.ll") or
    not at all ("Carlitos.Way"), so a title matches in either form."""
    return {k for k in (normalize_title(title), normalize_title(title, drop_apostrophes=True)) if k}


def _year(date: Optional[str]) -> Optional[int]:
    try:
        return int(date[:4]) if date else None
    except ValueError:
        return None


# -- HTTP ---------------------------------------------------------------------

def http_transport(key: str, retries: int = 3, timeout: int = 20) -> Transport:
    """Real TMDB calls. The long Read Access Token goes in a header, the short
    API Key in the URL; either works (Decisions log 2026-12-13)."""
    headers = {"Accept": "application/json", "User-Agent": "SubFlux"}
    extra: dict = {}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    else:
        extra["api_key"] = key

    def get(path: str, params: dict) -> tuple[int, object]:
        url = f"{API}{path}?{urllib.parse.urlencode({**params, **extra})}"
        last = ""
        for attempt in range(retries):
            if attempt:
                time.sleep(2 ** attempt)
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    last = f"HTTP {e.code}"
                    retry_after = e.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        time.sleep(min(int(retry_after), 30))
                    continue
                try:
                    return e.code, json.load(e)
                except ValueError:
                    return e.code, None
            except (urllib.error.URLError, OSError, ValueError) as e:
                last = str(getattr(e, "reason", e))
        raise TmdbUnavailable(f"TMDB did not answer ({last})")

    return get


class Client:
    def __init__(self, key: Optional[str], transport: Optional[Transport] = None):
        self.key = key
        self._get = transport or (http_transport(key) if key else None)
        # Set by a run once TMDB proved unreachable: later calls fail at once
        # instead of waiting for every movie (cached matches still work).
        self.offline = False

    def _call(self, path: str, params: dict) -> tuple[int, object]:
        if not self.key or self._get is None:
            raise TmdbKeyRejected("TMDB_API_KEY is not set")
        if self.offline:
            raise TmdbUnavailable("TMDB could not be reached earlier in this run")
        status, body = self._get(path, params)
        if status == 401:
            raise TmdbKeyRejected("TMDB rejected the API key; check TMDB_API_KEY")
        return status, body

    def validate(self) -> None:
        """Raise TmdbKeyRejected if the key is missing or refused, TmdbUnavailable
        if TMDB cannot be reached. Called at startup and before every run."""
        status, body = self._call("/authentication", {})
        if status != 200 or not (isinstance(body, dict) and body.get("success", True)):
            raise TmdbUnavailable(f"TMDB key check failed (HTTP {status})")

    def search(self, title: str, year: Optional[int]) -> list[dict]:
        params = {"query": title, "include_adult": "false", "language": "en-US"}
        if year:
            params["year"] = str(year)
        status, body = self._call("/search/movie", params)
        if status != 200 or not isinstance(body, dict):
            raise TmdbUnavailable(f"TMDB search failed (HTTP {status})")
        return list(body.get("results") or [])[:MAX_RESULTS]

    def details(self, tmdb_id: int) -> Optional[Movie]:
        status, body = self._call(f"/movie/{tmdb_id}",
                                  {"append_to_response": DETAILS_APPEND, "language": "en-US"})
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise TmdbUnavailable(f"TMDB details for {tmdb_id} failed (HTTP {status})")
        return Movie.from_details(body)


# -- cache and author picks ----------------------------------------------------

def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.now(timezone.utc)


def _cache_get(conn: sqlite3.Connection, key: str, now: datetime) -> Optional[dict]:
    row = conn.execute("SELECT data, fetched_at FROM tmdb_cache WHERE lookup_key = ?", (key,)).fetchone()
    if not row:
        return None
    fetched = datetime.fromisoformat(row["fetched_at"])
    if now - fetched > timedelta(days=CACHE_DAYS):
        return None
    return json.loads(row["data"])


def _cache_put(conn: sqlite3.Connection, key: str, data: dict, now: datetime) -> None:
    conn.execute(
        "INSERT INTO tmdb_cache (lookup_key, data, fetched_at) VALUES (?, ?, ?) "
        "ON CONFLICT(lookup_key) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at",
        (key, json.dumps(data, ensure_ascii=False), now.isoformat()),
    )


def movie_details(client: Client, conn: sqlite3.Connection, tmdb_id: int,
                  now: Optional[datetime] = None) -> Optional[Movie]:
    """Details for one TMDB id, cached for CACHE_DAYS."""
    now = _now(now)
    key = f"movie:{tmdb_id}"
    cached = _cache_get(conn, key, now)
    if cached:
        return Movie.from_dict(cached)
    movie = client.details(tmdb_id)
    if movie:
        _cache_put(conn, key, movie.to_dict(), now)
    return movie


def set_pick(conn: sqlite3.Connection, folder_name: str, tmdb_id: int,
             now: Optional[datetime] = None) -> None:
    """Remember the author's choice for a release folder, permanently."""
    conn.execute(
        "INSERT INTO tmdb_picks (folder_name, tmdb_id, picked_at) VALUES (?, ?, ?) "
        "ON CONFLICT(folder_name) DO UPDATE SET tmdb_id = excluded.tmdb_id, picked_at = excluded.picked_at",
        (folder_name, tmdb_id, _now(now).isoformat()),
    )


def get_pick(conn: sqlite3.Connection, folder_name: str) -> Optional[int]:
    row = conn.execute("SELECT tmdb_id FROM tmdb_picks WHERE folder_name = ?", (folder_name,)).fetchone()
    return int(row["tmdb_id"]) if row else None


# -- matching -------------------------------------------------------------------

def lookup(client: Client, conn: sqlite3.Connection, folder_name: str,
           title: "Optional[str] | list[str]", year: Optional[int],
           runtime_seconds: Optional[float] = None,
           now: Optional[datetime] = None) -> Lookup:
    """Identify the movie in a release folder.

    title (or several to try in order, see run.parse_name) and year come
    from the folder name; runtime_seconds from the MKV.
    Raises TmdbKeyRejected or TmdbUnavailable; the caller then leaves the
    folder for the next run (Decisions log 2026-12-13).
    """
    now = _now(now)

    picked = get_pick(conn, folder_name)
    if picked is not None:
        movie = movie_details(client, conn, picked, now)
        if movie:
            return Lookup(MATCH, movie=movie, picked_by_author=True, decided_by="author")
        log.warning("Picked TMDB movie %s for %s no longer exists on TMDB", picked, folder_name)

    cache_key = f"release:{folder_name}"
    cached = _cache_get(conn, cache_key, now)
    if cached:
        return Lookup.from_dict({**cached, "decided_by": "cache"})

    titles = [title] if isinstance(title, str) else list(title or [])
    result = Lookup(NONE)
    for t in dict.fromkeys(t for t in titles if t and normalize_title(t)):
        result = _match(client, conn, t, year, runtime_seconds, now)
        if result.status != NONE:
            break
    if result.status == MATCH:      # unknown and ambiguous are retried every run
        _cache_put(conn, cache_key, result.to_dict(), now)
    log.info("TMDB %s %s: %s%s", " / ".join(titles), year or "", result.status,
             f" ({result.movie.title} {result.movie.year}, by {result.decided_by})" if result.movie else
             f" ({len(result.candidates)} candidates)" if result.candidates else "")
    return result


def _match(client: Client, conn: sqlite3.Connection, title: str, year: Optional[int],
           runtime_seconds: Optional[float], now: datetime) -> Lookup:
    wanted = title_keys(title)

    candidates: list[Movie] = []
    any_year_results: list[dict] = []
    searches = [year, None] if year else [None]
    for search_year in searches:
        results = client.search(title, search_year)
        if search_year is None:
            any_year_results = results
        candidates = _confident(client, conn, results, wanted, year, now)
        if candidates:
            break
    if not candidates:
        return _any_year(client, conn, any_year_results, wanted, year, runtime_seconds, now)
    if len(candidates) == 1:
        return Lookup(MATCH, movie=candidates[0], decided_by="title")

    if year:
        exact = [m for m in candidates if m.year == year]
        if len(exact) == 1:
            return Lookup(MATCH, movie=exact[0], decided_by="year")
        if exact:
            candidates = exact

    if runtime_seconds:
        minutes = runtime_seconds / 60
        close = [m for m in candidates
                 if m.runtime and abs(m.runtime - minutes) <= RUNTIME_TOLERANCE_MIN]
        if len(close) == 1:
            return Lookup(MATCH, movie=close[0], decided_by="runtime")

    return Lookup(AMBIGUOUS, candidates=tuple(candidates))


def _any_year(client: Client, conn: sqlite3.Connection, results: list[dict], wanted: set[str],
              year: Optional[int], runtime_seconds: Optional[float], now: datetime) -> Lookup:
    """The folder's year is wrong (e.g. 'The.Taste.of.Tea.2014' for a 2004
    film): accept a film of any year only if it is the one film with that
    exact title whose running time is within ANY_YEAR_RUNTIME_MIN of the MKV."""
    if not year or not runtime_seconds or not results:
        return Lookup(NONE)
    minutes = runtime_seconds / 60
    fits = [m for m in _confident(client, conn, results, wanted, None, now)
            if m.runtime and abs(m.runtime - minutes) <= ANY_YEAR_RUNTIME_MIN]
    if len(fits) == 1:
        return Lookup(MATCH, movie=fits[0], decided_by="runtime_any_year")
    return Lookup(NONE)


def _confident(client: Client, conn: sqlite3.Connection, results: list[dict], wanted: set[str],
               year: Optional[int], now: datetime) -> list[Movie]:
    """Results whose year fits and whose title (or an alternate title) equals
    the wanted one."""
    found: list[Movie] = []
    for r in results:
        result_year = _year(r.get("release_date"))
        if year and (result_year is None or abs(result_year - year) > YEAR_TOLERANCE):
            continue
        movie = movie_details(client, conn, int(r["id"]), now)
        if movie is None:
            continue
        if any(wanted & title_keys(t) for t in movie.titles):
            if all(m.tmdb_id != movie.tmdb_id for m in found):
                found.append(movie)
    return found
