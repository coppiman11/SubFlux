"""Problem notifications: once a day, reset when fixed, failed copies grouped,
sending problems shown on the dashboard (chunk 16)."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from subflux import db, notify

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)


class Outbox:
    def __init__(self, error=None):
        self.sent = []
        self.error = error

    def __call__(self, urls, title, body):
        self.sent.append((title, body))
        return self.error


@pytest.fixture
def conn(config):
    c = db.connect(config.db_path)
    yield c
    c.close()


@pytest.fixture
def config(config):
    return replace(config, notify_urls=("ntfy://topic",))


@pytest.fixture
def box(monkeypatch):
    b = Outbox()
    monkeypatch.setattr(notify, "SENDER", b)
    return b


def key_problem(config, conn, at):
    return notify.tmdb_key_problem(config, conn, missing=False, now=at)


def banner_titles(conn):
    return [n["message"] for n in notify.active(conn)]


# -- once a day ---------------------------------------------------------------

def test_problem_notifies_once_then_daily(config, conn, box):
    assert key_problem(config, conn, T0) == notify.SENT
    assert key_problem(config, conn, T0 + timedelta(hours=1)) == notify.THROTTLED
    assert key_problem(config, conn, T0 + timedelta(hours=23, minutes=59)) == notify.THROTTLED
    assert key_problem(config, conn, T0 + timedelta(hours=24)) == notify.SENT
    assert len(box.sent) == 2
    assert box.sent[0][0] == "SubFlux stopped"
    assert "TMDB rejected the API key" in box.sent[0][1]


def test_fixed_problem_that_returns_notifies_at_once(config, conn, box):
    key_problem(config, conn, T0)
    notify.tmdb_key_ok(conn)
    assert banner_titles(conn) == []
    assert key_problem(config, conn, T0 + timedelta(hours=2)) == notify.SENT
    assert len(box.sent) == 2


def test_each_problem_has_its_own_throttle(config, conn, box):
    key_problem(config, conn, T0)
    assert notify.opensubtitles_vip_expired(config, conn, now=T0) == notify.SENT
    assert len(box.sent) == 2


def test_missing_and_rejected_key_texts(config, conn, box):
    notify.tmdb_key_problem(config, conn, missing=True, now=T0)
    (row,) = notify.active(conn)
    assert row["message"] == "SubFlux stopped: TMDB_API_KEY is not set"
    assert row["level"] == "error"
    assert "Add TMDB_API_KEY" in box.sent[0][1]
    assert "run" not in box.sent[0][0].lower() + box.sent[0][1].lower()


def test_no_urls_shows_banner_only(config, conn, box):
    config = replace(config, notify_urls=())
    assert key_problem(config, conn, T0) == notify.OFF
    assert box.sent == [] and banner_titles(conn) == ["SubFlux stopped: TMDB rejected the API key"]


# -- TMDB unreachable -------------------------------------------------------------

def test_unreachable_notifies_from_the_second_run_in_a_row(config, conn, box):
    assert notify.tmdb_unreachable(config, conn, 4, now=T0) == notify.QUIET
    assert banner_titles(conn) == ["TMDB couldn't be reached during the last run"]
    assert box.sent == []
    assert notify.tmdb_unreachable(config, conn, 3, now=T0 + timedelta(days=2)) == notify.SENT
    assert box.sent[0][0] == "SubFlux: TMDB unreachable"
    assert "2 times in a row. 3 new movies are waiting" in box.sent[0][1]
    assert "run" not in box.sent[0][1].lower()


def test_unreachable_streak_resets_when_tmdb_is_back(config, conn, box):
    notify.tmdb_unreachable(config, conn, 1, now=T0)
    notify.tmdb_reachable(conn)
    assert notify.tmdb_unreachable(config, conn, 1, now=T0 + timedelta(days=2)) == notify.QUIET
    assert box.sent == []
    (row,) = notify.active(conn)
    assert row["detail"] == "1 new movie was skipped. SubFlux tries it again at the next run."


# -- sending problems -------------------------------------------------------------

def test_failed_send_shows_a_banner_and_success_clears_it(config, conn, box):
    box.error = "A Connection error occurred."
    assert key_problem(config, conn, T0) == notify.FAILED
    assert "Notifications could not be sent" in banner_titles(conn)
    # not marked as sent, so the next check tries again
    box.error = None
    assert key_problem(config, conn, T0 + timedelta(minutes=5)) == notify.SENT
    assert banner_titles(conn) == ["SubFlux stopped: TMDB rejected the API key"]


def test_sender_crash_does_not_escape(config, conn, monkeypatch):
    def boom(*_):
        raise RuntimeError("bad plugin")
    monkeypatch.setattr(notify, "SENDER", boom)
    assert key_problem(config, conn, T0) == notify.FAILED


def test_test_notification(config, conn, box):
    assert notify.test(config, conn) == {"ok": True, "message": "Sent. Check your phone or wherever your notifications go."}
    box.error = "Unauthorized."
    result = notify.test(config, conn)
    assert result == {"ok": False, "message": "Not sent: Unauthorized."}
    assert notify.test(replace(config, notify_urls=()), conn)["ok"] is False


def test_apprise_rejects_an_invalid_address():
    error = notify.apprise_send(("not a url",), "t", "b")
    assert "not a valid notification address" in error


# -- failed copies -----------------------------------------------------------------

def failed_copy(conn, name, at, error="rsync: No space left on device", status="failed"):
    uid = conn.execute("INSERT INTO units (folder_name, location, state, title, year, created_at, updated_at) "
                       "VALUES (?, '!!!Ready', 'ready', ?, 2024, ?, ?)",
                       (name, name, at.isoformat(), at.isoformat())).lastrowid
    conn.execute("INSERT INTO copy_queue (unit_id, position, status, error, queued_at, finished_at) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (uid, uid, status, error, at.isoformat(), at.isoformat()))
    return uid


def test_failed_copy_waits_a_minute_then_notifies_once(config, conn, box):
    failed_copy(conn, "Marama", T0)
    assert notify.copy_failures(config, conn, now=T0 + timedelta(seconds=30)) is None
    assert notify.copy_failures(config, conn, now=T0 + timedelta(seconds=61)) == notify.SENT
    assert box.sent == [("SubFlux: copy failed",
                         "Marama (2024): rsync: No space left on device. Try again from the dashboard.")]
    assert notify.copy_failures(config, conn, now=T0 + timedelta(minutes=5)) is None
    assert len(box.sent) == 1


def test_failures_close_together_go_out_as_one(config, conn, box):
    failed_copy(conn, "A", T0)
    failed_copy(conn, "B", T0 + timedelta(seconds=40))
    assert notify.copy_failures(config, conn, now=T0 + timedelta(seconds=70)) is None   # B is too recent
    assert notify.copy_failures(config, conn, now=T0 + timedelta(seconds=101)) == notify.SENT
    (title, body), = box.sent
    assert title == "SubFlux: 2 copies failed"
    assert body.splitlines()[0].startswith("A (2024):") and body.splitlines()[1].startswith("B (2024):")


def test_collisions_are_not_notified(config, conn, box):
    failed_copy(conn, "C", T0, error="Movies already has a folder named C.", status="collision")
    assert notify.copy_failures(config, conn, now=T0 + timedelta(minutes=5)) is None
    assert box.sent == []


def test_retried_copy_that_fails_again_is_notified_again(config, conn, box):
    uid = failed_copy(conn, "D", T0)
    notify.copy_failures(config, conn, now=T0 + timedelta(minutes=2))
    later = T0 + timedelta(minutes=10)
    conn.execute("UPDATE copy_queue SET notified_at = NULL, finished_at = ? WHERE unit_id = ?",
                 (later.isoformat(), uid))      # what retry() + a new failure leave behind
    assert notify.copy_failures(config, conn, now=later + timedelta(minutes=2)) == notify.SENT
    assert len(box.sent) == 2
