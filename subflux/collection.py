"""The local subtitle collection (SPEC §7) and subtitles already in a unit folder.

/subs is indexed in the database: every subtitle or archive file with the
titles, year, release group and source read from its name. The index is
refreshed at the start of each run and only re-reads files whose size or
modification time changed, so the ~10,000 names are parsed once.

Matching: a collection file is a candidate for a movie when one of its
titles equals one of the movie's titles (TMDB title, original title,
alternate titles, and the titles read from the folder name) and its year is
the folder's year or TMDB's. Priority (SPEC §7):

  1. same release group
  2. same source (Blu-ray, WEB, ...)
  3. anything else
  4. no year in the file name (title only; the sync check decides)
  5. almost the same title (a letter or two off, e.g. a misspelled
     'Vicky.Christina.Barcelona'), same year (Decisions log 2026-12-15)

TV episodes are indexed but never matched.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from subflux.names import OTHER as OTHER_TYPE, Release, parse_release, release_type
from subflux.subtitles import ARCHIVE_SUFFIXES, SUBTITLE_SUFFIXES
from subflux.tmdb import Movie, title_keys

log = logging.getLogger("subflux.collection")

INDEXED_SUFFIXES = SUBTITLE_SUFFIXES | ARCHIVE_SUFFIXES
SAME_GROUP, SAME_SOURCE, OTHER, NO_YEAR, SIMILAR = 1, 2, 3, 4, 5
SIMILAR_RATIO = 0.9         # how alike two titles must be
SIMILAR_MIN_LENGTH = 8      # shorter titles: one letter makes another title (Drive, Driven)
PRIORITY_TEXT = {
    SAME_GROUP: "same title, year and release group",
    SAME_SOURCE: "same title, year and source",
    OTHER: "same title and year",
    NO_YEAR: "same title, no year in the file name",
    SIMILAR: "almost the same title, same year",
}

# Language tags and duplicate markers at the end of subtitle names:
# "Movie.2020.ell.srt", "Movie.2020 (1).srt", "Movie.2020.gr (2).srt"
_LANG_TAG = re.compile(r"[._ -](ell|el|gre|gr|greek|grk)$", re.IGNORECASE)
_DUPLICATE = re.compile(r"\s*\(\d{1,2}\)$")


@dataclass(frozen=True)
class Match:
    path: Path              # full path of the collection file
    rel_path: str           # path inside /subs, for the dashboard
    priority: int
    group: Optional[str]
    source: Optional[str]

    @property
    def reason(self) -> str:
        return PRIORITY_TEXT[self.priority]


# -- names --------------------------------------------------------------------

def release_stem(filename: str) -> str:
    """The release-name part of a subtitle file name: extension, language
    tag and duplicate marker removed."""
    stem = filename
    suffix = Path(stem).suffix.lower()
    if suffix in INDEXED_SUFFIXES:
        stem = stem[: -len(suffix)]
    for _ in range(3):  # tags and markers can come in either order
        before = stem
        stem = _DUPLICATE.sub("", stem)
        stem = _LANG_TAG.sub("", stem)
        if stem == before:
            break
    return stem.strip()


def parse_sub_name(filename: str) -> Release:
    return parse_release(release_stem(filename))


def same_source(a: Optional[str], b: Optional[str]) -> bool:
    """Same release type (names.release_type): BluRay, BDRip and BRRip match;
    Ultra HD Blu-ray is its own type (Decisions log 2026-12-21)."""
    if not a or not b:
        return False
    ta, tb = release_type(a), release_type(b)
    return ta == tb if ta != OTHER_TYPE else a.casefold() == b.casefold()


# -- index ----------------------------------------------------------------------

def refresh_index(conn: sqlite3.Connection, subs_dir: Path) -> dict[str, int]:
    """Bring the index up to date with the files on disk. Returns counts."""
    known = {row["path"]: (row["mtime"], row["size"])
             for row in conn.execute("SELECT path, mtime, size FROM subs_index")}
    seen: set[str] = set()
    changed: list[tuple[str, float, int]] = []
    for root, dirs, files in os.walk(subs_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if Path(name).suffix.lower() not in INDEXED_SUFFIXES or name.startswith("."):
                continue
            full = Path(root, name)
            rel = full.relative_to(subs_dir).as_posix()
            try:
                st = full.stat()
            except OSError:
                continue
            seen.add(rel)
            if known.get(rel) != (st.st_mtime, st.st_size):
                changed.append((rel, st.st_mtime, st.st_size))

    removed = [p for p in known if p not in seen]
    if changed:
        log.info("Collection index: reading %d new or changed file names", len(changed))
    conn.execute("BEGIN")
    try:
        for rel in removed:
            conn.execute("DELETE FROM subs_index WHERE path = ?", (rel,))
            conn.execute("DELETE FROM subs_content WHERE path = ?", (rel,))
        for rel, mtime, size in changed:
            _store(conn, rel, mtime, size)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    counts = {"files": len(seen), "added_or_changed": len(changed), "removed": len(removed)}
    log.info("Collection index: %(files)d files (%(added_or_changed)d new or changed, %(removed)d gone)", counts)
    return counts


def index_names(conn: sqlite3.Connection, rel_paths: Iterable[str]) -> int:
    """Index a list of names without files (test lab: a listing of /subs)."""
    n = 0
    conn.execute("BEGIN")
    for rel in rel_paths:
        rel = rel.replace("\\", "/").strip()
        if rel and Path(rel).suffix.lower() in INDEXED_SUFFIXES:
            _store(conn, rel, 0.0, 0)
            n += 1
    conn.execute("COMMIT")
    return n


def _store(conn: sqlite3.Connection, rel: str, mtime: float, size: int) -> None:
    r = parse_sub_name(Path(rel).name)
    keys = set()
    if not r.is_episode:
        for t in r.titles:
            keys |= title_keys(t)
    conn.execute("DELETE FROM subs_index WHERE path = ?", (rel,))
    conn.execute("DELETE FROM subs_content WHERE path = ?", (rel,))
    conn.execute(
        "INSERT INTO subs_index (path, mtime, size, title_key, year, release_group, source, is_episode, parsed) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (rel, mtime, size, next(iter(sorted(keys)), None), r.year, r.group, r.source, int(r.is_episode),
         json.dumps({"titles": r.titles, "year": r.year, "group": r.group, "source": r.source},
                    ensure_ascii=False)),
    )
    conn.executemany("INSERT OR IGNORE INTO subs_keys (path, title_key) VALUES (?, ?)",
                     [(rel, k) for k in keys])


# -- matching ---------------------------------------------------------------------

def find(conn: sqlite3.Connection, subs_dir: Path, folder: Release,
         movies: Iterable[Movie] = ()) -> list[Match]:
    """Collection files for a movie, best first.

    folder: the release read from the unit's folder name (titles, year,
    group, source). movies: the TMDB match, or every candidate when the
    lookup was ambiguous (Decisions log 2026-12-13).
    """
    titles = list(folder.titles)
    years = {folder.year} if folder.year else set()
    for m in movies:
        titles += m.titles
        if m.year:
            years.add(m.year)
    keys = set()
    for t in titles:
        keys |= title_keys(t)
    if not keys:
        return []

    marks = ",".join("?" * len(keys))
    rows = conn.execute(
        f"SELECT DISTINCT i.path, i.year, i.release_group, i.source FROM subs_keys k "
        f"JOIN subs_index i ON i.path = k.path "
        f"WHERE k.title_key IN ({marks}) AND i.is_episode = 0",
        tuple(keys),
    ).fetchall()

    out = []
    for row in rows:
        if row["year"] is None:
            priority = NO_YEAR
        elif row["year"] not in years:
            continue
        elif folder.group and row["release_group"] and folder.group.casefold() == row["release_group"].casefold():
            priority = SAME_GROUP
        elif same_source(folder.source, row["source"]):
            priority = SAME_SOURCE
        else:
            priority = OTHER
        out.append(Match(subs_dir / row["path"], row["path"], priority, row["release_group"], row["source"]))
    out += _similar(conn, subs_dir, keys, years, {m.rel_path for m in out})
    out.sort(key=lambda m: (m.priority, m.rel_path.casefold()))
    return out


def _similar(conn: sqlite3.Connection, subs_dir: Path, keys: set[str], years: set[int],
             already: set[str]) -> list[Match]:
    """Files of the same year whose title is almost the same as one of ours."""
    wanted = [k for k in keys if len(k) >= SIMILAR_MIN_LENGTH]
    if not wanted or not years:
        return []
    marks = ",".join("?" * len(years))
    rows = conn.execute(
        f"SELECT i.path, i.release_group, i.source, k.title_key FROM subs_index i "
        f"JOIN subs_keys k ON k.path = i.path WHERE i.year IN ({marks}) AND i.is_episode = 0",
        tuple(years),
    ).fetchall()
    found: dict[str, Match] = {}
    for row in rows:
        if row["path"] in already or row["path"] in found:
            continue
        key = row["title_key"]
        if len(key) < SIMILAR_MIN_LENGTH:
            continue
        if any(difflib.SequenceMatcher(None, key, w).ratio() >= SIMILAR_RATIO for w in wanted):
            found[row["path"]] = Match(subs_dir / row["path"], row["path"], SIMILAR,
                                       row["release_group"], row["source"])
    return list(found.values())


# -- subtitles already in the unit folder (source 1) ---------------------------------

def folder_subs(unit_path: Path, winner_prefix: str, own_names: Iterable[str] = (),
                skip_dirs: Iterable[str] = ()) -> list[Path]:
    """Subtitle files that came with the release or that the author dropped in.

    SubFlux's own files are left out: the `WINNER_` copy, and the
    `.el.srt` and candidate copies it wrote (own_names, from the database).
    An `.el.srt` SubFlux did not write is a release sub like any other
    (Decisions log 2026-12-18). skip_dirs: sample and extras folders (lower case).
    """
    own = {n.casefold() for n in own_names}
    skip = {d.casefold() for d in skip_dirs} | {"sample", "samples"}
    prefix = winner_prefix.casefold()
    found = []
    for root, dirs, files in os.walk(unit_path):
        dirs[:] = [d for d in dirs if d.casefold() not in skip and not d.startswith(".")]
        for name in files:
            low = name.casefold()
            if Path(low).suffix not in SUBTITLE_SUFFIXES or name.startswith("."):
                continue
            if low.startswith(prefix) or low in own:
                continue
            found.append(Path(root, name))
    return sorted(found)
