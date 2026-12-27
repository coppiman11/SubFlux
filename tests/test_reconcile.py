"""Manual moves (SPEC §5), saving to the collection (SPEC §6) and the
moved-back re-check (Decisions log 2026-12-18; chunk 12).

Each test runs SubFlux once (the fake engines of test_search), moves the
folder by hand, then reconciles or runs again.
"""
from datetime import datetime


from subflux import reconcile, sync
from subflux.fsops import FileOps
from test_run import CLOUD
from test_search import Engines, cand_rows, collect, files, greek_sub, movie, run, unit_row
from test_sync import TIMES, make_srt
from test_search import config, conn, _reset  # noqa: F401  (fixtures)

COLLECTED = "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt"


def first_run(config, conn, shift=2.0):
    movie(config)
    collect(config, COLLECTED, greek_sub("a", shift=shift))
    run(config, conn)
    return config.media_dir / config.review_dir / CLOUD


def move_to(config, src, folder):
    dst = config.media_dir / folder / CLOUD if folder else config.media_dir / CLOUD
    src.rename(dst)
    return dst


def reconciled(config, conn):
    return reconcile.reconcile(config, conn, FileOps.from_config(config))


def events(conn, kind):
    return [r["message"] for r in conn.execute("SELECT message FROM events WHERE kind = ? ORDER BY id", (kind,))]


def saved_files(config):
    return sorted(p.relative_to(config.subs_out_dir).as_posix() for p in config.subs_out_dir.rglob("*.srt"))


# -- where the folder is now ------------------------------------------------------------

def test_moved_to_another_folder_is_recorded(config, conn):
    review = first_run(config, conn)
    move_to(config, review, config.attention_dir)
    assert reconciled(config, conn) == {"moved": 1}
    row = unit_row(conn)
    assert (row["location"], row["state"]) == (config.attention_dir, "attention")
    assert reconciled(config, conn) == {}                       # nothing new the second time


def test_gone(config, conn):
    review = first_run(config, conn)
    move_to(config, review, config.review_dir).rename(config.media_dir.parent / "cold-storage")
    assert reconciled(config, conn) == {"gone": 1}
    row = unit_row(conn)
    assert (row["location"], row["state"]) == ("gone", "gone")
    assert reconciled(config, conn) == {}


# -- a drag to !!!Ready is Approve -------------------------------------------------------

def test_drag_to_ready_approves_and_saves_a_synced_sub(config, conn):
    review = first_run(config, conn)
    ready = move_to(config, review, config.ready_dir)
    (ready / f"{CLOUD}.el.srt").write_text("edited by hand\n" + (ready / f"{CLOUD}.el.srt").read_text("utf-8"),
                                           encoding="utf-8")
    assert reconciled(config, conn) == {"approved": 1}
    year = datetime.now().year
    assert saved_files(config) == [f"{year}/{CLOUD}.el.srt"]
    # Saved as it is at that moment, edits included
    assert (config.subs_out_dir / str(year) / f"{CLOUD}.el.srt").read_text("utf-8").startswith("edited by hand")
    row = unit_row(conn)
    assert (row["state"], row["location"], row["saved_path"]) == ("ready", config.ready_dir, f"{year}/{CLOUD}.el.srt")
    assert row["approved_at"]
    assert "SubFlux changed its timings" in events(conn, "collection")[0]


def test_unchanged_collection_sub_is_not_saved(config, conn):
    review = first_run(config, conn, shift=0.0)
    move_to(config, review, config.ready_dir)
    reconciled(config, conn)
    assert saved_files(config) == []
    assert "needed no timing change" in events(conn, "collection")[0]
    assert unit_row(conn)["state"] == "ready"


def test_same_words_and_timing_under_another_name_is_a_duplicate(config, conn):
    review = first_run(config, conn)
    synced = (review / f"{CLOUD}.el.srt").read_text("utf-8")
    collect(config, "renamed by someone.srt", synced.replace("\n", "\r\n"))   # other name, other line endings
    move_to(config, review, config.ready_dir)
    reconciled(config, conn)
    assert saved_files(config) == []
    assert "already there (12/renamed by someone.srt)" in events(conn, "collection")[0]


def test_same_words_other_timing_is_saved(config, conn):
    """The original (2 s off) is in the collection; the re-timed copy is new."""
    review = first_run(config, conn)
    move_to(config, review, config.ready_dir)
    reconciled(config, conn)
    assert saved_files(config) == [f"{datetime.now().year}/{CLOUD}.el.srt"]


def test_saved_name_never_overwrites(config, conn):
    year = datetime.now().year
    (config.subs_out_dir / str(year)).mkdir()
    (config.subs_out_dir / str(year) / f"{CLOUD}.el.srt").write_text(make_srt([(1, 2, "Άλλο")]), encoding="utf-8")
    review = first_run(config, conn)
    move_to(config, review, config.ready_dir)
    reconciled(config, conn)
    assert saved_files(config) == [f"{year}/{CLOUD}.1.el.srt", f"{year}/{CLOUD}.el.srt"]


def test_dry_run_approval_saves_nothing(config, conn):
    review = first_run(config, conn)
    move_to(config, review, config.ready_dir)
    dry = FileOps(config, dry_run=True)
    reconcile.reconcile(config, conn, dry)
    assert saved_files(config) == []
    assert events(conn, "collection")[0].startswith("Dry run: would approve. Would save")
    assert unit_row(conn)["approved_at"] is None
    # Once dry run is off, the approval and the save really happen
    reconcile.reconcile(config, conn, FileOps(config))
    assert saved_files(config) == [f"{datetime.now().year}/{CLOUD}.el.srt"]


def test_release_el_srt_in_sync_is_saved_on_approval(config, conn):
    movie(config, subs={f"{CLOUD}.el.srt": greek_sub("r", shift=0.0)})
    run(config, conn)
    move_to(config, config.media_dir / config.review_dir / CLOUD, config.ready_dir)
    reconciled(config, conn)
    assert saved_files(config) == [f"{datetime.now().year}/{CLOUD}.el.srt"]


# -- moved back to /unforged -------------------------------------------------------------

def test_moved_back_in_sync_is_left_as_is(config, conn):
    review = first_run(config, conn)
    back = move_to(config, review, "")
    el_text = (back / f"{CLOUD}.el.srt").read_text("utf-8")
    engines = Engines()
    run(config, conn, engines)
    dest = config.media_dir / config.review_dir / CLOUD
    assert (dest / f"{CLOUD}.el.srt").read_text("utf-8") == el_text
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv", f"WINNER_{COLLECTED}"]
    assert engines.synced == ["a", "a"]                          # only the .el.srt, no new search
    row = unit_row(conn)
    assert (row["state"], row["result"]) == ("to_review", "in_sync")
    assert events(conn, "manual_move")[0].startswith("Moved back to /unforged")
    # The original winner still decides saving: the re-check is not a winner
    winners = [c for c in cand_rows(conn, row["id"]) if c["is_winner"]]
    assert [w["original_name"] for w in winners] == [COLLECTED]


def test_moved_back_out_of_sync_keeps_the_authors_file(config, conn):
    review = first_run(config, conn)
    back = move_to(config, review, "")
    edited = make_srt([(s + 3, e + 3, f"Σωστό διορθωμένη γραμμή {i}") for i, (s, e) in enumerate(TIMES)])
    (back / f"{CLOUD}.el.srt").unlink()
    (back / f"{CLOUD}.el.srt").write_text(edited, encoding="utf-8")
    run(config, conn)
    dest = config.media_dir / config.review_dir / CLOUD
    assert files(dest) == [f"{CLOUD}.el.edited.srt", f"{CLOUD}.el.srt", f"{CLOUD}.mkv", f"WINNER_{COLLECTED}"]
    assert (dest / f"{CLOUD}.el.edited.srt").read_text("utf-8") == edited
    el = sync.parse_events((dest / f"{CLOUD}.el.srt").read_text("utf-8"))
    assert (el[0].start, el[0].text) == (TIMES[0][0], "Σωστό διορθωμένη γραμμή 0")
    assert unit_row(conn)["result"] == "passed"


def test_moved_back_out_of_sync_and_wrong_goes_to_attention(config, conn):
    review = first_run(config, conn)
    back = move_to(config, review, "")
    (back / f"{CLOUD}.el.srt").unlink()
    (back / f"{CLOUD}.el.srt").write_text(greek_sub("x", wrong=True), encoding="utf-8")
    run(config, conn)
    dest = config.media_dir / config.attention_dir / CLOUD
    assert f"{CLOUD}.el.edited.srt" in files(dest)
    assert unit_row(conn)["result"] == "low_score"


def test_moved_back_without_el_srt_searches_again(config, conn):
    review = first_run(config, conn)
    back = move_to(config, review, "")
    (back / f"{CLOUD}.el.srt").unlink()
    engines = Engines()
    run(config, conn, engines)
    dest = config.media_dir / config.review_dir / CLOUD
    # WINNER_ got its name back, took part as an in-folder sub, and won again
    assert files(dest) == [f"{CLOUD}.el.srt", f"{CLOUD}.mkv", f"WINNER_{COLLECTED}"]
    assert engines.synced == ["a", "a"]
    assert any("Renamed WINNER_" in m for m in events(conn, "files"))
    assert conn.execute("SELECT COUNT(*) FROM rejected").fetchone()[0] == 0
