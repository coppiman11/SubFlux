"""A run over /unforged with the no-search routes (chunk 5).

MKV tracks are faked per folder; TMDB answers come from the recorded responses.
"""
import json
import os
import shutil
import time
from dataclasses import replace

import pytest

from subflux import db, notify, tmdb, tracks
from subflux.run import run_once
from subflux.tracks import Inspection, Track
from test_tmdb import Recorded

OLD = time.time() - 3 * 3600

GREEK_AUDIO = Track(1, "audio", "AAC", language="gre")
FRENCH_AUDIO = Track(1, "audio", "AAC", language="fre")
GREEK_SUBS = Track(2, "subtitles", "SubRip/SRT", "S_TEXT/UTF8", language="gre")
FORCED_GREEK = Track(2, "subtitles", "SubRip/SRT", "S_TEXT/UTF8", language="gre", forced=True)
ENGLISH_SUBS = Track(3, "subtitles", "SubRip/SRT", "S_TEXT/UTF8", language="eng")

DOGTOOTH = "Dogtooth.2009.1080p.BluRay.x264-GRP"          # Greek original language
CLOUD = "Cloud.2024.1080p.BluRay.DDP5.1.x264-GrpB"   # Japanese, not animation
FLOW = "Flow.2024.1080p.BluRay.x264-GRP"                   # animation (by runtime)
BLAZE = "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC"       # ambiguous without runtime
COSTA = "Costa.Brava.Lebanon.2021.1080p.BluRay.DDP5.1.x264-GrpD"


@pytest.fixture
def conn(config):
    c = db.connect(config.db_path)
    yield c
    c.close()


@pytest.fixture
def config(config):
    return replace(config, tmdb_api_key="k")


def make(config, name, tracks_=(FRENCH_AUDIO, ENGLISH_SUBS), minutes=None):
    unit = config.media_dir / name
    unit.mkdir()
    (unit / f"{name}.mkv").write_text(json.dumps({"minutes": minutes, "name": name}))
    os.utime(unit / f"{name}.mkv", (OLD, OLD))
    os.utime(unit, (OLD, OLD))
    FAKE_TRACKS[name] = Inspection(tuple(tracks_), minutes * 60 if minutes else None)
    return unit


FAKE_TRACKS: dict = {}


def fake_inspect(mkv):
    folder = mkv.parent.name
    if folder not in FAKE_TRACKS:
        raise tracks.InspectError(f"mkvmerge could not read {mkv.name}")
    return FAKE_TRACKS[folder]


def run(config, conn, transport=None):
    client = tmdb.Client("k", transport or Recorded())
    return run_once(config, conn, client=client, inspect=fake_inspect)


def unit_row(conn, name):
    return conn.execute("SELECT * FROM units WHERE folder_name = ? ORDER BY id DESC", (name,)).fetchone()


def status_dirs(config):
    for d in config.status_dirs:
        (config.media_dir / d).mkdir(exist_ok=True)


@pytest.fixture(autouse=True)
def _reset():
    FAKE_TRACKS.clear()


# -- routes -------------------------------------------------------------------

def test_greek_movie_moves_to_ready(config, conn):
    status_dirs(config)
    make(config, DOGTOOTH, (Track(1, "audio", "AAC"),))   # untagged audio: language decides
    result = run(config, conn)
    assert result.status == "done"
    assert (config.media_dir / config.ready_dir / DOGTOOTH / f"{DOGTOOTH}.mkv").exists()
    assert not (config.media_dir / DOGTOOTH).exists()
    row = unit_row(conn, DOGTOOTH)
    assert (row["state"], row["location"], row["moved_by_subflux"]) == ("ready", config.ready_dir, 1)
    assert row["original_language"] == "el" and row["tmdb_id"] == 38810


def test_greek_audio_moves_to_ready(config, conn):
    status_dirs(config)
    make(config, CLOUD, (GREEK_AUDIO, ENGLISH_SUBS))
    run(config, conn)
    assert (config.media_dir / config.ready_dir / CLOUD).is_dir()


def test_embedded_greek_subs_move_to_ready(config, conn):
    status_dirs(config)
    make(config, CLOUD, (FRENCH_AUDIO, GREEK_SUBS))
    run(config, conn)
    row = unit_row(conn, CLOUD)
    assert row["state"] == "ready" and row["has_greek_subs"] == 1


def test_animation_with_embedded_subs_and_no_dub_needs_dub(config, conn):
    status_dirs(config)
    make(config, FLOW, (FRENCH_AUDIO, GREEK_SUBS), minutes=85)
    run(config, conn)
    assert (config.media_dir / config.dub_dir / FLOW).is_dir()
    row = unit_row(conn, FLOW)
    assert row["is_animation"] == 1 and row["state"] == "needs_dub"


def test_animation_with_dub_and_no_subs_found_goes_to_ready(config, conn):
    status_dirs(config)
    make(config, FLOW, (GREEK_AUDIO,), minutes=85)
    run(config, conn)
    assert (config.media_dir / config.ready_dir / FLOW).is_dir()
    row = unit_row(conn, FLOW)
    assert row["state"] == "ready" and row["result"] == "nothing_found" and row["el_srt"] is None


def test_ambiguous_movie_with_greek_audio_counts_as_not_animation(config, conn):
    status_dirs(config)
    make(config, BLAZE, (GREEK_AUDIO,))
    run(config, conn)
    row = unit_row(conn, BLAZE)
    assert row["state"] == "ready" and row["is_animation"] is None
    assert row["tmdb_status"] == "ambiguous"
    assert len(json.loads(row["tmdb_data"])["candidates"]) == 3   # kept for the picker


def test_forced_greek_subs_do_not_count(config, conn):
    make(config, COSTA, (FRENCH_AUDIO, FORCED_GREEK))
    run(config, conn)
    assert (config.media_dir / COSTA).is_dir()
    assert unit_row(conn, COSTA)["state"] == "searching"


def test_missing_status_folder_is_recreated_by_the_run(config, conn):
    make(config, DOGTOOTH)          # no !!! folders exist
    run(config, conn)
    assert (config.media_dir / config.ready_dir / DOGTOOTH).is_dir()


# -- collisions, dry run, failures --------------------------------------------------

def test_collision_leaves_unit_in_place(config, conn):
    status_dirs(config)
    make(config, DOGTOOTH)
    existing = config.media_dir / config.ready_dir / DOGTOOTH
    existing.mkdir()
    (existing / "keep.txt").write_text("mine")
    result = run(config, conn)
    assert (config.media_dir / DOGTOOTH / f"{DOGTOOTH}.mkv").exists()
    assert (existing / "keep.txt").read_text() == "mine" and len(list(existing.iterdir())) == 1
    row = unit_row(conn, DOGTOOTH)
    assert row["state"] == "collision" and config.ready_dir in row["reason"]
    assert result.counts["collision"] == 1


def test_dry_run_moves_nothing_but_records_outcome(config, conn):
    config = replace(config, dry_run=True)
    status_dirs(config)
    make(config, DOGTOOTH)
    run(config, conn)
    assert (config.media_dir / DOGTOOTH).is_dir()
    assert not (config.media_dir / config.ready_dir / DOGTOOTH).exists()
    row = unit_row(conn, DOGTOOTH)
    assert (row["state"], row["location"], row["moved_by_subflux"]) == ("ready", "", 0)
    assert "dry run" in row["reason"]
    event = conn.execute("SELECT message FROM events WHERE unit_id = ?", (row["id"],)).fetchone()
    assert event["message"].startswith("Dry run: would move to")


def test_real_run_after_dry_run_moves_it(config, conn):
    status_dirs(config)
    make(config, DOGTOOTH)
    run(replace(config, dry_run=True), conn)
    run(config, conn)
    assert (config.media_dir / config.ready_dir / DOGTOOTH).is_dir()
    assert conn.execute("SELECT COUNT(*) FROM units WHERE folder_name = ?", (DOGTOOTH,)).fetchone()[0] == 1


def test_moved_unit_is_not_processed_again(config, conn):
    status_dirs(config)
    make(config, DOGTOOTH)
    run(config, conn)
    second = run(config, conn)
    assert sum(second.counts.values()) == 0


def test_tmdb_down_leaves_unit_untouched(config, conn):
    status_dirs(config)
    make(config, DOGTOOTH)
    recorded = Recorded()

    def flaky(path, params):
        if path == "/authentication":
            return recorded(path, params)
        raise tmdb.TmdbUnavailable("timeout")

    result = run(config, conn, flaky)
    assert result.status == "done" and result.counts["tmdb_unavailable"] == 1
    assert (config.media_dir / DOGTOOTH).is_dir()
    assert unit_row(conn, DOGTOOTH)["state"] == "new"


def test_rejected_key_blocks_run(config, conn):
    make(config, DOGTOOTH)
    result = run(config, conn, lambda p, q: (401, {"success": False}))
    assert result.status == "blocked" and "TMDB" in result.message
    assert unit_row(conn, DOGTOOTH) is None
    status = conn.execute("SELECT status FROM runs WHERE id = ?", (result.run_id,)).fetchone()["status"]
    assert status == "blocked"
    assert [n["message"] for n in notify.active(conn)] == ["SubFlux stopped: TMDB rejected the API key"]


def test_missing_key_blocks_run(config, conn):
    result = run_once(replace(config, tmdb_api_key=None), conn, inspect=fake_inspect)
    assert result.status == "blocked"
    assert [n["message"] for n in notify.active(conn)] == ["SubFlux stopped: TMDB_API_KEY is not set"]


def test_working_key_clears_the_key_banner(config, conn):
    run(config, conn, lambda p, q: (401, {"success": False}))
    run(config, conn)
    assert notify.active(conn) == []


def test_unreachable_tmdb_does_not_block_the_run(config, conn):
    """Decisions log 2026-12-21: cached movies go ahead, new ones wait."""
    status_dirs(config)
    make(config, DOGTOOTH)
    run(config, conn)                                   # Dogtooth's match is now cached
    shutil.rmtree(config.media_dir / config.ready_dir / DOGTOOTH)
    conn.execute("DELETE FROM events")
    conn.execute("DELETE FROM units")
    make(config, DOGTOOTH)
    make(config, CLOUD)
    make(config, FLOW, minutes=84)
    calls = []

    def down(path, params):
        calls.append(path)
        raise tmdb.TmdbUnavailable("timeout")

    result = run(config, conn, down)
    assert result.status == "done"
    assert (config.media_dir / config.ready_dir / DOGTOOTH).is_dir()       # from the cache
    assert result.counts["tmdb_unavailable"] == 2
    assert (config.media_dir / CLOUD).is_dir() and (config.media_dir / FLOW).is_dir()
    assert calls == ["/authentication"]                 # no waiting for TMDB per movie
    (row,) = notify.active(conn)
    assert row["message"] == "TMDB couldn't be reached during the last run"
    assert row["detail"] == "2 new movies were skipped. SubFlux tries them again at the next run."
    run(config, conn)                                   # TMDB back: banner gone
    assert notify.active(conn) == []


def test_tmdb_lost_mid_run_skips_the_rest_without_waiting(config, conn):
    status_dirs(config)
    make(config, CLOUD)
    make(config, FLOW, minutes=84)
    recorded = Recorded()
    searches = []

    def flaky(path, params):
        if path == "/authentication":
            return recorded(path, params)
        searches.append(path)
        raise tmdb.TmdbUnavailable("timeout")

    result = run(config, conn, flaky)
    assert result.counts["tmdb_unavailable"] == 2
    assert len(searches) == 1


def test_unreadable_mkv_is_flagged(config, conn):
    unit = config.media_dir / COSTA
    unit.mkdir()
    (unit / "movie.mkv").write_text("x")
    os.utime(unit / "movie.mkv", (OLD, OLD))
    os.utime(unit, (OLD, OLD))
    run(config, conn)
    row = unit_row(conn, COSTA)
    assert row["state"] == "error" and "mkvmerge" in row["reason"]


def test_skipped_unit_is_recorded(config, conn):
    unit = config.media_dir / "Some.Show.S01E03.1080p.WEB-DL.x264-GRP"
    unit.mkdir()
    (unit / "episode.mkv").write_text("x")
    os.utime(unit / "episode.mkv", (OLD, OLD))
    os.utime(unit, (OLD, OLD))
    run(config, conn)
    row = unit_row(conn, unit.name)
    assert row["state"] == "skipped" and row["reason"] == "not_single_movie"


def test_run_log_file_written(config, conn):
    make(config, COSTA)
    run(config, conn)
    logs = list(config.logs_dir.glob("run-*.log"))
    assert len(logs) == 1 and COSTA in logs[0].read_text()


# -- folder names -> titles to try (test lab round 1) ------------------------------

from subflux.run import parse_name


@pytest.mark.parametrize("name,titles,year", [
    ("En.corps.2022.1080p.BluRay.DD+5.1.x264-GrpA", ["En corps"], 2022),
    ("Two.Seasons.Two.Strangers.2025.Hybrid.1080p.BluRay.DDP5.1.x264-GrpB",
     ["Two Seasons Two Strangers"], 2025),
    ("Sterben.AKA.Dying.2024.1080p.BluRay.DD+5.1.x264-GRPFF", ["Sterben", "Dying"], 2024),
    ("Das.Madchen.und.die.Spinne.AKA.The.Girl.and.the.Spider.2021.1080p.BluRay.DDP5.1.x264-GrpG",
     ["Das Madchen und die Spinne", "The Girl and the Spider"], 2021),
    ("Chun.gwong.ja.sit.1997.AKA.Happy.Together.1080p.BluRay.x264-GRP", ["Chun gwong ja sit"], 1997),
    ("Costa.Brava.Lebanon.2021.1080p.BluRay.DDP5.1.x264-GrpD", ["Costa Brava Lebanon"], 2021),
    ("The.Woman.Who.Ran.(2020).1080p.BluRay.x264-GRP", ["The Woman Who Ran"], 2020),
    ("Blade.Runner.2049.2017.1080p.BluRay.x264-GRP", ["Blade Runner 2049"], 2017),
])
def test_parse_name(name, titles, year):
    got, got_year = parse_name(name)
    assert got_year == year
    for t in titles:
        assert t in got
    assert got[0] == titles[0] or titles[0] in got
