"""Manual moves (SPEC §5 "Manual moves"): find where each tracked folder is now.

Runs at the start of every run and on every dashboard load. Only records
what the author did; the one file change it makes is saving an approved
.el.srt to the collection (a drag to !!!Ready counts as Approve).

- Now in !!!Ready with an .el.srt never approved: Approve (saved to the collection).
- Now in another !!! folder: the new location is recorded.
- Gone from /unforged and every !!! folder: marked gone.
- Back in /unforged from a !!! folder: marked moved back; the next run
  re-checks its .el.srt (run.py) instead of searching from scratch.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from subflux import saving
from subflux.config import Config
from subflux.fsops import FileOps

log = logging.getLogger("subflux.reconcile")

GONE = "gone"
MOVED_BACK = "moved_back"
APPROVED = "approved"
MOVED = "moved"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def state_for_folder(config: Config, folder: str) -> str:
    return {config.ready_dir: "ready", config.review_dir: "to_review",
            config.attention_dir: "attention", config.dub_dir: "needs_dub"}[folder]


def locate(config: Config, name: str, recorded: str) -> Optional[str]:
    """'' for /unforged, a !!! folder name, or None if nowhere. The recorded
    place wins if the name exists in more than one."""
    places = [recorded] if recorded not in ("", GONE) else []
    places += [p for p in ("", *config.status_dirs) if p not in places]
    for place in places:
        if (config.media_dir / place / name).is_dir():
            return place
    return None


def reconcile(config: Config, conn: sqlite3.Connection, ops: FileOps, run_id: Optional[int] = None) -> Counter:
    counts: Counter = Counter()
    rows = conn.execute(
        "SELECT * FROM units WHERE id IN (SELECT MAX(id) FROM units WHERE location != ? GROUP BY folder_name)",
        (GONE,)).fetchall()
    for unit in rows:
        recorded = unit["location"]
        now_at = locate(config, unit["folder_name"], recorded)
        if now_at == recorded:
            continue
        if now_at is None:
            _set(conn, unit, run_id, "Folder is gone (not in /unforged or any !!! folder)",
                 location=GONE, state=GONE)
            counts[GONE] += 1
        elif now_at == "":
            _set(conn, unit, run_id, f"Moved back to /unforged from {recorded} by hand: its .el.srt is "
                 "re-checked at the next run", location="", state=MOVED_BACK, reason="Moved back by hand")
            counts[MOVED_BACK] += 1
        elif now_at == config.ready_dir and unit["el_srt"] and not unit["approved_at"]:
            _approve(config, conn, ops, unit, run_id)
            counts[APPROVED] += 1
        else:
            _set(conn, unit, run_id, f"Moved to {now_at} by hand", location=now_at,
                 state=state_for_folder(config, now_at), reason=f"Moved to {now_at} by hand")
            counts[MOVED] += 1
    if counts:
        log.info("Manual moves: %s", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return counts


def _approve(config: Config, conn: sqlite3.Connection, ops: FileOps, unit: sqlite3.Row,
             run_id: Optional[int]) -> None:
    folder = config.media_dir / config.ready_dir / unit["folder_name"]
    if ops.dry_run:
        # Only reported: recorded as approved, it would never be saved once dry run is off.
        result = saving.save(config, conn, ops, unit, folder)
        _event(conn, unit["id"], run_id, "collection", f"Dry run: would approve. {result.message}",
               {"outcome": result.outcome, "path": result.path, "dry_run": True})
        log.info("%s: dry run, would approve. %s", unit["folder_name"], result.message)
        return
    _set(conn, unit, run_id, f"Approved by moving it to {config.ready_dir} by hand",
         location=config.ready_dir, state="ready", approved_at=_now(),
         reason=f"Approved by moving it to {config.ready_dir}")
    result = saving.save(config, conn, ops, unit, folder)
    if result.outcome == saving.SAVED:
        conn.execute("UPDATE units SET saved_path = ? WHERE id = ?", (result.path, unit["id"]))
    _event(conn, unit["id"], run_id, "collection", result.message,
           {"outcome": result.outcome, "path": result.path})
    log.info("%s: %s", unit["folder_name"], result.message)


def _set(conn: sqlite3.Connection, unit: sqlite3.Row, run_id: Optional[int], message: str, **values) -> None:
    values["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in values)
    conn.execute(f"UPDATE units SET {cols} WHERE id = ?", (*values.values(), unit["id"]))
    _event(conn, unit["id"], run_id, "manual_move", message,
           {"from": unit["location"], "to": values.get("location", unit["location"])})
    log.info("%s: %s", unit["folder_name"], message)


def _event(conn: sqlite3.Connection, uid: int, run_id: Optional[int], kind: str, message: str,
           data: Optional[dict] = None) -> None:
    conn.execute("INSERT INTO events (unit_id, run_id, at, kind, message, data) VALUES (?, ?, ?, ?, ?, ?)",
                 (uid, run_id, _now(), kind, message, json.dumps(data) if data else None))
