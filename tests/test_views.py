"""What the dashboard shows (SPEC §10; chunk 13)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from subflux import notify, db, schedule, views
from subflux.dashboard import reconcile_on_open
from test_reconcile import first_run
from test_search import config, conn, _reset  # noqa: F401  (fixtures)

NOW = datetime(2026, 12, 18, 14, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def add_unit(conn, name, state, location="", **values):
    cols = {"folder_name": name, "location": location, "state": state,
            "created_at": iso(NOW), "updated_at": values.pop("updated_at", iso(NOW)), **values}
    cur = conn.execute(f"INSERT INTO units ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                       tuple(cols.values()))
    return cur.lastrowid


def groups(config, conn):
    return {g["key"]: g for g in views.entries(config, conn, NOW)}


def names(group):
    return [e["folder"] for e in group["entries"]]


MOVIE = {"tmdb_id": 1, "title": "Solaris", "original_title": "Солярис", "year": 1972, "runtime": 167,
         "imdb_id": "tt0069293", "original_language": "ru"}


# -- main list ------------------------------------------------------------------------

def test_states_go_to_their_groups_and_hidden_ones_stay_out(config, conn):
    add_unit(conn, "Review.2024", "to_review", config.review_dir)
    add_unit(conn, "Attention.2024", "attention", config.attention_dir)
    add_unit(conn, "Dub.2024", "needs_dub", config.dub_dir)
    add_unit(conn, "Ready.2024", "ready", config.ready_dir)
    add_unit(conn, "cross-seed", "skipped", reason="not_single_movie")
    add_unit(conn, "Heat.1995", "collision", reason=f"A folder with this name already exists in {config.ready_dir}")
    add_unit(conn, "Broken.2024", "error", reason="mkvmerge could not read Broken.mkv")
    add_unit(conn, "Searching.2024", "searching")
    add_unit(conn, "Gone.2024", "gone", "gone")
    add_unit(conn, "Back.2024", "moved_back", reason="Moved back by hand")
    add_unit(conn, "Waiting.2024", "to_review", config.review_dir, retry_after=iso(NOW + timedelta(days=3)))
    g = groups(config, conn)
    assert [x["key"] for x in views.entries(config, conn, NOW)] == ["you", "attention", "to_review", "needs_dub",
                                                                    "ready"]
    assert names(g["you"]) == ["Broken.2024", "Heat.1995", "cross-seed"]     # newest first
    assert names(g["attention"]) == ["Attention.2024"]
    assert names(g["to_review"]) == ["Review.2024"]     # the one waiting out its 30 days is hidden
    assert names(g["needs_dub"]) == ["Dub.2024"]
    assert names(g["ready"]) == ["Ready.2024"]


def test_skipped_and_collision_texts(config, conn):
    add_unit(conn, "cross-seed", "skipped", reason="not_single_movie")
    add_unit(conn, "Only.mp4.2024", "skipped", reason="no_mkv")
    add_unit(conn, "Heat.1995", "collision", reason=f"A folder with this name already exists in {config.ready_dir}")
    you = {e["folder"]: e for e in groups(config, conn)["you"]["entries"]}
    assert you["cross-seed"]["flags"][0]["label"] == "Skipped: not a single movie"
    assert you["cross-seed"]["reason"] == ("This folder has several videos or looks like a TV show, "
                                          "so SubFlux left it alone.")
    assert you["Only.mp4.2024"]["reason"] == "No MKV file found in this folder, so SubFlux left it alone."
    assert you["Heat.1995"]["flags"][0]["label"] == "Name collision"
    assert you["Heat.1995"]["reason"] == ("A folder with this name already exists in !!!Ready, "
                                         "so SubFlux left it in /unforged.")
    assert not any(e["has_details"] for e in you.values())


def test_ambiguous_movie_needs_you_wherever_it_is(config, conn):
    data = {"status": "ambiguous", "movie": None,
            "candidates": [MOVIE, {**MOVIE, "tmdb_id": 2, "year": 2002, "runtime": 99, "original_title": "Solaris",
                                   "imdb_id": None}]}
    add_unit(conn, "Solaris.1080p", "to_review", config.review_dir, tmdb_status="ambiguous",
             tmdb_data=json.dumps(data), title="Solaris", reason="Passed")
    e = groups(config, conn)["you"]["entries"][0]
    assert e["flags"][0]["label"] == "TMDB unsure"
    assert e["location"] == config.review_dir
    assert e["options"] == [
        {"tmdb_id": 1, "title": "Solaris", "year": 1972, "runtime": "2 h 47 min", "original_title": "Солярис",
         "url": "https://www.themoviedb.org/movie/1"},
        {"tmdb_id": 2, "title": "Solaris", "year": 2002, "runtime": "1 h 39 min", "original_title": None,
         "url": "https://www.themoviedb.org/movie/2"},
    ]
    assert e["actions"] == []          # the movie is picked first
    assert groups(config, conn)["to_review"]["entries"] == []


def test_movie_link_prefers_imdb():
    assert views.movie_link({"movie": MOVIE}) == {"url": "https://www.imdb.com/title/tt0069293/", "site": "IMDb"}
    assert views.movie_link({"movie": {**MOVIE, "imdb_id": None}}) == {
        "url": "https://www.themoviedb.org/movie/1", "site": "TMDB"}
    assert views.movie_link(None) is None


def test_flags(config, conn):
    add_unit(conn, "Flow.2024", "needs_dub", config.dub_dir, is_animation=1, has_greek_dub=0, tmdb_status="match")
    add_unit(conn, "Caligari.1920", "ready", config.ready_dir, is_animation=0, has_greek_dub=0, is_silent=1,
             tmdb_status="match")
    add_unit(conn, "Unknown.2024", "to_review", config.review_dir, is_animation=None, has_greek_dub=1,
             tmdb_status="none")
    g = groups(config, conn)
    assert [f["label"] for f in g["needs_dub"]["entries"][0]["flags"]] == ["Animation", "Greek dub: no"]
    assert [f["label"] for f in g["ready"]["entries"][0]["flags"]] == ["Animation: no", "Greek dub: no", "Silent"]
    assert [f["label"] for f in g["to_review"]["entries"][0]["flags"]] == ["Animation: unknown", "Greek dub"]


def test_ready_group_collapses_once_everything_is_copied(config, conn):
    a = add_unit(conn, "A.2024", "ready", config.ready_dir)
    b = add_unit(conn, "B.2024", "ready", config.ready_dir)
    conn.execute("INSERT INTO copy_queue (unit_id, position, status, queued_at) VALUES (?, 1, 'copied', ?)",
                 (a, iso(NOW)))
    assert groups(config, conn)["ready"]["collapsed"] is False
    conn.execute("INSERT INTO copy_queue (unit_id, position, status, queued_at) VALUES (?, 2, 'copied', ?)",
                 (b, iso(NOW)))
    ready = groups(config, conn)["ready"]
    assert ready["collapsed"] is True
    assert all(e["copied"] and e["flags"][-1]["label"] == "Copied" for e in ready["entries"])


# -- status area ----------------------------------------------------------------------

def test_status_idle_with_next_run_and_last_run(config, conn):
    conn.execute("INSERT INTO runs (started_at, finished_at, trigger, dry_run, status, summary) "
                 "VALUES (?, ?, 'schedule', 0, 'done', ?)",
                 (iso(NOW - timedelta(hours=11)), iso(NOW - timedelta(hours=10)),
                  json.dumps({"message": "", "to_review": 2, "searching": 3, "skipped": 1})))
    st = views.status(config, conn, NOW.astimezone().replace(tzinfo=None))
    assert st["running"] is False and st["line"] == "Idle"
    assert st["sub"].startswith("Next run ")
    assert "6 movies checked, 2 moved." in st["sub"]
    assert st["crashed"] is None and st["banners"] == []


def test_status_dry_run_banner(config, conn):
    from dataclasses import replace
    st = views.status(replace(config, dry_run=True), conn)
    assert st["banners"][0]["title"] == "Dry run"


def test_status_run_that_never_finished_is_reported(config, conn):
    conn.execute("INSERT INTO runs (started_at, trigger, dry_run, status) VALUES (?, 'schedule', 0, 'running')",
                 (iso(NOW),))
    st = views.status(config, conn)
    assert "stopped before it finished" in st["crashed"]


def test_status_while_running(config, conn):
    lock = schedule.RunLock(config.config_dir, conn)
    assert lock.acquire()
    try:
        lock.status("Running: syncing Marama 2025, candidate 2 of 4")
        conn.execute("INSERT INTO runs (started_at, trigger, dry_run, status) VALUES (?, 'manual', 0, 'running')",
                     (iso(NOW),))
        st = views.status(config, conn)
    finally:
        lock.release()
    assert st["running"] is True
    assert st["line"] == "Running: syncing Marama 2025, candidate 2 of 4"
    assert st["crashed"] is None


def test_status_tmdb_key_problem(config, conn):
    conn.execute("INSERT INTO runs (started_at, finished_at, trigger, dry_run, status, summary) "
                 "VALUES (?, ?, 'schedule', 0, 'blocked', ?)",
                 (iso(NOW), iso(NOW), json.dumps({"message": "Not running: TMDB rejected the API key."})))
    notify.opensubtitles_vip_expired(config, conn)
    notify.tmdb_key_problem(config, conn, missing=False)
    st = views.status(config, conn, NOW)
    assert [(b["level"], b["title"]) for b in st["banners"]] == [
        ("error", "SubFlux stopped: TMDB rejected the API key"),        # errors first
        ("warning", "OpenSubtitles.com VIP has expired")]
    assert st["banners"][0]["text"].startswith("No new movies are checked until the key is fixed.")
    assert ", if the TMDB key works by then." in st["sub"]
    assert st["sub"].endswith("did not go ahead.")


def test_searching_count_in_status(config, conn):
    add_unit(conn, "A.2024", "searching", search_since=iso(NOW))
    add_unit(conn, "B.2024", "searching", search_since=iso(NOW), retry_after=iso(NOW + timedelta(days=5)))
    assert views.status(config, conn, NOW)["searching"] == 1


# -- Still searching --------------------------------------------------------------------

def test_still_searching_rows(config, conn):
    add_unit(conn, "New.2026", "searching", title="New", year=2026, search_since=iso(NOW - timedelta(days=3)),
             attempts=2, last_attempt=iso(NOW), reason="No candidate found yet")
    add_unit(conn, "Old.1973", "searching", title="Old", year=1973, search_since=iso(NOW - timedelta(days=250)),
             attempts=125, last_attempt=iso(NOW), reason="Found 3, none usable: 2 rejected by you, 1 not Greek")
    add_unit(conn, "Elsewhere.2024", "searching", config.review_dir)
    rows = views.searching(conn, NOW)
    assert [r["title"] for r in rows] == ["Old", "New"]          # oldest first
    old, new = rows
    assert old["old"] is True and old["age"] == "8 months"
    assert old["why"] == "Found 3, none usable: 2 rejected by you, 1 not Greek"
    assert new["old"] is False and new["why"] is None and new["attempts"] == 2


# -- details, from a real run ---------------------------------------------------------

def test_details_of_a_synced_movie(config, conn):
    first_run(config, conn)
    g = groups(config, conn)
    e = g["to_review"]["entries"][0]
    assert e["has_details"] and e["title"]
    d = views.details(config, conn, e["id"])
    c = d["chosen"]
    assert c["source"] == "Collection"
    assert c["collection_path"].startswith("/mnt/user/subs/")
    assert c["collection_path"].endswith("/Cloud.2024.1080p.WEB-DL.x264-OTHER.srt")
    assert c["windows_path"].startswith("\\\\crucible\\subs\\")
    assert c["windows_path"].endswith("\\Cloud.2024.1080p.WEB-DL.x264-OTHER.srt")
    assert c["changes"]["headline"].startswith("Shifted ")
    assert c["fit"]["parts"] and c["fit"]["length"]
    assert c["score"].endswith("%")
    assert d["candidates"][0]["chosen"] is True
    assert d["history"]
    assert views.details(config, conn, 9999) is None


def test_reconcile_on_open_notices_a_folder_that_is_gone(config, conn):
    folder = first_run(config, conn)
    import shutil
    shutil.rmtree(folder)
    reconcile_on_open(config)
    row = conn.execute("SELECT state FROM units ORDER BY id DESC LIMIT 1").fetchone()
    assert row["state"] == "gone"


def test_reconcile_on_open_waits_for_a_running_run(config, conn):
    folder = first_run(config, conn)
    import shutil
    shutil.rmtree(folder)
    other = db.connect(config.db_path)
    lock = schedule.RunLock(config.config_dir, other)
    assert lock.acquire()
    try:
        reconcile_on_open(config)
    finally:
        lock.release()
        other.close()
    row = conn.execute("SELECT state FROM units ORDER BY id DESC LIMIT 1").fetchone()
    assert row["state"] == "to_review"


# -- fit bar -----------------------------------------------------------------------------

def test_fit_merges_neighbours_and_marks_cuts():
    f = {"threshold": 0.85, "length": 600.0, "stretches": [
        {"start": 0, "end": 120, "score": 0.9}, {"start": 120, "end": 240, "score": 0.95},
        {"start": 240, "end": 360, "score": None}, {"start": 360, "end": 480, "score": 0.3},
        {"start": 480, "end": 600, "score": 0.9}],
        "problems": [{"start": 361.0, "end": 470.0, "score": 0.3, "first_line": 12, "last_line": 30,
                      "first_text": "Πού πας;", "last_text": "Θα τα πούμε αύριο."}]}
    out = views.fit(f, {"segments": [{"start": 0, "end": 300, "shift": 1.2, "lines": 10},
                                     {"start": 360, "end": 600, "shift": 41.6, "lines": 20}]})
    assert [p["kind"] for p in out["parts"]] == ["good", "none", "poor", "good"]
    assert out["parts"][0]["share"] == pytest.approx(0.4)
    assert out["parts"][1]["title"] == "4:00 to 6:00, no lines to check"
    assert out["parts"][2]["title"] == "6:00 to 8:00, 30%"
    assert out["cuts"] == [{"at": "6:00", "share": 0.6}]
    assert out["problems"] == [{"range": "6:01 to 7:50", "score": "30%",
                                "lines": "Lines 12 to 30, from “Πού πας;” to “Θα τα πούμε αύριο.”"}]
    assert out["length"] == "10:00"
    assert views.fit(None) is None


# -- settings ------------------------------------------------------------------------------

def test_clean_ignored():
    assert views.clean_ignored([" cross-seed ", "", "Cross-Seed", "tv*"]) == ["cross-seed", "tv*"]
    with pytest.raises(ValueError):
        views.clean_ignored(["/unforged/x"])
    with pytest.raises(ValueError):
        views.clean_ignored("cross-seed")


def test_clock_and_runtime():
    assert views.clock(6060) == "1:41:00"
    assert views.clock(2470) == "41:10"
    assert views.runtime_text(101) == "1 h 41 min"
    assert views.runtime_text(45) == "45 min"


# -- Review link (chunk 17) ------------------------------------------------------------

def test_review_link_points_at_the_el_srt_on_the_share(config, conn):
    folder = config.media_dir / config.review_dir / "Marama.2025.1080p"
    folder.mkdir(parents=True)
    (folder / "Marama.2025.1080p.el.srt").write_text("x")
    add_unit(conn, "Marama.2025.1080p", "to_review", config.review_dir, el_srt="Marama.2025.1080p.el.srt",
             title="Marama", year=2025)
    (entry,) = groups(config, conn)["to_review"]["entries"]
    assert entry["review"]["path"] == "\\\\crucible\\unforged\\!!!to review\\Marama.2025.1080p\\Marama.2025.1080p.el.srt"
    assert entry["review"]["url"] == ("subflux://open?path=%5C%5Ccrucible%5Cunforged%5C%21%21%21to%20review"
                                      "%5CMarama.2025.1080p%5CMarama.2025.1080p.el.srt")


def test_no_review_link_without_an_el_srt_or_outside_review_groups(config, conn):
    add_unit(conn, "Gone.2025", "attention", config.attention_dir, el_srt="Gone.2025.el.srt")
    folder = config.media_dir / config.ready_dir / "Done.2025"
    folder.mkdir(parents=True)
    (folder / "Done.2025.el.srt").write_text("x")
    add_unit(conn, "Done.2025", "ready", config.ready_dir, el_srt="Done.2025.el.srt")
    g = groups(config, conn)
    assert g["attention"]["entries"][0]["review"] is None
    assert g["ready"]["entries"][0]["review"] is None
