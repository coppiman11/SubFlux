"""Where a unit goes (SPEC §5 Step 1 and the Step 7 table). Pure logic.

The run gathers the facts (TMDB lookup, MKV tracks) and, once searching
exists, the search result; this module only decides.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Destinations (the folder setting each maps to is in Config)
READY = "ready"
REVIEW = "review"
ATTENTION = "attention"
DUB = "dub"
STAY = "stay"               # stays in /unforged

# Search results that feed Step 7 (chunk 10 and later produce these)
PASSED = "passed"
FAILED = "failed"           # below threshold, engines disagreed, split, audio-only, silent unsynced
NOTHING_FOUND = "nothing_found"


@dataclass(frozen=True)
class Facts:
    is_animation: Optional[bool]        # None = unknown, treated as not animation
    original_language: Optional[str]    # TMDB, ISO 639-1
    has_greek_audio: bool               # Greek dub (commentary excluded)
    has_full_greek_subs: bool           # embedded, not forced, not commentary

    @property
    def animation(self) -> bool:
        return self.is_animation is True


@dataclass(frozen=True)
class Route:
    destination: str
    reason: str             # code, see REASONS
    search: bool = False    # True: Steps 2 to 6 must run before the outcome is known

    @property
    def message(self) -> str:
        return REASONS[self.reason]


REASONS = {
    "greek_language": "Greek movie (original language Greek): no subs needed",
    "greek_audio": "Greek audio track: no subs needed",
    "embedded_greek": "Has full embedded Greek subs",
    "embedded_greek_needs_dub": "Animation with embedded Greek subs but no Greek dub",
    "needs_search": "Needs a subtitle search",
    "passed": "A candidate passed",
    "passed_needs_dub": "A candidate passed; animation with no Greek dub",
    "failed": "Best candidate failed verification",
    "nothing_dub": "Animation with Greek dub, no subs found (the dub is enough)",
    "nothing": "No candidate found yet",
}


def before_search(f: Facts) -> Route:
    """Step 1: the routes that need no search, or a request to search."""
    if f.original_language == "el":
        return Route(READY, "greek_language")
    if not f.animation and f.has_greek_audio:
        return Route(READY, "greek_audio")
    if f.has_full_greek_subs:
        if f.animation and not f.has_greek_audio:
            return Route(DUB, "embedded_greek_needs_dub")
        return Route(READY, "embedded_greek")
    return Route(STAY, "needs_search", search=True)


def after_search(f: Facts, result: str) -> Route:
    """Step 7 rows for a searched movie."""
    no_dub_animation = f.animation and not f.has_greek_audio
    if result == PASSED:
        return Route(DUB, "passed_needs_dub") if no_dub_animation else Route(REVIEW, "passed")
    if result == FAILED:
        return Route(ATTENTION, "failed")   # subtitle problems come before dub status
    if result == NOTHING_FOUND:
        if f.animation and f.has_greek_audio:
            return Route(READY, "nothing_dub")
        return Route(STAY, "nothing")
    raise ValueError(f"unknown search result {result!r}")
