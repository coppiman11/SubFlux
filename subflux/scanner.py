"""Find the processing units in /unforged (SPEC §3, §4).

Only direct children of media_dir are units. The scanner decides, for each
one, whether it is ready to process, and if not, why. It only reads: it
never moves anything or writes unit state (the run does that).
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

from subflux.config import Config
from subflux.fsops import FileOps

log = logging.getLogger("subflux.scanner")

IGNORED_SETTING = "ignored_folders"
EXTRAS_FILE = "extras-folders.yaml"
DEFAULT_EXTRAS = (
    "Extras",
    "Featurettes",
    "Behind The Scenes",
    "Deleted Scenes",
    "Bonus",
    "Interviews",
    "Trailers",
)
SAMPLE_FOLDERS = {"sample", "samples"}
_SAMPLE_NAME = re.compile(r"(^|[\W_])sample([\W_]|$)", re.IGNORECASE)

# Unit outcomes
PROCESS = "process"            # complete, one movie MKV: go on with the pipeline
INCOMPLETE = "incomplete"      # still downloading; picked up by a later run
WAITING = "waiting"            # "Retry in 30 days" date not reached
SKIPPED = "skipped"            # shown on the dashboard, never moved

# Skip reasons (SPEC §10 wording lives in the dashboard)
NOT_SINGLE_MOVIE = "not_single_movie"
NO_MKV = "no_mkv"


@dataclass(frozen=True)
class Unit:
    name: str
    path: Path
    outcome: str
    reason: Optional[str] = None   # skip reason, or why it is incomplete
    mkv: Optional[Path] = None     # the movie file, when outcome is PROCESS

    def describe(self) -> str:
        if self.outcome == PROCESS:
            return f"{self.name}: to process ({self.mkv.name})"
        return f"{self.name}: {self.outcome}" + (f" ({self.reason})" if self.reason else "")


# -- startup ------------------------------------------------------------------

def ensure_status_dirs(config: Config, ops: FileOps) -> None:
    """Create any missing !!! folder; existing ones are used as they are."""
    if not config.media_dir.is_dir():
        log.error("Media folder %s not found. Check the folder mapping.", config.media_dir)
        return
    for name in config.status_dirs:
        path = config.media_dir / name
        if not path.is_dir():
            log.info("Creating missing folder %s", name)
            ops.mkdir(path)


def ensure_extras_file(config: Config, ops: FileOps) -> None:
    """Write the default extras list to /config once, so it can be edited."""
    path = config.config_dir / EXTRAS_FILE
    if path.exists():
        return
    lines = [
        "# Subfolders whose MKVs are extras, not the movie (case-insensitive).",
        "# Add names here; SubFlux reads this file at the start of every run.",
        *[f"- {name}" for name in DEFAULT_EXTRAS],
    ]
    ops.write_text(path, "\n".join(lines) + "\n")


def load_extras(config: Config) -> set[str]:
    """Extras folder names, lower-cased. Falls back to the defaults if the
    file is missing or unreadable."""
    path = config.config_dir / EXTRAS_FILE
    defaults = {n.lower() for n in DEFAULT_EXTRAS}
    if not path.exists():
        return defaults
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        log.warning("Can't read %s (%s). Using the default extras folders.", path, exc)
        return defaults
    if data is None:
        return set()
    if not isinstance(data, list) or not all(isinstance(x, (str, int)) for x in data):
        log.warning("%s should be a list of folder names. Using the defaults.", path)
        return defaults
    return {str(x).strip().lower() for x in data if str(x).strip()}


# -- ignored folders (dashboard: Settings > Ignored folders) ------------------

def get_ignored_folders(conn: sqlite3.Connection, config: Config) -> list[str]:
    """The ignored-folders list. Seeded from EXCLUDE_DIRS on first use only."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (IGNORED_SETTING,)).fetchone()
    if row is not None:
        return list(json.loads(row["value"]))
    seeded = list(config.exclude_dirs)
    set_ignored_folders(conn, seeded)
    return seeded


def set_ignored_folders(conn: sqlite3.Connection, patterns: list[str]) -> None:
    clean = []
    for p in patterns:
        p = p.strip()
        if p and p.lower() not in (c.lower() for c in clean):
            clean.append(p)
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (IGNORED_SETTING, json.dumps(clean)),
    )


def is_ignored(name: str, patterns: list[str]) -> bool:
    """Always ignore !!! and dot folders; then the list, case-insensitive,
    with simple wildcards (e.g. cross-seed*)."""
    if name.startswith("!!!") or name.startswith("."):
        return True
    lowered = name.casefold()
    return any(fnmatch.fnmatchcase(lowered, p.casefold()) for p in patterns)


# -- scanning -----------------------------------------------------------------

def scan(config: Config, conn: sqlite3.Connection, now: Optional[datetime] = None) -> list[Unit]:
    """Every non-ignored folder directly in media_dir, with its outcome.

    Ignored folders and loose files are left out entirely.
    """
    now = now or datetime.now(timezone.utc)
    patterns = get_ignored_folders(conn, config)
    extras = load_extras(config)
    waiting = _retry_dates(conn)
    units = []
    for entry in sorted(os.scandir(config.media_dir), key=lambda e: e.name.casefold()):
        if not entry.is_dir(follow_symlinks=False):
            continue  # loose files (including MKVs) are skipped
        if is_ignored(entry.name, patterns):
            continue
        units.append(check_unit(Path(entry.path), config, extras, waiting.get(entry.name), now))
    return units


def check_unit(path: Path, config: Config, extras: set[str],
               retry_after: Optional[datetime], now: datetime) -> Unit:
    name = path.name
    if retry_after is not None and retry_after > now:
        return Unit(name, path, WAITING, f"retry after {retry_after.date().isoformat()}")

    busy = incomplete_reason(path, config.settle_minutes, now.timestamp())
    if busy:
        return Unit(name, path, INCOMPLETE, busy)

    movies = movie_mkvs(path, extras)
    if not movies:
        return Unit(name, path, SKIPPED, NO_MKV)
    if len(movies) > 1 or looks_like_episode(name) or looks_like_episode(movies[0].stem):
        return Unit(name, path, SKIPPED, NOT_SINGLE_MOVIE)
    return Unit(name, path, PROCESS, mkv=movies[0])


def incomplete_reason(path: Path, settle_minutes: int, now: float) -> Optional[str]:
    """Why the unit is still downloading, or None if complete (SPEC §4):
    no .part file anywhere, and nothing changed for settle_minutes."""
    newest = path.stat().st_mtime
    for root, dirs, files in os.walk(path):
        for d in dirs:
            newest = max(newest, _mtime(Path(root, d)))
        for f in files:
            if f.lower().endswith(".part"):
                return ".part file present"
            newest = max(newest, _mtime(Path(root, f)))
    if now - newest < settle_minutes * 60:
        return f"changed in the last {settle_minutes} minutes"
    return None


def movie_mkvs(path: Path, extras: set[str]) -> list[Path]:
    """MKVs in the unit, at any depth, minus samples and extras."""
    found = []
    for root, dirs, files in os.walk(path):
        rel_parts = {p.lower() for p in Path(root).relative_to(path).parts}
        if rel_parts & (SAMPLE_FOLDERS | extras):
            dirs.clear()
            continue
        for f in files:
            if f.lower().endswith(".mkv") and not _SAMPLE_NAME.search(f[:-4]):
                found.append(Path(root, f))
    return sorted(found)


# A real TV marker: S01, S01E03, E03 after a season, Season 2, 1x03
_TV_MARKER = re.compile(
    r"(?<![a-z0-9])(s\d{1,2}(e\d{1,3})?|season[ ._-]?\d{1,2}|\d{1,2}x\d{2})(?![a-z0-9])",
    re.IGNORECASE,
)


def looks_like_episode(name: str) -> bool:
    """guessit says episode AND the name has a TV marker. guessit alone reads
    titles like 'Two.Seasons.Two.Strangers.2025' as season 2 (test lab round 1)."""
    if not _TV_MARKER.search(name):
        return False
    from guessit import guessit  # slow import; only needed here
    try:
        return guessit(name).get("type") == "episode"
    except Exception:  # guessit can fail on odd names; treat as a movie
        log.debug("guessit failed on %r", name, exc_info=True)
        return False


def _mtime(p: Path) -> float:
    try:
        return p.stat(follow_symlinks=False).st_mtime
    except FileNotFoundError:  # removed while we looked
        return 0.0


def _retry_dates(conn: sqlite3.Connection) -> dict[str, datetime]:
    """Retry-after dates of units waiting in media_dir, by folder name."""
    out = {}
    rows = conn.execute(
        "SELECT folder_name, retry_after FROM units "
        "WHERE location = '' AND retry_after IS NOT NULL"
    )
    for row in rows:
        try:
            when = datetime.fromisoformat(row["retry_after"])
        except ValueError:
            log.warning("Bad retry date %r for %s; ignoring it", row["retry_after"], row["folder_name"])
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if row["folder_name"] not in out or when > out[row["folder_name"]]:
            out[row["folder_name"]] = when
    return out
