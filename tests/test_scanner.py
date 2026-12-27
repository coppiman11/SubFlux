"""Scanner: completeness check, always-ignored folders, extras (SPEC §3, §4, §17)."""
import os
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from subflux import db, scanner
from subflux.config import Config
from subflux.fsops import FileOps

OLD = time.time() - 3 * 3600  # well past SETTLE_MINUTES


@pytest.fixture
def conn(config):
    c = db.connect(config.db_path)
    yield c
    c.close()


def make_unit(config, name="Bergers.2024.1080p.BluRay.DD+5.1.x264-GrpA", files=None, age=OLD):
    """A unit folder with the given files (relative paths), all aged."""
    unit = config.media_dir / name
    unit.mkdir()
    for rel in files if files is not None else [f"{name}.mkv"]:
        p = unit / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    age_tree(unit, age)
    return unit


def age_tree(path, when):
    for root, dirs, files in os.walk(path):
        for n in dirs + files:
            os.utime(os.path.join(root, n), (when, when))
    os.utime(path, (when, when))


def by_name(units):
    return {u.name: u for u in units}


# -- always-ignored and excluded folders --------------------------------------

def test_bang_and_dot_folders_always_ignored(config, conn):
    for name in ("!!!Ready", "!!!No Subs", "!!!READY Series", ".Recycle.Bin", ".hidden"):
        make_unit(config, name)
    make_unit(config, "Cloud.2024.1080p.BluRay.DDP5.1.x264-GrpB")
    assert list(by_name(scanner.scan(config, conn))) == ["Cloud.2024.1080p.BluRay.DDP5.1.x264-GrpB"]


def test_bang_folders_ignored_even_if_list_is_empty(config, conn):
    scanner.set_ignored_folders(conn, [])
    make_unit(config, "!!!whatever")
    assert scanner.scan(config, conn) == []


def test_ignored_list_case_insensitive_with_wildcards():
    patterns = ["cross-seed*", "Keep"]
    assert scanner.is_ignored("cross-seed", patterns)
    assert scanner.is_ignored("Cross-Seed-old", patterns)
    assert scanner.is_ignored("KEEP", patterns)
    assert not scanner.is_ignored("keeper", patterns)
    assert not scanner.is_ignored("my-cross-seed", patterns)


def test_ignored_list_seeded_once_from_exclude_dirs(conn, config):
    assert scanner.get_ignored_folders(conn, config) == ["cross-seed"]
    scanner.set_ignored_folders(conn, ["cross-seed", "Temp*", "temp*", " "])
    other = Config(**{**config.__dict__, "exclude_dirs": ("something-else",)})
    assert scanner.get_ignored_folders(conn, other) == ["cross-seed", "Temp*"]


def test_excluded_folder_never_scanned(config, conn):
    make_unit(config, "cross-seed", files=["a.mkv", "b.mkv"])
    assert scanner.scan(config, conn) == []


def test_loose_mkv_skipped(config, conn):
    (config.media_dir / "Loose.Movie.2020.mkv").write_bytes(b"x")
    assert scanner.scan(config, conn) == []


# -- completeness check -------------------------------------------------------

def test_complete_unit_is_processed(config, conn):
    unit = make_unit(config)
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.PROCESS
    assert u.mkv == unit / f"{unit.name}.mkv"


def test_part_file_anywhere_means_incomplete(config, conn):
    make_unit(config, files=["movie.mkv", "Subs/eng.srt.part"])
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.INCOMPLETE
    assert ".part" in u.reason


def test_recent_change_means_incomplete(config, conn):
    unit = make_unit(config)
    recent = time.time() - 10 * 60
    os.utime(unit / f"{unit.name}.mkv", (recent, recent))
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.INCOMPLETE


def test_recent_folder_change_means_incomplete(config, conn):
    """A file removed or renamed only changes the folder's time."""
    unit = make_unit(config, files=["movie.mkv", "Subs/eng.srt"])
    recent = time.time() - 60
    os.utime(unit / "Subs", (recent, recent))
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.INCOMPLETE


def test_settle_time_boundary(config, conn):
    unit = make_unit(config, age=time.time())
    now = datetime.now(timezone.utc)
    assert scanner.incomplete_reason(unit, 30, now.timestamp() + 29 * 60) is not None
    assert scanner.incomplete_reason(unit, 30, now.timestamp() + 31 * 60) is None


def test_empty_new_folder_is_incomplete(config, conn):
    """qbitpull just created it: no MKV yet, but too recent to judge."""
    (config.media_dir / "Fresh.2025.1080p").mkdir()
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.INCOMPLETE


# -- samples and extras -------------------------------------------------------

def test_samples_and_extras_ignored(config, conn):
    unit = make_unit(config, files=[
        "Movie.2020.1080p.mkv",
        "Movie.2020.1080p-sample.mkv",
        "sample.mkv",
        "Sample/movie.mkv",
        "Extras/making of.mkv",
        "featurettes/one.mkv",
        "Behind The Scenes/a.mkv",
        "deleted scenes/b.mkv",
        "BONUS/c.mkv",
        "Interviews/d.mkv",
        "Trailers/e.mkv",
        "Extras/deep/f.mkv",
    ])
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.PROCESS
    assert u.mkv == unit / "Movie.2020.1080p.mkv"


def test_title_containing_sample_word_is_kept(config):
    unit = make_unit(config, files=["Samples.of.Life.2020.mkv", "Sampled.2021.mkv"])
    assert len(scanner.movie_mkvs(unit, set())) == 2  # "Samples" and "Sampled" are not "sample"


def test_extras_file_written_once_and_extendable(config, conn):
    ops = FileOps(config)
    scanner.ensure_extras_file(config, ops)
    path = config.config_dir / scanner.EXTRAS_FILE
    assert "featurettes" in scanner.load_extras(config)
    path.write_text(path.read_text() + "- Making Of\n")
    scanner.ensure_extras_file(config, ops)  # does not overwrite
    assert "making of" in scanner.load_extras(config)
    make_unit(config, files=["movie.mkv", "Making Of/x.mkv"])
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.PROCESS


def test_broken_extras_file_falls_back_to_defaults(config):
    (config.config_dir / scanner.EXTRAS_FILE).write_text("{not: [valid")
    assert scanner.load_extras(config) == {n.lower() for n in scanner.DEFAULT_EXTRAS}


# -- not a single movie / no MKV ----------------------------------------------

def test_several_mkvs_not_single_movie(config, conn):
    make_unit(config, files=["part1.mkv", "part2.mkv"])
    [u] = scanner.scan(config, conn)
    assert (u.outcome, u.reason) == (scanner.SKIPPED, scanner.NOT_SINGLE_MOVIE)


def test_tv_folder_not_single_movie(config, conn):
    name = "Severance.S01E01.1080p.ATVP.WEB-DL.DDP5.1.H.264-GrpF"
    make_unit(config, name)
    [u] = scanner.scan(config, conn)
    assert (u.outcome, u.reason) == (scanner.SKIPPED, scanner.NOT_SINGLE_MOVIE)


def test_no_mkv(config, conn):
    make_unit(config, files=["movie.mp4", "movie.srt"])
    [u] = scanner.scan(config, conn)
    assert (u.outcome, u.reason) == (scanner.SKIPPED, scanner.NO_MKV)


def test_only_sample_mkv_counts_as_no_mkv(config, conn):
    make_unit(config, files=["movie.avi", "Sample/sample.mkv"])
    [u] = scanner.scan(config, conn)
    assert (u.outcome, u.reason) == (scanner.SKIPPED, scanner.NO_MKV)


def test_real_release_names_are_movies():
    listing = Path(__file__).parent.parent / "samples" / "unforged-listing.txt"
    names = [line for line in listing.read_text(encoding="utf-8").splitlines()
             if line and not line.startswith(("#", "!!!")) and line != "cross-seed"]
    assert names
    assert [n for n in names if scanner.looks_like_episode(n)] == []


@pytest.mark.parametrize("name,episode", [
    ("Two.Seasons.Two.Strangers.2025.Hybrid.1080p.BluRay.DDP5.1.x264-GrpB", False),
    ("Some.Show.S01E03.1080p.WEB-DL.x264-GRP", True),
    ("Some.Show.S02.1080p.BluRay.x264-GRP", True),
    ("Some Show Season 2 1080p BluRay x264-GRP", True),
    ("Some.Show.1x03.720p.HDTV.x264-GRP", True),
])
def test_tv_markers(name, episode):
    assert scanner.looks_like_episode(name) is episode


# -- retry date ---------------------------------------------------------------

def _waiting_unit(conn, name, retry_after):
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO units (folder_name, location, state, retry_after, created_at, updated_at) "
        "VALUES (?, '', 'waiting', ?, ?, ?)",
        (name, retry_after, now, now),
    )


def test_retry_date_not_reached_is_waiting(config, conn):
    unit = make_unit(config)
    _waiting_unit(conn, unit.name, (datetime.now(timezone.utc) + timedelta(days=3)).isoformat())
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.WAITING


def test_retry_date_passed_is_processed(config, conn):
    unit = make_unit(config)
    _waiting_unit(conn, unit.name, (datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    [u] = scanner.scan(config, conn)
    assert u.outcome == scanner.PROCESS


# -- startup: missing !!! folders ---------------------------------------------

def test_missing_status_folders_created_existing_kept(config):
    ready = config.media_dir / config.ready_dir
    ready.mkdir()
    (ready / "Old.Movie.2001").mkdir()
    scanner.ensure_status_dirs(config, FileOps(config))
    for name in config.status_dirs:
        assert (config.media_dir / name).is_dir()
    assert (ready / "Old.Movie.2001").is_dir()


def test_status_folders_not_created_in_dry_run(config):
    ops = FileOps(config, dry_run=True)
    scanner.ensure_status_dirs(config, ops)
    assert not (config.media_dir / config.dub_dir).exists()
    assert len(ops.planned) == 4
