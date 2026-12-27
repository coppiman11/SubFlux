"""The copy queue (SPEC §10 Copy queue; chunk 15).

Movies are put straight into !!!Ready in the database and on disk; the
worker's step() copies them with the real rsync.
"""
import os
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from subflux import copyqueue, views
from subflux.copyqueue import QueueError, Worker
from subflux.dashboard import Dashboard
from subflux.fsops import CopyFailed, FileOps, SafetyError
from test_dashboard import get, post
from test_search import config, conn, _reset  # noqa: F401  (fixtures)

NOW = datetime.now(timezone.utc).isoformat(timespec="seconds")


def ready_movie(config, conn, name="Nobody.2.2021.1080p", title="Nobody 2", year=2021, size=3000, extra=True):
    folder = config.media_dir / config.ready_dir / name
    folder.mkdir(parents=True)
    (folder / f"{name}.mkv").write_bytes(os.urandom(size))
    (folder / f"{name}.el.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nΓεια\n", encoding="utf-8")
    if extra:
        (folder / "Featurettes").mkdir()
        (folder / "Featurettes" / "making-of.mkv").write_bytes(os.urandom(500))
    cur = conn.execute("INSERT INTO units (folder_name, location, state, title, year, tmdb_status, created_at, updated_at) "
                       "VALUES (?, ?, 'ready', ?, ?, 'match', ?, ?)", (name, config.ready_dir, title, year, NOW, NOW))
    return cur.lastrowid


def status(conn, uid):
    row = conn.execute("SELECT * FROM copy_queue WHERE unit_id = ?", (uid,)).fetchone()
    return row["status"] if row else None


def entry(config, conn, uid):
    for g in views.entries(config, conn):
        for e in g["entries"]:
            if e["id"] == uid:
                return e
    return None


def same_tree(a, b):
    files = lambda root: sorted((str(p.relative_to(root)), p.stat().st_size) for p in root.rglob("*") if p.is_file())
    return files(a) == files(b)


# -- adding, removing, order ----------------------------------------------------------

def test_copy_to_movies_queues_and_copies_the_whole_folder(config, conn):
    uid = ready_movie(config, conn)
    msg = copyqueue.add(config, conn, uid)
    assert msg == "Nobody 2 (2021) added to the copy queue. Copying starts now."
    assert entry(config, conn, uid)["actions"] == ["copy_remove"]
    assert Worker(config).step(conn)
    src = config.media_dir / config.ready_dir / "Nobody.2.2021.1080p"
    dst = config.movies_dir / "Nobody.2.2021.1080p"
    assert same_tree(src, dst)
    assert src.is_dir()                                     # the original is never deleted
    assert status(conn, uid) == "copied"
    e = entry(config, conn, uid)
    assert e["copied"] and e["actions"] == [] and e["flags"][-1]["label"] == "Copied"
    assert copyqueue.summary(config, conn) is None          # nothing left to show
    history = [r["message"] for r in conn.execute("SELECT message FROM events WHERE unit_id = ?", (uid,))]
    assert history == ["Added to the copy queue", "Copied to Movies"]


def test_copied_files_stay_editable(config, conn):
    uid = ready_movie(config, conn, extra=False)
    os.chmod(config.media_dir / config.ready_dir / "Nobody.2.2021.1080p" / "Nobody.2.2021.1080p.mkv", 0o644)
    old = os.umask(0)
    try:
        copyqueue.add(config, conn, uid)
        Worker(config).step(conn)
    finally:
        os.umask(old)
    dst = config.movies_dir / "Nobody.2.2021.1080p"
    assert (dst.stat().st_mode & 0o777) == 0o777
    assert ((dst / "Nobody.2.2021.1080p.mkv").stat().st_mode & 0o777) == 0o666


def test_one_movie_at_a_time_in_order_with_places_in_line(config, conn):
    a = ready_movie(config, conn, "A.2020", "A", 2020)
    b = ready_movie(config, conn, "B.2020", "B", 2020)
    c = ready_movie(config, conn, "C.2020", "C", 2020)
    copyqueue.add(config, conn, a)
    assert copyqueue.add(config, conn, b) == "B (2020) added to the copy queue (2nd in line)."
    copyqueue.add(config, conn, c)
    assert entry(config, conn, c)["flags"][-1]["label"] == "In copy queue · 3rd"
    s = copyqueue.summary(config, conn)
    assert s["current"]["name"] == "A (2020)" and s["waiting"] == 2 and s["batch"]["movies"] == 3
    w = Worker(config)
    w.step(conn)
    assert [status(conn, x) for x in (a, b, c)] == ["copied", "queued", "queued"]
    s = copyqueue.summary(config, conn)
    assert s["current"]["name"] == "B (2020)" and s["batch"]["copied"] == 1 and s["batch"]["movies"] == 3
    w.step(conn)
    w.step(conn)
    assert [status(conn, x) for x in (a, b, c)] == ["copied"] * 3
    assert not w.step(conn)                                 # nothing left


def test_only_ready_movies_once_each(config, conn):
    uid = ready_movie(config, conn)
    copyqueue.add(config, conn, uid)
    with pytest.raises(QueueError, match="Already in the copy queue"):
        copyqueue.add(config, conn, uid)
    conn.execute("UPDATE units SET state = 'to_review', location = ? WHERE id = ?", (config.review_dir, uid))
    with pytest.raises(QueueError, match="Only movies in !!!Ready"):
        copyqueue.add(config, conn, uid)
    Worker(config).step(conn)
    assert status(conn, uid) == "failed"                    # it left !!!Ready before its turn
    assert "no longer in !!!Ready" in conn.execute("SELECT error FROM copy_queue").fetchone()["error"]


def test_a_copied_movie_is_not_offered_again(config, conn):
    uid = ready_movie(config, conn)
    copyqueue.add(config, conn, uid)
    Worker(config).step(conn)
    with pytest.raises(QueueError, match="Already copied"):
        copyqueue.add(config, conn, uid)


def test_remove_before_start_but_not_once_copying(config, conn):
    a = ready_movie(config, conn, "A.2020", "A", 2020)
    b = ready_movie(config, conn, "B.2020", "B", 2020)
    copyqueue.add(config, conn, a)
    copyqueue.add(config, conn, b)
    assert copyqueue.remove(conn, b) == "B (2020) removed from the copy queue."
    assert status(conn, b) is None and entry(config, conn, b)["actions"] == ["copy"]
    conn.execute("UPDATE copy_queue SET status = 'copying' WHERE unit_id = ?", (a,))
    with pytest.raises(QueueError, match="already started"):
        copyqueue.remove(conn, a)


def test_dry_run_queues_nothing(config, conn):
    dry = replace(config, dry_run=True)
    uid = ready_movie(dry, conn, size=3_000_000)
    assert copyqueue.add(dry, conn, uid) == "Dry run: would copy Nobody 2 (2021) (3 MB) to Movies."
    assert status(conn, uid) is None
    conn.execute("INSERT INTO copy_queue (unit_id, position, status, queued_at) VALUES (?, 1, 'queued', ?)", (uid, NOW))
    assert not Worker(dry).step(conn)                       # a queue left from before stays put
    assert not (dry.movies_dir / "Nobody.2.2021.1080p").exists()


def test_rsync_refuses_outside_movies_and_in_dry_run(config, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    with pytest.raises(SafetyError):
        FileOps(config).rsync_folder(src, config.subs_out_dir / "x", lambda: True)
    ops = FileOps(config, dry_run=True)
    assert ops.rsync_folder(src, config.movies_dir / "x", lambda: True) == "done"
    assert ops.planned and not (config.movies_dir / "x").exists()


# -- collisions, failures, retry ----------------------------------------------------------

def test_name_collision_never_copies_over(config, conn):
    uid = ready_movie(config, conn)
    theirs = config.movies_dir / "Nobody.2.2021.1080p"
    theirs.mkdir()
    (theirs / "keep.txt").write_text("mine")
    copyqueue.add(config, conn, uid)
    Worker(config).step(conn)
    assert status(conn, uid) == "collision"
    assert [p.name for p in theirs.iterdir()] == ["keep.txt"]
    e = entry(config, conn, uid)
    assert e["flags"][0]["label"] == "Not copied: name taken" and e["actions"] == ["copy_retry"] and e["warn"]
    assert "Movies already has a folder named Nobody.2.2021.1080p" in e["reason"]
    assert copyqueue.summary(config, conn)["problems"] == 1
    # the author renames theirs, then Try again
    theirs.rename(config.movies_dir / "old")
    assert copyqueue.retry(config, conn, uid) == "Trying Nobody 2 (2021) again."
    Worker(config).step(conn)
    assert status(conn, uid) == "copied"


def test_failed_copy_resumes_into_its_own_folder_on_try_again(config, conn, monkeypatch):
    uid = ready_movie(config, conn)
    copyqueue.add(config, conn, uid)

    def broken(self, src, dst, tick, interval=1.0):
        (dst / "half.part").write_bytes(b"x" * 10)
        raise CopyFailed("Not enough free space in Movies.")
    monkeypatch.setattr(FileOps, "rsync_folder", broken)
    Worker(config).step(conn)
    assert status(conn, uid) == "failed"
    e = entry(config, conn, uid)
    assert e["flags"][0]["label"] == "Copy failed" and e["reason"] == "Not enough free space in Movies."
    assert copyqueue.view(config, conn)["problems"][0]["error"] == "Not enough free space in Movies."
    monkeypatch.undo()
    copyqueue.retry(config, conn, uid)
    Worker(config).step(conn)
    assert status(conn, uid) == "copied"                    # its own folder: not a collision
    dst = config.movies_dir / "Nobody.2.2021.1080p"
    assert (dst / "half.part").exists()                     # SubFlux never deletes in /movies
    assert (dst / "Nobody.2.2021.1080p.mkv").stat().st_size == 3000


def test_rsync_error_in_plain_words(config, conn, tmp_path):
    src = tmp_path / "gone"
    with pytest.raises(CopyFailed, match="disappeared|rsync stopped"):
        FileOps(config).rsync_folder(src, config.movies_dir, lambda: True)


def test_problems_can_be_removed(config, conn):
    uid = ready_movie(config, conn)
    (config.movies_dir / "Nobody.2.2021.1080p").mkdir()
    copyqueue.add(config, conn, uid)
    Worker(config).step(conn)
    copyqueue.remove(conn, uid)
    assert status(conn, uid) is None and entry(config, conn, uid)["actions"] == ["copy"]


# -- pause, resume, restart -------------------------------------------------------------------

def test_interrupted_copy_resumes_after_a_restart(config, conn):
    uid = ready_movie(config, conn, size=200_000, extra=False)
    copyqueue.add(config, conn, uid)
    name = "Nobody.2.2021.1080p"
    dst = config.movies_dir / name
    dst.mkdir()
    src_mkv = config.media_dir / config.ready_dir / name / f"{name}.mkv"
    (dst / f"{name}.mkv").write_bytes(src_mkv.read_bytes()[:50_000])     # half a file, as rsync left it
    conn.execute("UPDATE copy_queue SET status = 'copying', dest_created = 1 WHERE unit_id = ?", (uid,))
    Worker(config).step(conn)                               # the new process picks it up
    assert status(conn, uid) == "copied"
    assert (dst / f"{name}.mkv").read_bytes() == src_mkv.read_bytes()


def test_pause_stops_at_once_and_resume_continues(config, conn, monkeypatch):
    uid = ready_movie(config, conn, extra=False)
    copyqueue.add(config, conn, uid)
    calls = []
    real = FileOps.rsync_folder

    def slow(self, src, dst, tick, interval=1.0):
        calls.append(1)
        if len(calls) == 1:
            copyqueue.set_paused(conn, True)               # the author presses Pause mid-copy
            assert tick() is False
            return "stopped"
        return real(self, src, dst, tick, interval)
    monkeypatch.setattr(FileOps, "rsync_folder", slow)
    w = Worker(config)
    w.step(conn)
    assert status(conn, uid) == "copying" and copyqueue.is_paused(conn)
    assert copyqueue.summary(config, conn)["paused"]
    assert entry(config, conn, uid)["flags"][-1]["label"].startswith("Copy paused at")
    assert not w.step(conn)                                 # paused: nothing happens
    copyqueue.set_paused(conn, False)
    w.step(conn)
    assert status(conn, uid) == "copied"


def test_real_rsync_is_stopped_by_tick(config, tmp_path):
    src = tmp_path / "big"
    src.mkdir()
    (src / "a.bin").write_bytes(os.urandom(64 * 1024 * 1024))
    dst = config.movies_dir / "big"
    dst.mkdir()
    started = time.monotonic()
    assert FileOps(config).rsync_folder(src, dst, lambda: False, interval=0.01) == "stopped"
    assert time.monotonic() - started < 20


def test_pause_survives_a_restart_and_adding_while_paused(config, conn):
    copyqueue.set_paused(conn, True)
    uid = ready_movie(config, conn)
    assert "paused: press Resume" in copyqueue.add(config, conn, uid)
    assert not Worker(config).step(conn)
    assert status(conn, uid) == "queued"


def test_worker_thread_copies_and_stops(config, conn):
    uid = ready_movie(config, conn)
    copyqueue.add(config, conn, uid)
    w = Worker(config, poll=0.05, tick=0.05).start()
    try:
        for _ in range(200):
            if status(conn, uid) == "copied":
                break
            time.sleep(0.05)
    finally:
        w.stop()
    assert status(conn, uid) == "copied" and not w.thread.is_alive()


# -- dashboard API --------------------------------------------------------------------------

@pytest.fixture
def app(config, conn):
    d = Dashboard(config, lambda: "started", host="127.0.0.1", port=0, reconcile_on_load=False).start()
    yield d
    d.stop()


def test_api_copy_remove_retry_pause_and_view(app, config, conn):
    uid = ready_movie(config, conn)
    code, body = post(app, f"/api/unit/{uid}/copy")
    assert code == 200 and "added to the copy queue" in body["message"]
    assert post(app, f"/api/unit/{uid}/copy")[0] == 409
    assert post(app, "/api/queue/pause") == (200, {"message": "Copy queue paused. What's copied so far is kept.",
                                                   "paused": True})
    code, _, text = get(app, "/api/queue")
    assert '"paused": true' in text and "Nobody 2 (2021)" in text
    code, _, text = get(app, "/api/state")
    assert '"queue": {"paused": true' in text
    assert post(app, f"/api/unit/{uid}/copy-remove")[0] == 200
    assert post(app, f"/api/unit/{uid}/copy-retry")[0] == 409
    assert post(app, "/api/queue/resume")[1]["paused"] is False


def test_copy_works_during_a_run(app, config, conn):
    from subflux import schedule
    uid = ready_movie(config, conn)
    lock = schedule.RunLock(config.config_dir, conn)
    assert lock.acquire()
    try:
        assert post(app, f"/api/unit/{uid}/copy")[0] == 200
    finally:
        lock.release()


def test_queue_view_when_empty(app):
    code, _, text = get(app, "/api/queue")
    assert code == 200 and '"waiting": []' in text and '"current": null' in text
