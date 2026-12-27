"""The dashboard's action buttons (SPEC §10 Actions; chunk 14).

Each test runs SubFlux once (the fake engines of test_search) to put a movie
in a !!! folder, then presses a button through actions.Actions or the
dashboard's HTTP API.
"""
import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from subflux import actions, schedule, scanner, tmdb, views
from subflux.dashboard import Dashboard
from subflux.fsops import FileOps
from subflux.tracks import Inspection
from test_reconcile import COLLECTED, move_to, saved_files
from test_run import CLOUD, ENGLISH_SUBS, FAKE_TRACKS, FLOW, FRENCH_AUDIO, GREEK_AUDIO, fake_inspect
from test_search import collect, files, greek_sub, movie, run, unit_row
from test_search import config, conn, _reset  # noqa: F401  (fixtures)

YEAR = datetime.now().year


def review(config, conn, shift=2.0):
    movie(config)
    collect(config, COLLECTED, greek_sub("a", shift=shift))
    run(config, conn)
    return config.media_dir / config.review_dir / CLOUD


def act(config, conn, dry=False, client=None):
    return actions.Actions(config, conn, FileOps(config, dry_run=dry), client=client, inspect=fake_inspect)


def uid(conn, name=CLOUD):
    return unit_row(conn, name)["id"]


def entry(config, conn, name=CLOUD):
    for g in views.entries(config, conn):
        for e in g["entries"]:
            if e["folder"] == name:
                return g["key"], e
    return None


class FakeTmdb:
    """search() and details() for the picker, without the network."""

    def __init__(self, *movies):
        self.movies = {m.tmdb_id: m for m in movies}
        self.searches = []

    def search(self, title, year):
        self.searches.append((title, year))
        return [{"id": i} for i in self.movies]

    def details(self, tmdb_id):
        return self.movies.get(tmdb_id)


ANIMATED_CLOUD = tmdb.Movie(99, "Cloud", "Cloud", 2024, "ja", genre_ids=(16,), runtime=100)
OTHER_CLOUD = tmdb.Movie(98, "Cloud", "Cloud", 1999, "en", runtime=90)


# -- the buttons each row gets ---------------------------------------------------------

def test_buttons_per_folder(config, conn):
    review(config, conn)
    group, e = entry(config, conn)
    assert (group, e["actions"]) == ("to_review", ["approve", "retry"])
    (config.media_dir / config.review_dir / CLOUD / f"{CLOUD}.el.srt").unlink()
    group, e = entry(config, conn)
    assert e["actions"] == ["search_again", "retry"]
    assert e["reason"] == "No .el.srt in this folder"


def test_el_hash_is_recorded_when_written(config, conn):
    folder = review(config, conn)
    row = unit_row(conn)
    assert row["el_hash"] == actions.file_hash(folder / f"{CLOUD}.el.srt")


# -- Approve ----------------------------------------------------------------------------

def test_approve_moves_to_ready_and_saves(config, conn):
    review(config, conn)
    r = act(config, conn).approve(uid(conn))
    assert (config.media_dir / config.ready_dir / CLOUD).is_dir()
    assert saved_files(config) == [f"{YEAR}/{CLOUD}.el.srt"]
    row = unit_row(conn)
    assert (row["state"], row["location"]) == ("ready", config.ready_dir)
    assert row["approved_at"] and row["saved_path"] == f"{YEAR}/{CLOUD}.el.srt"
    assert r.message == f"Cloud (2024) approved: moved to {config.ready_dir}, saved to the collection."


def test_approve_unchanged_collection_sub_says_why_not_saved(config, conn):
    review(config, conn, shift=0.0)
    r = act(config, conn).approve(uid(conn))
    assert saved_files(config) == []
    assert "not saved to the collection: it came from your own files" in r.message


def test_approve_animation_without_dub_goes_to_needs_dub_unsaved(config, conn):
    movie(config, FLOW, minutes=85)
    collect(config, "Flow.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("x", wrong=True))
    run(config, conn)
    assert unit_row(conn, FLOW)["state"] == "attention"
    r = act(config, conn).approve(uid(conn, FLOW))
    assert (config.media_dir / config.dub_dir / FLOW).is_dir()
    assert saved_files(config) == []
    assert unit_row(conn, FLOW)["approved_at"] is None
    assert "when you mark the dub done" in r.message


def test_approve_without_el_srt_is_refused(config, conn):
    folder = review(config, conn)
    (folder / f"{CLOUD}.el.srt").unlink()
    with pytest.raises(actions.ActionError, match="No .el.srt"):
        act(config, conn).approve(uid(conn))
    assert folder.is_dir()


def test_approve_after_a_drag_is_refused_with_where_it_is(config, conn):
    folder = review(config, conn)
    move_to(config, folder, config.attention_dir)
    move_to(config, config.media_dir / config.attention_dir / CLOUD, config.dub_dir)
    with pytest.raises(actions.ActionError, match=f"it is in {config.dub_dir} now"):
        act(config, conn).approve(uid(conn))


def test_approve_name_collision_moves_nothing(config, conn):
    folder = review(config, conn)
    (config.media_dir / config.ready_dir / CLOUD).mkdir()
    with pytest.raises(actions.ActionError, match="already in"):
        act(config, conn).approve(uid(conn))
    assert folder.is_dir() and unit_row(conn)["state"] == "to_review"


def test_approve_dry_run_changes_nothing(config, conn):
    folder = review(config, conn)
    r = act(config, conn, dry=True).approve(uid(conn))
    assert folder.is_dir() and saved_files(config) == []
    assert unit_row(conn)["state"] == "to_review" and unit_row(conn)["approved_at"] is None
    assert r.message.startswith("Dry run: Cloud (2024) would be approved") and "would save it" in r.message


# -- Retry in 30 days / Search again ----------------------------------------------------

def test_retry_cleans_up_rejects_and_waits(config, conn):
    folder = review(config, conn)
    plan = act(config, conn).cleanup_plan(uid(conn))
    assert plan["delete"] == [f"{CLOUD}.el.srt", f"WINNER_{COLLECTED}"]
    assert (plan["reject"], plan["edited"], plan["rename"]) == (1, False, [])
    r = act(config, conn).retry(uid(conn))
    back = config.media_dir / CLOUD
    assert not folder.exists() and files(back) == [f"{CLOUD}.mkv"]
    row = unit_row(conn)
    assert (row["location"], row["el_srt"]) == ("", None)
    after = datetime.fromisoformat(row["retry_after"])
    assert timedelta(days=29) < after - datetime.now(timezone.utc) <= timedelta(days=30)
    assert conn.execute("SELECT COUNT(*) FROM rejected").fetchone()[0] == 1
    assert entry(config, conn) is None                         # hidden while it waits
    assert "searches again on" in r.message
    run(config, conn)                                          # still waiting: untouched
    assert files(back) == [f"{CLOUD}.mkv"]


def test_search_again_never_tries_the_rejected_sub(config, conn):
    review(config, conn)
    act(config, conn).search_again(uid(conn))
    run(config, conn)
    row = unit_row(conn)
    assert (row["state"], row["location"]) == ("searching", "")
    assert "rejected by you" in row["reason"]


def test_retry_gives_a_release_sub_its_name_back(config, conn):
    movie(config, subs={"greek.srt": greek_sub("f")})
    run(config, conn)
    folder = config.media_dir / config.review_dir / CLOUD
    assert "WINNER_greek.srt" in files(folder)
    plan = act(config, conn).cleanup_plan(uid(conn))
    assert (plan["delete"], plan["rename"]) == ([f"{CLOUD}.el.srt"], [["WINNER_greek.srt", "greek.srt"]])
    act(config, conn).retry(uid(conn))
    assert files(config.media_dir / CLOUD) == [f"{CLOUD}.mkv", "greek.srt"]


def test_retry_warns_when_the_el_srt_was_edited(config, conn):
    folder = review(config, conn)
    el = folder / f"{CLOUD}.el.srt"
    el.write_text(el.read_text("utf-8").replace("γραμμή 0", "γραμμή μηδέν"), encoding="utf-8")
    assert act(config, conn).cleanup_plan(uid(conn))["edited"] is True


def test_retry_dry_run_changes_nothing(config, conn):
    folder = review(config, conn)
    before = files(folder)
    r = act(config, conn, dry=True).retry(uid(conn))
    assert files(folder) == before
    row = unit_row(conn)
    assert (row["state"], row["retry_after"]) == ("to_review", None)
    assert conn.execute("SELECT COUNT(*) FROM rejected").fetchone()[0] == 0
    assert r.message.startswith("Dry run: Retry in 30 days would delete 2 files")


# -- Done, move to !!!Ready -------------------------------------------------------------

def dub_movie(config, conn):
    movie(config, FLOW, minutes=85)
    collect(config, "Flow.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))
    run(config, conn)
    return config.media_dir / config.dub_dir / FLOW


def test_done_with_a_greek_dub_moves_and_saves(config, conn):
    dub_movie(config, conn)
    FAKE_TRACKS[FLOW] = Inspection((GREEK_AUDIO, ENGLISH_SUBS), 85 * 60)
    r = act(config, conn).done_dub(uid(conn, FLOW))
    assert r.confirm is None
    assert (config.media_dir / config.ready_dir / FLOW).is_dir()
    assert saved_files(config) == [f"{YEAR}/{FLOW}.el.srt"]
    row = unit_row(conn, FLOW)
    assert (row["state"], row["has_greek_dub"]) == ("ready", 1)


def test_done_without_a_greek_dub_asks_first(config, conn):
    folder = dub_movie(config, conn)
    a = act(config, conn)
    r = a.done_dub(uid(conn, FLOW))
    assert "still has no Greek audio track" in r.confirm and folder.is_dir()
    r = a.done_dub(uid(conn, FLOW), confirmed=True)
    assert r.confirm is None and (config.media_dir / config.ready_dir / FLOW).is_dir()
    assert "no Greek audio track" in unit_row(conn, FLOW)["reason"]


# -- Ignore this folder -------------------------------------------------------------------

def test_ignore_adds_the_folder_and_hides_the_row(config, conn):
    tv = config.media_dir / "Two.Movies.Pack"
    tv.mkdir()
    for n in ("a.mkv", "b.mkv"):
        (tv / n).write_text("x")
    import os
    from test_run import OLD
    for p in (tv, tv / "a.mkv", tv / "b.mkv"):
        os.utime(p, (OLD, OLD))
    run(config, conn)
    group, e = entry(config, conn, "Two.Movies.Pack")
    assert (group, e["actions"]) == ("you", ["ignore"])
    r = act(config, conn).ignore(e["id"])
    assert "Two.Movies.Pack" in scanner.get_ignored_folders(conn, config)
    assert entry(config, conn, "Two.Movies.Pack") is None
    assert "remove it in Settings" in r.message


# -- TMDB: Use this movie / Change --------------------------------------------------------

def test_change_moves_back_and_next_run_sorts_with_the_new_movie(config, conn):
    folder = review(config, conn)
    a = act(config, conn, client=FakeTmdb(ANIMATED_CLOUD, OTHER_CLOUD))
    options = a.movie_options(uid(conn))
    assert [o["tmdb_id"] for o in options["options"]] == [99, 98]
    assert options["current"] == unit_row(conn)["tmdb_id"] and "back to /unforged" in options["effect"]
    r = a.pick(uid(conn), 99)
    back = config.media_dir / CLOUD
    assert not folder.exists() and f"{CLOUD}.el.srt" in files(back)     # files kept
    row = unit_row(conn)
    assert (row["state"], row["tmdb_id"], row["is_animation"]) == ("moved_back", 99, 1)
    assert tmdb.get_pick(conn, CLOUD) == 99
    assert "Moved back to /unforged" in r.message
    run(config, conn)           # the sub still fits; animation without a dub now
    assert (config.media_dir / config.dub_dir / CLOUD / f"{CLOUD}.el.srt").is_file()


def test_change_in_ready_only_changes_the_match(config, conn):
    review(config, conn)
    act(config, conn).approve(uid(conn))
    a = act(config, conn, client=FakeTmdb(OTHER_CLOUD))
    assert "stays in" in a.movie_options(uid(conn))["effect"]
    r = a.pick(uid(conn), 98)
    assert (config.media_dir / config.ready_dir / CLOUD).is_dir()
    row = unit_row(conn)
    assert (row["state"], row["year"]) == ("ready", 1999)
    assert r.message == f"Now matched to Cloud (1999). It stays in {config.ready_dir}."


def test_picker_search_box(config, conn):
    review(config, conn)
    fake = FakeTmdb(OTHER_CLOUD)
    act(config, conn, client=fake).movie_options(uid(conn), "  Cloud   1999 ")
    assert fake.searches == [("Cloud 1999", None)]


# -- through the dashboard ----------------------------------------------------------------

@pytest.fixture
def app(config, conn):
    d = Dashboard(config, lambda: "started", host="127.0.0.1", port=0, reconcile_on_load=False,
                  inspect=fake_inspect).start()
    yield d
    d.stop()


def post(app, path, data=None):
    req = urllib.request.Request(f"http://127.0.0.1:{app.port}{path}", data=json.dumps(data or {}).encode(),
                                 method="POST", headers={"Content-Type": "application/json", "X-SubFlux": "1"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_api_approve_and_error(app, config, conn):
    review(config, conn)
    status, body = post(app, f"/api/unit/{uid(conn)}/approve")
    assert status == 200 and body["message"].startswith("Cloud (2024) approved")
    status, body = post(app, f"/api/unit/{uid(conn)}/approve")
    assert status == 409 and "no longer waiting for review" in body["error"]


def test_api_refuses_while_a_run_is_going(app, config, conn):
    review(config, conn)
    lock = schedule.RunLock(config.config_dir, conn)
    assert lock.acquire()
    try:
        status, body = post(app, f"/api/unit/{uid(conn)}/approve")
    finally:
        lock.release()
    assert status == 409 and "busy with a run" in body["error"]
    assert unit_row(conn)["state"] == "to_review"


def test_api_cleanup_plan(app, config, conn):
    review(config, conn)
    with urllib.request.urlopen(f"http://127.0.0.1:{app.port}/api/unit/{uid(conn)}/cleanup", timeout=10) as r:
        plan = json.loads(r.read())
    assert plan["delete"] == [f"{CLOUD}.el.srt", f"WINNER_{COLLECTED}"] and plan["title"] == "Cloud (2024)"
