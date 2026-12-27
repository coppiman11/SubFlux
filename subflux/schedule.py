"""Scheduling and the run lock (SPEC §9).

- `next_run(cron, after)`: the next time a five-field cron expression
  (minute hour day month weekday) matches, in the container's local time
  (`TZ`). Supports `*`, numbers, ranges `a-b`, steps `*/n` and `a-b/n`,
  and lists `a,b`. Day and weekday follow cron: when both are restricted,
  either may match.
- `RunLock`: one run at a time, across processes (the service and
  `python -m subflux run`), with a live status line for the dashboard.
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))
STATUS_KEY = "run_status"


class CronError(ValueError):
    """The schedule is not a valid cron expression."""


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]        # 0 = Sunday (7 is folded into 0)
    any_day: bool
    any_weekday: bool

    def matches(self, t: datetime) -> bool:
        if t.minute not in self.minutes or t.hour not in self.hours or t.month not in self.months:
            return False
        day_ok = t.day in self.days
        weekday_ok = (t.isoweekday() % 7) in self.weekdays
        if self.any_day and self.any_weekday:
            return True
        if self.any_day:
            return weekday_ok
        if self.any_weekday:
            return day_ok
        return day_ok or weekday_ok


def parse(expr: str) -> Cron:
    parts = expr.split()
    if len(parts) != 5:
        raise CronError(f"'{expr}' needs 5 fields (minute hour day month weekday), it has {len(parts)}")
    sets = [_field(p, name, lo, hi) for p, (name, lo, hi) in zip(parts, FIELDS)]
    weekdays = frozenset(d % 7 for d in sets[4])
    return Cron(*sets[:4], weekdays, parts[2] == "*", parts[4] == "*")


def _field(text: str, name: str, lo: int, hi: int) -> frozenset[int]:
    out: set[int] = set()
    for item in text.split(","):
        rng, _, step_text = item.partition("/")
        try:
            step = int(step_text) if step_text else 1
            if rng == "*":
                start, end = lo, hi
            elif "-" in rng:
                a, b = rng.split("-", 1)
                start, end = int(a), int(b)
            else:
                start = int(rng)
                end = hi if step_text else start
        except ValueError:
            raise CronError(f"'{item}' is not a valid {name}") from None
        if step < 1 or not (lo <= start <= end <= hi):
            raise CronError(f"'{item}' is out of range for {name} ({lo}-{hi})")
        out.update(range(start, end + 1, step))
    return frozenset(out)


def next_run(cron: Cron, after: datetime) -> datetime:
    """First matching minute strictly after `after` (searches up to ~4 years)."""
    start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = start.replace(hour=0, minute=0)
    for _ in range(366 * 4):
        if cron.matches(day.replace(hour=min(cron.hours), minute=min(cron.minutes))):
            for h in sorted(cron.hours):
                for m in sorted(cron.minutes):
                    t = day.replace(hour=h, minute=m)
                    if t >= start:
                        return t
        day += timedelta(days=1)
    raise CronError("the schedule never matches")


# -- one run at a time ---------------------------------------------------------------

class RunLock:
    """An exclusive lock on /config/run.lock. Held while a run is going; the
    status line is kept in the database so the dashboard can show it."""

    def __init__(self, config_dir: Path, conn: sqlite3.Connection):
        self.path = config_dir / "run.lock"
        self.conn = conn
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        set_status(self.conn, None)
        if self._fh is not None:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None

    def status(self, text: str) -> None:
        set_status(self.conn, text)


def set_status(conn: sqlite3.Connection, text: Optional[str]) -> None:
    value = json.dumps({"text": text, "pid": os.getpid(),
                        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")} if text else None)
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (STATUS_KEY, value))


def is_running(config_dir: Path) -> bool:
    """True while some process holds the run lock."""
    path = config_dir / "run.lock"
    if not path.exists():
        return False
    with open(path, "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def current_status(config_dir: Path, conn: sqlite3.Connection) -> Optional[str]:
    """What the active run is doing, e.g. "Running: syncing Marama 2025,
    candidate 2 of 4"; None when idle (a status left by a crashed run is ignored)."""
    if not is_running(config_dir):
        return None
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (STATUS_KEY,)).fetchone()
    data = json.loads(row["value"]) if row and row["value"] else None
    return data["text"] if data else "Running"
