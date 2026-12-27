"""Container entry point.

    python -m subflux                    service: prepare, start the dashboard on
                                         DASHBOARD_PORT, then run on SCHEDULE_CRON
    python -m subflux run                one run now, then exit (test lab)
    python -m subflux tmdb-names FILE    TMDB lookup for every folder name in FILE
                                         (one per line, e.g. `ls -1` output); reads only
    python -m subflux collection-check FOLDERS SUBS
                                         collection matches for every folder name, from
                                         a listing of /subs (test lab round 2); reads only
    python -m subflux scores             every subtitle tried in the latest search of each
                                         movie: score, engine gap, result (threshold tuning)
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from subflux import __version__, candidates, db, scanner, schedule, tmdb
from subflux.config import ConfigError, load_config
from subflux.fsops import FileOps
from subflux.logs import setup_logging

log = logging.getLogger("subflux")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    setup_logging()
    log.info("SubFlux %s starting (uid=%s gid=%s umask=%04o)",
             __version__, os.getuid(), os.getgid(), _current_umask())
    try:
        config = load_config()
    except ConfigError as exc:
        log.error("Settings problem: %s. Fix it in the container settings and restart.", exc)
        return 1
    for key, value in config.describe().items():
        log.info("  %s = %s", key, value)
    if config.dry_run:
        log.info("DRY RUN is on: nothing in your folders will be written, moved or deleted")

    for path in (config.config_dir, config.logs_dir, config.work_dir):
        path.mkdir(parents=True, exist_ok=True)
    conn = db.connect(config.db_path)
    log.info("Database ready (schema version %s)", db.schema_version(conn))
    ops = FileOps.from_config(config)
    scanner.ensure_extras_file(config, ops)
    candidates.ensure_signals_file(config.config_dir, ops)
    scanner.ensure_status_dirs(config, ops)
    log.info("Ignored folders: %s", ", ".join(scanner.get_ignored_folders(conn, config)) or "none")

    if argv[:1] == ["run"]:
        from subflux.run import run_once
        result = run_once(config, conn, "manual")
        conn.close()
        return 0 if result.status == "done" else 1
    if argv[:1] == ["scores"]:
        return scores(conn)
    if argv[:1] == ["tmdb-names"] and len(argv) == 2:
        return tmdb_names(config, conn, Path(argv[1]))
    if argv[:1] == ["collection-check"] and len(argv) == 3:
        return collection_check(config, conn, Path(argv[1]), Path(argv[2]))
    if argv:
        log.error("Unknown command: %s", " ".join(argv))
        return 2

    try:
        cron = schedule.parse(config.schedule_cron)
    except schedule.CronError as exc:
        log.error("SCHEDULE_CRON: %s. Fix it in the container settings and restart.", exc)
        return 1
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    serve(config, conn, cron, stop)
    conn.close()
    log.info("SubFlux stopping")
    return 0


def start_run_now(config):
    """The dashboard's Run now: one run in the background, with its own
    database connection. "busy" when a run is already going."""
    from subflux.run import run_once
    if schedule.is_running(config.config_dir):
        return "busy"

    def work():
        conn = db.connect(config.db_path)
        try:
            run_once(config, conn, "manual")
        except Exception:
            log.exception("The run started from the dashboard failed")
        finally:
            conn.close()
    threading.Thread(target=work, name="run-now", daemon=True).start()
    return "started"


def check_tmdb_key(config, client=None) -> None:
    """At startup (SPEC §9), in the background so the dashboard is up at once:
    a missing or rejected key shows the banner and notifies; a valid one
    clears it. An unreachable TMDB changes nothing here."""
    from subflux import notify
    conn = db.connect(config.db_path)
    client = client or tmdb.Client(config.tmdb_api_key)
    try:
        client.validate()
        notify.tmdb_key_ok(conn)
        log.info("TMDB key works")
    except tmdb.TmdbKeyRejected as exc:
        log.error("%s. No new movies are checked until it is fixed.", exc)
        notify.tmdb_key_problem(config, conn, missing=not client.key)
    except tmdb.TmdbUnavailable as exc:
        log.warning("%s; checking again before the next run", exc)
    except Exception:
        log.exception("Checking the TMDB key failed")
    finally:
        conn.close()


def check_opensubtitles(config) -> None:
    """At startup, in the background: the OpenSubtitles.com login and account
    state for Settings and the banners (Decisions log 2026-12-21)."""
    from subflux import online
    conn = db.connect(config.db_path)
    try:
        online.check_account(config, conn)
    finally:
        conn.close()


def serve(config, conn, cron, stop: threading.Event) -> None:
    """Start the dashboard, then wait for each scheduled time (container
    local time, TZ) and run."""
    from subflux.copyqueue import Worker
    from subflux.dashboard import Dashboard
    try:
        dashboard = Dashboard(config, lambda: start_run_now(config)).start()
    except OSError as exc:
        log.error("The dashboard could not start on port %s: %s", config.dashboard_port, exc)
        dashboard = None
    copier = Worker(config).start()     # the copy queue (chunk 15); resumes an interrupted copy
    threading.Thread(target=check_tmdb_key, args=(config,), name="tmdb-check", daemon=True).start()
    threading.Thread(target=check_opensubtitles, args=(config,), name="opensubtitles-check", daemon=True).start()
    try:
        _schedule_loop(config, conn, cron, stop)
    finally:
        copier.stop()
        if dashboard is not None:
            dashboard.stop()


def _schedule_loop(config, conn, cron, stop: threading.Event) -> None:
    from datetime import datetime
    from subflux.run import run_once
    while not stop.is_set():
        due = schedule.next_run(cron, datetime.now())
        log.info("Next run: %s", due.strftime("%Y-%m-%d %H:%M"))
        while not stop.is_set() and datetime.now() < due:
            stop.wait(min(30.0, max(0.0, (due - datetime.now()).total_seconds())))
        if stop.is_set():
            break
        try:
            run_once(config, conn, "schedule")
        except Exception:
            log.exception("The scheduled run failed; trying again at the next scheduled time")


def tmdb_names(config, conn, listing: Path) -> int:
    """Print the TMDB result for every folder name in a listing (test lab round 1).
    No running time is known here, so some names come out ambiguous that a
    real run would settle."""
    from subflux.run import parse_name
    client = tmdb.Client(config.tmdb_api_key)
    try:
        client.validate()
    except tmdb.TmdbError as exc:
        log.error("%s", exc)
        return 1
    names = [line.strip() for line in listing.read_text(encoding="utf-8-sig").splitlines()]  # -sig: PowerShell BOM
    ignored = scanner.get_ignored_folders(conn, config)
    names = [n for n in names if n and not n.startswith(("#", "!!!", ".")) and not scanner.is_ignored(n, ignored)]
    counts = {tmdb.MATCH: 0, tmdb.AMBIGUOUS: 0, tmdb.NONE: 0}
    lines = []
    for name in names:
        titles, year = parse_name(name)
        title = " / ".join(titles)
        r = tmdb.lookup(client, conn, name, titles, year)
        counts[r.status] += 1
        if r.movie:
            m = r.movie
            extra = ", ".join(x for x in ("animation" if m.is_animation else "",
                                          "silent" if m.is_silent else "",
                                          f"lang {m.original_language}") if x)
            lines.append(f"MATCH      {name}\n           -> {m.title} ({m.year}) [{extra}] {m.tmdb_url}")
        elif r.candidates:
            lines.append(f"AMBIGUOUS  {name}  (parsed: {title} {year or ''})")
            for c in r.candidates:
                lines.append(f"           ?  {c.title} ({c.year}, {c.runtime or '?'} min) {c.tmdb_url}")
        else:
            lines.append(f"NONE       {name}  (parsed: {title} {year or ''})")
    print("\n".join(lines))
    print(f"\n{len(names)} names: {counts[tmdb.MATCH]} matched, "
          f"{counts[tmdb.AMBIGUOUS]} ambiguous, {counts[tmdb.NONE]} not found")
    return 0


def _read_listing(path: Path) -> list[str]:
    lines = [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def collection_check(config, conn, folders: Path, subs: Path) -> int:
    """For every folder name, the collection files that would be candidates."""
    from subflux import collection
    from subflux.names import parse_release
    if config.tmdb_api_key:
        client = tmdb.Client(config.tmdb_api_key)
        try:
            client.validate()
        except tmdb.TmdbError as exc:
            log.error("%s", exc)
            return 1
    else:   # no key: TMDB results already cached in the database only
        log.info("No TMDB key: using cached TMDB results only")

        def offline(path, params):
            raise tmdb.TmdbUnavailable("offline")
        client = tmdb.Client("offline", offline)
    index = db.connect(":memory:")
    log.info("Reading %s ...", subs.name)
    n = collection.index_names(index, _read_listing(subs))
    episodes = index.execute("SELECT COUNT(*) FROM subs_index WHERE is_episode = 1").fetchone()[0]
    ignored = scanner.get_ignored_folders(conn, config)
    names = [x for x in _read_listing(folders)
             if not x.startswith(("!!!", ".")) and not scanner.is_ignored(x, ignored)]
    by_priority = {p: 0 for p in collection.PRIORITY_TEXT}
    none = 0
    lines = []
    for name in names:
        release = parse_release(name)
        try:
            movies = tmdb.lookup(client, conn, name, release.titles, release.year).search_movies
        except tmdb.TmdbUnavailable:
            movies = []
        matches = collection.find(index, Path("/subs"), release, movies)
        if not matches:
            none += 1
            lines.append(f"NONE   {name}")
            continue
        by_priority[matches[0].priority] += 1
        lines.append(f"{len(matches):>4}   {name}")
        for m in matches[:5]:
            lines.append(f"         {m.priority} {m.rel_path}")
        if len(matches) > 5:
            lines.append(f"         ... {len(matches) - 5} more")
    print("\n".join(lines))
    print(f"\n{n} collection files ({episodes} TV episodes, never matched). {len(names)} folders:")
    for p, text in collection.PRIORITY_TEXT.items():
        print(f"  {by_priority[p]:>4}  best match is {p}: {text}")
    print(f"  {none:>4}  no match in the collection")
    return 0


def scores(conn) -> int:
    """Every candidate of each unit's latest search, for tuning SCORE_THRESHOLD
    and DISAGREE_TOLERANCE_SEC (test lab round 3)."""
    units = conn.execute(
        "SELECT u.id, u.folder_name, u.state, u.result FROM units u "
        "WHERE EXISTS (SELECT 1 FROM candidates c WHERE c.unit_id = u.id) ORDER BY u.folder_name").fetchall()
    for u in units:
        print(f"{u['folder_name']}\n    {u['state']} ({u['result']})")
        last = conn.execute("SELECT MAX(run_id) FROM candidates WHERE unit_id = ?", (u["id"],)).fetchone()[0]
        for c in conn.execute("SELECT * FROM candidates WHERE unit_id = ? AND run_id = ? ORDER BY rank",
                              (u["id"], last)):
            score = "  n/a" if c["score"] is None else f"{c['score']:5.0%}"
            gap = "   n/a" if c["gap"] is None else f"{c['gap']:5.2f}s"
            engines = ""
            if c["sync_data"]:
                data = json.loads(c["sync_data"])
                engines = ", ".join(_engine(a) for a in data["attempts"])
                if data.get("reference", "text") != "text":
                    engines += f" (against the {data['reference']})"
                problems = (data.get("fit") or {}).get("problems") or []
            else:
                problems = []
            mark = "*" if c["is_winner"] else " "
            print(f"  {mark} {score}  gap {gap}  {c['result']:<18} {c['source']:<10} {c['original_name']}")
            if engines:
                print(f"{'':12}engines: {engines}")
            for p in problems:
                print(f"{'':12}poor fit {_clock(p['start'])}-{_clock(p['end'])}, lines {p['first_line']}-"
                      f"{p['last_line']}, {p['score']:.0%}")
    if not units:
        print("No subtitles tried yet.")
    return 0


def _engine(attempt: dict) -> str:
    if attempt["score"] is None:
        return f"{attempt['engine']} failed"
    if attempt["engine"] == "ffsubsync audio":      # ffsubsync's own score, not a percentage
        return f"{attempt['engine']} {attempt['score']:.1f}"
    return f"{attempt['engine']} {attempt['score']:.0%}"


def _clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:d}:{s // 60 % 60:02d}:{s % 60:02d}"


def _current_umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


if __name__ == "__main__":
    raise SystemExit(main())
