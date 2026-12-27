"""Saving an approved .el.srt to the collection (SPEC §6 "Saving to the collection").

Saved when SubFlux changed its timings, when it came from an online source,
or when it is a release .el.srt that was already in sync. Never when it came
from the collection unchanged, or when the Greek subs were embedded.

Duplicates are judged by content, words and timings, never by name: an
exact copy anywhere in /subs (or /subs-out) is not saved again; a re-timed
copy is saved under the synced release's name (Decisions log 2026-12-18).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from subflux import subtitles
from subflux.config import Config
from subflux.fsops import FileOps

log = logging.getLogger("subflux.saving")

ONLINE_SOURCES = {"subs4free", "opensubtitles", "podnapisi"}
IN_SYNC = "in_sync"     # search.IN_SYNC (not imported: search pulls in the sync engines)

# Outcomes
SAVED = "saved"
DUPLICATE = "duplicate"
NOT_NEEDED = "not_needed"
NO_FILE = "no_file"


@dataclass
class Saved:
    outcome: str
    message: str
    path: Optional[str] = None      # relative to /subs-out (saved) or /subs (duplicate)


def needs_saving(conn: sqlite3.Connection, unit: sqlite3.Row) -> tuple[bool, str]:
    """Does this unit's .el.srt go to the collection, and why (or why not)."""
    if not unit["el_srt"]:
        return False, "no .el.srt written by SubFlux"
    if unit["result"] == IN_SYNC and not unit["el_by_subflux"]:
        return True, "it came with the release and was already in sync"
    winner = conn.execute(
        "SELECT source, sync_data FROM candidates WHERE unit_id = ? AND is_winner = 1 "
        "ORDER BY run_id DESC, id DESC LIMIT 1", (unit["id"],)).fetchone()
    if winner is None:
        return False, "no record of where it came from"
    if winner["source"] in ONLINE_SOURCES:
        return True, f"it came from {winner['source']}"
    data = json.loads(winner["sync_data"]) if winner["sync_data"] else {}
    changes = data.get("changes") or {}
    if changes.get("kind") not in (None, "none"):
        return True, "SubFlux changed its timings"
    return False, "it came from your own files and needed no timing change"


def save(config: Config, conn: sqlite3.Connection, ops: FileOps, unit: sqlite3.Row,
         unit_path: Path) -> Saved:
    """Copy the unit's .el.srt, as it is now, to /subs-out/<year>/<mkv basename>.el.srt."""
    wanted, why = needs_saving(conn, unit)
    if not wanted:
        return Saved(NOT_NEEDED, f"Not saved to the collection: {why}")
    el = unit_path / unit["el_srt"]
    if not el.is_file():
        return Saved(NO_FILE, f"Not saved to the collection: {unit['el_srt']} is no longer in the folder")
    try:
        [prepared] = subtitles.prepare(el, config.work_dir / "saving")
    except (subtitles.NormalizeError, OSError, ValueError) as exc:
        return Saved(NO_FILE, f"Not saved to the collection: could not read {el.name} ({exc})")
    fingerprint = subtitles.file_hash(prepared.srt)
    same = find_duplicate(config, conn, fingerprint)
    if same:
        return Saved(DUPLICATE, f"Not saved to the collection: the same subtitle is already there ({same})", same)

    year = unit["synced_year"] or datetime.now().year
    folder = config.subs_out_dir / str(year)
    stem = Path(unit["mkv_name"]).stem if unit["mkv_name"] else unit["folder_name"]
    ops.mkdir(folder)
    target = _free(folder, f"{stem}.el.srt")
    ops.copy_file(el, target)
    rel = target.relative_to(config.subs_out_dir).as_posix()
    verb = "Would save" if ops.dry_run else "Saved"
    return Saved(SAVED, f"{verb} to the collection: {rel} ({why})", rel)


def find_duplicate(config: Config, conn: sqlite3.Connection, fingerprint: str) -> Optional[str]:
    """A collection file with the same words and timings, or None."""
    for folder, label in ((config.subs_out_dir, "subs-out"), ):
        for path in _subtitle_files(folder):
            if fingerprint in _fingerprints(path, config.work_dir):
                return f"{label}/{path.relative_to(folder).as_posix()}"
    if config.subs_dir.is_dir():
        fill_fingerprints(config, conn)
        row = conn.execute("SELECT path FROM subs_content WHERE file_hash = ? LIMIT 1", (fingerprint,)).fetchone()
        if row:
            return row["path"]
    return None


def fill_fingerprints(config: Config, conn: sqlite3.Connection) -> int:
    """Read every collection file not fingerprinted yet (the first time:
    all of them; later: only new or changed ones). Returns how many."""
    from subflux import collection
    collection.refresh_index(conn, config.subs_dir)
    todo = [r["path"] for r in conn.execute("SELECT path FROM subs_index WHERE hashed = 0")]
    if todo:
        log.info("Collection: reading %d files for the duplicate check", len(todo))
    for n, rel in enumerate(todo, 1):
        hashes = _fingerprints(config.subs_dir / rel, config.work_dir)
        conn.executemany("INSERT OR IGNORE INTO subs_content (path, file_hash) VALUES (?, ?)",
                         [(rel, h) for h in hashes])
        conn.execute("UPDATE subs_index SET hashed = 1 WHERE path = ?", (rel,))
        if n % 500 == 0:
            log.info("Collection: %d of %d read", n, len(todo))
    shutil.rmtree(config.work_dir / "fingerprint", ignore_errors=True)
    return len(todo)


def _fingerprints(path: Path, work_dir: Path) -> set[str]:
    try:
        prepared = subtitles.prepare(path, work_dir / "fingerprint")
    except (subtitles.NormalizeError, OSError, ValueError):
        return set()
    out = set()
    for p in prepared:
        try:
            out.add(subtitles.file_hash(p.srt))
        except Exception:      # an unparseable member is simply not a duplicate
            continue
    return out


def _subtitle_files(folder: Path):
    if not folder.is_dir():
        return
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in sorted(files):
            if Path(name).suffix.lower() in subtitles.SUBTITLE_SUFFIXES and not name.startswith("."):
                yield Path(root, name)


def _free(folder: Path, name: str) -> Path:
    """`name`, or `Movie.1.el.srt`, `Movie.2.el.srt`... if taken. Never overwrite."""
    candidate, i = folder / name, 0
    base = name[:-len(".el.srt")] if name.endswith(".el.srt") else Path(name).stem
    while candidate.exists():
        i += 1
        candidate = folder / f"{base}.{i}.el.srt"
    return candidate
