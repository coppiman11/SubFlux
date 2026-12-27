"""Sync and score (SPEC §5 Steps 4 to 6, §10 "What SubFlux changed").

A candidate is synced against a reference subtitle track taken from the MKV
(used only as a clock), simplest first:

1. Simple sync: one constant delay plus, when needed, a framerate stretch.
   alass (splitting off) and ffsubsync both do this; the better-scoring
   output is kept. The two must agree (median gap between their line start
   times within DISAGREE_TOLERANCE_SEC), or the result cannot pass.
2. Split sync, only if the simple sync did not pass: alass with splitting
   on. Its result never passes, whatever the score.

Score = share of Greek lines whose time overlaps at least one reference line.

The reference is a text track, or the on-screen times of an image track
(PGS, VobSub) written as a timing-only SRT; both are synced and scored the
same way. With only audio, ffsubsync syncs against the speech, and the
result can never pass (SPEC §5 Step 5).

Everything is written in the work folder; the MKV is only read.
"""
from __future__ import annotations

import bisect
import os
import re
import difflib
import logging
import math
import statistics
import subprocess
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

import pysubs2

from .subtitles import dialogue_lines

log = logging.getLogger("subflux.sync")

SCORE_TOLERANCE_SEC = 0.1       # "small tolerance" when checking overlap (Step 6)
LARGE_SHIFT_SEC = 30.0          # shifts this big often mean the wrong release (§10)
NO_CHANGE_SEC = 0.05            # below this, a line did not move
STRETCH_MIN = 0.0005            # 0.05%: about 3.6 s over two hours
SEGMENT_JUMP_SEC = 0.1          # offset change that starts a new segment
FIT_STRETCH_SEC = 300.0         # "where it fits" bar: one score per 5 minutes
ENGINE_TIMEOUT = 600

# Reasons a result cannot pass (SPEC §5 Step 7, shown on the dashboard)
PASSED = "passed"
LOW_SCORE = "low_score"
DISAGREED = "engines_disagreed"
SPLIT = "split_sync"
NO_RESULT = "sync_failed"
AUDIO_ONLY = "audio_sync"
REASON_TEXT = {
    PASSED: "Passed",
    LOW_SCORE: "Low score",
    DISAGREED: "Engines disagreed",
    SPLIT: "Only a split sync fitted",
    NO_RESULT: "Neither sync engine produced a result",
    AUDIO_ONLY: "Audio-only sync (cannot be verified)",
}

ALASS = "alass"
FFSUBSYNC = "ffsubsync"
ALASS_SPLIT = "alass split"
FFSUBSYNC_AUDIO = "ffsubsync audio"

IMAGE_CLEAR_BYTES = 50          # PGS "clear" packets (end of a subtitle) are about 30 bytes
IMAGE_MAX_SEC = 10.0            # an image line with no clear packet after it ends here
_FFS_SCORE = re.compile(r"score: (-?\d+(?:\.\d+)?)")

COMMON_FPS = (23.976, 24.0, 25.0, 29.97, 30.0)


class SyncError(RuntimeError):
    """An engine or ffmpeg failed."""


# -- events ---------------------------------------------------------------------

@dataclass(frozen=True)
class Event:
    start: float        # seconds
    end: float
    text: str


def parse_events(srt: str) -> list[Event]:
    """Timed text lines of an SRT, in time order, empty lines dropped."""
    subs = pysubs2.SSAFile.from_string(srt, format_="srt")
    out = []
    for e in subs.events:
        text = " ".join(dialogue_lines(e.text.replace("\\N", "\n")))
        if text:
            out.append(Event(e.start / 1000, e.end / 1000, text))
    out.sort(key=lambda e: (e.start, e.end))
    return out


# -- score (Step 6) ------------------------------------------------------------------

def overlap_score(greek: list[Event], reference: list[Event],
                  tolerance: float = SCORE_TOLERANCE_SEC) -> float:
    """Share of Greek lines whose time overlaps at least one reference line,
    each Greek line widened by `tolerance` on both sides. 0 when either is empty."""
    if not greek or not reference:
        return 0.0
    return sum(line_hits(greek, reference, tolerance)) / len(greek)


def line_hits(greek: list[Event], reference: list[Event],
              tolerance: float = SCORE_TOLERANCE_SEC) -> list[bool]:
    """For each Greek line: does it overlap a reference line?"""
    # Merge the reference into non-overlapping spans, then look each line up.
    spans: list[list[float]] = []
    for e in sorted(reference, key=lambda e: e.start):
        if spans and e.start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], e.end)
        else:
            spans.append([e.start, e.end])
    starts = [s[0] for s in spans]
    hits = []
    for e in greek:
        lo, hi = e.start - tolerance, e.end + tolerance
        i = bisect.bisect_right(starts, hi) - 1     # last span starting before the line ends
        hits.append(i >= 0 and spans[i][1] >= lo)
    return hits


# -- where it fits (§10) -------------------------------------------------------------

def fit_map(srt: str, reference: list[Event], threshold: float,
            stretch: float = FIT_STRETCH_SEC, tolerance: float = SCORE_TOLERANCE_SEC) -> dict:
    """The score per stretch of the movie, and the poor parts with their lines.

    Line numbers are positions in `srt` (the file written as the .el.srt), so
    they match the row numbers Subtitle Edit shows. Each poor part also keeps
    its first and last line's text, to find it after edits that renumber.
    A stretch with no Greek lines has score None.
    """
    subs = pysubs2.SSAFile.from_string(srt, format_="srt")
    numbered = []
    for n, e in enumerate(subs.events, 1):
        text = " ".join(dialogue_lines(e.text.replace("\\N", "\n")))
        if text:
            numbered.append((n, Event(e.start / 1000, e.end / 1000, text)))
    hits = line_hits([e for _, e in numbered], reference, tolerance) if reference else [False] * len(numbered)
    end = max([e.end for _, e in numbered] + [e.end for e in reference] + [0.0])
    count = max(1, math.ceil(end / stretch))
    buckets: list[list[int]] = [[] for _ in range(count)]
    for i, (_, e) in enumerate(numbered):
        buckets[min(count - 1, int(e.start // stretch))].append(i)

    stretches, problems, current = [], [], []
    for k, idx in enumerate(buckets):
        score = sum(hits[i] for i in idx) / len(idx) if idx else None
        stretches.append({"start": k * stretch, "end": min((k + 1) * stretch, end), "lines": len(idx),
                          "score": score})
        if score is not None and score < threshold:
            current += idx
        else:
            if current:
                problems.append(_problem(current, numbered, hits))
            current = []
    if current:
        problems.append(_problem(current, numbered, hits))
    return {"stretch": stretch, "threshold": threshold, "length": end,
            "stretches": stretches, "problems": problems}


def _problem(idx: list[int], numbered: list[tuple[int, Event]], hits: list[bool]) -> dict:
    """A run of poor stretches, trimmed to its first and last line that does not fit."""
    missed = [i for i in idx if not hits[i]] or idx
    (first_n, first), (last_n, last) = numbered[missed[0]], numbered[missed[-1]]
    return {"start": first.start, "end": last.end, "score": sum(hits[i] for i in idx) / len(idx),
            "first_line": first_n, "last_line": last_n,
            "first_text": _clip(first.text), "last_text": _clip(last.text)}


def _clip(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# -- engine cross-check -------------------------------------------------------------

def pair_events(a: list[Event], b: list[Event]) -> list[tuple[Event, Event]]:
    """The same lines in two versions of a sub. By position when the text
    matches line for line, otherwise by aligning the text."""
    if len(a) == len(b) and all(x.text == y.text for x, y in zip(a, b)):
        return list(zip(a, b))
    matcher = difflib.SequenceMatcher(None, [e.text for e in a], [e.text for e in b], autojunk=False)
    pairs = []
    for block in matcher.get_matching_blocks():
        pairs.extend(zip(a[block.a:block.a + block.size], b[block.b:block.b + block.size]))
    return pairs


def engine_gap(a: list[Event], b: list[Event]) -> Optional[float]:
    """Median absolute difference of line start times between two engines'
    outputs, in seconds. None when they share no lines."""
    pairs = pair_events(a, b)
    if not pairs:
        return None
    return statistics.median(abs(x.start - y.start) for x, y in pairs)


# -- what changed (§10) ------------------------------------------------------------

@dataclass(frozen=True)
class Segment:
    start: float        # movie time of the segment's first line (after sync)
    end: float          # movie time of its last line's end
    shift: float        # seconds added to the original times
    lines: int


@dataclass(frozen=True)
class Changes:
    kind: str                               # none, shift, stretch, segments
    shift: float = 0.0                      # at time 0 (shift, stretch)
    stretch: float = 1.0                    # factor applied to times
    fps_from: Optional[float] = None
    fps_to: Optional[float] = None
    segments: tuple[Segment, ...] = ()
    largest_shift: float = 0.0
    lines_before: int = 0
    lines_after: int = 0
    text_unchanged: bool = True
    conversion: Optional[str] = None        # from subtitles.Prepared.describe_conversion

    @property
    def large_shift(self) -> bool:
        return abs(self.largest_shift) > LARGE_SHIFT_SEC

    def headline(self) -> str:
        """One line for the movie entry."""
        if self.kind == "none":
            return "No timing change needed"
        if self.kind == "shift":
            return f"Shifted {_secs(self.shift)}"
        if self.kind == "stretch":
            verb = "stretched" if self.stretch > 1 else "compressed"
            text = f"{verb} {_percent(self.stretch)}"
            text = f"Shifted {_secs(self.shift)}, {text}" if abs(self.shift) >= NO_CHANGE_SEC else text.capitalize()
            if self.fps_from and self.fps_to:
                text += f" ({_fps(self.fps_from)} → {_fps(self.fps_to)} fps)"
            return text
        segs = self.segments
        parts = [f"{_secs(segs[0].shift)} until {_clock(segs[0].end)}"]
        parts += [f"then {_secs(s.shift)}" for s in segs[1:-1]]
        parts.append(f"then {_secs(segs[-1].shift)} from {_clock(segs[-1].start)}")
        return f"{len(segs)} segments: " + ", ".join(parts)

    def details(self) -> list[str]:
        """Lines shown on click."""
        out = [self.headline()]
        if self.kind == "segments":
            for s in self.segments:
                out.append(f"{_clock(s.start)} to {_clock(s.end)}: {_secs(s.shift)} ({s.lines} lines)")
        if self.large_shift:
            out.append(f"Large shift ({_secs(self.largest_shift)}): this often means a different release")
        if self.conversion:
            out.append(self.conversion)
        if self.text_unchanged:
            out.append(f"Text not changed ({self.lines_after} lines, same text)")
        else:
            out.append(f"Text changed: {self.lines_before} lines before, {self.lines_after} after")
        return out

    def to_dict(self) -> dict:
        d = asdict(self)
        d["segments"] = [asdict(s) for s in self.segments]
        d["headline"] = self.headline()
        d["large_shift"] = self.large_shift
        return d


def describe_changes(original: list[Event], synced: list[Event], split: bool = False,
                     conversion: Optional[str] = None) -> Changes:
    """Compare original and synced line times (works for any engine)."""
    pairs = pair_events(original, synced)
    # Same lines, in any order: lines pushed before 00:00:00 are clipped there and re-sorted
    text_same = Counter(e.text for e in original) == Counter(e.text for e in synced)
    common = dict(lines_before=len(original), lines_after=len(synced),
                  text_unchanged=text_same, conversion=conversion)
    if not pairs:
        return Changes(kind="none", **common)
    offsets = [b.start - a.start for a, b in pairs]

    # The large-shift warning looks at the delay, not at the drift a
    # framerate stretch causes towards the end of the movie.
    if split:
        stretch, segments = _segments(pairs)
        if len(segments) > 1:
            largest = max((s.shift for s in segments), key=abs)
            return Changes(kind="segments", segments=tuple(segments), stretch=stretch,
                           largest_shift=largest, **common)
        shift = segments[0].shift
        if abs(stretch - 1) >= STRETCH_MIN:
            return _stretched(stretch, shift, common)
        if abs(shift) < NO_CHANGE_SEC:
            return Changes(kind="none", **common)
        return Changes(kind="shift", shift=shift, largest_shift=shift, **common)

    stretch, shift = _fit(pairs)
    if abs(stretch - 1) >= STRETCH_MIN:
        return _stretched(stretch, shift, common)
    if all(abs(o) < NO_CHANGE_SEC for o in offsets):
        return Changes(kind="none", **common)
    shift = statistics.median(offsets)
    return Changes(kind="shift", shift=shift, largest_shift=shift, **common)


def _stretched(stretch: float, shift: float, common: dict) -> Changes:
    fps_from, fps_to = _fps_pair(stretch)
    return Changes(kind="stretch", shift=shift, stretch=stretch, fps_from=fps_from, fps_to=fps_to,
                   largest_shift=shift, **common)


def _fit(pairs: list[tuple[Event, Event]]) -> tuple[float, float]:
    """Least-squares synced = stretch * original + shift."""
    xs = [a.start for a, _ in pairs]
    ys = [b.start for _, b in pairs]
    if len(pairs) < 2 or max(xs) - min(xs) < 1:
        return 1.0, statistics.median(y - x for x, y in zip(xs, ys))
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    stretch = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return stretch, my - stretch * mx


def _segments(pairs: list[tuple[Event, Event]]) -> tuple[float, list[Segment]]:
    """Split into runs of lines that share one shift. Tries no stretch, the
    common framerate ratios and the fitted one, and keeps whichever gives
    the fewest segments (alass applies one framerate to the whole file)."""
    fitted, _ = _fit(pairs)
    options = [1.0, fitted] + [a / b for a in COMMON_FPS for b in COMMON_FPS if a != b]
    best: Optional[tuple[float, list[Segment]]] = None
    for stretch in options:
        segs = _runs(pairs, stretch)
        if best is None or len(segs) < len(best[1]):
            best = (stretch, segs)
    return best


def _runs(pairs: list[tuple[Event, Event]], stretch: float) -> list[Segment]:
    segs: list[list[tuple[Event, Event, float]]] = []
    for a, b in pairs:
        shift = b.start - a.start * stretch
        if segs and abs(shift - segs[-1][-1][2]) <= SEGMENT_JUMP_SEC:
            segs[-1].append((a, b, shift))
        else:
            segs.append([(a, b, shift)])
    return [Segment(start=run[0][1].start, end=run[-1][1].end,
                    shift=statistics.median(s for _, _, s in run), lines=len(run)) for run in segs]


def _fps_pair(stretch: float) -> tuple[Optional[float], Optional[float]]:
    """The common framerates the stretch converts between, if any.
    Times stretched by 25/23.976 mean the sub was made for 25 fps."""
    for a in COMMON_FPS:
        for b in COMMON_FPS:
            if a != b and abs(stretch - a / b) < 0.0005:
                return a, b
    return None, None


def _secs(value: float) -> str:
    sign = "+" if value >= 0 else "-"
    v = abs(value)
    return f"{sign}{v:.1f} s" if v >= 10 else f"{sign}{v:.2f} s"


def _percent(stretch: float) -> str:
    p = abs(stretch - 1) * 100
    return f"{p:.1f}%" if p >= 1 else f"{p:.2f}%"


def _fps(value: float) -> str:
    return f"{value:g}"


def _clock(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


# -- engines ---------------------------------------------------------------------

Runner = Callable[[list[str]], Optional[str]]   # runs a command, returns its output


def _run(cmd: list[str]) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=ENGINE_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError(f"{cmd[0]}: {exc.__class__.__name__}") from None
    if out.returncode != 0:
        tail = (out.stderr or out.stdout).strip().splitlines()[-1:] or ["no output"]
        raise SyncError(f"{cmd[0]} failed: {tail[0][:200]}")
    return f"{out.stdout}\n{out.stderr}"


def extract_reference(mkv: Path, track_id: int, out: Path, run: Runner = _run) -> Path:
    """Write the MKV's subtitle track as SRT (the MKV is only read)."""
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(mkv),
         "-map", f"0:{track_id}", "-c:s", "srt", str(out)])
    return out


def extract_image_reference(mkv: Path, track_id: int, out: Path, run: Runner = _run) -> Path:
    """Write the on-screen times of an image subtitle track as a timing-only
    SRT. The images are not read (Decisions log 2026-12-18)."""
    csv = run(["ffprobe", "-v", "error", "-select_streams", str(track_id), "-show_entries",
               "packet=pts_time,duration_time,size", "-of", "csv=p=0", str(mkv)]) or ""
    events = image_timings(csv)
    if not events:
        raise SyncError("the image subtitle track has no timings")
    out.write_text(_srt(events), encoding="utf-8")
    return out


def image_timings(csv: str) -> list[tuple[float, float]]:
    """(start, end) of each subtitle image, from ffprobe packet rows
    `pts_time,duration_time,size`. A packet with an image starts a line; it
    ends after its duration when the file stores one, otherwise at the next
    packet (PGS follows each image with a small "clear" packet), at most
    IMAGE_MAX_SEC later."""
    packets = []
    for row in csv.splitlines():
        parts = row.strip().split(",")
        if len(parts) < 3:
            continue
        try:
            pts, size = float(parts[0]), int(parts[2])
        except ValueError:
            continue
        try:
            duration = float(parts[1])
        except ValueError:
            duration = None
        packets.append((pts, duration, size))
    packets.sort(key=lambda p: p[0])
    out = []
    for i, (pts, duration, size) in enumerate(packets):
        if size <= IMAGE_CLEAR_BYTES:
            continue
        if duration and duration > 0:
            end = pts + duration
        elif i + 1 < len(packets):
            end = packets[i + 1][0]
        else:
            end = pts + IMAGE_MAX_SEC
        end = min(end, pts + IMAGE_MAX_SEC)
        if end > pts:
            out.append((pts, end))
    return out


def _srt(events: list[tuple[float, float]]) -> str:
    def ts(sec: float) -> str:
        ms = round(sec * 1000)
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    return "".join(f"{n}\n{ts(a)} --> {ts(b)}\nimage {n}\n\n" for n, (a, b) in enumerate(events, 1))


def alass_command(ref: Path, sub: Path, out: Path, split: bool) -> list[str]:
    cmd = ["alass", str(ref), str(sub), str(out)]
    if not split:
        cmd.insert(1, "--no-split")
    return cmd


def ffsubsync_command(ref: Path, sub: Path, out: Path) -> list[str]:
    return ["ffs", str(ref), "-i", str(sub), "-o", str(out)]


def ffsubsync_audio_command(ref: Path, sub: Path, out: Path, track_id: Optional[int]) -> list[str]:
    """Against the movie's audio (`ref` is the MKV) or, after the first
    candidate, the speech saved from it (`ref` is the .npz)."""
    cmd = ffsubsync_command(ref, sub, out)
    if ref.suffix != ".npz":
        cmd += ["--serialize-speech"]
        if track_id is not None:
            cmd += ["--reference-stream", f"0:{track_id}"]
    return cmd


# -- the sync of one candidate (Step 5) -------------------------------------------

@dataclass
class Attempt:
    engine: str
    score: Optional[float] = None
    error: Optional[str] = None
    srt: Optional[str] = field(default=None, repr=False)


@dataclass
class SyncResult:
    passed: bool
    reason: str                     # PASSED or why not
    method: Optional[str]           # engine of the kept output
    score: Optional[float]
    srt: Optional[str] = field(default=None, repr=False)   # the kept output
    gap: Optional[float] = None     # engines' median start-time gap (simple sync)
    attempts: list[Attempt] = field(default_factory=list)
    changes: Optional[Changes] = None
    fit: Optional[dict] = None      # fit_map of the kept output
    reference: str = "text"         # text, image or audio (tracks.Reference.kind)
    audio_score: Optional[float] = None    # ffsubsync's own score, audio only (not a percentage)

    @property
    def rank_score(self) -> Optional[float]:
        """For choosing the best of several failed candidates."""
        return self.score if self.score is not None else self.audio_score

    def describe(self) -> str:
        return REASON_TEXT[self.reason]

    def to_dict(self) -> dict:
        """For the database and dashboard (sub text left out)."""
        return {
            "passed": self.passed, "reason": self.reason, "method": self.method,
            "score": self.score, "gap": self.gap,
            "attempts": [{"engine": a.engine, "score": a.score, "error": a.error} for a in self.attempts],
            "changes": self.changes.to_dict() if self.changes else None,
            "fit": self.fit, "reference": self.reference, "audio_score": self.audio_score,
        }


def sync_candidate(reference_srt: Path, candidate_srt: str, folder: Path, threshold: float,
                   tolerance: float, conversion: Optional[str] = None, run: Runner = _run) -> SyncResult:
    """Sync one candidate against the reference and decide if it passes.

    folder: an empty work folder for this candidate. run: runs one command
    (replaced in tests).
    """
    folder.mkdir(parents=True, exist_ok=True)
    reference = parse_events(reference_srt.read_text(encoding="utf-8", errors="replace"))
    original_path = folder / "original.srt"
    original_path.write_text(candidate_srt, encoding="utf-8")
    original = parse_events(candidate_srt)

    def attempt(engine: str, cmd: list[str], out: Path) -> Attempt:
        try:
            run(cmd)
            text = out.read_text(encoding="utf-8", errors="replace")
            return Attempt(engine, overlap_score(parse_events(text), reference), srt=text)
        except (SyncError, OSError, ValueError, pysubs2.exceptions.Pysubs2Error) as exc:
            log.info("%s could not sync %s: %s", engine, folder.name, exc)
            return Attempt(engine, error=str(exc))

    alass = attempt(ALASS, alass_command(reference_srt, original_path, folder / "alass.srt", False),
                    folder / "alass.srt")
    ffs = attempt(FFSUBSYNC, ffsubsync_command(reference_srt, original_path, folder / "ffsubsync.srt"),
                  folder / "ffsubsync.srt")
    attempts = [alass, ffs]
    simple = [a for a in attempts if a.srt is not None]
    gap = engine_gap(parse_events(alass.srt), parse_events(ffs.srt)) if len(simple) == 2 else None
    best_simple = max(simple, key=lambda a: a.score, default=None)

    if best_simple and best_simple.score >= threshold and gap is not None and gap <= tolerance:
        return _result(True, PASSED, best_simple, gap, attempts, original, conversion, reference, threshold)

    split = attempt(ALASS_SPLIT, alass_command(reference_srt, original_path, folder / "alass-split.srt", True),
                    folder / "alass-split.srt")
    attempts.append(split)
    if split.srt is not None and split.score >= threshold:
        return _result(False, SPLIT, split, gap, attempts, original, conversion, reference, threshold)
    if best_simple and best_simple.score >= threshold:
        # Good fit, but the engines disagree on where (or one engine failed).
        return _result(False, DISAGREED, best_simple, gap, attempts, original, conversion, reference, threshold)
    done = [a for a in attempts if a.srt is not None]
    if not done:
        return SyncResult(False, NO_RESULT, None, None, gap=gap, attempts=attempts)
    best = max(done, key=lambda a: a.score)
    return _result(False, LOW_SCORE, best, gap, attempts, original, conversion, reference, threshold)


def already_in_sync(result: SyncResult, original_srt: str) -> bool:
    """Passed, and neither simple-sync engine changed anything (Decisions log
    2026-12-18): a plain score would miss a small constant offset."""
    if not result.passed:
        return False
    original = parse_events(original_srt)
    simple = [a for a in result.attempts if a.engine in (ALASS, FFSUBSYNC)]
    return len(simple) == 2 and all(
        a.srt is not None and describe_changes(original, parse_events(a.srt)).kind == "none" for a in simple)


def _result(passed: bool, reason: str, kept: Attempt, gap: Optional[float], attempts: list[Attempt],
            original: list[Event], conversion: Optional[str], reference: list[Event],
            threshold: float) -> SyncResult:
    changes = describe_changes(original, parse_events(kept.srt), split=kept.engine == ALASS_SPLIT,
                               conversion=conversion)
    return SyncResult(passed, reason, kept.engine, kept.score, srt=kept.srt, gap=gap,
                      attempts=attempts, changes=changes, fit=fit_map(kept.srt, reference, threshold))


class AudioReference:
    """The movie's audio as ffsubsync's reference. The first sync reads the
    audio and saves the detected speech; later candidates reuse it. The MKV
    is reached through a link in the work folder, so the saved speech lands
    there and nothing is written next to the movie."""

    def __init__(self, mkv: Path, track_id: Optional[int], work: Path):
        work.mkdir(parents=True, exist_ok=True)
        self.link = work / "audio-reference.mkv"
        if self.link.is_symlink() or self.link.exists():
            self.link.unlink()
        os.symlink(mkv.resolve(), self.link)
        self.speech = self.link.with_suffix(".npz")
        if self.speech.exists():
            self.speech.unlink()
        self.track_id = track_id

    def path(self) -> Path:
        return self.speech if self.speech.exists() else self.link


def sync_audio(speech: AudioReference, candidate_srt: str, folder: Path,
               conversion: Optional[str] = None, run: Runner = _run) -> SyncResult:
    """Sync one candidate against the movie's audio with ffsubsync. It never
    passes; ffsubsync's score only ranks candidates (SPEC §5 Step 5)."""
    folder.mkdir(parents=True, exist_ok=True)
    original_path = folder / "original.srt"
    original_path.write_text(candidate_srt, encoding="utf-8")
    out_path = folder / "ffsubsync-audio.srt"
    try:
        output = run(ffsubsync_audio_command(speech.path(), original_path, out_path, speech.track_id)) or ""
        text = out_path.read_text(encoding="utf-8", errors="replace")
        synced = parse_events(text)
    except (SyncError, OSError, ValueError, pysubs2.exceptions.Pysubs2Error) as exc:
        log.info("ffsubsync could not sync %s against the audio: %s", folder.name, exc)
        return SyncResult(False, NO_RESULT, None, None, attempts=[Attempt(FFSUBSYNC_AUDIO, error=str(exc))],
                          reference="audio")
    scores = _FFS_SCORE.findall(output)
    attempt = Attempt(FFSUBSYNC_AUDIO, float(scores[-1]) if scores else None, srt=text)
    changes = describe_changes(parse_events(candidate_srt), synced, split=False, conversion=conversion)
    return SyncResult(False, AUDIO_ONLY, FFSUBSYNC_AUDIO, None, srt=text, attempts=[attempt],
                      changes=changes, reference="audio", audio_score=attempt.score)
