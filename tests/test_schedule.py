"""Scheduling and the run lock (SPEC §9; chunk 12)."""
from datetime import datetime

import pytest

from subflux import schedule
from subflux.run import run_once
from test_run import CLOUD
from test_search import Engines, collect, greek_sub, movie, run
from test_search import config, conn, _reset  # noqa: F401  (fixtures)


@pytest.mark.parametrize("expr, after, expected", [
    # The default: every other day at 03:00. Odd days, so both the 31st and the 1st.
    ("0 3 */2 * *", datetime(2026, 12, 17, 10, 0), datetime(2026, 12, 19, 3, 0)),
    ("0 3 */2 * *", datetime(2026, 12, 19, 2, 59), datetime(2026, 12, 19, 3, 0)),
    ("0 3 */2 * *", datetime(2026, 12, 19, 3, 0), datetime(2026, 12, 21, 3, 0)),    # strictly after
    ("0 3 */2 * *", datetime(2026, 12, 31, 4, 0), datetime(2027, 1, 1, 3, 0)),
    ("30 6 * * 1-5", datetime(2026, 12, 19, 12, 0), datetime(2026, 12, 21, 6, 30)),  # Saturday -> Monday
    ("0 12 * * 7", datetime(2026, 12, 17, 0, 0), datetime(2026, 12, 20, 12, 0)),     # 7 is Sunday
    ("0 0 13 * 5", datetime(2026, 12, 17, 0, 0), datetime(2026, 12, 18, 0, 0)),      # 13th or a Friday
    ("15,45 */6 * * *", datetime(2026, 12, 17, 6, 20), datetime(2026, 12, 17, 6, 45)),
    ("0 0 29 2 *", datetime(2026, 3, 1), datetime(2028, 2, 29, 0, 0)),                # leap day
])
def test_next_run(expr, after, expected):
    assert schedule.next_run(schedule.parse(expr), after) == expected


@pytest.mark.parametrize("expr", ["0 3 * *", "61 * * * *", "a * * * *", "0 3 */0 * *", "0 25 * * *", "0 0 31 2 *"])
def test_bad_schedule(expr):
    with pytest.raises(schedule.CronError):
        schedule.next_run(schedule.parse(expr), datetime(2026, 1, 1))


# -- one run at a time ------------------------------------------------------------------

def test_lock_is_exclusive(config, conn):
    a = schedule.RunLock(config.config_dir, conn)
    b = schedule.RunLock(config.config_dir, conn)
    assert schedule.current_status(config.config_dir, conn) is None
    assert a.acquire()
    assert not b.acquire()
    a.status("Running: checking Cloud")
    assert schedule.current_status(config.config_dir, conn) == "Running: checking Cloud"
    a.release()
    assert schedule.current_status(config.config_dir, conn) is None
    assert b.acquire()
    b.release()


def test_status_left_by_a_crashed_run_is_ignored(config, conn):
    schedule.set_status(conn, "Running: syncing something")
    assert schedule.current_status(config.config_dir, conn) is None


def test_second_run_is_refused_while_one_is_going(config, conn):
    lock = schedule.RunLock(config.config_dir, conn)
    assert lock.acquire()
    try:
        result = run_once(config, conn, "manual")
    finally:
        lock.release()
    assert (result.status, result.message) == ("busy", "A run is already going")
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_live_status_names_the_movie_and_candidate(config, conn):
    movie(config)
    collect(config, "Cloud.2024.1080p.WEB-DL.x264-OTHER.srt", greek_sub("a"))
    seen = []
    engines = Engines()

    def spy(cmd):
        seen.append(schedule.current_status(config.config_dir, conn))
        return engines(cmd)
    run(config, conn, spy)
    assert "Running: syncing Cloud 2024, candidate 1 of 1" in seen
    assert schedule.current_status(config.config_dir, conn) is None     # cleared at the end
