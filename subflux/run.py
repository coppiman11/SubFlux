"""One run over /unforged (SPEC §5): scan, inspect, look up, search, route, move.

Routes that need no search (Greek movie, embedded Greek subs) move straight
away. The others go through the subtitle search (search.py), then Step 7.
Locking, the schedule and the live status come in chunk 12.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from subflux import actions, history, notify, online as online_sources, reconcile, schedule, candidates, collection, routing, scanner, search, sync, tmdb, tracks
from subflux.names import parse_name, parse_release
from subflux.config import Config
from subflux.fsops import FileOps, SafetyError
from subflux.logs import RunLog

log = logging.getLogger("subflux.run")

# Unit states (units.state)
STATE_FOR = {
    routing.READY: "ready",
    routing.REVIEW: "to_review",
    routing.ATTENTION: "attention",
    routing.DUB: "needs_dub",
}
SEARCHING = "searching"             # nothing found yet: the Still searching page
SKIPPED = "skipped"
COLLISION = "collision"
ERROR = "error"
TMDB_UNAVAILABLE = "tmdb_unavailable"   # left untouched, TMDB could not be reached

SKIP_TEXT = {
    scanner.NOT_SINGLE_MOVIE: "not a single movie (several videos, or looks like a TV show)",
    scanner.NO_MKV: "no MKV file found",
}


@dataclass
class RunResult:
    run_id: int
    status: str                                     # done, blocked, failed
    message: str = ""
    counts: Counter = field(default_factory=Counter)
    notes: dict = field(default_factory=dict)       # e.g. opensubtitles_limit: reached


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def folder_for(config: Config, destination: str) -> str:
    return {
        routing.READY: config.ready_dir,
        routing.REVIEW: config.review_dir,
        routing.ATTENTION: config.attention_dir,
        routing.DUB: config.dub_dir,
    }[destination]


class Run:
    def __init__(self, config: Config, conn: sqlite3.Connection, trigger: str = "manual",
                 client: Optional[tmdb.Client] = None,
                 inspect: Callable[[Path], tracks.Inspection] = tracks.inspect,
                 online=None, runner: sync.Runner = sync._run):
        self.config = config
        self.conn = conn
        self.trigger = trigger
        self.client = client or tmdb.Client(config.tmdb_api_key)
        self.inspect = inspect
        self.ops = FileOps.from_config(config)
        self.run_id = 0
        self.online = online if online is not None else online_sources.Online.from_config(config, conn)
        self.runner = runner
        self._search: Optional[search.Search] = None
        self.lock: Optional[schedule.RunLock] = None

    # -- run ------------------------------------------------------------------

    def execute(self) -> RunResult:
        lock = schedule.RunLock(self.config.config_dir, self.conn)
        if not lock.acquire():
            log.info("A run is already going; not starting another")
            return RunResult(0, "busy", "A run is already going")
        self.lock = lock
        try:
            return self._execute_locked()
        finally:
            lock.release()

    def _status(self, text: str) -> None:
        if self.lock is not None:
            self.lock.status(f"Running: {text}")

    def _execute_locked(self) -> RunResult:
        cur = self.conn.execute(
            "INSERT INTO runs (started_at, trigger, dry_run, status) VALUES (?, ?, ?, 'running')",
            (_now(), self.trigger, int(self.config.dry_run)),
        )
        self.run_id = cur.lastrowid
        with RunLog(self.config.logs_dir, self.run_id):
            try:
                result = self._execute()
            finally:
                self.online.finish()
            if self.online.limit_reached:
                result.notes["opensubtitles_limit"] = "reached"
            self._status("trimming old history")
            history.trim(self.config, self.conn)
            log.info("Run %s %s. %s", self.run_id, result.status,
                     ", ".join(f"{k}: {v}" for k, v in sorted(result.counts.items())) or result.message)
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, summary = ? WHERE id = ?",
            (_now(), result.status, json.dumps({"message": result.message, **result.counts, **result.notes}),
             self.run_id),
        )
        return result

    def _execute(self) -> RunResult:
        log.info("Run %s started (%s%s)", self.run_id, self.trigger, ", DRY RUN" if self.config.dry_run else "")
        self._status("checking folders you moved by hand")
        reconcile.reconcile(self.config, self.conn, self.ops, self.run_id)
        self._status("checking the TMDB key")
        self.client.offline = False
        try:
            self.client.validate()
            notify.tmdb_key_ok(self.conn)
        except tmdb.TmdbKeyRejected as exc:
            self._key_problem()
            return RunResult(self.run_id, "blocked", f"Not running: {exc}.")
        except tmdb.TmdbUnavailable as exc:
            # Not a reason to stop (Decisions log 2026-12-21): movies with a
            # cached match go ahead, the others wait for the next run.
            log.warning("%s; movies that need TMDB wait for the next run", exc)
            self.client.offline = True

        result = RunResult(self.run_id, "done")
        self._status("checking the OpenSubtitles.com account")
        self.online.start()
        scanner.ensure_status_dirs(self.config, self.ops)   # in case one was deleted since startup
        self._status("looking for new movies")
        for unit in scanner.scan(self.config, self.conn):
            self._status(f"checking {unit.name}")
            try:
                outcome = self._unit(unit)
            except tmdb.TmdbKeyRejected as exc:
                self._key_problem()
                result.status, result.message = "blocked", f"Stopped: {exc}"
                break
            except Exception:
                log.exception("Unexpected problem with %s; leaving it untouched", unit.name)
                outcome = ERROR
            result.counts[outcome] += 1
        if result.status == "done":
            skipped = result.counts.get(TMDB_UNAVAILABLE, 0)
            if skipped:
                notify.tmdb_unreachable(self.config, self.conn, skipped)
            else:
                notify.tmdb_reachable(self.conn)
        return result

    def _key_problem(self) -> None:
        notify.tmdb_key_problem(self.config, self.conn, missing=not self.client.key)

    # -- one unit ---------------------------------------------------------------

    def _unit(self, unit: scanner.Unit) -> str:
        if unit.outcome in (scanner.INCOMPLETE, scanner.WAITING):
            log.info("%s: %s, later run", unit.name, unit.reason)
            return unit.outcome
        if unit.outcome == scanner.SKIPPED:
            uid = self._unit_row(unit.name)
            self._update(uid, state=SKIPPED, reason=unit.reason)
            log.info("%s: skipped, %s", unit.name, SKIP_TEXT.get(unit.reason, unit.reason))
            return SKIPPED
        return self._process(unit)

    def _process(self, unit: scanner.Unit) -> str:
        assert unit.mkv is not None
        uid = self._unit_row(unit.name)
        self._update(uid, mkv_name=str(unit.mkv.relative_to(unit.path)))

        try:
            inspection = self.inspect(unit.mkv)
        except tracks.InspectError as exc:
            self._update(uid, state=ERROR, reason=str(exc))
            self._event(uid, "error", str(exc))
            log.warning("%s: %s", unit.name, exc)
            return ERROR

        titles, year = parse_name(unit.name, unit.mkv)
        title = titles[0] if titles else None
        try:
            found = tmdb.lookup(self.client, self.conn, unit.name, titles, year, inspection.duration_seconds)
        except tmdb.TmdbUnavailable as exc:
            log.warning("%s: %s; leaving it for the next run", unit.name, exc)
            self.client.offline = True      # don't wait for TMDB again for every other movie
            return TMDB_UNAVAILABLE

        facts = routing.Facts(
            is_animation=found.is_animation,
            original_language=found.original_language,
            has_greek_audio=inspection.has_greek_audio,
            has_full_greek_subs=inspection.has_full_greek_subs,
        )
        movie = found.movie
        self._update(
            uid,
            title=movie.title if movie else title,
            year=movie.year if movie and movie.year else year,
            tmdb_id=movie.tmdb_id if movie else None,
            tmdb_status=found.status,
            tmdb_data=json.dumps(found.to_dict(), ensure_ascii=False),
            is_animation=None if found.is_animation is None else int(found.is_animation),
            original_language=found.original_language,
            has_greek_dub=int(inspection.has_greek_audio),
            has_greek_subs=int(inspection.has_full_greek_subs),
            is_silent=int(found.is_silent or inspection.silent_audio_signal),
        )
        log.info("%s: TMDB %s%s, animation %s, Greek dub %s, full Greek subs %s",
                 unit.name, found.status,
                 f" ({movie.title} {movie.year}, {movie.original_language})" if movie else "",
                 {True: "yes", False: "no", None: "unknown"}[found.is_animation],
                 "yes" if inspection.has_greek_audio else "no",
                 "yes" if inspection.has_full_greek_subs else "no")

        route = routing.before_search(facts)
        if route.search:
            try:
                return self._searched(uid, unit, inspection, found, facts)
            finally:
                self.ops.clear_work_dir()
        return self._move(uid, unit, route)

    # -- search (Steps 2 to 7) ---------------------------------------------------

    def _searcher(self) -> search.Search:
        """Built at the first unit that needs it: the collection index is refreshed once per run."""
        if self._search is None:
            if self.config.subs_dir.is_dir():
                collection.refresh_index(self.conn, self.config.subs_dir)
            else:
                log.warning("Collection folder %s not found; searching without it", self.config.subs_dir)
            self._search = search.Search(self.config, self.conn, self.ops, self.online, self.runner,
                                         scanner.load_extras(self.config))
            self._search.progress = self._status
        return self._search

    def _searched(self, uid: int, unit: scanner.Unit, inspection: tracks.Inspection,
                  found: tmdb.Lookup, facts: routing.Facts) -> str:
        assert unit.mkv is not None
        release = parse_release(unit.name)
        if not release.titles:
            release = parse_release(unit.mkv.stem)
        movie = found.movie
        row = self.conn.execute("SELECT title, year FROM units WHERE id = ?", (uid,)).fetchone()
        key = candidates.movie_key(movie.tmdb_id if movie else None, row["title"] or "", row["year"])
        prior = self.conn.execute("SELECT state, el_srt FROM units WHERE id = ?", (uid,)).fetchone()
        searcher = self._searcher()
        searcher.unit_label = row["title"] and f"{row['title']} {row['year'] or ''}".strip() or unit.name
        recheck = None
        if prior["state"] == reconcile.MOVED_BACK:
            el = unit.path / prior["el_srt"] if prior["el_srt"] else None
            if el is not None and el.is_file():
                recheck = el
            else:
                self._restore_winner(uid, unit)
        if recheck is not None:
            out = self._searcher().recheck(unit.mkv, inspection, found, recheck)
        else:
            out = self._searcher().run(unit.path, unit.mkv, inspection, found, release, key,
                                       self._own_names(unit.name))
        self._event(uid, "search", out.message, {
            "reference": out.reference,
            "tried": [{"name": t.candidate.name, "score": t.score, "result": t.code} for t in out.tried],
            "skipped": [{"name": s.candidate.name, "source": s.candidate.source, "reason": s.reason}
                        for s in out.skipped],
            "unreadable": [{"name": n, "reason": r} for n, r in out.unreadable],
        })
        log.info("%s: %s", unit.name, out.message)

        if out.kind == search.ERROR:
            self._store_candidates(uid, out, winner=recheck is None)
            # A moved-back folder keeps that state, so the next run re-checks it again.
            self._update(uid, state=reconcile.MOVED_BACK if recheck is not None else ERROR, reason=out.message)
            return ERROR
        if out.kind == search.DEFERRED:
            # Stays in /unforged and is searched again at the next run (Decisions log 2026-12-21).
            now = _now()
            self.conn.execute(
                "UPDATE units SET state = ?, reason = ?, search_since = COALESCE(search_since, ?), "
                "attempts = attempts + 1, last_attempt = ?, updated_at = ? WHERE id = ?",
                (SEARCHING, out.message, now, now, now, uid))
            return SEARCHING
        if out.kind == search.NOTHING_FOUND:
            route = routing.after_search(facts, routing.NOTHING_FOUND)
            if route.destination != routing.STAY:
                self._update(uid, result=routing.NOTHING_FOUND)
                return self._move(uid, unit, route)
            now = _now()
            self.conn.execute(
                "UPDATE units SET state = ?, reason = ?, result = ?, search_since = COALESCE(search_since, ?), "
                "attempts = attempts + 1, last_attempt = ?, updated_at = ? WHERE id = ?",
                (SEARCHING, out.message, routing.NOTHING_FOUND, now, now, now, uid))
            return SEARCHING

        route = routing.after_search(facts, routing.PASSED if out.kind == search.PASSED else routing.FAILED)
        dest_name = folder_for(self.config, route.destination)
        message = route.message if out.kind == search.PASSED else f"{route.message}: {out.message}"
        if (self.config.media_dir / dest_name / unit.name).exists():
            # Write nothing: SubFlux's files left in /unforged would be mistaken later.
            self._store_candidates(uid, out)
            self._update(uid, result=out.code)
            return self._collision(uid, unit, dest_name)
        if recheck is not None:
            return self._rechecked(uid, unit, out, route, message, recheck)
        if out.code == search.IN_SYNC:
            # Left exactly as it is: nothing written (Decisions log 2026-12-18).
            self._store_candidates(uid, out)
            el = out.chosen.candidate.path.relative_to(unit.path).as_posix()
            self._update(uid, result=out.code, el_srt=el, el_by_subflux=0, el_hash=None,
                         synced_year=datetime.now().year)
            return self._move(uid, unit, route, message)
        try:
            written = search.write_files(self.ops, self.config, unit.path, unit.mkv, out)
        except (SafetyError, OSError) as exc:
            self._store_candidates(uid, out)
            reason = f"Could not write the subtitle files: {exc}"
            self._update(uid, state=ERROR, reason=reason)
            self._event(uid, "error", reason)
            log.error("%s: %s", unit.name, reason)
            return ERROR
        self._store_candidates(uid, out, written)
        synced = out.chosen is not None and out.chosen.result is not None
        self._update(uid, result=out.code, el_srt=written.el_srt, el_by_subflux=1, el_hash=actions.text_hash(out.srt),
                     synced_year=datetime.now().year if synced else None)
        self._event(uid, "files", f"Wrote {written.el_srt}" + (" (dry run: not written)" if self.config.dry_run else ""),
                    {"el_srt": written.el_srt, "names": list(written.names.values()),
                     "dry_run": self.config.dry_run})
        return self._move(uid, unit, route, message)

    def _rechecked(self, uid: int, unit: scanner.Unit, out: search.Outcome, route: routing.Route,
                   message: str, el: Path) -> str:
        """Moved back by hand: in sync, left as is; re-synced, the author's file is kept as .el.edited.srt."""
        written = None
        if out.srt is not None:
            try:
                written = search.write_recheck(self.ops, unit.path, unit.mkv, el, out.srt)
            except (SafetyError, OSError) as exc:
                reason = f"Could not write the re-synced subtitle: {exc}"
                self._update(uid, state=ERROR, reason=reason)
                self._event(uid, "error", reason)
                return ERROR
            self._update(uid, result=out.code, synced_year=datetime.now().year, approved_at=None,
                         el_hash=actions.text_hash(out.srt))
        else:
            self._update(uid, result=out.code, approved_at=None)
        # The re-checked file is recorded, but only a re-synced one replaces the winner
        # (its timing change is what decides saving to the collection).
        self._store_candidates(uid, out, written, winner=written is not None)
        return self._move(uid, unit, route, message)

    def _restore_winner(self, uid: int, unit: scanner.Unit) -> None:
        """Moved back without its .el.srt: a fresh search; WINNER_ files get their
        original names back (Decisions log 2026-12-18)."""
        prefix = self.config.winner_prefix
        for path in sorted(unit.path.rglob(f"{prefix}*")):
            if not path.is_file() or not path.name.startswith(prefix):
                continue
            target = search.free_name(path.parent, path.name[len(prefix):], set())
            try:
                self.ops.move(path, target)
                self._event(uid, "files", f"Renamed {path.name} back to {target.name}")
            except (SafetyError, OSError) as exc:
                log.warning("%s: could not rename %s: %s", unit.name, path.name, exc)
        self._update(uid, el_srt=None, approved_at=None)

    def _own_names(self, folder_name: str) -> list[str]:
        """Files SubFlux wrote into this folder earlier: candidate copies and
        its .el.srt (not subs that came with the release)."""
        rows = self.conn.execute(
            "SELECT c.name_in_folder FROM candidates c JOIN units u ON u.id = c.unit_id "
            "WHERE u.folder_name = ? AND c.name_in_folder IS NOT NULL AND c.source != 'folder' "
            "UNION SELECT el_srt FROM units WHERE folder_name = ? AND el_srt IS NOT NULL AND el_by_subflux = 1",
            (folder_name, folder_name))
        return [Path(r[0]).name for r in rows]

    def _store_candidates(self, uid: int, out: search.Outcome, written: Optional[search.Written] = None,
                          winner: bool = True) -> None:
        now = _now()
        for i, t in enumerate(out.tried):
            c, p, r = t.candidate, t.candidate.prepared, t.result
            source_path = None
            if c.path is not None:
                root = self.config.subs_dir if c.source == "collection" else None
                source_path = str(c.path.relative_to(root)) if root and c.path.is_relative_to(root) else c.path.name
            self.conn.execute(
                "INSERT INTO candidates (unit_id, run_id, source, original_name, source_path, page_url, "
                "release_name, class, class_signal, text_hash, encoding, sync_method, score, is_winner, "
                "name_in_folder, change_summary, created_at, rank, match_priority, archive_member, result, gap, "
                "sync_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, self.run_id, c.source, c.name, source_path, c.page_url, c.listing.get("release name"),
                 c.cls, c.signal, c.text_hash or "", p.encoding if p else None,
                 r.method if r else None, r.score if r else None, int(winner and t is out.chosen),
                 written.names.get(i) if written else None,
                 json.dumps(r.changes.to_dict(), ensure_ascii=False) if r and r.changes else None,
                 now, t.rank, c.match_priority, p.archive_member if p else None, t.code,
                 r.gap if r else None, json.dumps(r.to_dict(), ensure_ascii=False) if r else None))

    def _collision(self, uid: int, unit: scanner.Unit, dest_name: str) -> str:
        reason = f"A folder with this name already exists in {dest_name}"
        self._update(uid, state=COLLISION, reason=reason)
        self._event(uid, "collision", reason, {"destination": dest_name})
        log.warning("%s: %s; left in place", unit.name, reason)
        return COLLISION

    def _move(self, uid: int, unit: scanner.Unit, route: routing.Route, message: Optional[str] = None) -> str:
        dest_name = folder_for(self.config, route.destination)
        target = self.config.media_dir / dest_name / unit.name
        state = STATE_FOR[route.destination]
        message = message or route.message
        if target.exists():
            return self._collision(uid, unit, dest_name)
        try:
            self.ops.move(unit.path, target)
        except (SafetyError, OSError) as exc:
            reason = f"Could not move to {dest_name}: {exc}"
            self._update(uid, state=ERROR, reason=reason)
            self._event(uid, "error", reason)
            log.error("%s: %s", unit.name, reason)
            return ERROR
        if self.config.dry_run:
            self._update(uid, state=state, reason=f"{message} (dry run: not moved)")
            self._event(uid, "move", f"Dry run: would move to {dest_name}. {message}",
                        {"destination": dest_name, "reason": route.reason, "dry_run": True})
            log.info("%s: would move to %s (%s)", unit.name, dest_name, message)
        else:
            self._update(uid, state=state, reason=message, location=dest_name, moved_by_subflux=1)
            self._event(uid, "move", f"Moved to {dest_name}. {message}",
                        {"destination": dest_name, "reason": route.reason})
            log.info("%s: moved to %s (%s)", unit.name, dest_name, message)
        return state

    # -- database ---------------------------------------------------------------

    def _unit_row(self, name: str) -> int:
        """The unit's row while it sits in /unforged, created if new."""
        row = self.conn.execute(
            "SELECT id FROM units WHERE folder_name = ? AND location = '' ORDER BY id DESC LIMIT 1",
            (name,),
        ).fetchone()
        if row:
            return int(row["id"])
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO units (folder_name, location, state, created_at, updated_at) VALUES (?, '', 'new', ?, ?)",
            (name, now, now),
        )
        return int(cur.lastrowid)

    def _update(self, uid: int, **values) -> None:
        values["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in values)
        self.conn.execute(f"UPDATE units SET {cols} WHERE id = ?", (*values.values(), uid))

    def _event(self, uid: int, kind: str, message: str, data: Optional[dict] = None) -> None:
        self.conn.execute(
            "INSERT INTO events (unit_id, run_id, at, kind, message, data) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, self.run_id, _now(), kind, message, json.dumps(data) if data else None),
        )


def run_once(config: Config, conn: sqlite3.Connection, trigger: str = "manual", **kwargs) -> RunResult:
    return Run(config, conn, trigger, **kwargs).execute()
