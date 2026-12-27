"""Candidate classification and ranking (SPEC §5 Step 2).

Every subtitle found for a movie becomes a Candidate. This module decides:

- its class: Official (a SubRip signal in the listing or the file) or Unknown
- which candidates are left out: machine-translated, not Greek, rejected
  earlier by the author for this movie, or a duplicate of a better-ranked one
- the order they are tried in, with at most N per source
- whether online sources are searched before or after the local Official ones

It only reads: no downloads, no files written. Chunk 10 runs the loop.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, Optional

import yaml

from subflux.names import TYPE_ORDER
from subflux.subtitles import Prepared, _TAGS, _SRT_TIME

log = logging.getLogger("subflux.candidates")

SIGNALS_FILE = "official-signals.yaml"
# Decisions log 2026-12-21: -OFFiCiAL- is an OpenSubtitles.com uploader, who writes
# ΕΠΙΣΗΜΟΙ ΥΠΟΤΙΤΛΟΙ ("official subtitles") in the comments.
DEFAULT_SIGNALS = ("subrip", "sub rip", "(DVD)", "*OFFiCiAL*", "-OFFiCiAL-", "ΕΠΙΣΗΜΟΙ ΥΠΟΤΙΤΛΟΙ")

OFFICIAL = "official"
UNKNOWN = "unknown"

# Source order within a ranking group (SPEC §5 Step 2, "Sources")
SOURCES = ("folder", "collection", "opensubtitles", "subs4free", "podnapisi")
LOCAL_SOURCES = {"folder", "collection"}
SOURCE_NAMES = {
    "folder": "already in the folder",
    "collection": "collection",
    "subs4free": "Subs4Free",
    "opensubtitles": "OpenSubtitles.com",
    "podnapisi": "Podnapisi",
}

HEAD_EVENTS = 5       # content check reads the first 5 ...
TAIL_EVENTS = 10      # ... and the last 10 events

# Why a candidate was left out (shown in the log and dashboard)
SKIP_MACHINE = "machine-translated"
SKIP_NOT_GREEK = "not Greek"
SKIP_REJECTED = "rejected earlier for this movie"
SKIP_DUPLICATE = "same text as a better-ranked candidate"
SKIP_CAP = "over the limit per source"


@dataclass(frozen=True)
class Candidate:
    source: str                             # one of SOURCES
    name: str                               # original file name
    prepared: Optional[Prepared] = None     # None: online, not downloaded yet
    match_priority: int = 0                 # SPEC §7 (1 best); 0 for in-folder subs
    listing: dict[str, str] = field(default_factory=dict)   # e.g. {"release name": ..., "description": ...}
    machine_translated: bool = False        # flagged by the source
    page_url: Optional[str] = None
    path: Optional[Path] = None             # local file (folder or collection)
    cls: str = UNKNOWN
    signal: Optional[str] = None            # what made it Official, for the dashboard
    remote: Optional[str] = None            # online: the listing it downloads from (online.Online)
    type_rank: int = len(TYPE_ORDER) - 1    # release type, names.TYPE_ORDER (0 best)
    downloads: int = 0                      # download count the source gives (Subs4Free)

    @property
    def is_local(self) -> bool:
        return self.source in LOCAL_SOURCES

    @property
    def text_hash(self) -> Optional[str]:
        return self.prepared.text_hash if self.prepared else None

    @property
    def group(self) -> int:
        """1 local Official, 2 online Official, 3 local Unknown, 4 online Unknown."""
        if self.cls == OFFICIAL:
            return 1 if self.is_local else 2
        return 3 if self.is_local else 4

    @property
    def rank_key(self) -> tuple[int, int, int, int, int]:
        """Decisions log 2026-12-21: class and place, release match, source,
        release type, then the most downloaded. In-folder subs have match
        priority 0, so they still come before the collection."""
        return (self.group, self.match_priority, SOURCES.index(self.source), self.type_rank, -self.downloads)

    def describe_class(self) -> str:
        if self.cls == OFFICIAL:
            return f"Official: {self.signal}" if self.signal else "Official"
        return "Unknown"


@dataclass(frozen=True)
class Skipped:
    candidate: Candidate
    reason: str


@dataclass(frozen=True)
class Ranking:
    order: list[Candidate]      # to try, best first
    skipped: list[Skipped]

    @property
    def has_local_official(self) -> bool:
        return any(c.group == 1 for c in self.order)


# -- Official signals --------------------------------------------------------------

def ensure_signals_file(config_dir: Path, ops) -> None:
    """Write the default keyword list to /config once, so it can be edited."""
    path = config_dir / SIGNALS_FILE
    if path.exists():
        return
    lines = [
        "# Words that mark a subtitle as Official (ripped from an official source).",
        "# Matched in the listing (release name, description, comments, uploader) and in the",
        "# first 5 and last 10 lines of the file. Case and accents are ignored; a",
        "# space also matches a dot, dash or underscore. SubFlux reads this file",
        "# at the start of every run.",
        *[f"- {_yaml_word(s)}" for s in DEFAULT_SIGNALS],
    ]
    ops.write_text(path, "\n".join(lines) + "\n")


def _yaml_word(word: str) -> str:
    return word if word[:1].isalnum() else '"' + word.replace('"', '\\"') + '"'


def load_signals(config_dir: Path) -> list[str]:
    """Official keywords. Falls back to the defaults if the file is missing or unreadable."""
    path = config_dir / SIGNALS_FILE
    if not path.exists():
        return list(DEFAULT_SIGNALS)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("Can't read %s (%s). Using the default Official signals.", path, exc)
        return list(DEFAULT_SIGNALS)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        # e.g. `- *OFFiCiAL*` without quotes: YAML reads * as an alias. Read it as a plain list.
        data = _plain_list(text)
        if not data:
            log.warning("Can't read %s: write one word per line, like \"- subrip\". "
                        "Using the default Official signals.", path)
            return list(DEFAULT_SIGNALS)
    if data is None:
        return []
    if not isinstance(data, list) or not all(isinstance(x, (str, int)) for x in data):
        log.warning("%s should be a list of words. Using the defaults.", path)
        return list(DEFAULT_SIGNALS)
    return [str(x).strip() for x in data if str(x).strip()]


def _plain_list(text: str) -> list[str]:
    """`- word` lines, quotes optional; comments and blank lines ignored."""
    words = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not line.startswith("-"):
            return []
        word = line[1:].strip()
        if len(word) >= 2 and word[0] == word[-1] and word[0] in "\"'":
            word = word[1:-1]
        if word:
            words.append(word)
    return words


def _fold(text: str) -> str:
    """Lower case, accents removed (Υποτιτλισμός = ΥΠΟΤΙΤΛΙΣΜΟΣ), final ς as σ."""
    decomposed = unicodedata.normalize("NFD", text)
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return bare.casefold()


def _pattern(keyword: str) -> re.Pattern:
    words = _fold(keyword).split()
    return re.compile(r"[\s._-]+".join(re.escape(w) for w in words))


def find_signal(text: str, keywords: Iterable[str]) -> Optional[str]:
    """The first keyword found in text, or None."""
    folded = _fold(text)
    for kw in keywords:
        if kw.strip() and _pattern(kw).search(folded):
            return kw
    return None


def edge_events(srt: str) -> list[str]:
    """Text of the first 5 and last 10 events, formatting stripped, each event on one line."""
    events = []
    for block in re.split(r"\n\s*\n", srt.strip()):
        lines = []
        for line in block.split("\n"):
            s = line.strip()
            if not s or s.isdigit() or _SRT_TIME.search(s):
                continue
            s = " ".join(_TAGS.sub(" ", s).split())
            if s:
                lines.append(s)
        if lines:
            events.append(" ".join(lines))
    if len(events) <= HEAD_EVENTS + TAIL_EVENTS:
        return events
    return events[:HEAD_EVENTS] + events[-TAIL_EVENTS:]


def classify(cand: Candidate, keywords: list[str]) -> Candidate:
    """The candidate with its class set. Listing first (free), then content."""
    for label, text in cand.listing.items():
        if text and find_signal(text, keywords):
            return replace(cand, cls=OFFICIAL, signal=f'{label} "{_short(text)}"')
    if cand.prepared:
        for line in edge_events(cand.prepared.srt):
            if find_signal(line, keywords):
                return replace(cand, cls=OFFICIAL, signal=f'content line "{_short(line)}"')
    return replace(cand, cls=UNKNOWN, signal=None)


def _short(text: str, limit: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# -- rejected list -------------------------------------------------------------------

def movie_key(tmdb_id: Optional[int], title: str = "", year: Optional[int] = None) -> str:
    """How the rejected list identifies a movie: TMDB id, else title + year."""
    if tmdb_id:
        return f"tmdb:{tmdb_id}"
    return f"name:{' '.join(_fold(title).split())}|{year or ''}"


def rejected_hashes(conn: sqlite3.Connection, key: str) -> set[str]:
    rows = conn.execute("SELECT text_hash FROM rejected WHERE movie_key = ?", (key,))
    return {r[0] for r in rows}


# -- ranking -----------------------------------------------------------------------

def rank(candidates: Iterable[Candidate], cap: int, rejected: set[str] = frozenset()) -> Ranking:
    """Order candidates for trying (SPEC §5 Step 2).

    Candidates must already be classified. Left out, in this order:
    machine-translated, not Greek, rejected for this movie, duplicates
    (same text hash: the best-ranked copy stays, and is Official if any
    copy was), then anything over `cap` per source.
    Online candidates not downloaded yet have no text, so they skip the
    Greek, rejected and duplicate checks until they are downloaded, when
    their turn comes (search.Search checks them then).
    """
    skipped: list[Skipped] = []
    kept: list[Candidate] = []
    for c in candidates:
        if c.machine_translated:
            skipped.append(Skipped(c, SKIP_MACHINE))
        elif c.prepared and not c.prepared.is_greek:
            skipped.append(Skipped(c, SKIP_NOT_GREEK))
        elif c.text_hash and c.text_hash in rejected:
            skipped.append(Skipped(c, SKIP_REJECTED))
        else:
            kept.append(c)

    kept, dups = _dedup(kept)
    skipped += dups

    kept.sort(key=lambda c: c.rank_key)
    per_source: dict[str, int] = {}
    order = []
    for c in kept:
        n = per_source.get(c.source, 0)
        if n >= cap:
            skipped.append(Skipped(c, SKIP_CAP))
            continue
        per_source[c.source] = n + 1
        order.append(c)
    return Ranking(order=order, skipped=skipped)


def _dedup(cands: list[Candidate]) -> tuple[list[Candidate], list[Skipped]]:
    by_hash: dict[str, list[Candidate]] = {}
    out: list[Candidate] = []
    for c in cands:
        if c.text_hash:
            by_hash.setdefault(c.text_hash, []).append(c)
        else:
            out.append(c)
    skipped = []
    for copies in by_hash.values():
        official = next((c for c in copies if c.cls == OFFICIAL), None)
        if official:
            # Same text, so the signal holds for every copy
            copies = [c if c.cls == OFFICIAL else replace(c, cls=OFFICIAL, signal=_borrowed(official))
                      for c in copies]
        copies.sort(key=lambda c: c.rank_key)
        out.append(copies[0])
        skipped += [Skipped(c, SKIP_DUPLICATE) for c in copies[1:]]
    return out, skipped


def _borrowed(official: Candidate) -> str:
    return f"{official.signal} (same text on {SOURCE_NAMES[official.source]})"


def search_online_first(local: Ranking) -> bool:
    """True: search online before trying anything (no local Official
    candidate). False: try the local Official ones first and search online
    only if they all fail."""
    return not local.has_local_official
