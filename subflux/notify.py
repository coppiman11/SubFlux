"""Problem notifications and dashboard notices (SPEC §9, §11).

Each problem has a key in the `notices` table. While it is active the
dashboard shows its banner; the notification goes out when the problem
starts, then at most once every 24 hours while it continues. Clearing a
problem resets that, so if it comes back the notification goes out at once
(Decisions log 2026-12-21).

Failed copies are separate events: each is notified once, and failures less
than a minute apart go out as one message.

Sending uses Apprise with the URLs in NOTIFY_URLS. With none set, problems
only show on the dashboard. If sending fails, a notice says so (it is never
itself notified).
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from subflux.config import Config

log = logging.getLogger("subflux.notify")

RESEND_AFTER = timedelta(hours=24)
COPY_GROUP = timedelta(seconds=60)      # failed copies closer than this go out together
UNREACHABLE_NOTIFY_STREAK = 2           # TMDB unreachable this many runs in a row before notifying
SOURCE_FAILED_STREAK = 3                # an online source failed this many runs in a row: banner + notification

# Notice keys
TMDB_KEY = "tmdb_key"
TMDB_UNREACHABLE = "tmdb_unreachable"
OPENSUBTITLES_LOGIN = "opensubtitles_login"
OPENSUBTITLES_VIP = "opensubtitles_vip"
SOURCE_PREFIX = "source_"              # + opensubtitles, podnapisi, subs4free
SEND_FAILED = "notify_failed"
DISMISSIBLE = {OPENSUBTITLES_VIP}      # banners with a Dismiss button (notified once)

ERROR = "error"
WARNING = "warning"

# Outcomes
SENT = "sent"
THROTTLED = "throttled"         # already sent in the last 24 hours
QUIET = "quiet"                 # shown on the dashboard, not notified (yet)
OFF = "off"                     # NOTIFY_URLS is empty
FAILED = "failed"

# (urls, title, body) -> None when sent, else the reason it failed
Sender = Callable[[tuple, str, str], Optional[str]]


def apprise_send(urls: tuple, title: str, body: str) -> Optional[str]:
    import apprise
    with apprise.LogCapture(level=logging.WARNING, fmt="%(message)s") as captured:
        a = apprise.Apprise()
        bad = [u for u in urls if not a.add(u)]
        ok = bool(a.notify(title=title, body=body)) if len(a) else False
    if ok and not bad:
        return None
    reasons = [line.strip() for line in captured.getvalue().splitlines() if line.strip()]
    if bad:
        reasons.insert(0, f"{len(bad)} of the {len(urls)} addresses in NOTIFY_URLS "
                          f"{'is' if len(bad) == 1 else 'are'} not a valid notification address.")
    return " ".join(dict.fromkeys(reasons)) or "The notification service did not accept it."


SENDER: Sender = apprise_send       # tests replace this


def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    t = datetime.fromisoformat(s)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# -- sending -------------------------------------------------------------------

def send(config: Config, conn: sqlite3.Connection, title: str, body: str,
         sender: Optional[Sender] = None) -> tuple[str, Optional[str]]:
    """Send one notification now. Returns (SENT | OFF | FAILED, reason)."""
    if not config.notify_urls:
        return OFF, None
    try:
        error = (sender or SENDER)(tuple(config.notify_urls), title, body)
    except Exception as exc:        # a broken service must never stop a run or the copy queue
        log.exception("Sending the notification failed")
        error = f"Sending failed: {exc}"
    if error:
        log.warning("Notification not sent (%s): %s", title, error)
        _set(conn, SEND_FAILED, WARNING, "Notifications could not be sent",
             "Check NOTIFY_URLS in the container settings. Send test notification in Settings shows the error.")
        return FAILED, error
    log.info("Notification sent: %s", title)
    clear(conn, SEND_FAILED)
    return SENT, None


def test(config: Config, conn: sqlite3.Connection, sender: Optional[Sender] = None) -> dict:
    """Settings' Send test notification."""
    if not config.notify_urls:
        return {"ok": False, "message": "Notifications are off. Set NOTIFY_URLS in the container settings first."}
    outcome, error = send(config, conn, "SubFlux test",
                          "Notifications work. SubFlux will tell you here when something needs fixing.", sender)
    if outcome == SENT:
        return {"ok": True, "message": "Sent. Check your phone or wherever your notifications go."}
    return {"ok": False, "message": f"Not sent: {error}"}


def settings(config: Config) -> dict:
    return {"count": len(config.notify_urls)}


# -- problems ------------------------------------------------------------------

def _set(conn: sqlite3.Connection, key: str, level: str, banner: str, detail: str) -> Optional[sqlite3.Row]:
    """Mark the problem active; returns the row as it was before."""
    before = conn.execute("SELECT * FROM notices WHERE key = ?", (key,)).fetchone()
    conn.execute(
        "INSERT INTO notices (key, active, message, detail, level) VALUES (?, 1, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET active = 1, message = excluded.message, "
        "detail = excluded.detail, level = excluded.level",
        (key, banner, detail, level))
    return before


def problem(config: Config, conn: sqlite3.Connection, key: str, *, banner: str, detail: str,
            title: str, body: str, level: str = WARNING, notify: bool = True,
            now: Optional[datetime] = None, sender: Optional[Sender] = None) -> str:
    """A problem is (still) there: show its banner, and notify unless it was
    already notified in the last 24 hours. notify=False shows it only."""
    now = _now(now)
    before = _set(conn, key, level, banner, detail)
    if not notify:
        return QUIET
    last = _parse(before["last_sent"]) if before is not None else None
    if before is not None and before["active"] and last is not None and now - last < RESEND_AFTER:
        return THROTTLED
    outcome, _ = send(config, conn, title, body, sender)
    if outcome == SENT:
        conn.execute("UPDATE notices SET last_sent = ? WHERE key = ?", (_iso(now), key))
    return outcome


def clear(conn: sqlite3.Connection, key: str) -> None:
    """The problem is gone: hide its banner; a later recurrence notifies at once."""
    conn.execute("UPDATE notices SET active = 0, streak = 0 WHERE key = ?", (key,))


def dismiss(conn: sqlite3.Connection, key: str) -> bool:
    """The banner's Dismiss button. Only for banners that ask nothing of the author."""
    if key not in DISMISSIBLE:
        return False
    clear(conn, key)
    return True


def active(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Active notices for the dashboard, errors first."""
    return conn.execute("SELECT * FROM notices WHERE active = 1 "
                        "ORDER BY CASE level WHEN 'error' THEN 0 ELSE 1 END, key").fetchall()


def is_active(conn: sqlite3.Connection, key: str) -> bool:
    row = conn.execute("SELECT active FROM notices WHERE key = ?", (key,)).fetchone()
    return bool(row and row["active"])


# -- the problems SubFlux notifies (SPEC §11) ------------------------------------

def tmdb_key_problem(config: Config, conn: sqlite3.Connection, missing: bool, **kw) -> str:
    what = "TMDB_API_KEY is not set" if missing else "TMDB rejected the API key"
    fix = ("Add TMDB_API_KEY in the container settings." if missing
           else "Check TMDB_API_KEY in the container settings.")
    return problem(
        config, conn, TMDB_KEY, level=ERROR,
        banner=f"SubFlux stopped: {what}",
        detail=f"No new movies are checked until the key is fixed. Copy to Movies and the other buttons "
               f"still work. {fix} SubFlux checks the key again when it restarts and before every run.",
        title="SubFlux stopped",
        body=f"{what}. No new movies are checked until it's fixed. {fix} Copying still works.",
        **kw)


def tmdb_key_ok(conn: sqlite3.Connection) -> None:
    clear(conn, TMDB_KEY)


def tmdb_unreachable(config: Config, conn: sqlite3.Connection, skipped: int, **kw) -> str:
    """A run skipped movies because TMDB could not be reached. Shown at once,
    notified from the second run in a row."""
    conn.execute("INSERT INTO notices (key, active, streak) VALUES (?, 0, 0) ON CONFLICT(key) DO NOTHING",
                 (TMDB_UNREACHABLE,))
    conn.execute("UPDATE notices SET streak = streak + 1 WHERE key = ?", (TMDB_UNREACHABLE,))
    streak = conn.execute("SELECT streak FROM notices WHERE key = ?", (TMDB_UNREACHABLE,)).fetchone()["streak"]
    movies = f"{skipped} new {'movie was' if skipped == 1 else 'movies were'} skipped"
    waiting = f"{skipped} new {'movie is' if skipped == 1 else 'movies are'} waiting"
    return problem(
        config, conn, TMDB_UNREACHABLE, level=WARNING,
        banner="TMDB couldn't be reached during the last run",
        detail=f"{movies}. SubFlux tries {'it' if skipped == 1 else 'them'} again at the next run.",
        title="SubFlux: TMDB unreachable",
        body=f"TMDB couldn't be reached {streak} times in a row. {waiting} and will be checked once it's back.",
        notify=streak >= UNREACHABLE_NOTIFY_STREAK, **kw)


def tmdb_reachable(conn: sqlite3.Connection) -> None:
    clear(conn, TMDB_UNREACHABLE)


# Online sources (SPEC §8, chunks 18 and 19).

def opensubtitles_login_rejected(config: Config, conn: sqlite3.Connection, **kw) -> str:
    return problem(
        config, conn, OPENSUBTITLES_LOGIN, level=WARNING,
        banner="OpenSubtitles.com rejected the login",
        detail="SubFlux searches without logging in, with fewer downloads a day. "
               "Check OPENSUBTITLES_USER and OPENSUBTITLES_PASS in the container settings.",
        title="SubFlux: OpenSubtitles login rejected",
        body="Continuing without logging in. Check the username and password in the container settings.",
        **kw)


def opensubtitles_vip_expired(config: Config, conn: sqlite3.Connection, **kw) -> str:
    return problem(
        config, conn, OPENSUBTITLES_VIP, level=WARNING,
        banner="OpenSubtitles.com VIP has expired",
        detail="SubFlux continues with the free-account limit of about 20 downloads a day.",
        title="SubFlux: OpenSubtitles VIP expired",
        body="SubFlux continues with the free-account limit of about 20 downloads a day.",
        **kw)


def source_failed(config: Config, conn: sqlite3.Connection, source: str, name: str, reason: str,
                  **kw) -> str:
    """An online source failed during a run. Counted quietly; from the 3rd
    run in a row it shows a banner and is notified (Decisions log 2026-12-21)."""
    key = SOURCE_PREFIX + source
    conn.execute("INSERT INTO notices (key, active, streak) VALUES (?, 0, 0) ON CONFLICT(key) DO NOTHING", (key,))
    conn.execute("UPDATE notices SET streak = streak + 1 WHERE key = ?", (key,))
    streak = conn.execute("SELECT streak FROM notices WHERE key = ?", (key,)).fetchone()["streak"]
    if streak < SOURCE_FAILED_STREAK:
        return QUIET
    why = _sentence(reason)
    return problem(
        config, conn, key, level=WARNING,
        banner=f"{name} isn't working",
        detail=f"It failed {streak} runs in a row. Last error: {why} SubFlux keeps searching the other sources.",
        title=f"SubFlux: {name} not working",
        body=f"{name} failed {streak} runs in a row. Last error: {why} The other sources are still searched.",
        **kw)


def source_ok(conn: sqlite3.Connection, source: str) -> None:
    clear(conn, SOURCE_PREFIX + source)


def _sentence(text: Optional[str]) -> str:
    text = (text or "No reason given").strip()
    return text if text.endswith((".", "!", "?")) else text + "."


# -- failed copies ---------------------------------------------------------------

def copy_failures(config: Config, conn: sqlite3.Connection, now: Optional[datetime] = None,
                  sender: Optional[Sender] = None) -> Optional[str]:
    """Notify failed copies not notified yet, once the latest failure is a
    minute old (so a full disk gives one message, not one per movie).
    Name collisions are only shown on the dashboard."""
    now = _now(now)
    rows = conn.execute(
        "SELECT q.id, q.error, q.finished_at, u.title, u.year, u.folder_name FROM copy_queue q "
        "JOIN units u ON u.id = q.unit_id WHERE q.status = 'failed' AND q.notified_at IS NULL "
        "ORDER BY q.finished_at, q.id").fetchall()
    if not rows:
        return None
    latest = max((_parse(r["finished_at"]) for r in rows if r["finished_at"]), default=None)
    if latest is not None and now - latest < COPY_GROUP:
        return None

    def name(r):
        if r["title"]:
            return f"{r['title']} ({r['year']})" if r["year"] else r["title"]
        return r["folder_name"]

    if len(rows) == 1:
        title = "SubFlux: copy failed"
        body = f"{name(rows[0])}: {_sentence(rows[0]['error'])} Try again from the dashboard."
    else:
        title = f"SubFlux: {len(rows)} copies failed"
        body = "\n".join(f"{name(r)}: {_sentence(r['error'])}" for r in rows) + "\nTry again from the dashboard."
    outcome, _ = send(config, conn, title, body, sender)
    # Marked even when sending failed: the dashboard shows both the failure and
    # the sending problem; retrying every few seconds would only flood the log.
    conn.executemany("UPDATE copy_queue SET notified_at = ? WHERE id = ?", [(_iso(now), r["id"]) for r in rows])
    return outcome
