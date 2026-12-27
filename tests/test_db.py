from subflux import db


def test_new_database_gets_full_schema(tmp_path):
    conn = db.connect(tmp_path / "subflux.db")
    assert db.schema_version(conn) == len(db.MIGRATIONS)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"units", "events", "candidates", "rejected", "runs", "settings",
            "tmdb_cache", "subs_index", "copy_queue", "notices"} <= tables


def test_reopening_does_not_migrate_again(tmp_path):
    path = tmp_path / "subflux.db"
    conn = db.connect(path)
    conn.execute("INSERT INTO settings (key, value) VALUES ('k', '1')")
    conn.close()
    conn = db.connect(path)
    assert conn.execute("SELECT value FROM settings WHERE key='k'").fetchone()[0] == "1"


def test_newer_database_is_refused(tmp_path):
    path = tmp_path / "subflux.db"
    db.connect(path).execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")
    try:
        db.connect(path)
    except RuntimeError as exc:
        assert "newer" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_database_files_follow_umask(tmp_path):
    import os
    old = os.umask(0)
    try:
        db.connect(tmp_path / "subflux.db").close()
    finally:
        os.umask(old)
    assert (tmp_path / "subflux.db").stat().st_mode & 0o777 == 0o666
