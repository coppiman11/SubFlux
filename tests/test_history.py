"""History retention (SPEC §10 History; chunk 12)."""
from datetime import datetime, timedelta, timezone

from subflux import history
from test_search import conn, config  # noqa: F401  (fixtures)

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
OLD = (NOW - timedelta(days=200)).isoformat()
RECENT = (NOW - timedelta(days=10)).isoformat()


def unit(conn, name, state, location=""):
    return conn.execute("INSERT INTO units (folder_name, location, state, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)", (name, location, state, OLD, OLD)).lastrowid


def event(conn, uid, at):
    conn.execute("INSERT INTO events (unit_id, at, kind, message) VALUES (?, ?, 'search', 'x')", (uid, at))


def candidate(conn, uid, at, winner=0):
    conn.execute("INSERT INTO candidates (unit_id, source, original_name, class, text_hash, is_winner, created_at) "
                 "VALUES (?, 'collection', 'a.srt', 'unknown', 'h', ?, ?)", (uid, winner, at))


def count(conn, table, uid):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE unit_id = ?", (uid,)).fetchone()[0]


def test_old_history_trimmed_recent_kept(config, conn):
    uid = unit(conn, "Done.Movie", "to_review", "!!!to review")
    event(conn, uid, OLD)
    event(conn, uid, RECENT)
    candidate(conn, uid, OLD)
    candidate(conn, uid, OLD, winner=1)       # the chosen sub is kept
    history.trim(config, conn, NOW)
    assert (count(conn, "events", uid), count(conn, "candidates", uid)) == (1, 1)
    assert conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 1   # the entry stays


def test_still_searching_keeps_everything(config, conn):
    uid = unit(conn, "Rare.Movie", "searching")
    event(conn, uid, OLD)
    candidate(conn, uid, OLD)
    history.trim(config, conn, NOW)
    assert (count(conn, "events", uid), count(conn, "candidates", uid)) == (1, 1)


def test_gone_entry_removed_once_its_history_has_aged_out(config, conn):
    old = unit(conn, "Old.Gone", "gone", "gone")
    event(conn, old, OLD)
    fresh = unit(conn, "Fresh.Gone", "gone", "gone")
    event(conn, fresh, RECENT)
    history.trim(config, conn, NOW)
    names = [r[0] for r in conn.execute("SELECT folder_name FROM units")]
    assert names == ["Fresh.Gone"]
