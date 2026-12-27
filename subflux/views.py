"""What the dashboard shows (SPEC §10), built from the database.

Pure reads: every function takes a connection and returns plain dicts and
lists, ready for JSON. The dashboard server (dashboard.py) only serves them.
"""
from __future__ import annotations

import json
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Optional

from subflux import copyqueue, notify, schedule
from subflux.config import Config

# Main list groups, in page order.
YOU, ATTENTION, REVIEW, DUB, READY = "you", "attention", "to_review", "needs_dub", "ready"
GROUP_FOR_STATE = {
    "skipped": YOU, "collision": YOU, "error": YOU,
    "attention": ATTENTION, "to_review": REVIEW, "needs_dub": DUB, "ready": READY,
}
GROUPS = [
    (YOU, "Needs you", "SubFlux stopped and is waiting for you: a folder it skipped, "
                       "a name collision, an error, or a movie TMDB was unsure about."),
    (ATTENTION, "Needs attention", "Synced, but a check failed. Review the sub, then approve or retry."),
    (REVIEW, "To review", "Synced and passed. Check it in Subtitle Edit, then approve."),
    (DUB, "Needs dub", "Animation without a Greek dub. Add a dubbed version to the folder, then mark it done."),
    (READY, "Ready", "Approved. Copy to Movies when you want it there."),
]
SKIP_TEXT = {
    "not_single_movie": ("Skipped: not a single movie",
                         "This folder has several videos or looks like a TV show, so SubFlux left it alone."),
    "no_mkv": ("Skipped: no MKV", "No MKV file found in this folder, so SubFlux left it alone."),
}
SOURCE_LABEL = {
    "folder": "Already in the folder", "collection": "Collection", "subs4free": "Subs4Free",
    "opensubtitles": "OpenSubtitles.com", "podnapisi": "Podnapisi",
}
CLASS_LABEL = {"official": "Official/SubRip", "unknown": "Unknown"}
RESULT_LABEL = {
    "passed": "Passed", "low_score": "Low score", "engines_disagreed": "Engines disagreed",
    "split_sync": "Split sync", "sync_failed": "Sync failed", "not_synced": "Not synced",
    "in_sync": "Already in sync", "audio_only": "Audio only",
}
REFERENCE_LABEL = {
    "text": "timed against a text subtitle track",
    "image": "timed against image subtitles",
    "audio": "timed against the audio",
}
HOST_SUBS = "/mnt/user/subs"        # what /subs is on the server (SPEC §3)
OLD_SEARCH_DAYS = 183               # "searching for more than 6 months"


# -- small helpers ------------------------------------------------------------------


def web_link(url):
    """A link from an online source, only if it is a plain web address (security
    audit 2026-12-27: a hacked source must not plant a javascript: link)."""
    if isinstance(url, str) and url.lower().startswith(("https://", "http://")):
        return url
    return None

def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def when(ts, now: Optional[datetime] = None) -> str:
    """'Thu 18 Dec at 03:00' in local time; the year only when it isn't this year."""
    dt = ts if isinstance(ts, datetime) else _parse(ts)
    if dt is None:
        return ""
    local = dt.astimezone() if dt.tzinfo else dt
    now = (now or datetime.now()).astimezone()
    day = f"{local:%a} {local.day} {local:%b}" + (f" {local.year}" if local.year != now.year else "")
    return f"{day} at {local:%H:%M}"


def short_date(ts) -> str:
    """'2 Apr 2026'."""
    dt = ts if isinstance(ts, datetime) else _parse(ts)
    if dt is None:
        return ""
    local = dt.astimezone()
    return f"{local.day} {local:%b %Y}"


def clock(seconds: Optional[float]) -> str:
    """1:41:00, or 41:10 under an hour."""
    if seconds is None:
        return ""
    s = int(round(seconds))
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def runtime_text(minutes: Optional[int]) -> str:
    if not minutes:
        return ""
    h, m = divmod(int(minutes), 60)
    return f"{h} h {m} min" if h else f"{m} min"


def percent(score: Optional[float]) -> Optional[str]:
    return None if score is None else f"{score:.0%}"


def _json(text: Optional[str]):
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def windows_share(config: Config) -> str:
    """'\\\\crucible' from SMB_ROOT ('\\\\crucible\\unforged')."""
    parts = [p for p in config.smb_root.split("\\") if p]
    return "\\\\" + parts[0] if parts else ""


def movie_link(tmdb_data: Optional[dict]) -> Optional[dict]:
    """IMDb page when TMDB knows the IMDb id, else the TMDB page."""
    movie = (tmdb_data or {}).get("movie")
    if not movie:
        return None
    if movie.get("imdb_id"):
        return {"url": f"https://www.imdb.com/title/{movie['imdb_id']}/", "site": "IMDb"}
    return {"url": f"https://www.themoviedb.org/movie/{movie['tmdb_id']}", "site": "TMDB"}


def _pick_option(m: dict) -> dict:
    return {"tmdb_id": m.get("tmdb_id"), "title": m.get("title"), "year": m.get("year"),
            "runtime": runtime_text(m.get("runtime")),
            "original_title": m.get("original_title") if m.get("original_title") != m.get("title") else None,
            "url": f"https://www.themoviedb.org/movie/{m['tmdb_id']}"}


# -- status area --------------------------------------------------------------------

def status(config: Config, conn: sqlite3.Connection, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    running_text = schedule.current_status(config.config_dir, conn)
    running = running_text is not None
    try:
        due = schedule.next_run(schedule.parse(config.schedule_cron), now)
        next_label = when(due.astimezone(), now)
    except schedule.CronError:
        next_label = None

    last = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    last_run = crashed = limit_note = None
    banners = []
    if config.dry_run:
        banners.append({"level": "warning", "title": "Dry run",
                        "text": "Nothing is moved or written. The dashboard shows what SubFlux would do. "
                                "Set DRY_RUN=0 to run for real."})
    if last is not None:
        summary = _json(last["summary"]) or {}
        if last["status"] == "running" and not running:
            crashed = (f"The last run, started {when(last['started_at'], now)}, stopped before it finished. "
                       f"Details are in the log in /config/logs.")
        elif last["status"] == "failed":
            crashed = f"The last run failed {when(last['started_at'], now)}: {summary.get('message', '')}".strip()
        if last["status"] in ("done", "blocked"):
            counts = {k: v for k, v in summary.items()
                      if k != "message" and isinstance(v, int) and not isinstance(v, bool)}
            checked = sum(counts.values())
            moved = sum(counts.get(k, 0) for k in ("ready", "to_review", "attention", "needs_dub"))
            text = f"Last run {when(last['started_at'], now)}"
            if last["status"] == "done":
                text += f": {checked} {'movie' if checked == 1 else 'movies'} checked, {moved} moved."
                if summary.get("opensubtitles_limit"):
                    limit_note = "OpenSubtitles daily limit reached; continues at the next run."
            else:       # the reason is in the TMDB key banner (chunk 16)
                text += " did not go ahead."
            last_run = text
    # Problems (SPEC §9, §11): the TMDB key, TMDB unreachable, OpenSubtitles,
    # Subs4Free, notifications that could not be sent. Errors first.
    for n in notify.active(conn):
        banners.append({"level": n["level"] or "warning", "title": n["message"] or n["key"], "text": n["detail"] or "",
                        "dismiss": n["key"] if n["key"] in notify.DISMISSIBLE else None})
    if next_label is None:
        next_text = "SCHEDULE_CRON is not valid, so no run is scheduled."
    elif notify.is_active(conn, notify.TMDB_KEY):
        next_text = f"Next run {next_label}, if the TMDB key works by then."
    else:
        next_text = f"Next run {next_label}."

    queue = copyqueue.summary(config, conn)

    return {
        "running": running,
        "line": running_text or "Idle",
        "sub": ("Buttons that move folders are paused until the run ends. Copy to Movies still works."
                if running else " ".join(x for x in (next_text, last_run, limit_note) if x)),
        "crashed": crashed if not running else None,
        "banners": banners,
        "dry_run": config.dry_run,
        "retry_days": config.retry_days,
        "searching": searching_count(conn, now),
        "queue": queue,
    }


# -- main list ----------------------------------------------------------------------

def _waiting(row: sqlite3.Row, now: datetime) -> bool:
    """Waiting out "Retry in 30 days": hidden everywhere until then."""
    after = _parse(row["retry_after"])
    return after is not None and after > now.astimezone(timezone.utc)


def _ambiguous_options(row: sqlite3.Row) -> Optional[list]:
    if row["tmdb_status"] != "ambiguous":
        return None
    data = _json(row["tmdb_data"]) or {}
    return [_pick_option(c) for c in data.get("candidates", [])] or None


def entries(config: Config, conn: sqlite3.Connection, now: Optional[datetime] = None) -> list[dict]:
    """The main list: one dict per group (in page order), each with its entries."""
    now = now or datetime.now()
    copies = copyqueue.unit_states(conn)
    grouped: dict[str, list] = {key: [] for key, _, _ in GROUPS}
    for row in conn.execute("SELECT * FROM units ORDER BY updated_at DESC, id DESC"):
        if _waiting(row, now):
            continue
        options = _ambiguous_options(row)
        group = GROUP_FOR_STATE.get(row["state"])
        if options and row["state"] in ("searching", "attention", "to_review", "needs_dub", "ready"):
            group = YOU             # a decision is needed first
        if group is None:
            continue                # searching, new, moved back, gone
        grouped[group].append(entry(config, row, options, copies.get(row["id"])))
    out = []
    for key, title, desc in GROUPS:
        items = grouped[key]
        out.append({"key": key, "title": title, "desc": desc, "entries": items,
                    "collapsed": key == READY and bool(items) and all(e["copied"] for e in items)})
    return out


def entry(config: Config, row: sqlite3.Row, options: Optional[list] = None,
          copy: Optional[dict] = None) -> dict:
    data = _json(row["tmdb_data"])
    state = row["state"]
    skip = SKIP_TEXT.get(row["reason"] or "") if state == "skipped" else None
    flags = []
    if state not in ("skipped", "collision"):
        if row["is_animation"] is not None or row["tmdb_status"]:
            flags.append({"label": {1: "Animation", 0: "Animation: no"}.get(row["is_animation"], "Animation: unknown"),
                          "tone": "violet" if row["is_animation"] == 1 else None})
        if row["has_greek_dub"] is not None:
            flags.append({"label": "Greek dub" if row["has_greek_dub"] else "Greek dub: no",
                          "tone": "green" if row["has_greek_dub"] else None})
        if row["is_silent"]:
            flags.append({"label": "Silent", "tone": "blue"})
    copy_status = copy["status"] if copy else None
    copied = copy_status == "copied"
    if state == "ready" and not options:
        if copied:
            flags.append({"label": "Copied", "tone": "green"})
        elif copy_status == "queued":
            flags.append({"label": f"In copy queue · {copyqueue.ordinal(copy['place'])}", "tone": None})
        elif copy_status == "copying":
            flags.append({"label": f"Copy paused at {copy['percent']}%" if copy["paused"]
                          else f"Copying {copy['percent']}%", "tone": "amber" if copy["paused"] else "blue"})
        elif copy_status == "failed":
            flags.insert(0, {"label": "Copy failed", "tone": "red"})
        elif copy_status == "collision":
            flags.insert(0, {"label": "Not copied: name taken", "tone": "red"})
    if state == "collision":
        flags.insert(0, {"label": "Name collision", "tone": "red"})
    if state == "error":
        flags.insert(0, {"label": "Error", "tone": "red"})
    if skip:
        flags.insert(0, {"label": skip[0], "tone": "red"})
    if options:
        flags.insert(0, {"label": "TMDB unsure", "tone": "red"})

    if skip:
        reason = skip[1]
    elif state == "collision":
        reason = (row["reason"] or "A folder with this name already exists") + ", so SubFlux left it in /unforged."
    else:
        reason = row["reason"] or ""
    has_details = state not in ("skipped", "collision") and bool(row["tmdb_status"] or row["result"])
    buttons: list[str] = []
    if options:
        pass                        # the movie is picked first; its buttons come after
    elif state == "skipped":
        buttons = ["ignore"]
    elif state in ("to_review", "attention"):
        if _has_el(config, row):
            buttons = ["approve", "retry"]
        else:
            buttons = ["search_again", "retry"]
            reason = "No .el.srt in this folder"
    elif state == "needs_dub":
        buttons = ["done"]
    elif state == "ready":
        buttons = {None: ["copy"], "queued": ["copy_remove"], "failed": ["copy_retry"],
                   "collision": ["copy_retry"]}.get(copy_status, [])
        if copy_status in ("failed", "collision"):
            reason = copy["error"] or "The copy to Movies didn't finish."
    return {
        "id": row["id"],
        "folder": row["folder_name"],
        "location": row["location"] or "/unforged",
        "state": state,
        "title": row["title"] if state not in ("skipped", "collision") else None,
        "year": row["year"],
        "link": movie_link(data),
        "flags": flags,
        "reason": reason,
        "warn": state in ("attention", "error", "collision", "skipped") or bool(options)
                or copy_status in ("failed", "collision"),
        "options": options,
        "actions": buttons,
        "review": review_link(config, row) if state in ("to_review", "attention") and not options else None,
        "copied": copied,
        "has_details": has_details,
        "updated": row["updated_at"],
    }


def review_link(config: Config, row: sqlite3.Row) -> Optional[dict]:
    """The Review button's link (SPEC §12): the .el.srt's Windows path under
    SMB_ROOT, for the Review helper. None when there is no .el.srt."""
    if not _has_el(config, row):
        return None
    parts = [p for p in (row["location"] or "", row["folder_name"], *row["el_srt"].split("/")) if p]
    unc = "\\".join([config.smb_root.rstrip("\\")] + parts)
    return {"url": "subflux://open?path=" + urllib.parse.quote(unc, safe=""), "path": unc}


def _has_el(config: Config, row: sqlite3.Row) -> bool:
    if not row["el_srt"]:
        return False
    return (config.media_dir / (row["location"] or "") / row["folder_name"] / row["el_srt"]).is_file()


# -- one entry's details ------------------------------------------------------------

def details(config: Config, conn: sqlite3.Connection, unit_id: int) -> Optional[dict]:
    row = conn.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
    if row is None:
        return None
    data = _json(row["tmdb_data"]) or {}
    movie = data.get("movie")
    match = None
    if movie:
        match = {"title": movie.get("title"), "year": movie.get("year"),
                 "runtime": runtime_text(movie.get("runtime")),
                 "url": f"https://www.themoviedb.org/movie/{movie['tmdb_id']}",
                 "picked_by_you": bool(data.get("picked_by_author")),
                 "can_change": row["state"] not in ("skipped", "collision", "ignored", "gone")}
    last_run = conn.execute("SELECT MAX(run_id) FROM candidates WHERE unit_id = ?", (unit_id,)).fetchone()[0]
    rows = conn.execute("SELECT * FROM candidates WHERE unit_id = ? AND run_id IS ? ORDER BY rank, id",
                        (unit_id, last_run)).fetchall()
    cands = [candidate(config, c) for c in rows]
    chosen = next((c for c in cands if c["chosen"]), None)
    history = [{"when": when(e["at"]), "what": e["message"]} for e in conn.execute(
        "SELECT at, message FROM events WHERE unit_id = ? ORDER BY at DESC, id DESC", (unit_id,))]
    return {"id": unit_id, "match": match, "chosen": chosen, "candidates": cands, "history": history,
            "el_srt": row["el_srt"]}


def candidate(config: Config, c: sqlite3.Row) -> dict:
    sync_data = _json(c["sync_data"]) or {}
    changes = _json(c["change_summary"]) or sync_data.get("changes")
    source = c["source"]
    where = {"collection_path": None, "windows_path": None}
    if source == "collection" and c["source_path"]:
        rel = PurePosixPath(c["source_path"])
        where["collection_path"] = f"{HOST_SUBS}/{rel.as_posix()}"
        share = windows_share(config)
        if share:
            where["windows_path"] = share + "\\subs\\" + "\\".join(rel.parts)
    method = c["sync_method"]
    reference = sync_data.get("reference")
    method_text = None
    if method:
        method_text = method + (f", {REFERENCE_LABEL[reference]}" if reference in REFERENCE_LABEL else "")
    return {
        "source": SOURCE_LABEL.get(source, source),
        "original_name": c["original_name"] + (f" (in {c['archive_member']})" if c["archive_member"] else ""),
        **where,
        "page_url": web_link(c["page_url"]),
        "release_name": c["release_name"],
        "class": CLASS_LABEL.get(c["class"], c["class"]),
        "signal": c["class_signal"],
        "name_in_folder": c["name_in_folder"],
        "method": method_text,
        "score": percent(c["score"]),
        "result": RESULT_LABEL.get(c["result"] or "", (c["result"] or "").replace("_", " ").capitalize() or None),
        "passed": c["result"] == "passed",
        "chosen": bool(c["is_winner"]),
        "changes": _changes(changes),
        "fit": fit(sync_data.get("fit"), changes),
    }


def _changes(ch: Optional[dict]) -> Optional[dict]:
    if not ch:
        return None
    from subflux.sync import Changes, Segment     # rebuild to reuse the wording
    try:
        obj = Changes(**{**{k: v for k, v in ch.items() if k not in ("headline", "large_shift", "segments")},
                         "segments": tuple(Segment(**s) for s in ch.get("segments", []))})
        return {"headline": obj.headline(), "details": obj.details()[1:], "large": obj.large_shift}
    except (TypeError, KeyError):
        return {"headline": ch.get("headline", ""), "details": [], "large": bool(ch.get("large_shift"))}


def fit(f: Optional[dict], changes: Optional[dict] = None) -> Optional[dict]:
    """The "Where it fits" bar: one part per stretch, merged when neighbours
    look the same; cut points from a split sync."""
    if not f or not f.get("stretches"):
        return None
    threshold = f.get("threshold", 0.85)
    parts: list[dict] = []
    for s in f["stretches"]:
        score = s.get("score")
        kind = "none" if score is None else ("good" if score >= threshold else "poor")
        if parts and parts[-1]["kind"] == kind and kind != "poor":
            parts[-1]["end"] = s["end"]
            continue
        parts.append({"kind": kind, "start": s["start"], "end": s["end"], "score": score})
    length = f.get("length") or parts[-1]["end"] or 1
    bar = []
    for p in parts:
        label = f"{clock(p['start'])} to {clock(p['end'])}"
        bar.append({"kind": p["kind"], "share": max(0.0, (p["end"] - p["start"]) / length),
                    "title": label + (", no lines to check" if p["kind"] == "none"
                                      else f", {percent(p['score'])}" if p["kind"] == "poor" else "")})
    cuts = []
    segs = (changes or {}).get("segments") or []
    for s in segs[1:]:
        cuts.append({"at": clock(s["start"]), "share": min(1.0, s["start"] / length)})
    problems = [{
        "range": f"{clock(p['start'])} to {clock(p['end'])}",
        "score": percent(p["score"]),
        "lines": f"Lines {p['first_line']} to {p['last_line']}, from “{p['first_text']}” to “{p['last_text']}”",
    } for p in f.get("problems", [])]
    return {"length": clock(length), "parts": bar, "cuts": cuts, "problems": problems}


# -- Still searching ------------------------------------------------------------------

def _searching_rows(conn: sqlite3.Connection, now: datetime):
    for row in conn.execute("SELECT * FROM units WHERE state = 'searching' AND location = '' "
                            "ORDER BY search_since IS NULL, search_since, id"):
        if not _waiting(row, now):
            yield row


def searching_count(conn: sqlite3.Connection, now: Optional[datetime] = None) -> int:
    return sum(1 for _ in _searching_rows(conn, now or datetime.now()))


def searching(conn: sqlite3.Connection, now: Optional[datetime] = None) -> list[dict]:
    now = now or datetime.now()
    out = []
    for row in _searching_rows(conn, now):
        since = _parse(row["search_since"])
        age_days = (now.astimezone(timezone.utc) - since).days if since else 0
        reason = row["reason"] or ""
        out.append({
            "id": row["id"],
            "title": row["title"] or row["folder_name"],
            "year": row["year"],
            "folder": row["folder_name"],
            "link": movie_link(_json(row["tmdb_data"])),
            "since": short_date(since) if since else "",
            "old": age_days > OLD_SEARCH_DAYS,
            "age": f"{age_days // 30} months" if age_days > OLD_SEARCH_DAYS else None,
            "attempts": row["attempts"],
            "last": short_date(row["last_attempt"]),
            "why": reason if reason.startswith(("Found ", "OpenSubtitles ")) else None,
            "unsure": row["tmdb_status"] == "ambiguous",
        })
    return out


# -- Settings -------------------------------------------------------------------------

def clean_ignored(values) -> list[str]:
    """Validate the Ignored folders list sent by the dashboard."""
    if not isinstance(values, list):
        raise ValueError("Expected a list of folder names")
    out = []
    for v in values:
        if not isinstance(v, str):
            raise ValueError("Folder names must be text")
        v = v.strip()
        if not v:
            continue
        if "/" in v or "\\" in v:
            raise ValueError(f"“{v}” is not a folder name: use the name only, without a path")
        if v.casefold() not in {x.casefold() for x in out}:
            out.append(v)
    return out
