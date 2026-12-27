"""History retention (SPEC §10 History), at the end of every run.

- A movie's entry stays as long as its folder exists; only its event
  history (events, candidates tried, scores) older than HISTORY_MONTHS goes.
- Still searching (in /unforged, no sub found yet): nothing is trimmed.
- The chosen candidate of each movie is kept (saving to the collection
  needs it); "searching since" and the attempt count live on the unit and
  are never trimmed.
- A gone folder's entry is removed once all its history has aged out.
- Files are never touched.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from subflux.config import Config

log = logging.getLogger("subflux.history")

KEPT = "SELECT id FROM units WHERE location = '' AND state = 'searching'"


def cutoff(months: int, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(days=round(months * 30.44))).isoformat(timespec="seconds")


def trim(config: Config, conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, int]:
    before = cutoff(config.history_months, now)
    counts = {
        "events": conn.execute(
            f"DELETE FROM events WHERE at < ? AND unit_id NOT IN ({KEPT})", (before,)).rowcount,
        "candidates": conn.execute(
            f"DELETE FROM candidates WHERE created_at < ? AND is_winner = 0 AND unit_id NOT IN ({KEPT})",
            (before,)).rowcount,
        "gone": conn.execute(
            "DELETE FROM units WHERE state = 'gone' AND updated_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.unit_id = units.id AND e.at >= ?) "
            "AND NOT EXISTS (SELECT 1 FROM copy_queue q WHERE q.unit_id = units.id)",
            (before, before)).rowcount,
    }
    counts["runs"] = conn.execute(
        "DELETE FROM runs WHERE started_at < ? AND status != 'running' "
        "AND id NOT IN (SELECT run_id FROM events WHERE run_id IS NOT NULL) "
        "AND id NOT IN (SELECT run_id FROM candidates WHERE run_id IS NOT NULL)", (before,)).rowcount
    if any(counts.values()):
        log.info("History older than %s months trimmed: %s", config.history_months,
                 ", ".join(f"{v} {k}" for k, v in counts.items() if v))
    return counts
