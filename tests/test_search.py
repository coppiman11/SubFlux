"""The candidate loop and file writing (SPEC §5 Steps 2 to 7, §6 Files; chunk 10).

Runs go through run_once with faked MKV tracks, recorded TMDB answers and
fake sync engines: an engine lines a candidate up with the reference unless
its text contains "Λάθος" (wrong), which it leaves 7 s off. The last test
runs the real tools on a small MKV made with ffmpeg.
"""
import json
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from subflux import candidates as C
from subflux import db, search, sync, tmdb
from subflux.run import run_once
from subflux.subtitles import text_hash
from subflux.tracks import Inspection, Track
from test_run import CLOUD, FLOW, FRENCH_AUDIO, ENGLISH_SUBS, FAKE_TRACKS, GREEK_AUDIO, OLD, fake_inspect
from test_sync import ENGLISH, TIMES, irregular, make_srt  # noqa: F401  (irregular is a fixture)
from test_tmdb import Recorded

PGS_ENGLISH = Track(3, "subtitles", "HDMV PGS", "S_HDMV/PGS", language="eng")
SCORE_AUDIO = Track(1, "audio", "AAC", language="zxx", name="Orchestra")


def greek_sub(tag, wrong=False, shift=2.0):
    """40 Greek lines on the reference's clock, moved by `shift` (engines fix
    that); `wrong` ones are 7 s off and the engines can't fix them."""
    word = "Λάθος" if wrong else "Σωστό"
    move = 7.0 if wrong else shift
    return make_srt([(s - move, e - move, f"{word} {tag} ελληνική γραμμή {i}") for i, (s, e) in enumerate(TIMES)])


# ffprobe's packet rows for an image track timed like ENGLISH: an image, then a
# small "clear" packet when it leaves the screen; no durations (like Mulan).
PGS_PACKETS = "".join(f"{s:.6f},N/A,20000\n{e:.6f},N/A,30\n" for s, e in TIMES)


class Engines:
    """ffmpeg writes the English reference, ffprobe lists image packets;
    alass and ffsubsync re-time. Against audio, ffsubsync saves the speech
    on the first call and reports a score: the sub's tag's length."""

    def __init__(self):
        self.synced = []
        self.audio_refs = []

    def __call__(self, cmd):
        if cmd[0] == "ffprobe":
            return PGS_PACKETS
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_text(ENGLISH, encoding="utf-8")
            return
        if cmd[0] == "alass":
            sub, out = Path(cmd[-2]), Path(cmd[-1])
        else:
            sub, out = Path(cmd[cmd.index("-i") + 1]), Path(cmd[cmd.index("-o") + 1])
        text = sub.read_text(encoding="utf-8")
        events = sync.parse_events(text)
        tag = events[0].text.split()[1]
        self.synced.append(tag)
        ref = Path(cmd[1])
        if cmd[0] == "ffs" and ref.suffix in (".mkv", ".npz"):
            self.audio_refs.append(ref.suffix)
            if "--serialize-speech" in cmd:
                ref.with_suffix(".npz").write_text("speech")
            out.write_text(make_srt([(s, e, ev.text) for (s, e), ev in zip(TIMES, events)]), encoding="utf-8")
            return f"INFO computing alignments...\nINFO score: {len(tag) * 10.0:.3f}\n"
        if "Λάθος" in text:
            out.write_text(text, encoding="utf-8")
        else:
            out.write_text(make_srt([(s, e, ev.text) for (s, e), ev in zip(TIMES, events)]), encoding="utf-8")


@pytest.fixture
def config(config):
    c = replace(config, tmdb_api_key="k", settle_minutes=0)
    for d in c.status_dirs:
        (c.media_dir / d).mkdir()
    return c


@pytest.fixture
def conn(config):
    c = db.connect(config.db_path)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _reset():
    FAKE_TRACKS.clear()


def movie(config, name=CLOUD, tracks=(FRENCH_AUDIO, ENGLISH_SUBS), minutes=None, subs=None):
    unit = config.media_dir / name
    unit.mkdir()
    for fname, text in (subs or {}).items():
        (unit / fname).write_text(text, encoding="utf-8")
        os.utime(unit / fname, (OLD, OLD))
    (unit / f"{name}.mkv").write_text("not a real mkv")
    os.utime(unit / f"{name}.mkv", (OLD, OLD))
    os.utime(unit, (OLD, OLD))
    FAKE_TRACKS[name] = Inspection(tuple(tracks), minutes * 60 if minutes else None)
    return unit


def collect(config, name, text):
    path = config.subs_dir / "12" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run(config, conn, engines=None):
    engines = engines or Engines()
    return run_once(config, conn, client=tmdb.Client("k", Recorded()), inspect=fake_inspect, runner=engines)


def unit_row(conn, name=CLOUD):
    return conn.execute("SELECT * FROM units WHERE folder_name = ? ORDER BY id DESC", (name,)).fetchone()


def cand_rows(conn, uid):
    return conn.execute("SELECT * FROM candidates WHERE unit_id = ? ORDER BY rank", (uid,)).fetchall()


def files(folder):
    return sorted(p.name for p in folder.iterdir())


# -- passed ---------------------------------------------------------------------

def test_collection_sub_passes_and_goes_to_review(config, conn):
    movie(config)
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))
    run(config, conn)
    dest = config.media_dir / config.review_dir / CLOUD
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv", "WINNER_Cloud.2024.1080p.WEB-DL.x264-OTHER.srt"]
    el = sync.parse_events((dest / f"{CLOUD}.el.srt").read_text(encoding="utf-8"))
    assert (el[0].start, el[0].text) == (TIMES[0][0], "Σωστό a ελληνική γραμμή 0")
    assert (dest / "WINNER_Cloud.2024.1080p.WEB-DL.x264-OTHER.srt").read_text(encoding="utf-8") == greek_sub("a")

    row = unit_row(conn)
    assert (row["state"], row["result"], row["el_srt"]) == ("to_review", "passed", f"{CLOUD}.el.srt")
    assert row["synced_year"] is not None
    [c] = cand_rows(conn, row["id"])
    assert (c["source"], c["is_winner"], c["result"], c["score"]) == ("collection", 1, "passed", 1.0)
    assert c["source_path"] == "12/Cloud.2024.1080p.WEB-DL.x264-OTHER.srt"
    assert c["name_in_folder"] == "WINNER_Cloud.2024.1080p.WEB-DL.x264-OTHER.srt"
    data = json.loads(c["sync_data"])
    assert data["changes"]["headline"] == "Shifted +2.00 s"
    assert data["fit"]["problems"] == [] and data["fit"]["stretches"][0]["score"] == 1.0


def test_in_folder_sub_wins_and_is_renamed_in_place(config, conn):
    movie(config, subs={"greek.srt": greek_sub("f")})
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("c"))
    engines = Engines()
    run(config, conn, engines)
    dest = config.media_dir / config.review_dir / CLOUD
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv", "WINNER_greek.srt"]
    assert set(engines.synced) == {"f"}         # stopped at the first pass


def test_stops_at_first_pass_and_copies_the_failed_ones(config, conn):
    movie(config, subs={"bad.srt": greek_sub("x", wrong=True)})
    collect(config, "Cloud.2024.1080p.BluRay.x264-GrpB.srt", greek_sub("y", wrong=True))
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("z"))
    collect(config, "Cloud.2024.720p.WEB-DL.x264-THIRD.srt", greek_sub("w"))
    run(config, conn)
    dest = config.media_dir / config.review_dir / CLOUD
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv", "Cloud.2024.1080p.BluRay.x264-GrpB.srt",
                           "WINNER_Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", "bad.srt"]
    rows = cand_rows(conn, unit_row(conn)["id"])
    assert [(r["source"], r["result"], r["is_winner"]) for r in rows] == [
        ("folder", "low_score", 0), ("collection", "low_score", 0), ("collection", "passed", 1)]
    assert rows[0]["name_in_folder"] == "bad.srt"


def test_animation_without_dub_that_passes_needs_dub(config, conn):
    movie(config, FLOW, minutes=85)
    collect(config, "Flow.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))
    run(config, conn)
    assert (config.media_dir / config.dub_dir / FLOW / f"{FLOW}.el.srt").exists()
    assert unit_row(conn, FLOW)["state"] == "needs_dub"


# -- failed -------------------------------------------------------------------------

def test_none_pass_best_score_goes_to_attention(config, conn):
    half = make_srt([(s - (0 if i % 2 else 7), e - (0 if i % 2 else 7), f"Μισό ελληνική γραμμή {i}")
                     for i, (s, e) in enumerate(TIMES)])
    movie(config, subs={"wrong.srt": greek_sub("x", wrong=True), "half Λάθος.srt": half.replace("Μισό", "Λάθος Μισό")})
    run(config, conn)
    dest = config.media_dir / config.attention_dir / CLOUD
    assert f"{CLOUD}.el.srt" in files(dest) and "WINNER_half Λάθος.srt" in files(dest)
    row = unit_row(conn)
    assert row["state"] == "attention" and row["result"] == "low_score"
    assert row["reason"] == "Best candidate failed verification: low score, best 50%"
    best = [r for r in cand_rows(conn, row["id"]) if r["is_winner"]][0]
    assert best["original_name"] == "half Λάθος.srt"
    problems = json.loads(best["sync_data"])["fit"]["problems"]
    assert problems and problems[0]["first_line"] == 1


def test_silent_movie_with_image_intertitles_syncs_against_them(config, conn):
    movie(config, tracks=(SCORE_AUDIO, PGS_ENGLISH))
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("s"))
    run(config, conn)
    assert unit_row(conn)["result"] == "passed"


def test_silent_movie_without_subtitle_reference_is_written_unsynced(config, conn):
    movie(config, tracks=(SCORE_AUDIO, replace(PGS_ENGLISH, forced=True)))
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("s"))
    engines = Engines()
    run(config, conn, engines)
    dest = config.media_dir / config.attention_dir / CLOUD
    assert (dest / f"{CLOUD}.el.srt").read_text(encoding="utf-8") == greek_sub("s")
    assert engines.synced == []
    row = unit_row(conn)
    assert row["result"] == "silent_unsynced" and row["synced_year"] is None
    [c] = cand_rows(conn, row["id"])
    assert (c["result"], c["score"], c["is_winner"]) == ("not_synced", None, 1)


def test_image_subs_only_sync_against_image_timings_and_can_pass(config, conn):
    movie(config, tracks=(FRENCH_AUDIO, PGS_ENGLISH))
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))
    engines = Engines()
    run(config, conn, engines)
    dest = config.media_dir / config.review_dir / CLOUD
    assert f"{CLOUD}.el.srt" in files(dest)
    row = unit_row(conn)
    assert (row["state"], row["result"]) == ("to_review", "passed")
    [c] = cand_rows(conn, row["id"])
    assert (c["score"], json.loads(c["sync_data"])["reference"]) == (1.0, "image")
    assert engines.audio_refs == []


def test_image_subs_wrong_sub_fails(config, conn):
    movie(config, tracks=(FRENCH_AUDIO, PGS_ENGLISH))
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("w", wrong=True))
    run(config, conn)
    assert (config.media_dir / config.attention_dir / CLOUD).is_dir()
    assert unit_row(conn)["result"] == "low_score"


def test_audio_only_syncs_every_candidate_and_needs_attention(config, conn):
    forced_pgs = Track(4, "subtitles", "HDMV PGS", "S_HDMV/PGS", language="eng", forced=True)
    movie(config, tracks=(FRENCH_AUDIO, forced_pgs))
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))
    collect(config, "Cloud.2024.1080p.BluRay.x264-OTHER.srt", greek_sub("longer"))
    engines = Engines()
    run(config, conn, engines)
    dest = config.media_dir / config.attention_dir / CLOUD
    assert sorted(engines.synced) == ["a", "longer"]               # nothing can pass: all tried
    assert engines.audio_refs == [".mkv", ".npz"]                   # speech read once, then reused
    el = sync.parse_events((dest / f"{CLOUD}.el.srt").read_text(encoding="utf-8"))
    assert el[0].text.split()[1] == "longer"                        # best ffsubsync score
    assert not any(p.suffix == ".npz" for p in dest.iterdir())      # nothing written next to the movie
    row = unit_row(conn)
    assert (row["state"], row["result"]) == ("attention", "audio_sync")
    best = [r for r in cand_rows(conn, row["id"]) if r["is_winner"]][0]
    data = json.loads(best["sync_data"])
    assert (best["score"], best["result"], data["reference"], data["audio_score"]) == (None, "audio_sync", "audio", 60.0)
    assert data["changes"]["headline"] == "Shifted +2.00 s"


def test_audio_sync_failing_on_every_candidate_is_an_error(config, conn):
    movie(config, tracks=(FRENCH_AUDIO,))
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))

    def broken(cmd):
        raise sync.SyncError("ffs failed: no audio")
    run(config, conn, broken)
    assert (config.media_dir / CLOUD).is_dir()
    assert unit_row(conn)["state"] == "error"


# -- a release .el.srt (Decisions log 2026-12-18) -------------------------------------

def test_release_el_srt_already_in_sync_is_left_as_is(config, conn):
    movie(config, subs={f"{CLOUD}.el.srt": greek_sub("r", shift=0.0)})
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("c"))
    engines = Engines()
    run(config, conn, engines)
    dest = config.media_dir / config.review_dir / CLOUD
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv"]
    assert (dest / f"{CLOUD}.el.srt").read_text(encoding="utf-8") == greek_sub("r", shift=0.0)
    assert engines.synced.count("c") == 0                       # nothing else searched
    row = unit_row(conn)
    assert (row["state"], row["result"], row["el_srt"], row["el_by_subflux"]) == (
        "to_review", "in_sync", f"{CLOUD}.el.srt", 0)


def test_release_el_srt_out_of_sync_wins_after_sync(config, conn):
    movie(config, subs={f"{CLOUD}.el.srt": greek_sub("r")})
    engines = Engines()
    run(config, conn, engines)
    dest = config.media_dir / config.review_dir / CLOUD
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv", f"WINNER_{CLOUD}.el.srt"]
    assert (dest / f"WINNER_{CLOUD}.el.srt").read_text(encoding="utf-8") == greek_sub("r")
    assert engines.synced == ["r", "r"]                         # synced once (alass, ffsubsync), not again
    assert unit_row(conn)["el_by_subflux"] == 1


def test_release_el_srt_that_loses_is_renamed(config, conn):
    movie(config, subs={f"{CLOUD}.el.srt": greek_sub("r", wrong=True)})
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("c"))
    run(config, conn)
    dest = config.media_dir / config.review_dir / CLOUD
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv", f"{CLOUD}.release.srt",
                           "WINNER_Cloud.2024.1080p.WEB-DL.x264-OTHER.srt"]
    assert (dest / f"{CLOUD}.release.srt").read_text(encoding="utf-8") == greek_sub("r", wrong=True)
    names = {r["original_name"]: r["name_in_folder"] for r in cand_rows(conn, unit_row(conn)["id"])}
    assert names[f"{CLOUD}.el.srt"] == f"{CLOUD}.release.srt"


# -- nothing found --------------------------------------------------------------------

def test_nothing_found_stays_and_counts_attempts(config, conn):
    movie(config)
    run(config, conn)
    first = unit_row(conn)
    assert (first["state"], first["attempts"], first["reason"]) == ("searching", 1, "No candidate found yet")
    run(config, conn)
    second = unit_row(conn)
    assert second["attempts"] == 2 and second["search_since"] == first["search_since"]
    assert files(config.media_dir / CLOUD) == [f"{CLOUD}.mkv"]


def test_found_but_none_usable_says_why(config, conn):
    english = make_srt([(s, e, f"Plain English line {i}") for i, (s, e) in enumerate(TIMES)])
    rejected = greek_sub("r")
    movie(config, subs={"english.srt": english})
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", rejected)
    collect(config, "Cloud.2024.720p.WEB-DL.x264-OTHER.srt", rejected)
    run(config, conn)                       # first run: the copies are tried (and pass)
    key = C.movie_key(unit_row(conn)["tmdb_id"])
    conn.execute("INSERT INTO rejected VALUES (?, ?, 'now')", (key, text_hash(rejected)))
    # The author sends it back (as "Retry in 30 days" will, chunk 14)
    shutil.move(config.media_dir / config.review_dir / CLOUD, config.config_dir / "elsewhere")
    movie(config, subs={"english.srt": english})
    run(config, conn)
    row = unit_row(conn)
    assert row["state"] == "searching"
    assert row["reason"] == "Found 3, none usable: 2 rejected by you, 1 not Greek"


def test_author_dropped_srt_ends_the_search(config, conn):
    unit = movie(config)
    run(config, conn)
    assert unit_row(conn)["state"] == "searching"
    (unit / "my fix.srt").write_text(greek_sub("m"), encoding="utf-8")
    run(config, conn)
    assert (config.media_dir / config.review_dir / CLOUD / "WINNER_my fix.srt").exists()


# -- safety ---------------------------------------------------------------------------

def test_collision_writes_nothing(config, conn):
    movie(config)
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))
    (config.media_dir / config.review_dir / CLOUD).mkdir()
    run(config, conn)
    assert files(config.media_dir / CLOUD) == [f"{CLOUD}.mkv"]
    row = unit_row(conn)
    assert row["state"] == "collision"
    assert cand_rows(conn, row["id"])[0]["name_in_folder"] is None


def test_dry_run_writes_and_moves_nothing_but_records_scores(config, conn):
    config = replace(config, dry_run=True)
    movie(config, subs={"greek.srt": greek_sub("f")})
    run(config, conn)
    assert files(config.media_dir / CLOUD) == [f"{CLOUD}.mkv", "greek.srt"]
    row = unit_row(conn)
    assert row["state"] == "to_review" and "dry run" in row["reason"] and row["location"] == ""
    [c] = cand_rows(conn, row["id"])
    assert c["score"] == 1.0 and c["name_in_folder"] == "WINNER_greek.srt"
    assert not list(config.work_dir.iterdir())     # work folder emptied after the unit


def test_taken_names_get_a_number(tmp_path):
    (tmp_path / "Movie.el.srt").write_text("x")
    (tmp_path / "Other.srt").write_text("x")
    taken = set()
    assert search.free_name(tmp_path, "Movie.el.srt", taken).name == "Movie.1.el.srt"
    assert search.free_name(tmp_path, "Movie.el.srt", taken).name == "Movie.2.el.srt"
    assert search.free_name(tmp_path, "Other.srt", taken).name == "Other (1).srt"
    assert search.free_name(tmp_path, "New.srt", taken).name == "New.srt"


def test_copy_never_overwrites_a_file_with_the_same_name(config, conn):
    name = "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt"
    movie(config, subs={"bad.srt": greek_sub("x", wrong=True)})
    (config.media_dir / CLOUD / f"WINNER_{name}").write_text("the author's file", encoding="utf-8")
    collect(config, name, greek_sub("a"))
    run(config, conn)
    dest = config.media_dir / config.review_dir / CLOUD
    assert (dest / f"WINNER_{name}").read_text(encoding="utf-8") == "the author's file"
    assert (dest / f"WINNER_Cloud.2024.1080p.WEB-DL.x264-OTHER (1).srt").exists()


# -- end to end with the real tools -------------------------------------------------

needs_tools = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("alass", "ffs", "ffmpeg", "mkvmerge")), reason="sync tools not installed")


@needs_tools
def test_end_to_end_on_a_small_mkv(config, conn, tmp_path, irregular):  # noqa: F811
    unit = config.media_dir / CLOUD
    unit.mkdir()
    eng = tmp_path / "eng.srt"
    eng.write_text(make_srt([(s, e, f"English {i}") for i, (s, e) in enumerate(irregular)]), encoding="utf-8")
    length = int(irregular[-1][1]) + 5
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s=32x32:d={length}:r=1",
                    "-i", str(eng), "-map", "0", "-map", "1", "-c:v", "ffv1", "-c:s", "srt",
                    "-metadata:s:s:0", "language=eng", str(unit / f"{CLOUD}.mkv")], check=True)
    os.utime(unit / f"{CLOUD}.mkv", (OLD, OLD))
    os.utime(unit, (OLD, OLD))
    greek = make_srt([(s - 3.4, e - 3.4, f"Ελληνική γραμμή νούμερο {i}") for i, (s, e) in enumerate(irregular)])
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek)

    run_once(config, conn, client=tmdb.Client("k", Recorded()))
    dest = config.media_dir / config.review_dir / CLOUD
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv", "WINNER_Cloud.2024.1080p.WEB-DL.x264-OTHER.srt"]
    row = unit_row(conn)
    [c] = cand_rows(conn, row["id"])
    assert c["result"] == "passed" and c["score"] > 0.99
    assert json.loads(c["change_summary"])["headline"] == "Shifted +3.40 s"


def test_scores_printout_for_the_lab(config, conn, capsys):
    from subflux.__main__ import scores
    movie(config, subs={"bad Λάθος.srt": greek_sub("x", wrong=True)})
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))
    run(config, conn)
    scores(conn)
    out = capsys.readouterr().out
    assert "to_review (passed)" in out
    assert "*  100%  gap  0.00s  passed" in out and "0%  gap  0.00s  low_score" in out
    assert "engines: alass 100%, ffsubsync 100%" in out
