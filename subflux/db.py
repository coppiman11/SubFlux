"""SQLite state (SPEC §3: /config/subflux.db).

The schema is versioned with SQLite's user_version. To change it, append a
new entry to MIGRATIONS; never edit an entry that has shipped.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    -- One row per processing unit (release folder) SubFlux has seen.
    CREATE TABLE units (
        id              INTEGER PRIMARY KEY,
        folder_name     TEXT NOT NULL,          -- release folder name
        location        TEXT NOT NULL,          -- '' for /unforged, else the !!! folder name; 'gone'
        moved_by_subflux INTEGER NOT NULL DEFAULT 0,
        state           TEXT NOT NULL,          -- new, skipped, searching, ready, to_review, attention, needs_dub, collision, gone
        reason          TEXT,                   -- shown on the dashboard
        mkv_name        TEXT,
        title           TEXT,
        year            INTEGER,
        tmdb_id         INTEGER,
        is_animation    INTEGER,                -- 1, 0, NULL = unknown
        has_greek_dub   INTEGER,
        is_silent       INTEGER,
        search_since    TEXT,                   -- ISO dates
        attempts        INTEGER NOT NULL DEFAULT 0,
        last_attempt    TEXT,
        retry_after     TEXT,                   -- "Retry in 30 days"
        synced_year     INTEGER,                -- for /subs-out/<year>/
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    );
    CREATE INDEX units_folder ON units (folder_name, location);

    -- Event history per unit (SPEC §10 History).
    CREATE TABLE events (
        id          INTEGER PRIMARY KEY,
        unit_id     INTEGER NOT NULL REFERENCES units(id) ON DELETE CASCADE,
        run_id      INTEGER REFERENCES runs(id),
        at          TEXT NOT NULL,
        kind        TEXT NOT NULL,              -- search, candidate, move, action, ...
        message     TEXT NOT NULL,
        data        TEXT                        -- JSON details
    );
    CREATE INDEX events_unit ON events (unit_id, at);

    -- Every candidate tried for a unit, with where it came from and its score.
    CREATE TABLE candidates (
        id              INTEGER PRIMARY KEY,
        unit_id         INTEGER NOT NULL REFERENCES units(id) ON DELETE CASCADE,
        run_id          INTEGER REFERENCES runs(id),
        source          TEXT NOT NULL,          -- folder, collection, subs4free, opensubtitles, podnapisi
        original_name   TEXT NOT NULL,
        source_path     TEXT,                   -- collection path
        page_url        TEXT,                   -- online page
        release_name    TEXT,
        class           TEXT NOT NULL,          -- official, unknown
        class_signal    TEXT,
        text_hash       TEXT NOT NULL,
        encoding        TEXT,
        sync_method     TEXT,
        score           REAL,
        is_winner       INTEGER NOT NULL DEFAULT 0,
        name_in_folder  TEXT,
        change_summary  TEXT,                   -- JSON
        created_at      TEXT NOT NULL
    );
    CREATE INDEX candidates_unit ON candidates (unit_id);

    -- Candidates the author rejected for a movie (Retry in 30 days, Search again).
    CREATE TABLE rejected (
        movie_key   TEXT NOT NULL,              -- tmdb id, or normalized title+year
        text_hash   TEXT NOT NULL,
        rejected_at TEXT NOT NULL,
        PRIMARY KEY (movie_key, text_hash)
    );

    -- One row per run.
    CREATE TABLE runs (
        id          INTEGER PRIMARY KEY,
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        trigger     TEXT NOT NULL,              -- schedule, manual
        dry_run     INTEGER NOT NULL,
        status      TEXT NOT NULL,              -- running, done, failed, blocked
        summary     TEXT
    );

    -- Key/value settings edited from the dashboard (e.g. ignored folders).
    CREATE TABLE settings (
        key     TEXT PRIMARY KEY,
        value   TEXT NOT NULL                   -- JSON
    );

    -- TMDB lookup per parsed title+year (SPEC §7).
    CREATE TABLE tmdb_cache (
        lookup_key  TEXT PRIMARY KEY,
        data        TEXT NOT NULL,              -- JSON, or 'null' for no match
        fetched_at  TEXT NOT NULL
    );

    -- Index of the /subs collection, refreshed by mtime (SPEC §7).
    CREATE TABLE subs_index (
        path        TEXT PRIMARY KEY,
        mtime       REAL NOT NULL,
        size        INTEGER NOT NULL,
        title_key   TEXT,                       -- normalized title
        year        INTEGER,
        release_group TEXT,
        source      TEXT,
        text_hash   TEXT
    );
    CREATE INDEX subs_index_title ON subs_index (title_key, year);

    -- Copy queue to /movies (SPEC §10).
    CREATE TABLE copy_queue (
        id          INTEGER PRIMARY KEY,
        unit_id     INTEGER NOT NULL REFERENCES units(id),
        position    INTEGER NOT NULL,
        status      TEXT NOT NULL,              -- queued, copying, copied, failed, collision
        bytes_total INTEGER,
        bytes_done  INTEGER,
        error       TEXT,
        queued_at   TEXT NOT NULL,
        finished_at TEXT
    );

    -- Last time each problem notification was sent (once a day, SPEC §8, §9).
    CREATE TABLE notices (
        key         TEXT PRIMARY KEY,
        active      INTEGER NOT NULL,
        message     TEXT,
        last_sent   TEXT
    );
    """,
    # 2: the author's TMDB pick per release folder (Decisions log 2026-12-13).
    # tmdb_cache keys are 'release:<folder>' and 'movie:<id>' from here on.
    """
    CREATE TABLE tmdb_picks (
        folder_name TEXT PRIMARY KEY,           -- release folder name; survives moves
        tmdb_id     INTEGER NOT NULL,
        picked_at   TEXT NOT NULL
    );
    """,
    # 3: lookup and track facts per unit, for routing and the dashboard (chunk 5)
    """
    ALTER TABLE units ADD COLUMN original_language TEXT;
    ALTER TABLE units ADD COLUMN has_greek_subs INTEGER;
    ALTER TABLE units ADD COLUMN tmdb_status TEXT;     -- match, ambiguous, none
    ALTER TABLE units ADD COLUMN tmdb_data TEXT;       -- JSON Lookup, incl. candidates for the picker
    """,
    # 4: collection index details (chunk 7). A file can carry several titles
    # (AKA names, guessit misreads), so its title keys get their own table.
    """
    ALTER TABLE subs_index ADD COLUMN is_episode INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE subs_index ADD COLUMN parsed TEXT;     -- JSON: titles, year, group, source
    CREATE TABLE subs_keys (
        path        TEXT NOT NULL REFERENCES subs_index(path) ON DELETE CASCADE,
        title_key   TEXT NOT NULL,
        PRIMARY KEY (path, title_key)
    );
    CREATE INDEX subs_keys_title ON subs_keys (title_key);
    """,
    # 5: the candidate loop (chunk 10). Per candidate: its place in the
    # ranking, sync details (engine scores, gap, what changed, where it fits).
    # Per unit: the result code and the .el.srt SubFlux wrote.
    """
    ALTER TABLE candidates ADD COLUMN rank INTEGER;
    ALTER TABLE candidates ADD COLUMN match_priority INTEGER;
    ALTER TABLE candidates ADD COLUMN archive_member TEXT;
    ALTER TABLE candidates ADD COLUMN result TEXT;          -- passed, low_score, engines_disagreed, split_sync, sync_failed, not_synced
    ALTER TABLE candidates ADD COLUMN gap REAL;
    ALTER TABLE candidates ADD COLUMN sync_data TEXT;       -- JSON SyncResult.to_dict (incl. "fit")
    ALTER TABLE units ADD COLUMN result TEXT;               -- the search result code, for the dashboard
    ALTER TABLE units ADD COLUMN el_srt TEXT;               -- the .el.srt SubFlux wrote, relative to the unit
    """,
    # 6: manual moves and saving to the collection (chunk 12).
    """
    ALTER TABLE units ADD COLUMN approved_at TEXT;          -- Approve, or a drag to !!!Ready
    ALTER TABLE units ADD COLUMN saved_path TEXT;           -- the copy saved to /subs-out, relative to it
    ALTER TABLE units ADD COLUMN el_by_subflux INTEGER NOT NULL DEFAULT 1;  -- 0: a release .el.srt left as is
    ALTER TABLE subs_index ADD COLUMN hashed INTEGER NOT NULL DEFAULT 0;     -- subs_content filled
    -- Content fingerprints of collection files (words and timings), for the
    -- duplicate check when saving (Decisions log 2026-12-18). Archives give one row per sub.
    CREATE TABLE subs_content (
        path        TEXT NOT NULL,
        file_hash   TEXT NOT NULL,
        PRIMARY KEY (path, file_hash)
    );
    CREATE INDEX subs_content_hash ON subs_content (file_hash);
    """,
    # 7: dashboard actions (chunk 14). The hash of the .el.srt as SubFlux wrote
    # it, so Retry can warn that the author's edits would be deleted.
    """
    ALTER TABLE units ADD COLUMN el_hash TEXT;
    """,
    # 8: the copy queue (chunk 15). dest_created: SubFlux made the /movies
    # folder itself, so a retry resumes into it instead of calling it a
    # collision. notified_at: a failed copy was notified (chunk 16).
    """
    ALTER TABLE copy_queue ADD COLUMN dest_created INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE copy_queue ADD COLUMN started_at TEXT;
    ALTER TABLE copy_queue ADD COLUMN notified_at TEXT;
    CREATE INDEX copy_queue_unit ON copy_queue (unit_id);
    """,
    # 9: notifications (chunk 16). The banner text, its level, and how many
    # runs in a row the problem was seen (TMDB unreachable notifies from 2).
    """
    ALTER TABLE notices ADD COLUMN detail TEXT;
    ALTER TABLE notices ADD COLUMN level TEXT NOT NULL DEFAULT 'warning';
    ALTER TABLE notices ADD COLUMN streak INTEGER NOT NULL DEFAULT 0;
    """,
]


def connect(path: Path | str) -> sqlite3.Connection:
    """Open the database and bring its schema up to date."""
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # dashboard reads while a run writes
    migrate(conn)
    _open_permissions(Path(path))
    return conn


def _open_permissions(path: Path) -> None:
    """SQLite creates its files 0644 whatever the umask. Apply the umask
    instead, so the files stay editable over SMB like everything else."""
    umask = os.umask(0)
    os.umask(umask)
    for p in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            if p.exists():
                os.chmod(p, 0o666 & ~umask)
        except PermissionError:
            pass  # not our file (e.g. created by root before); leave it


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> None:
    current = schema_version(conn)
    if current > len(MIGRATIONS):
        raise RuntimeError(
            f"Database schema version {current} is newer than this SubFlux "
            f"({len(MIGRATIONS)}). Update SubFlux."
        )
    for version in range(current + 1, len(MIGRATIONS) + 1):
        conn.execute("BEGIN")
        try:
            for statement in _split(MIGRATIONS[version - 1]):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _split(script: str) -> list[str]:
    """Split a migration into statements (no semicolons inside strings)."""
    lines = [line.split("--", 1)[0] for line in script.splitlines()]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]
