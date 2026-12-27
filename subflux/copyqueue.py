"""The copy queue (SPEC §10 "Copy queue"; chunk 15).

Copies movie folders from !!!Ready to /movies, one at a time, with rsync.
The queue lives in the database (table copy_queue), so it survives restarts
and an interrupted copy resumes. Pause stops the whole queue at once, even
mid-file; Resume continues where it stopped.

One row per movie. Statuses: queued, copying, copied, failed, collision.
Removing deletes the row (only before the copy starts, or for a problem).

Dashboard side: add, remove, retry, set_paused, summary, view.
Worker side: Worker, a thread that copies the next movie when there is one.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from subflux import db, notify
from subflux.config import Config
from subflux.fsops import CopyFailed, FileOps, SafetyError

log = logging.getLogger("subflux.copyqueue")

ACTIVE = ("queued", "copying")
PROBLEMS = ("failed", "collision")
PAUSED_KEY = "copy_paused"
BATCH_KEY = "copy_batch"        # when the current batch started: the whole-queue bar counts from here
RECENT = 5


class QueueError(Exception):
    """Nothing was done; the message is shown under the row's buttons."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _get(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _put(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def is_paused(conn: sqlite3.Connection) -> bool:
    return _get(conn, PAUSED_KEY) == "true"


def set_paused(conn: sqlite3.Connection, paused: bool) -> str:
    _put(conn, PAUSED_KEY, "true" if paused else "false")
    log.info("Copy queue %s from the dashboard", "paused" if paused else "resumed")
    return "Copy queue paused. What's copied so far is kept." if paused else "Copy queue resumed."


def folder_size(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def human_size(n: Optional[int]) -> str:
    n = n or 0
    if n >= 1000 ** 3:
        return f"{n / 1000 ** 3:.1f} GB"
    if n >= 1000 ** 2:
        return f"{n / 1000 ** 2:.0f} MB"
    return f"{max(n, 0) / 1000:.0f} KB"


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def label(unit: sqlite3.Row) -> str:
    if unit["title"]:
        return f"{unit['title']} ({unit['year']})" if unit["year"] else unit["title"]
    return unit["folder_name"]


def source_path(config: Config, unit: sqlite3.Row) -> Path:
    return config.media_dir / (unit["location"] or "") / unit["folder_name"]


def _unit(conn: sqlite3.Connection, unit_id: int) -> sqlite3.Row:
    unit = conn.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
    if unit is None:
        raise QueueError("This movie is no longer known to SubFlux. Reload the page.")
    return unit


def _row(conn: sqlite3.Connection, unit_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM copy_queue WHERE unit_id = ? ORDER BY id DESC LIMIT 1",
                        (unit_id,)).fetchone()


def _event(conn: sqlite3.Connection, unit_id: int, message: str) -> None:
    conn.execute("INSERT INTO events (unit_id, at, kind, message) VALUES (?, ?, 'copy', ?)",
                 (unit_id, _now(), message))


def _place(conn: sqlite3.Connection, row_id: int) -> int:
    """1 for the movie copying now (or first in line), 2 for the next, ..."""
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM copy_queue WHERE status IN ('queued', 'copying') "
        "ORDER BY status = 'copying' DESC, position")]
    return ids.index(row_id) + 1 if row_id in ids else 0


def _start_batch_if_idle(conn: sqlite3.Connection, now: str) -> None:
    if not conn.execute("SELECT 1 FROM copy_queue WHERE status IN ('queued', 'copying')").fetchone():
        _put(conn, BATCH_KEY, now)


def _next_position(conn: sqlite3.Connection) -> int:
    return (conn.execute("SELECT MAX(position) FROM copy_queue").fetchone()[0] or 0) + 1


# -- dashboard actions ---------------------------------------------------------------

def add(config: Config, conn: sqlite3.Connection, unit_id: int) -> str:
    """Copy to Movies. Returns the toast."""
    unit = _unit(conn, unit_id)
    if unit["state"] != "ready" or unit["location"] != config.ready_dir:
        raise QueueError(f"Only movies in {config.ready_dir} can be copied. Reload the page.")
    existing = _row(conn, unit_id)
    if existing is not None:
        raise QueueError({"copied": "Already copied to Movies.", "queued": "Already in the copy queue.",
                          "copying": "Already copying."}.get(existing["status"],
                                                             "Already in the copy queue, with a problem."))
    src = source_path(config, unit)
    if not src.is_dir():
        raise QueueError(f"The folder is no longer in {config.ready_dir}. Reload the page.")
    size = folder_size(src)
    name = label(unit)
    if config.dry_run:
        return f"Dry run: would copy {name} ({human_size(size)}) to Movies."
    now = _now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        _start_batch_if_idle(conn, now)
        cur = conn.execute("INSERT INTO copy_queue (unit_id, position, status, bytes_total, bytes_done, queued_at) "
                           "VALUES (?, ?, 'queued', ?, 0, ?)", (unit_id, _next_position(conn), size, now))
        _event(conn, unit_id, "Added to the copy queue")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    place = _place(conn, cur.lastrowid)
    log.info("Copy queue: added %s (%s)", unit["folder_name"], human_size(size))
    if place == 1:
        text = f"{name} added to the copy queue."
        text += " The queue is paused: press Resume to start." if is_paused(conn) else " Copying starts now."
        return text
    return f"{name} added to the copy queue ({ordinal(place)} in line)."


def remove(conn: sqlite3.Connection, unit_id: int) -> str:
    """Remove from queue: a waiting movie, or a problem. Never a copy in progress."""
    unit = _unit(conn, unit_id)
    row = _row(conn, unit_id)
    if row is None or row["status"] == "copied":
        raise QueueError("This movie is not in the copy queue. Reload the page.")
    deleted = conn.execute("DELETE FROM copy_queue WHERE id = ? AND status IN ('queued', 'failed', 'collision')",
                           (row["id"],)).rowcount
    if not deleted:
        raise QueueError("Its copy has already started, so it can't be removed. Pause the queue if you need to.")
    _event(conn, unit_id, "Removed from the copy queue")
    log.info("Copy queue: removed %s", unit["folder_name"])
    return f"{label(unit)} removed from the copy queue."


def retry(config: Config, conn: sqlite3.Connection, unit_id: int) -> str:
    """Try again after a failure or a name collision: back to the end of the line."""
    unit = _unit(conn, unit_id)
    row = _row(conn, unit_id)
    if row is None or row["status"] not in PROBLEMS:
        raise QueueError("This copy has no problem to retry. Reload the page.")
    if config.dry_run:
        return f"Dry run: would try copying {label(unit)} again."
    now = _now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        _start_batch_if_idle(conn, now)
        conn.execute("UPDATE copy_queue SET status = 'queued', error = NULL, finished_at = NULL, notified_at = NULL, "
                     "position = ?, queued_at = ? WHERE id = ?", (_next_position(conn), now, row["id"]))
        _event(conn, unit_id, "Copy to Movies: trying again")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    place = _place(conn, row["id"])
    return f"Trying {label(unit)} again" + (f" ({ordinal(place)} in line)." if place > 1 else ".")


# -- what the dashboard shows ----------------------------------------------------------

def unit_states(conn: sqlite3.Connection) -> dict[int, dict]:
    """Per unit: its copy status for the row (flag, place in line, percent, error)."""
    out: dict[int, dict] = {}
    paused = is_paused(conn)
    places = {}
    n = 0
    for r in conn.execute("SELECT id FROM copy_queue WHERE status IN ('queued', 'copying') "
                          "ORDER BY status = 'copying' DESC, position"):
        n += 1
        places[r["id"]] = n
    for r in conn.execute("SELECT * FROM copy_queue ORDER BY id"):
        total, done = r["bytes_total"] or 0, r["bytes_done"] or 0
        out[r["unit_id"]] = {"status": r["status"], "place": places.get(r["id"], 0),
                             "percent": int(done * 100 / total) if total else 0, "error": r["error"],
                             "paused": paused}
    return out


def _name(r: sqlite3.Row) -> str:
    if r["title"]:
        return f"{r['title']} ({r['year']})" if r["year"] else r["title"]
    return r["folder_name"]


def _item(r: sqlite3.Row) -> dict:
    total, done = r["bytes_total"] or 0, r["bytes_done"] or 0
    return {"unit_id": r["unit_id"], "name": _name(r), "folder": r["folder_name"], "status": r["status"],
            "percent": int(done * 100 / total) if total else 0,
            "done": human_size(done), "total": human_size(total), "error": r["error"],
            "finished": r["finished_at"]}


def _rows(conn: sqlite3.Connection, where: str, order: str, params=()) -> list[sqlite3.Row]:
    return conn.execute("SELECT q.*, u.title, u.year, u.folder_name FROM copy_queue q JOIN units u ON u.id = q.unit_id "
                        f"WHERE {where} ORDER BY {order}", params).fetchall()


def summary(config: Config, conn: sqlite3.Connection) -> Optional[dict]:
    """The strip in the status area; None when there is nothing to show."""
    active = _rows(conn, "q.status IN ('queued', 'copying')", "q.status = 'copying' DESC, q.position")
    problems = conn.execute("SELECT COUNT(*) FROM copy_queue WHERE status IN ('failed', 'collision')").fetchone()[0]
    if not active and not problems:
        return None
    paused = is_paused(conn)
    out = {"paused": paused, "dry_run": config.dry_run, "problems": problems, "current": None, "waiting": 0}
    if active:
        cur = active[0]
        out["current"] = _item(cur)
        out["current"]["started"] = cur["status"] == "copying"
        out["waiting"] = len(active) - 1
        batch = _get(conn, BATCH_KEY) or ""
        rows = conn.execute("SELECT status, bytes_total, bytes_done FROM copy_queue "
                            "WHERE status IN ('queued', 'copying', 'copied') AND queued_at >= ?", (batch,)).fetchall()
        total = sum(r["bytes_total"] or 0 for r in rows)
        done = sum((r["bytes_total"] if r["status"] == "copied" else r["bytes_done"]) or 0 for r in rows)
        out["batch"] = {"movies": len(rows), "copied": sum(r["status"] == "copied" for r in rows),
                        "done": human_size(done), "total": human_size(total),
                        "percent": int(done * 100 / total) if total else 0}
    return out


def view(config: Config, conn: sqlite3.Connection) -> dict:
    """The full queue, for the View queue modal."""
    active = [_item(r) for r in _rows(conn, "q.status IN ('queued', 'copying')",
                                      "q.status = 'copying' DESC, q.position")]
    current = active[0] if active and active[0]["status"] == "copying" else None
    return {
        "paused": is_paused(conn),
        "dry_run": config.dry_run,
        "current": current,
        "waiting": active[1:] if current else active,
        "problems": [_item(r) for r in _rows(conn, "q.status IN ('failed', 'collision')", "q.finished_at DESC")],
        "recent": [_item(r) for r in _rows(conn, "q.status = 'copied'", "q.finished_at DESC LIMIT ?", (RECENT,))],
    }


# -- the worker --------------------------------------------------------------------------

class Worker:
    """Copies the queue, one movie at a time, in its own thread.

    Checks every `poll` seconds for work. Pause (a setting in the database,
    changed by the dashboard) and stop() both end a running rsync at once.
    In dry run nothing is copied.
    """

    def __init__(self, config: Config, poll: float = 2.0, tick: float = 1.0):
        self.config = config
        self.poll = poll
        self.tick = tick
        self._stop = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def start(self) -> "Worker":
        self.thread = threading.Thread(target=self._loop, name="copy-queue", daemon=True)
        self.thread.start()
        return self

    def stop(self, timeout: float = 40) -> None:
        self._stop.set()
        if self.thread is not None:
            self.thread.join(timeout)

    def _loop(self) -> None:
        conn = db.connect(self.config.db_path)
        try:
            while not self._stop.is_set():
                self.notify_failures(conn)
                try:
                    worked = self.step(conn)
                except Exception:
                    log.exception("The copy queue hit an error; trying again shortly")
                    worked = False
                if not worked:
                    self._stop.wait(self.poll)
        finally:
            conn.close()

    def notify_failures(self, conn: sqlite3.Connection) -> None:
        """Failed copies are notified a minute after the last one (chunk 16).
        Also checked during a long copy, so a failure before it isn't held back."""
        try:
            notify.copy_failures(self.config, conn)
        except Exception:
            log.exception("Notifying failed copies hit an error")

    def step(self, conn: sqlite3.Connection) -> bool:
        """Copy the next movie, if there is one and the queue may run.
        True when a copy was attempted (finished, failed or stopped)."""
        if self.config.dry_run or is_paused(conn) or self._stop.is_set():
            return False
        row = conn.execute("SELECT * FROM copy_queue WHERE status = 'copying' ORDER BY position LIMIT 1").fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM copy_queue WHERE status = 'queued' ORDER BY position LIMIT 1").fetchone()
            if row is None:
                return False
            claimed = conn.execute("UPDATE copy_queue SET status = 'copying', started_at = ? "
                                   "WHERE id = ? AND status = 'queued'", (_now(), row["id"])).rowcount
            if not claimed:
                return True         # removed meanwhile; look again
        else:
            log.info("Copy queue: resuming the interrupted copy of unit %s", row["unit_id"])
        self._copy(conn, row["id"])
        return True

    def _copy(self, conn: sqlite3.Connection, row_id: int) -> None:
        row = conn.execute("SELECT * FROM copy_queue WHERE id = ?", (row_id,)).fetchone()
        unit = conn.execute("SELECT * FROM units WHERE id = ?", (row["unit_id"],)).fetchone()
        ops = FileOps.from_config(self.config)
        src = source_path(self.config, unit)
        if unit["state"] != "ready" or unit["location"] != self.config.ready_dir or not src.is_dir():
            return self._fail(conn, row, "failed", f"The folder is no longer in {self.config.ready_dir}.")
        dst = self.config.movies_dir / unit["folder_name"]
        if (dst.exists() or dst.is_symlink()) and not row["dest_created"]:
            return self._fail(conn, row, "collision",
                              f"Movies already has a folder named {unit['folder_name']}. SubFlux doesn't copy "
                              f"over it. Rename or move that folder, then Try again.")
        if not dst.is_dir():
            conn.execute("UPDATE copy_queue SET dest_created = 1 WHERE id = ?", (row_id,))
            ops.mkdir(dst)
        total = folder_size(src)
        conn.execute("UPDATE copy_queue SET bytes_total = ?, bytes_done = ? WHERE id = ?",
                     (total, min(folder_size(dst), total), row_id))
        log.info("Copy queue: copying %s (%s) to %s", unit["folder_name"], human_size(total), dst)

        def tick() -> bool:
            conn.execute("UPDATE copy_queue SET bytes_done = ? WHERE id = ?", (min(folder_size(dst), total), row_id))
            self.notify_failures(conn)
            return not (self._stop.is_set() or is_paused(conn))

        try:
            outcome = ops.rsync_folder(src, dst, tick, self.tick)
        except (CopyFailed, SafetyError, OSError) as exc:
            conn.execute("UPDATE copy_queue SET bytes_done = ? WHERE id = ?", (min(folder_size(dst), total), row_id))
            return self._fail(conn, row, "failed", str(exc))
        if outcome == "stopped":
            conn.execute("UPDATE copy_queue SET bytes_done = ? WHERE id = ?", (min(folder_size(dst), total), row_id))
            log.info("Copy queue: %s stopped (%s), resumes later", unit["folder_name"],
                     "shutting down" if self._stop.is_set() else "paused")
            return
        mismatch = size_mismatch(src, dst)
        if mismatch:
            return self._fail(conn, row, "failed", mismatch)
        conn.execute("UPDATE copy_queue SET status = 'copied', bytes_total = ?, bytes_done = ?, finished_at = ? "
                     "WHERE id = ?", (total, total, _now(), row_id))
        _event(conn, unit["id"], "Copied to Movies")
        log.info("Copy queue: %s copied", unit["folder_name"])

    def _fail(self, conn: sqlite3.Connection, row: sqlite3.Row, status: str, reason: str) -> None:
        conn.execute("UPDATE copy_queue SET status = ?, error = ?, finished_at = ? WHERE id = ?",
                     (status, reason, _now(), row["id"]))
        what = "Not copied, name collision" if status == "collision" else "Copy to Movies failed"
        _event(conn, row["unit_id"], f"{what}: {reason}")
        log.warning("Copy queue: unit %s %s: %s", row["unit_id"], status, reason)


def size_mismatch(src: Path, dst: Path) -> Optional[str]:
    """None when every file in src is in dst with the same size."""
    for root, _, files in os.walk(src):
        for name in files:
            s = Path(root) / name
            d = dst / s.relative_to(src)
            try:
                if not d.is_file() or d.stat().st_size != s.stat().st_size:
                    return f"{s.relative_to(src)} has a different size in Movies after copying."
            except OSError:
                return f"Couldn't check the size of {s.relative_to(src)} in Movies."
    return None
