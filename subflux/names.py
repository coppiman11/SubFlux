"""Reading release names (folder, MKV and subtitle file names) with guessit.

guessit misreads some names, so the raw text before the year is kept as a
second title to try, and "X AKA Y" names give X and Y separately.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

log = logging.getLogger("subflux.names")


@dataclass(frozen=True)
class Release:
    titles: list[str] = field(default_factory=list)   # to try, best first
    year: Optional[int] = None
    group: Optional[str] = None       # release group, e.g. GrpA
    source: Optional[str] = None      # e.g. Blu-ray, Web, Ultra HD Blu-ray
    is_episode: bool = False


def parse_release(text: str) -> Release:
    from guessit import guessit  # slow import
    try:
        g = dict(guessit(text))
    except Exception:
        log.debug("guessit failed on %r", text, exc_info=True)
        g = {}
    title = g.get("title")
    if isinstance(title, list):
        title = " ".join(str(t) for t in title)
    year = g.get("year")
    if isinstance(year, list):
        year = year[0]
    year = int(year) if year else _year_in(text)
    raw = _before_year(text, year)
    titles: list[str] = []
    for t in (str(title) if title else None, raw):
        if not t:
            continue
        parts = [p.strip() for p in _AKA.split(t) if p.strip()]
        titles += [t] if len(parts) == 1 else parts
    group = g.get("release_group")
    source = g.get("source")
    if isinstance(source, list):
        source = source[0]
    if not source:
        source = next((name for pattern, name in _SOURCE_FALLBACK if pattern.search(text)), None)
    return Release(
        titles=list(dict.fromkeys(titles)),
        year=year,
        group=str(group) if group else None,
        source=str(source) if source else None,
        is_episode=g.get("type") == "episode" and bool(_TV_MARKER.search(text)),
    )


def parse_name(name: str, mkv: Optional[Path] = None) -> tuple[list[str], Optional[int]]:
    """Titles to try on TMDB, in order, and the year, from the folder name
    (falling back to the MKV's name)."""
    for text in (name, mkv.stem if mkv else None):
        if not text:
            continue
        r = parse_release(text)
        if r.titles:
            return r.titles, r.year
    return [], None


# Release types, in the order candidates are preferred when all else ties
# (Decisions log 2026-12-21). Ultra HD Blu-ray is its own type.
UHD, BLURAY, WEB, DVD, HDTV, OTHER = "uhd", "bluray", "web", "dvd", "hdtv", "other"
TYPE_ORDER = (UHD, BLURAY, WEB, DVD, HDTV, OTHER)


def release_type(source: Optional[str]) -> str:
    """The type of a guessit source: Blu-ray, BDRip and BRRip are all
    "Blu-ray"; WEB-DL and WEBRip are both "Web"."""
    s = (source or "").casefold()
    if "blu-ray" in s:
        return UHD if "ultra hd" in s else BLURAY
    if s in ("web", "dvd", "hdtv"):
        return s
    return OTHER


def type_rank(source: Optional[str]) -> int:
    return TYPE_ORDER.index(release_type(source))


# Names guessit leaves without a source
_SOURCE_FALLBACK = [
    (re.compile(r"(?<![a-z0-9])uhd[ ._-]?bd(?:rip|remux)?(?![a-z0-9])", re.IGNORECASE), "Ultra HD Blu-ray"),
    (re.compile(r"(?<![a-z0-9])bd[ ._-]?remux(?![a-z0-9])", re.IGNORECASE), "Blu-ray"),
]


_TV_MARKER = re.compile(
    r"(?<![a-z0-9])(s\d{1,2}(e\d{1,3})?|season[ ._-]?\d{1,2}|\d{1,2}x\d{2})(?![a-z0-9])",
    re.IGNORECASE,
)

_AKA = re.compile(r"\s+a\.?k\.?a\.?\s+", re.IGNORECASE)


_YEAR = re.compile(r"(?<![0-9])(18[89][0-9]|19[0-9]{2}|20[0-9]{2})(?![0-9])")


def _year_in(text: str) -> Optional[int]:
    """The last year-like number in the name, when guessit found none
    (it ignores the year of names it takes for TV, like 'Two.Seasons...2025')."""
    years = _YEAR.findall(text)
    return int(years[-1]) if years else None


def _before_year(text: str, year: Optional[int]) -> Optional[str]:
    """The folder name up to its year, separators turned into spaces:
    'En.corps.2022.1080p...' -> 'En corps'. The last occurrence of the
    year is used, so '1917.2019' gives '1917'."""
    if not year:
        return None
    cut = text.rfind(str(year))
    if cut <= 0:
        return None
    raw = re.sub(r"[._]+", " ", text[:cut])
    raw = raw.strip(" -([")
    return " ".join(raw.split()) or None


