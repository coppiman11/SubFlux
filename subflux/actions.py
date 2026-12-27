"""The dashboard's action buttons (SPEC §10 "Actions"; chunk 14).

Each action takes the run lock (one thing at a time touches the folders),
checks where the folder really is first (reconcile), then acts. Every
change to files goes through FileOps, so DRY_RUN only reports.

Approve, Retry in 30 days, Search again, Done (move to !!!Ready),
Ignore this folder, and the TMDB pick (Use this movie / Change).
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from subflux import candidates, reconcile, saving, scanner, tmdb, tracks
from subflux.config import Config
from subflux.fsops import FileOps, SafetyError
from subflux.names import parse_name

log = logging.getLogger("subflux.actions")

REVIEWABLE = ("to_review", "attention")


class ActionError(Exception):
    """The action was not done; the message is shown under the row's buttons."""


@dataclass
class Result:
    message: str                        # the toast
    confirm: Optional[str] = None       # set: nothing was done, ask this first
    data: dict = field(default_factory=dict)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def text_hash(text: str) -> str:
    """Hash of an .el.srt as SubFlux writes it (UTF-8), to tell later whether it was edited."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def label(unit: sqlite3.Row) -> str:
    if unit["title"]:
        return f"{unit['title']} ({unit['year']})" if unit["year"] else unit["title"]
    return unit["folder_name"]


def place(config: Config, location: str) -> str:
    return f"{location}" if location else "/unforged"


def unit_path(config: Config, unit: sqlite3.Row) -> Path:
    return config.media_dir / (unit["location"] or "") / unit["folder_name"]


def el_path(config: Config, unit: sqlite3.Row) -> Optional[Path]:
    """The unit's .el.srt if it is in the folder now, else None."""
    if not unit["el_srt"]:
        return None
    path = unit_path(config, unit) / unit["el_srt"]
    return path if path.is_file() else None


class Actions:
    def __init__(self, config: Config, conn: sqlite3.Connection, ops: Optional[FileOps] = None,
                 client: Optional[tmdb.Client] = None,
                 inspect: Callable[[Path], tracks.Inspection] = tracks.inspect):
        self.config = config
        self.conn = conn
        self.ops = ops or FileOps.from_config(config)
        self.client = client
        self.inspect = inspect

    @property
    def dry(self) -> bool:
        return self.ops.dry_run

    # -- shared ---------------------------------------------------------------------

    def _unit(self, unit_id: int, states: tuple[str, ...] = (), what: str = "") -> sqlite3.Row:
        reconcile.reconcile(self.config, self.conn, self.ops)
        unit = self.conn.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
        if unit is None or unit["state"] == reconcile.GONE:
            raise ActionError("This folder is gone: it is not in /unforged or any !!! folder.")
        if states and unit["state"] not in states:
            raise ActionError(f"This movie is no longer {what}: it is in {place(self.config, unit['location'])} "
                              "now. The page has been refreshed.")
        if not unit_path(self.config, unit).is_dir():
            raise ActionError(f"The folder is not in {place(self.config, unit['location'])} anymore. "
                              "It was moved by hand.")
        return unit

    def _set(self, unit: sqlite3.Row, **values) -> None:
        values["updated_at"] = _iso(_now())
        cols = ", ".join(f"{k} = ?" for k in values)
        self.conn.execute(f"UPDATE units SET {cols} WHERE id = ?", (*values.values(), unit["id"]))

    def _event(self, unit: sqlite3.Row, message: str, data: Optional[dict] = None) -> None:
        self.conn.execute("INSERT INTO events (unit_id, run_id, at, kind, message, data) VALUES (?, NULL, ?, ?, ?, ?)",
                          (unit["id"], _iso(_now()), "action", message, json.dumps(data) if data else None))
        log.info("%s: %s", unit["folder_name"], message)

    def _free_target(self, unit: sqlite3.Row, folder: str) -> Path:
        target = self.config.media_dir / folder / unit["folder_name"]
        if target.exists():
            raise ActionError(f"A folder with this name is already in {place(self.config, folder)}, so nothing "
                              "was moved. Rename or remove one of them.")
        return target

    def _move(self, unit: sqlite3.Row, target: Path) -> None:
        try:
            self.ops.move(unit_path(self.config, unit), target)
        except (SafetyError, OSError) as exc:
            raise ActionError(f"Could not move the folder: {exc}") from exc

    def _save(self, unit: sqlite3.Row, folder: Path) -> str:
        """Save to the collection on entering !!!Ready; returns the toast's ending."""
        result = saving.save(self.config, self.conn, self.ops, unit, folder)
        if result.outcome == saving.SAVED and not self.dry:
            self.conn.execute("UPDATE units SET saved_path = ? WHERE id = ?", (result.path, unit["id"]))
        self._event(unit, result.message, {"outcome": result.outcome, "path": result.path, "dry_run": self.dry})
        return {
            saving.SAVED: "would save it to the collection" if self.dry else "saved to the collection",
            saving.DUPLICATE: "already in the collection, so not saved again",
            saving.NOT_NEEDED: "not saved to the collection: " + result.message.split(": ", 1)[-1],
            saving.NO_FILE: result.message[0].lower() + result.message[1:],
        }[result.outcome]

    # -- Approve ----------------------------------------------------------------------

    def approve(self, unit_id: int) -> Result:
        unit = self._unit(unit_id, REVIEWABLE, "waiting for review")
        if el_path(self.config, unit) is None:
            raise ActionError("No .el.srt in this folder anymore, so there is nothing to approve. "
                              "Use Search again instead.")
        needs_dub = unit["is_animation"] == 1 and not unit["has_greek_dub"]
        folder = self.config.dub_dir if needs_dub else self.config.ready_dir
        target = self._free_target(unit, folder)
        source = unit_path(self.config, unit)
        self._move(unit, target)
        name = label(unit)
        if self.dry:
            self._event(unit, f"Dry run: would approve and move to {folder}", {"dry_run": True})
            tail = f", {self._save(unit, source)}" if not needs_dub else ""
            return Result(f"Dry run: {name} would be approved and moved to {folder}{tail}. Nothing was changed.")
        if needs_dub:
            self._set(unit, location=folder, state="needs_dub", moved_by_subflux=1,
                      reason="Approved. Animation without a Greek dub: add a dubbed version, then mark it done.")
            self._event(unit, f"Approved. Moved to {folder}: animation without a Greek dub")
            return Result(f"{name} approved and moved to {folder}. It goes to the collection when you mark "
                          "the dub done.")
        self._set(unit, location=folder, state="ready", moved_by_subflux=1, approved_at=_iso(_now()),
                  reason=f"Approved {_now().astimezone():%-d %b}")
        self._event(unit, f"Approved. Moved to {folder}")
        unit = self.conn.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
        return Result(f"{name} approved: moved to {folder}, {self._save(unit, target)}.")

    # -- Retry in 30 days / Search again ----------------------------------------------

    def cleanup_plan(self, unit_id: int) -> dict:
        """What Retry and Search again would do, for the confirmation dialog."""
        unit = self._unit(unit_id, REVIEWABLE, "waiting for review")
        deletes, renames, edited = self._plan(unit)
        key = self._movie_key(unit)
        hashes = self._candidate_hashes(unit)
        rejected = candidates.rejected_hashes(self.conn, key)
        return {
            "title": label(unit),
            "delete": [p.name for p in deletes],
            "rename": [[a.name, b.name] for a, b in renames],
            "reject": len(hashes - rejected),
            "edited": edited,
            "retry_on": f"{(_now() + timedelta(days=self.config.retry_days)).astimezone():%-d %b %Y}",
            "dry_run": self.dry,
        }

    def retry(self, unit_id: int) -> Result:
        return self._reset(unit_id, self.config.retry_days)

    def search_again(self, unit_id: int) -> Result:
        return self._reset(unit_id, 0)

    def _plan(self, unit: sqlite3.Row) -> tuple[list[Path], list[tuple[Path, Path]], bool]:
        """Files SubFlux added (to delete), WINNER_ renames to undo, and whether
        the author edited the .el.srt since SubFlux wrote it."""
        from subflux.search import free_name
        folder = unit_path(self.config, unit)
        deletes: list[Path] = []
        renames: list[tuple[Path, Path]] = []
        edited = False
        el = el_path(self.config, unit)
        if el is not None and unit["el_by_subflux"]:
            deletes.append(el)
            edited = bool(unit["el_hash"]) and file_hash(el) != unit["el_hash"]
        prefix = self.config.winner_prefix
        taken: set[str] = set()
        rows = self.conn.execute("SELECT DISTINCT source, name_in_folder FROM candidates "
                                 "WHERE unit_id = ? AND name_in_folder IS NOT NULL", (unit["id"],))
        for row in rows:
            path = folder / row["name_in_folder"]
            if not path.is_file() or path in deletes:
                continue
            if row["source"] != "folder":
                deletes.append(path)                    # a copy SubFlux added
            elif path.name.startswith(prefix):          # came with the release: keep, unprefix
                renames.append((path, free_name(path.parent, path.name[len(prefix):], taken)))
        return deletes, renames, edited

    def _movie_key(self, unit: sqlite3.Row) -> str:
        return candidates.movie_key(unit["tmdb_id"], unit["title"] or "", unit["year"])

    def _candidate_hashes(self, unit: sqlite3.Row) -> set[str]:
        return {r["text_hash"] for r in self.conn.execute(
            "SELECT DISTINCT text_hash FROM candidates WHERE unit_id = ? AND text_hash != ''", (unit["id"],))}

    def _reset(self, unit_id: int, days: int) -> Result:
        unit = self._unit(unit_id, REVIEWABLE, "waiting for review")
        what = f"Retry in {days} days" if days else "Search again"
        deletes, renames, _ = self._plan(unit)
        target = self._free_target(unit, "")
        hashes = self._candidate_hashes(unit)
        name = label(unit)
        when = _now() + timedelta(days=days)
        if self.dry:
            for p in deletes:
                self.ops.delete_file(p)
            for a, b in renames:
                self.ops.move(a, b)
            self._move(unit, target)
            self._event(unit, f"Dry run: {what} would delete {len(deletes)} files and move the folder back "
                              "to /unforged", {"dry_run": True})
            return Result(f"Dry run: {what} would delete {len(deletes)} "
                          f"{'file' if len(deletes) == 1 else 'files'}, reject {len(hashes)} "
                          f"{'sub' if len(hashes) == 1 else 'subs'} and move {name} back to /unforged. "
                          "Nothing was changed.")
        try:
            for p in deletes:
                self.ops.delete_file(p)
            for a, b in renames:
                self.ops.move(a, b)
        except (SafetyError, OSError) as exc:
            raise ActionError(f"Could not remove SubFlux's files: {exc}") from exc
        key, now = self._movie_key(unit), _iso(_now())
        self.conn.executemany("INSERT OR IGNORE INTO rejected (movie_key, text_hash, rejected_at) VALUES (?, ?, ?)",
                              [(key, h, now) for h in sorted(hashes)])
        self._move(unit, target)
        self._set(unit, location="", state="new", moved_by_subflux=0, el_srt=None, el_hash=None,
                  approved_at=None, result=None, retry_after=_iso(when) if days else None,
                  reason=f"{what}: back in /unforged")
        removed = ", ".join(p.name for p in deletes) or "nothing"
        self._event(unit, f"{what}: deleted {removed}; {len(hashes)} subs rejected for this movie; moved back "
                          "to /unforged" + (f", searched again from {when.astimezone():%-d %b %Y}" if days else ""),
                    {"deleted": [p.name for p in deletes], "renamed": [[a.name, b.name] for a, b in renames]})
        if days:
            return Result(f"{name} moved back to /unforged. SubFlux searches again on {when.astimezone():%-d %b %Y}.")
        return Result(f"{name} moved back to /unforged. The next run searches again.")

    # -- Done, move to !!!Ready --------------------------------------------------------

    def done_dub(self, unit_id: int, confirmed: bool = False) -> Result:
        unit = self._unit(unit_id, ("needs_dub",), "waiting for a dub")
        folder = unit_path(self.config, unit)
        mkv = folder / unit["mkv_name"] if unit["mkv_name"] else None
        if mkv is None or not mkv.is_file():
            raise ActionError("The MKV file is not in the folder, so its audio could not be checked.")
        try:
            has_dub = self.inspect(mkv).has_greek_audio
        except tracks.InspectError as exc:
            raise ActionError(f"Could not check the audio tracks: {exc}") from exc
        if has_dub != bool(unit["has_greek_dub"]):
            self._set(unit, has_greek_dub=int(has_dub))
        if not has_dub and not confirmed:
            return Result("", confirm=f"{mkv.name} still has no Greek audio track. Move it to "
                                      f"{self.config.ready_dir} anyway?")
        target = self._free_target(unit, self.config.ready_dir)
        self._move(unit, target)
        name, dub = label(unit), "with a Greek dub" if has_dub else "without a Greek dub (you confirmed)"
        save = unit["el_srt"] and not unit["approved_at"]
        if self.dry:
            self._event(unit, f"Dry run: would move to {self.config.ready_dir}, {dub}", {"dry_run": True})
            tail = f", {self._save(unit, folder)}" if save else ""
            return Result(f"Dry run: {name} would move to {self.config.ready_dir}{tail}. Nothing was changed.")
        self._set(unit, location=self.config.ready_dir, state="ready", moved_by_subflux=1,
                  approved_at=unit["approved_at"] or (_iso(_now()) if unit["el_srt"] else None),
                  reason=f"Dub done {_now().astimezone():%-d %b}" + ("" if has_dub else ": no Greek audio track"))
        self._event(unit, f"Marked done: moved to {self.config.ready_dir}, {dub}")
        tail = ""
        if save:
            unit = self.conn.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
            tail = f", {self._save(unit, target)}"
        return Result(f"{name} moved to {self.config.ready_dir}{tail}.")

    # -- Ignore this folder ------------------------------------------------------------

    def ignore(self, unit_id: int) -> Result:
        unit = self._unit(unit_id, ("skipped",), "skipped")
        name = unit["folder_name"]
        current = scanner.get_ignored_folders(self.conn, self.config)
        if name.lower() not in (c.lower() for c in current):
            scanner.set_ignored_folders(self.conn, current + [name])
        self._set(unit, state="ignored", reason="Added to Ignored folders")
        self._event(unit, "Added to Ignored folders from the dashboard")
        return Result(f"{name} added to Ignored folders. To undo, remove it in Settings.")

    # -- TMDB: Use this movie / Change ------------------------------------------------

    def _client(self) -> tmdb.Client:
        if self.client is None:
            self.client = tmdb.Client(self.config.tmdb_api_key)
        return self.client

    def movie_options(self, unit_id: int, query: str = "") -> dict:
        """TMDB results for the picker: the folder name searched again, or the author's query."""
        unit = self.conn.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
        if unit is None:
            raise ActionError("This folder is gone.")
        query = " ".join(query.split())
        try:
            if query:
                results = self._client().search(query, None)
            else:
                titles, year = parse_name(unit["folder_name"])
                results = []
                for title in titles[:2]:
                    results = self._client().search(title, year) or (self._client().search(title, None) if year else [])
                    if results:
                        query = title
                        break
            movies = [m for m in (tmdb.movie_details(self._client(), self.conn, int(r["id"])) for r in results) if m]
        except tmdb.TmdbError as exc:
            raise ActionError(f"Can't reach TMDB right now ({exc}). Try again in a moment.") from exc
        loc = unit["location"]
        return {
            "query": query,
            "current": unit["tmdb_id"] if unit["tmdb_status"] == tmdb.MATCH else None,
            "effect": self._pick_effect(unit),
            "options": [{"tmdb_id": m.tmdb_id, "title": m.title, "year": m.year,
                         "runtime": f"{m.runtime // 60} h {m.runtime % 60} min" if m.runtime and m.runtime >= 60
                         else (f"{m.runtime} min" if m.runtime else ""),
                         "original_title": m.original_title if m.original_title != m.title else None,
                         "animation": m.is_animation, "url": m.tmdb_url} for m in movies],
            "in_ready": loc == self.config.ready_dir,
        }

    def _pick_effect(self, unit: sqlite3.Row) -> str:
        loc = unit["location"]
        if not loc:
            return "The next run searches for subs with the movie you pick."
        if loc == self.config.ready_dir:
            return f"Only the title and links change. The folder stays in {loc}."
        return ("SubFlux moves the folder back to /unforged with all its files. The next run re-checks its sub "
                "with the movie you pick and sorts it again.")

    def pick(self, unit_id: int, tmdb_id: int) -> Result:
        unit = self._unit(unit_id, what="")
        if unit["state"] in ("skipped", "collision", "ignored"):
            raise ActionError("This folder has no movie to change.")
        try:
            movie = tmdb.movie_details(self._client(), self.conn, int(tmdb_id))
        except tmdb.TmdbError as exc:
            raise ActionError(f"Can't reach TMDB right now ({exc}). Try again in a moment.") from exc
        if movie is None:
            raise ActionError("TMDB no longer has this movie. Pick another one.")
        loc = unit["location"]
        move_back = bool(loc) and loc != self.config.ready_dir
        target = self._free_target(unit, "") if move_back else None
        tmdb.set_pick(self.conn, unit["folder_name"], movie.tmdb_id)
        found = tmdb.Lookup(tmdb.MATCH, movie=movie, picked_by_author=True, decided_by="author")
        self._set(unit, title=movie.title, year=movie.year, tmdb_id=movie.tmdb_id, tmdb_status=tmdb.MATCH,
                  tmdb_data=json.dumps(found.to_dict(), ensure_ascii=False),
                  is_animation=int(movie.is_animation), original_language=movie.original_language)
        now_as = f"{movie.title} ({movie.year})" if movie.year else movie.title
        self._event(unit, f"Movie changed by you to {now_as} (TMDB {movie.tmdb_id})")
        if not move_back:
            if loc:
                return Result(f"Now matched to {now_as}. It stays in {loc}.")
            return Result(f"Now matched to {now_as}. The next run searches for subs with it.")
        assert target is not None
        self._move(unit, target)
        if self.dry:
            self._event(unit, "Dry run: would move back to /unforged to re-check with the new movie", {"dry_run": True})
            return Result(f"Now matched to {now_as}. Dry run: the folder would move back to /unforged. "
                          "Nothing was moved.")
        self._set(unit, location="", state=reconcile.MOVED_BACK, moved_by_subflux=0,
                  reason="Moved back after you changed the movie")
        self._event(unit, f"Moved back to /unforged from {loc}: the next run re-checks its sub with {now_as}")
        return Result(f"Now matched to {now_as}. Moved back to /unforged: the next run re-checks its sub "
                      "and sorts it again.")
