"""Sync and score: overlap score, engine cross-check, what changed, the
simple-then-split decision (SPEC §5 Steps 5-6, §10, §17). Most tests fake the
engines (they write a re-timed copy); the last ones run the real alass and
ffsubsync installed in the image."""
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from subflux import sync as S
from subflux import sync


def make_srt(events):
    """events: (start, end, text) in seconds."""
    out = []
    for i, (start, end, text) in enumerate(events, 1):
        out.append(f"{i}\n{_ts(start)} --> {_ts(end)}\n{text}\n")
    return "\n".join(out)


def _ts(t):
    ms = round(t * 1000)
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


# A 40-line "movie": a line every 30 s, 2.5 s long, over about 20 minutes.
TIMES = [(10 + i * 30, 12.5 + i * 30) for i in range(40)]
ENGLISH = make_srt([(s, e, f"English line {i}") for i, (s, e) in enumerate(TIMES)])
GREEK_TEXT = [f"Ελληνική γραμμή {i}" for i in range(40)]


def greek(shift=0.0, stretch=1.0, times=TIMES):
    return make_srt([((s - shift) / stretch, (e - shift) / stretch, t)
                     for (s, e), t in zip(times, GREEK_TEXT)])


def ev(srt):
    return S.parse_events(srt)


# -- score --------------------------------------------------------------------------

def test_score_full_overlap():
    assert S.overlap_score(ev(greek()), ev(ENGLISH)) == 1.0


def test_score_shifted_sub_fails():
    assert S.overlap_score(ev(greek(shift=7)), ev(ENGLISH)) == 0.0


def test_score_partial():
    # Half the Greek lines sit in the silence between English lines.
    mixed = make_srt([(s + (15 if i % 2 else 0), e + (15 if i % 2 else 0), "γ")
                      for i, (s, e) in enumerate(TIMES)])
    assert S.overlap_score(ev(mixed), ev(ENGLISH)) == 0.5


def test_score_tolerance():
    # Greek line ends 0.05 s before the English line starts: counts with tolerance.
    g = [S.Event(0.0, 9.95, "γ")]
    r = [S.Event(10.0, 12.0, "e")]
    assert S.overlap_score(g, r) == 1.0
    assert S.overlap_score(g, r, tolerance=0) == 0.0


def test_score_long_reference_line_covers_later_greek():
    # One long English line spans two short Greek lines.
    r = [S.Event(0, 10, "e"), S.Event(3, 4, "e2")]
    g = [S.Event(6, 7, "γ"), S.Event(8, 9, "γ")]
    assert S.overlap_score(g, r) == 1.0


def test_score_empty():
    assert S.overlap_score([], ev(ENGLISH)) == 0.0
    assert S.overlap_score(ev(greek()), []) == 0.0


def test_parse_strips_formatting_and_empty_lines():
    srt = make_srt([(1, 2, "<i>Γεια</i>"), (3, 4, "{\\an8}"), (5, 6, "Τέλος")])
    assert [e.text for e in ev(srt)] == ["Γεια", "Τέλος"]


# -- engine cross-check ------------------------------------------------------------

def test_gap_same_output_is_zero():
    assert S.engine_gap(ev(greek()), ev(greek())) == 0.0


def test_gap_one_line_off():
    a = ev(greek())
    b = ev(greek(shift=-0.5))
    assert S.engine_gap(a, b) == pytest.approx(0.5)


def test_gap_pairs_by_text_when_a_line_is_missing():
    a = ev(greek())
    b = [e for e in ev(greek()) if e.text != GREEK_TEXT[5]]
    assert S.engine_gap(a, b) == 0.0


def test_gap_nothing_in_common():
    assert S.engine_gap([S.Event(0, 1, "a")], [S.Event(0, 1, "b")]) is None


# -- what changed ------------------------------------------------------------------

def test_changes_none():
    c = S.describe_changes(ev(greek()), ev(greek()))
    assert c.kind == "none"
    assert c.headline() == "No timing change needed"
    assert "Text not changed (40 lines, same text)" in c.details()


def test_changes_constant_shift():
    c = S.describe_changes(ev(greek(shift=2.35)), ev(greek()))
    assert c.kind == "shift"
    assert c.headline() == "Shifted +2.35 s"
    assert not c.large_shift


def test_changes_negative_shift():
    assert S.describe_changes(ev(greek(shift=-1.2)), ev(greek())).headline() == "Shifted -1.20 s"


def test_changes_framerate_stretch():
    # Sub made for 25 fps, movie is 23.976: times grow by 25/23.976.
    ratio = 25 / 23.976
    c = S.describe_changes(ev(greek(shift=0.8, stretch=ratio)), ev(greek()))
    assert c.kind == "stretch"
    assert (c.fps_from, c.fps_to) == (25.0, 23.976)
    assert c.headline() == "Shifted +0.80 s, stretched 4.3% (25 → 23.976 fps)"
    assert not c.large_shift        # late lines move far, but only because of the stretch


def test_changes_compressed():
    ratio = 23.976 / 25
    c = S.describe_changes(ev(greek(stretch=ratio)), ev(greek()))
    assert c.headline() == "Compressed 4.1% (23.976 → 25 fps)"


def test_changes_segments():
    # Lines 0-14 shifted +1.2 s, 15-29 +21.6 s (an extra scene), 30-39 +20.9 s.
    shifts = [1.2] * 15 + [21.6] * 15 + [20.9] * 10
    original = make_srt([(s - d, e - d, t) for (s, e), d, t in zip(TIMES, shifts, GREEK_TEXT)])
    c = S.describe_changes(ev(original), ev(greek()), split=True)
    assert c.kind == "segments"
    assert [round(s.shift, 1) for s in c.segments] == [1.2, 21.6, 20.9]
    assert c.headline() == "3 segments: +1.20 s until 00:07:12, then +21.6 s, then +20.9 s from 00:15:10"
    assert "00:15:10 to 00:19:42: +20.9 s (10 lines)" in c.details()
    assert not c.large_shift


def test_changes_split_with_one_segment_reads_as_shift():
    c = S.describe_changes(ev(greek(shift=3)), ev(greek()), split=True)
    assert c.headline() == "Shifted +3.00 s"


def test_changes_large_shift_flag():
    c = S.describe_changes(ev(greek(shift=45)), ev(greek()))
    assert c.large_shift
    assert "Large shift (+45.0 s): this often means a different release" in c.details()


def test_changes_text_changed_and_conversion():
    synced = [e for e in ev(greek()) if e.text != GREEK_TEXT[3]]
    c = S.describe_changes(ev(greek()), synced, conversion="Converted from Windows-1253 to UTF-8")
    assert not c.text_unchanged
    assert "Converted from Windows-1253 to UTF-8" in c.details()
    assert "Text changed: 40 lines before, 39 after" in c.details()


def test_changes_to_dict():
    d = S.describe_changes(ev(greek(shift=2)), ev(greek())).to_dict()
    assert d["headline"] == "Shifted +2.00 s" and d["large_shift"] is False


# -- the decision (Step 5) --------------------------------------------------------

class FakeEngines:
    """Writes a candidate re-timed as each engine would, or fails."""

    def __init__(self, alass=None, ffsubsync=None, split=None):
        self.outputs = {S.ALASS: alass, S.FFSUBSYNC: ffsubsync, S.ALASS_SPLIT: split}
        self.calls = []

    def __call__(self, cmd):
        if cmd[0] == "alass":
            engine = S.ALASS if "--no-split" in cmd else S.ALASS_SPLIT
        else:
            engine = S.FFSUBSYNC
        self.calls.append(engine)
        out = self.outputs[engine]
        if out is None:
            raise S.SyncError(f"{engine} failed")
        Path(cmd[-1]).write_text(out, encoding="utf-8")


@pytest.fixture
def ref(tmp_path):
    p = tmp_path / "ref.srt"
    p.write_text(ENGLISH, encoding="utf-8")
    return p


def run_sync(ref, tmp_path, engines, candidate=None, tolerance=0.2):
    return S.sync_candidate(ref, candidate or greek(shift=2), tmp_path / "cand1", threshold=0.8,
                            tolerance=tolerance, run=engines)


def test_simple_sync_passes_when_engines_agree(ref, tmp_path):
    engines = FakeEngines(alass=greek(), ffsubsync=greek(shift=-0.1))
    r = run_sync(ref, tmp_path, engines)
    assert r.passed and r.reason == S.PASSED
    assert r.method == S.ALASS and r.score == 1.0
    assert r.gap == pytest.approx(0.1)
    assert r.changes.headline() == "Shifted +2.00 s"
    assert S.ALASS_SPLIT not in engines.calls      # split only if simple failed


def test_engines_disagree_cannot_pass(ref, tmp_path):
    # Both fit well, but 0.5 s apart: one has locked onto a wrong delay.
    engines = FakeEngines(alass=greek(), ffsubsync=greek(shift=-0.5), split=greek(shift=20))
    r = run_sync(ref, tmp_path, engines)
    assert not r.passed and r.reason == S.DISAGREED
    assert r.gap == pytest.approx(0.5)
    assert r.srt is not None and r.score == 1.0


def test_one_engine_failing_cannot_pass(ref, tmp_path):
    r = run_sync(ref, tmp_path, FakeEngines(alass=greek(), ffsubsync=None, split=None))
    assert not r.passed and r.reason == S.DISAGREED and r.gap is None
    assert r.attempts[1].error


def test_low_score(ref, tmp_path):
    bad = greek(shift=15)
    r = run_sync(ref, tmp_path, FakeEngines(alass=bad, ffsubsync=bad, split=bad))
    assert not r.passed and r.reason == S.LOW_SCORE and r.score == 0.0
    assert r.srt is not None                       # still written, for the author


def test_split_sync_never_passes(ref, tmp_path):
    bad = greek(shift=15)
    engines = FakeEngines(alass=bad, ffsubsync=bad, split=greek())
    r = run_sync(ref, tmp_path, engines)
    assert not r.passed and r.reason == S.SPLIT
    assert r.method == S.ALASS_SPLIT and r.score == 1.0
    assert engines.calls == [S.ALASS, S.FFSUBSYNC, S.ALASS_SPLIT]


def test_low_score_keeps_best_output(ref, tmp_path):
    half = make_srt([(s + (15 if i % 2 else 0), e + (15 if i % 2 else 0), t)
                     for i, ((s, e), t) in enumerate(zip(TIMES, GREEK_TEXT))])
    r = run_sync(ref, tmp_path, FakeEngines(alass=greek(shift=15), ffsubsync=half, split=greek(shift=15)))
    assert r.reason == S.LOW_SCORE and r.method == S.FFSUBSYNC and r.score == 0.5


def test_no_engine_worked(ref, tmp_path):
    r = run_sync(ref, tmp_path, FakeEngines())
    assert not r.passed and r.reason == S.NO_RESULT and r.srt is None and r.changes is None
    assert r.to_dict()["attempts"][0]["error"]


def test_to_dict_leaves_out_text(ref, tmp_path):
    d = run_sync(ref, tmp_path, FakeEngines(alass=greek(), ffsubsync=greek())).to_dict()
    assert "srt" not in d and d["changes"]["headline"] == "Shifted +2.00 s"


def test_commands():
    assert S.alass_command(Path("r"), Path("s"), Path("o"), split=False) == ["alass", "--no-split", "r", "s", "o"]
    assert S.alass_command(Path("r"), Path("s"), Path("o"), split=True) == ["alass", "r", "s", "o"]
    assert S.ffsubsync_command(Path("r"), Path("s"), Path("o")) == ["ffs", "r", "-i", "s", "-o", "o"]


def test_extract_reference_command(tmp_path):
    calls = []
    S.extract_reference(Path("/m/movie.mkv"), 3, tmp_path / "ref.srt", run=calls.append)
    assert calls[0][-5:] == ["-map", "0:3", "-c:s", "srt", str(tmp_path / "ref.srt")]


# -- real engines (installed in the image) ----------------------------------------

needs_engines = pytest.mark.skipif(not (shutil.which("alass") and shutil.which("ffs")),
                                   reason="alass and ffsubsync not installed")


@pytest.fixture(scope="module")
def irregular():
    """600 lines at irregular times, so there is exactly one right delay."""
    rnd = random.Random(1)
    t, times = 10.0, []
    for _ in range(600):
        t += rnd.uniform(2, 12)
        d = rnd.uniform(1, 4)
        times.append((t, t + d))
        t += d
    return times


def _greek_from(times, move):
    return make_srt([(*move(s, e, i), f"Ελληνικά {i}") for i, (s, e) in enumerate(times)])


@pytest.fixture
def real_ref(tmp_path, irregular):
    p = tmp_path / "ref.srt"
    p.write_text(make_srt([(s, e, f"English {i}") for i, (s, e) in enumerate(irregular)]), encoding="utf-8")
    return p


@needs_engines
def test_real_engines_constant_delay(real_ref, tmp_path, irregular):
    sub = _greek_from(irregular, lambda s, e, i: (s - 3.4, e - 3.4))
    r = S.sync_candidate(real_ref, sub, tmp_path / "c", threshold=0.8, tolerance=0.2)
    assert r.passed and r.score > 0.99 and r.gap < 0.05
    assert r.changes.headline() == "Shifted +3.40 s"


@needs_engines
def test_real_engines_framerate(real_ref, tmp_path, irregular):
    ratio = 25 / 23.976
    sub = _greek_from(irregular, lambda s, e, i: ((s - 0.8) / ratio, (e - 0.8) / ratio))
    r = S.sync_candidate(real_ref, sub, tmp_path / "c", threshold=0.8, tolerance=0.2)
    assert r.passed
    assert r.changes.headline() == "Shifted +0.80 s, stretched 4.3% (25 → 23.976 fps)"


@needs_engines
def test_real_engines_extra_scene_goes_to_split(real_ref, tmp_path, irregular):
    sub = _greek_from(irregular, lambda s, e, i: (s - 1.2, e - 1.2) if i < 300 else (s - 41.6, e - 41.6))
    r = S.sync_candidate(real_ref, sub, tmp_path / "c", threshold=0.8, tolerance=0.2)
    assert not r.passed and r.reason == S.SPLIT and r.score > 0.95
    assert r.changes.kind == "segments" and len(r.changes.segments) == 2


@needs_engines
def test_extract_reference_from_mkv(tmp_path):
    src = tmp_path / "eng.srt"
    src.write_text(make_srt([(1, 2.5, "Hello"), (4, 6, "<i>World</i>")]), encoding="utf-8")
    mkv = tmp_path / "movie.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=32x32:d=8:r=1",
                    "-i", str(src), "-map", "0", "-map", "1", "-c:v", "ffv1", "-c:s", "srt", str(mkv)], check=True)
    out = S.extract_reference(mkv, 1, tmp_path / "ref.srt")
    events = S.parse_events(out.read_text(encoding="utf-8"))
    assert [(e.start, e.text) for e in events] == [(1.0, "Hello"), (4.0, "World")]


# -- where it fits (§10) -----------------------------------------------------------

def test_fit_map_names_the_poor_stretch_with_its_lines():
    # 40 lines over ~20 minutes; lines 15 to 24 (about 07:40 to 12:10) are 7 s off.
    sub = make_srt([(s + (7 if 14 <= i < 24 else 0), e + (7 if 14 <= i < 24 else 0), f"Γραμμή {i + 1}")
                    for i, (s, e) in enumerate(TIMES)])
    fit = S.fit_map(sub, ev(ENGLISH), threshold=0.8)
    assert [round(x["score"], 2) for x in fit["stretches"]] == [1.0, 0.4, 0.6, 1.0]
    [p] = fit["problems"]
    assert (p["first_line"], p["last_line"]) == (15, 24)      # trimmed to the lines that miss
    assert (p["first_text"], p["last_text"]) == ("Γραμμή 15", "Γραμμή 24")
    assert p["score"] == 0.5


def test_fit_map_of_a_good_sub_has_no_problems():
    fit = S.fit_map(greek(), ev(ENGLISH), threshold=0.8)
    assert fit["problems"] == [] and all(x["score"] == 1.0 for x in fit["stretches"])


def test_lines_clipped_at_the_start_still_count_as_unchanged_text():
    # A big negative shift piles the first lines up at 00:00:00, out of order (lab round 3).
    original = ev(make_srt([(30, 32, "Πρώτη"), (35, 37, "Δεύτερη"), (90, 92, "Τρίτη")]))
    synced = ev(make_srt([(0, 0.5, "Δεύτερη"), (0, 2, "Πρώτη"), (50, 52, "Τρίτη")]))
    assert S.describe_changes(original, synced, split=True).text_unchanged is True
    assert S.describe_changes(original, synced[:2], split=True).text_unchanged is False


# -- image subtitle timings (Decisions log 2026-12-18) ---------------------------------

def test_image_timings_end_at_the_clear_packet():
    """Mulan's PGS track: no durations, each image followed by a ~30-byte clear packet."""
    csv = "96.471000,N/A,23311\n99.140000,N/A,30\n121.621000,N/A,21854\n126.084000,N/A,30\n"
    assert sync.image_timings(csv) == [(96.471, 99.14), (121.621, 126.084)]


def test_image_timings_use_stored_durations_and_cap_missing_ends():
    csv = "5.0,2.5,4000\n1.0,N/A,4000\n2.0,N/A,4000\nbad,row\n100.0,N/A,4000\n"
    assert sync.image_timings(csv) == [(1.0, 2.0), (2.0, 5.0), (5.0, 7.5), (100.0, 100.0 + sync.IMAGE_MAX_SEC)]


def test_image_reference_srt(tmp_path):
    out = sync.extract_image_reference(Path("m.mkv"), 4, tmp_path / "ref.srt",
                                       run=lambda cmd: "3661.5,N/A,9000\n3663.25,N/A,30\n")
    assert sync.parse_events(out.read_text(encoding="utf-8")) == [sync.Event(3661.5, 3663.25, "image 1")]
    assert "01:01:01,500 --> 01:01:03,250" in out.read_text(encoding="utf-8")
    with pytest.raises(sync.SyncError):
        sync.extract_image_reference(Path("m.mkv"), 4, tmp_path / "ref.srt", run=lambda cmd: "")
