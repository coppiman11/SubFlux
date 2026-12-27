"""The subtitle search for one movie (SPEC §5 Steps 2 to 6, §6 Files).

Gather candidates (subs in the folder, the collection, online sources
through online.Online), rank them, sync them in rank order against the
reference track and stop at the first that passes. Then write the files:
`<mkv>.el.srt`, the `WINNER_` original and copies of every other candidate
tried. Routing (Step 7) and the database stay in run.py.

The reference is a text track, an image track's on-screen times (both can
pass) or, failing those, the audio (never passes; every candidate is synced
and the best by ffsubsync's score is kept).

Decisions (Decisions log 2026-12-16):
- No candidate passed: the .el.srt is the highest-scoring one (ties: rank
  order), whatever the sync method.
- Found but none usable (not Greek, machine-translated, rejected earlier):
  counts as nothing found, with the reasons kept for the Still searching page.
- Online candidates beyond the early downloads are downloaded when their
  turn comes. If none passed and OpenSubtitles candidates were left untried
  because its daily limit was reached, the movie waits for the next run
  (DEFERRED; Decisions log 2026-12-21).
"""
from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from subflux import candidates as C
from subflux import collection, online as online_sources, subtitles, sync, tracks
from subflux.config import Config
from subflux.fsops import FileOps
from subflux.collection import parse_sub_name
from subflux.names import Release, type_rank
from subflux.tmdb import Lookup, Movie

log = logging.getLogger("subflux.search")

# Outcome kinds
PASSED = "passed"
FAILED = "failed"
NOTHING_FOUND = "nothing_found"
DEFERRED = "deferred"               # OpenSubtitles limit reached with candidates left: next run
ERROR = "error"

# Result codes beyond sync's (stored per unit and candidate)
NOT_SYNCED = "not_synced"           # silent movie without a subtitle reference
SILENT_UNSYNCED = "silent_unsynced"
IN_SYNC = "in_sync"                 # an .el.srt already in the folder needed no change: left as is

UNREADABLE = "unreadable"
FOUND_REASONS = {                   # how the Still searching page words each reason
    C.SKIP_REJECTED: "rejected by you",
    C.SKIP_NOT_GREEK: "not Greek",
    C.SKIP_MACHINE: "machine-translated",
    UNREADABLE: "unreadable",
}


@dataclass
class Tried:
    candidate: C.Candidate
    rank: int                                   # 1 = first in the ranking
    result: Optional[sync.SyncResult] = None    # None: not synced (silent movie)

    @property
    def score(self) -> Optional[float]:
        return self.result.score if self.result else None

    @property
    def code(self) -> str:
        return self.result.reason if self.result else NOT_SYNCED


@dataclass
class Outcome:
    kind: str                                   # PASSED, FAILED, NOTHING_FOUND, ERROR
    code: str = ""                              # result code for the unit (sync reason, silent_unsynced)
    message: str = ""
    tried: list[Tried] = field(default_factory=list)
    chosen: Optional[Tried] = None              # its text becomes the .el.srt
    srt: Optional[str] = None
    skipped: list[C.Skipped] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)    # (file, why)
    reference: Optional[str] = None             # which track was the clock

    def found_note(self) -> str:
        """For the Still searching page."""
        reasons = Counter(FOUND_REASONS.get(s.reason, s.reason) for s in self.skipped)
        reasons.update(FOUND_REASONS[UNREADABLE] for _ in self.unreadable)
        total = sum(reasons.values())
        if not total:
            return "No candidate found yet"
        parts = ", ".join(f"{n} {why}" for why, n in reasons.most_common())
        return f"Found {total}, none usable: {parts}"


@dataclass
class Written:
    el_srt: Optional[str] = None                        # relative to the unit folder
    names: dict[int, str] = field(default_factory=dict)  # Tried index -> name in folder


class Search:
    def __init__(self, config: Config, conn: sqlite3.Connection, ops: FileOps,
                 online=None, runner: sync.Runner = sync._run,
                 extras: Iterable[str] = ()):
        self.config = config
        self.conn = conn
        self.ops = ops
        self.online = online if online is not None else online_sources.NoOnline()
        self.runner = runner
        self.extras = set(extras)
        self.keywords = C.load_signals(config.config_dir)
        self._reference_kind = tracks.TEXT
        self._results: dict[str, sync.SyncResult] = {}     # by text hash, for this movie
        self.progress: Callable[[str], None] = lambda text: None   # the run's live status line
        self.unit_label = ""
        # per movie, for downloads when a candidate's turn comes
        self._fps: Optional[float] = None
        self._rejected: set[str] = set()
        self._late_skips: list[C.Skipped] = []
        self._pending = 0

    # -- gathering -------------------------------------------------------------

    def local(self, unit: Path, release: Release, movies: list[Movie], own_names: Iterable[str],
              fps: Optional[float]) -> tuple[list[C.Candidate], list[tuple[str, str]]]:
        """In-folder subs (source 1) and collection matches, classified."""
        found: list[tuple[str, Path, int, int]] = [
            ("folder", p, 0, type_rank(parse_sub_name(p.name).source))
            for p in collection.folder_subs(unit, self.config.winner_prefix, own_names, self.extras)]
        if self.config.subs_dir.is_dir():
            found += [("collection", m.path, m.priority, type_rank(m.source))
                      for m in collection.find(self.conn, self.config.subs_dir, release, movies)]
        cands, unreadable = [], []
        for n, (source, path, priority, kind) in enumerate(found):
            try:
                prepared = subtitles.prepare(path, self.config.work_dir / "candidates" / str(n), fps)
            except (subtitles.NormalizeError, OSError) as exc:
                log.info("Skipping %s: %s", path.name, exc)
                unreadable.append((path.name, str(exc)))
                continue
            for p in prepared:
                cands.append(C.classify(C.Candidate(source=source, name=p.name, prepared=p,
                                                    match_priority=priority, path=path, type_rank=kind),
                                        self.keywords))
        return cands, unreadable

    # -- the loop --------------------------------------------------------------

    def run(self, unit: Path, mkv: Path, inspection: tracks.Inspection, found: Lookup,
            release: Release, movie_key: str, own_names: Iterable[str] = ()) -> Outcome:
        movies = found.search_movies
        self._fps, self._late_skips, self._pending = inspection.fps, [], 0
        local, unreadable = self.local(unit, release, movies, own_names, inspection.fps)
        rejected = self._rejected = C.rejected_hashes(self.conn, movie_key)
        cap = self.config.max_candidates_per_source

        def with_online() -> C.Ranking:
            self.progress(f"searching online for {self.unit_label}")
            found_online = self.online.search(release, movies, self.config.work_dir, inspection.fps)
            return C.rank(local + found_online, cap, rejected)

        ranking = C.rank(local, cap, rejected)
        online_searched = C.search_online_first(ranking)
        if online_searched:
            ranking = with_online()
        out = Outcome(kind=NOTHING_FOUND, skipped=ranking.skipped, unreadable=unreadable)
        if not ranking.order:
            out.message = out.found_note()
            return out

        ref = self._reference(mkv, inspection, found)
        if ref is None:
            first = next((c for cand in ranking.order for c in self._ready(cand)), None)
            if first is None:
                return self._nothing(ranking, unreadable)
            best = Tried(first, 1)
            return Outcome(FAILED, SILENT_UNSYNCED, "silent movie without a subtitle reference, not synced",
                           tried=[best], chosen=best, srt=best.candidate.prepared.srt,
                           skipped=ranking.skipped + self._late_skips, unreadable=unreadable)
        try:
            clock, described = self._clock(mkv, ref)
        except (sync.SyncError, OSError) as exc:
            return Outcome(ERROR, message=f"Could not read the reference track: {exc}",
                           skipped=ranking.skipped, unreadable=unreadable)

        if not isinstance(clock, sync.AudioReference):
            for cand in ranking.order:
                if not is_release_el(cand):
                    continue
                t = Tried(cand, 1, self._sync(clock, cand, 1))
                if sync.already_in_sync(t.result, cand.prepared.srt):
                    log.info("%s is already in sync: left as is", cand.name)
                    return Outcome(PASSED, IN_SYNC, f"{cand.name} came with the release and is already in sync",
                                   tried=[t], chosen=t, skipped=ranking.skipped, unreadable=unreadable,
                                   reference=described)

        tried: list[Tried] = []
        passed = self._try(ranking.order if online_searched else [c for c in ranking.order if c.group == 1],
                           clock, tried)
        if not passed and not online_searched:
            ranking = with_online()
            passed = self._try(ranking.order, clock, tried)
        skipped = ranking.skipped + self._late_skips
        out = Outcome(FAILED, tried=tried, skipped=skipped, unreadable=unreadable,
                      reference=described)
        if passed:
            out.kind, out.code, out.chosen = PASSED, sync.PASSED, passed
            out.message = f"passed, score {passed.score:.0%}"
        elif self._pending:
            n = self._pending
            return Outcome(DEFERRED, message=f"OpenSubtitles daily limit reached: {n} "
                                             f"{'sub' if n == 1 else 'subs'} not tried yet",
                           tried=tried, skipped=skipped, unreadable=unreadable, reference=described)
        elif not tried:
            return self._nothing(ranking, unreadable)
        else:
            synced = [t for t in tried if t.result and t.result.srt is not None]
            if not synced:
                return Outcome(ERROR, message="No candidate could be synced (both engines failed on every one)",
                               tried=tried, skipped=skipped, unreadable=unreadable)
            best = max(synced, key=lambda t: (t.result.rank_score is not None,
                                              t.result.rank_score or 0, -t.rank))
            out.chosen, out.code = best, best.result.reason
            out.message = best.result.describe().lower() if best.score is None \
                else f"{best.result.describe().lower()}, best {best.score:.0%}"
        out.srt = out.chosen.result.srt
        return out

    def _reference(self, mkv: Path, inspection: tracks.Inspection, found: Lookup):
        """The track to time against; AUDIO_KIND when only the audio is left
        (ffsubsync picks the track if the file has none we can name); None
        for a silent movie with no subtitle reference (no sync at all)."""
        inspection = tracks.with_event_counts(mkv, inspection) \
            if tracks.missing_event_counts(inspection.tracks) else inspection
        ref = inspection.reference(found.original_language)
        if ref is not None and ref.kind != tracks.AUDIO_KIND:
            return ref
        if found.is_silent or inspection.silent_audio_signal:
            return None
        return ref or tracks.AUDIO_KIND

    def _clock(self, mkv: Path, ref):
        """The reference to sync against (a timing SRT, or the audio) and its description."""
        self.config.work_dir.mkdir(parents=True, exist_ok=True)
        self._results = {}
        if ref == tracks.AUDIO_KIND or ref.kind == tracks.AUDIO_KIND:
            self._reference_kind = tracks.AUDIO_KIND
            track = None if ref == tracks.AUDIO_KIND else ref.track.id
            described = ref.describe() if track is not None else "audio: first audio track"
            return sync.AudioReference(mkv, track, self.config.work_dir / "audio"), described
        self._reference_kind = ref.kind
        path = self.config.work_dir / "reference.srt"
        extract = sync.extract_image_reference if ref.image else sync.extract_reference
        return extract(mkv, ref.track.id, path, run=self.runner), ref.describe()

    # -- moved back by hand (SPEC §5 Manual moves) ---------------------------------

    def recheck(self, mkv: Path, inspection: tracks.Inspection, found: Lookup, el: Path) -> Outcome:
        """The .el.srt of a folder moved back to /unforged: already in sync
        (left as is), else re-synced; no new candidates are searched."""
        try:
            [prepared] = subtitles.prepare(el, self.config.work_dir / "candidates" / "recheck", inspection.fps)
        except (subtitles.NormalizeError, OSError, ValueError) as exc:
            return Outcome(ERROR, message=f"Could not read {el.name}: {exc}")
        cand = C.classify(C.Candidate(source="folder", name=el.name, prepared=prepared, path=el), self.keywords)
        t = Tried(cand, 1)
        ref = self._reference(mkv, inspection, found)
        if ref is None:
            return Outcome(FAILED, SILENT_UNSYNCED, "silent movie without a subtitle reference: left as is",
                           tried=[t], chosen=t)
        try:
            clock, described = self._clock(mkv, ref)
        except (sync.SyncError, OSError) as exc:
            return Outcome(ERROR, message=f"Could not read the reference track: {exc}")
        t.result = self._sync(clock, cand, 1)
        out = Outcome(FAILED, code=t.result.reason, tried=[t], chosen=t, reference=described)
        if sync.already_in_sync(t.result, prepared.srt):
            out.kind, out.code, out.message = PASSED, IN_SYNC, f"{el.name} is already in sync: left as is"
        elif t.result.srt is None:
            out.message = f"{t.result.describe().lower()}: {el.name} left as is"
        else:
            out.kind = PASSED if t.result.passed else FAILED
            out.srt = t.result.srt
            out.message = t.result.describe().lower() + ("" if t.score is None else f", score {t.score:.0%}")
        return out

    def _sync(self, clock, cand: C.Candidate, rank: int) -> sync.SyncResult:
        if cand.text_hash in self._results:
            return self._results[cand.text_hash]
        result = self._sync_new(clock, cand, rank)
        if cand.text_hash:
            self._results[cand.text_hash] = result
        return result

    def _sync_new(self, clock, cand: C.Candidate, rank: int) -> sync.SyncResult:
        folder = self.config.work_dir / "sync" / str(rank)
        if isinstance(clock, sync.AudioReference):
            return sync.sync_audio(clock, cand.prepared.srt, folder, cand.prepared.describe_conversion(),
                                   run=self.runner)
        result = sync.sync_candidate(clock, cand.prepared.srt, folder, self.config.score_threshold,
                                     self.config.disagree_tolerance_sec, cand.prepared.describe_conversion(),
                                     run=self.runner)
        result.reference = self._reference_kind
        return result

    def _nothing(self, ranking: C.Ranking, unreadable: list[tuple[str, str]]) -> Outcome:
        """Candidates were listed but none could be used (or downloaded)."""
        if self._pending:
            n = self._pending
            return Outcome(DEFERRED, message=f"OpenSubtitles daily limit reached: {n} "
                                             f"{'sub' if n == 1 else 'subs'} not tried yet",
                           skipped=ranking.skipped + self._late_skips, unreadable=unreadable)
        out = Outcome(NOTHING_FOUND, skipped=ranking.skipped + self._late_skips, unreadable=unreadable)
        out.message = out.found_note()
        return out

    def _ready(self, cand: C.Candidate) -> list[C.Candidate]:
        """The candidate with its text: online ones are downloaded now, and
        checked like local ones were (Greek, rejected earlier). [] if it
        can't be used."""
        if cand.prepared is not None:
            return [cand]
        got = self.online.fetch(cand, self.config.work_dir, self._fps)
        if not got:
            if self.online.pending(cand):
                self._pending += 1
                log.info("Not tried: %s (OpenSubtitles daily limit reached)", cand.name)
            return []
        out = []
        for c in got:
            if not c.prepared.is_greek:
                self._late_skips.append(C.Skipped(c, C.SKIP_NOT_GREEK))
            elif c.text_hash in self._rejected:
                self._late_skips.append(C.Skipped(c, C.SKIP_REJECTED))
            else:
                out.append(c)
        return out

    def _try(self, order: list[C.Candidate], clock, tried: list[Tried]) -> Optional[Tried]:
        done = {t.candidate.text_hash for t in tried}
        total = len(tried) + sum(1 for c in order if c.prepared is None or c.text_hash not in done)
        for listed in order:
            for cand in self._ready(listed):
                if cand.text_hash in done:
                    if listed.prepared is None:     # downloaded just now: same text as one tried
                        self._late_skips.append(C.Skipped(cand, C.SKIP_DUPLICATE))
                    continue
                done.add(cand.text_hash)
                t = Tried(cand, len(tried) + 1)
                self.progress(f"syncing {self.unit_label}, candidate {t.rank} of {total}")
                t.result = self._sync(clock, cand, t.rank)
                tried.append(t)
                score = _pct(t.score) if t.result.audio_score is None else f"{t.result.audio_score:.1f} (ffsubsync)"
                log.info("Candidate %d %s (%s, %s): %s, score %s, gap %s", t.rank, cand.name,
                         C.SOURCE_NAMES[cand.source], cand.describe_class(), t.result.describe(),
                         score, "n/a" if t.result.gap is None else f"{t.result.gap:.2f} s")
                if t.result.passed:
                    return t
        return None


def is_release_el(cand: C.Candidate) -> bool:
    """An .el.srt that sits in the folder and SubFlux did not write."""
    return (cand.source == "folder" and cand.prepared is not None and not cand.prepared.archive_member
            and cand.name.casefold().endswith(".el.srt"))


# -- files (SPEC §6) ------------------------------------------------------------------

def write_recheck(ops: FileOps, unit: Path, mkv: Path, el: Path, srt: str) -> Written:
    """Moved back and re-synced: the author's file becomes `<mkv>.el.edited.srt`
    and the re-synced one takes its place (Decisions log 2026-12-18)."""
    edited = free_name(el.parent, f"{mkv.stem}.el.edited.srt", set())
    ops.move(el, edited)
    ops.write_text(el, srt)     # in dry run neither change is made
    return Written(el_srt=el.relative_to(unit).as_posix(), names={0: edited.relative_to(unit).as_posix()})


def write_files(ops: FileOps, config: Config, unit: Path, mkv: Path, out: Outcome) -> Written:
    """Write the .el.srt, the WINNER_ original and the other candidates tried,
    next to the MKV. Never overwrites: a taken name gets a number. In dry run
    nothing is written, but the names are worked out the same way."""
    assert out.chosen is not None and out.srt is not None
    folder = mkv.parent
    taken: set[str] = set()
    written = Written()
    moved: dict[Path, Path] = {}    # folder subs renamed before the .el.srt is written

    # A release .el.srt with the MKV's name makes way (Decisions log 2026-12-18):
    # WINNER_ if it won, otherwise <mkv>.release.srt.
    release_el = next((p for p in folder.iterdir() if p.name.casefold() == f"{mkv.stem}.el.srt".casefold()
                       and p.is_file()), None) if folder.is_dir() else None
    if release_el is not None:
        chosen = out.chosen.candidate
        if chosen.source == "folder" and chosen.path == release_el:
            target = free_name(folder, config.winner_prefix + release_el.name, taken)
        else:
            target = free_name(folder, f"{mkv.stem}.release.srt", taken)
        ops.move(release_el, target)
        moved[release_el] = target

    el = free_name(folder, f"{mkv.stem}.el.srt", taken) if release_el is None or not config.dry_run \
        else folder / f"{mkv.stem}.el.srt"
    ops.write_text(el, out.srt)
    written.el_srt = el.relative_to(unit).as_posix()

    for i, t in enumerate(out.tried):
        c = t.candidate
        winner = t is out.chosen
        original = c.prepared.file if c.prepared and c.prepared.archive_member else c.path
        if c.source == "folder" and not (c.prepared and c.prepared.archive_member):
            if c.path in moved:
                written.names[i] = moved[c.path].relative_to(unit).as_posix()
                continue
            if not winner:
                written.names[i] = c.path.relative_to(unit).as_posix()     # left where it is
                continue
            target = free_name(c.path.parent, config.winner_prefix + c.name, taken)
            ops.move(c.path, target)
        else:
            name = (config.winner_prefix if winner else "") + c.name
            target = free_name(folder, name, taken)
            ops.copy_file(original, target)
        written.names[i] = target.relative_to(unit).as_posix()
    return written


def free_name(folder: Path, name: str, taken: set[str]) -> Path:
    """`name` in `folder`, or with a number added if that is taken
    (`Movie.1.el.srt`, `Other (1).srt`). Remembers what it handed out."""
    def free(n: str) -> bool:
        return not (folder / n).exists() and n.casefold() not in taken

    candidate, i = name, 0
    while not free(candidate):
        i += 1
        if name.casefold().endswith(".el.srt"):
            candidate = f"{name[:-len('.el.srt')]}.{i}.el.srt"
        else:
            stem, suffix = Path(name).stem, Path(name).suffix
            candidate = f"{stem} ({i}){suffix}"
    taken.add(candidate.casefold())
    return folder / candidate


def _pct(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value:.0%}"
