"""Track inspection (SPEC §5 Steps 0, 1 and 4).

Reads the MKV's tracks with `mkvmerge -J`, which gives both the legacy
language tag and the IETF one, the track name, the forced flag and (in
files muxed by mkvmerge) the event count. Track ids match ffmpeg's stream
indexes, so later chunks can extract a track by id.

Everything here only reads the file; the MKV is never modified.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger("subflux.tracks")

GREEK_TAGS = {"gre", "ell", "el"}
GREEK_TITLE_WORDS = {"greek", "ελληνικά", "ελληνικα", "gr", "gre", "ell"}
TEXT_CODECS = {"S_TEXT/UTF8", "S_TEXT/ASCII", "S_TEXT/ASS", "S_TEXT/SSA", "S_TEXT/WEBVTT"}
IMAGE_CODECS = {"S_HDMV/PGS", "S_VOBSUB"}   # only their on-screen times are used
PLAIN_ENGLISH_NAMES = {"english", "american", "british", "american english", "british english",
                       "english (us)", "english (uk)", "us", "uk"}
SCORE_WORDS = re.compile(r"\b(orchestra|orchestral|score|music|soundtrack)\b", re.IGNORECASE)

# Reference levels (SPEC §5 Step 4), lower is better.
PLAIN_ENGLISH = 1
OTHER_ENGLISH = 2   # English, not SDH, name not one of the plain ones (e.g. "Alternate")
ENGLISH_SDH = 3
OTHER_LANGUAGE = 4
AUDIO = 5
LEVEL_NAMES = {
    PLAIN_ENGLISH: "plain English",
    OTHER_ENGLISH: "English",
    ENGLISH_SDH: "English SDH",
    OTHER_LANGUAGE: "other language",
    AUDIO: "audio",
}


class InspectError(RuntimeError):
    """The MKV's tracks could not be read."""


@dataclass(frozen=True)
class Track:
    id: int                         # mkvmerge track id = ffmpeg stream index
    type: str                       # video, audio, subtitles
    codec: str                      # display name, e.g. "SubRip/SRT", "HDMV PGS"
    codec_id: str = ""              # e.g. S_TEXT/UTF8
    language: str = ""              # legacy ISO 639-2, e.g. gre; "" if missing
    language_ietf: str = ""         # e.g. el-GR; "" if missing
    name: str = ""
    forced: bool = False
    default: bool = False
    events: Optional[int] = None    # number of frames/events, when the file says

    @property
    def is_commentary(self) -> bool:
        return "commentary" in self.name.casefold()

    @property
    def is_text(self) -> bool:
        return self.type == "subtitles" and self.codec_id.upper() in TEXT_CODECS

    @property
    def is_image(self) -> bool:
        return self.type == "subtitles" and self.codec_id.upper() in IMAGE_CODECS

    @property
    def is_sdh(self) -> bool:
        return "sdh" in _words(self.name)

    def describe(self) -> str:
        lang = self.language_ietf or self.language or "und"
        bits = [f"#{self.id} {self.type} {self.codec} {lang}"]
        if self.name:
            bits.append(f"'{self.name}'")
        if self.forced:
            bits.append("forced")
        return " ".join(bits)


TEXT, IMAGE, AUDIO_KIND = "text", "image", "audio"


@dataclass(frozen=True)
class Reference:
    track: Track
    level: int
    image: bool = False     # an image subtitle track: only its on-screen times are read

    @property
    def kind(self) -> str:
        if self.level == AUDIO:
            return AUDIO_KIND
        return IMAGE if self.image else TEXT

    def describe(self) -> str:
        prefix = "image subtitles, " if self.image else ""
        return f"{prefix}{LEVEL_NAMES[self.level]}: {self.track.describe()}"


@dataclass(frozen=True)
class Inspection:
    tracks: tuple[Track, ...]
    duration_seconds: Optional[float] = None   # running time, for the TMDB tiebreaker
    fps: Optional[float] = None                # video frame rate (MicroDVD .sub needs it)

    @property
    def audio(self) -> list[Track]:
        return [t for t in self.tracks if t.type == "audio"]

    @property
    def subtitles(self) -> list[Track]:
        return [t for t in self.tracks if t.type == "subtitles"]

    @property
    def greek_audio(self) -> list[Track]:
        """Greek audio tracks, commentary excluded (a Greek commentary is not a dub)."""
        return [t for t in self.audio if is_greek(t) and not t.is_commentary]

    @property
    def has_greek_audio(self) -> bool:
        return bool(self.greek_audio)

    @property
    def full_greek_subs(self) -> list[Track]:
        """Greek subtitle tracks that are not forced and not commentary. Any codec."""
        return [t for t in self.subtitles if is_greek(t) and not t.forced and not t.is_commentary]

    @property
    def has_full_greek_subs(self) -> bool:
        return bool(self.full_greek_subs)

    @property
    def silent_audio_signal(self) -> bool:
        """Secondary silent-film signal: every audio track (commentary aside) is
        zxx or titled like a score. False when there is no such track."""
        tracks = [t for t in self.audio if not t.is_commentary]
        return bool(tracks) and all(_is_score_track(t) for t in tracks)

    def reference(self, original_language: Optional[str] = None) -> Optional[Reference]:
        return pick_reference(self.tracks, original_language)


# -- reading the file ---------------------------------------------------------

def inspect(mkv: Path, timeout: int = 120) -> Inspection:
    try:
        out = subprocess.run(
            ["mkvmerge", "-J", str(mkv)],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InspectError(f"mkvmerge could not read {mkv.name}: {exc}") from exc
    # mkvmerge exits 1 for warnings, 2 for errors
    if out.returncode >= 2 or not out.stdout.strip():
        raise InspectError(f"mkvmerge could not read {mkv.name}: {out.stderr.strip() or out.stdout.strip()}")
    return parse_mkvmerge(json.loads(out.stdout))


def parse_mkvmerge(data: dict) -> Inspection:
    tracks = []
    for t in data.get("tracks", []):
        p = t.get("properties", {})
        events = p.get("tag_number_of_frames")
        tracks.append(Track(
            id=int(t["id"]),
            type=t.get("type", ""),
            codec=t.get("codec", ""),
            codec_id=p.get("codec_id", ""),
            language=_clean_lang(p.get("language")),
            language_ietf=_clean_lang(p.get("language_ietf")),
            name=(p.get("track_name") or "").strip(),
            forced=bool(p.get("forced_track")),
            default=bool(p.get("default_track")),
            events=int(events) if events not in (None, "") else None,
        ))
    duration = data.get("container", {}).get("properties", {}).get("duration")
    fps = None
    for t in data.get("tracks", []):
        frame = t.get("properties", {}).get("default_duration")    # nanoseconds per frame
        if t.get("type") == "video" and frame:
            fps = round(1e9 / frame, 3)
            break
    return Inspection(tuple(tracks), duration / 1e9 if duration else None, fps)


def _clean_lang(value: Optional[str]) -> str:
    return (value or "").strip().lower()


# -- language rules -----------------------------------------------------------

def is_greek(track: Track) -> bool:
    """SPEC §5 Step 1: legacy gre/ell, IETF el or el-*, or und/missing with a
    Greek-looking title. Ancient Greek (grc) never counts."""
    legacy, ietf = track.language, track.language_ietf
    if legacy == "grc" or ietf == "grc" or ietf.startswith("grc-"):
        return False
    if legacy in GREEK_TAGS:
        return True
    if ietf == "el" or ietf.startswith("el-"):
        return True
    if _is_undetermined(legacy) and _is_undetermined(ietf.split("-")[0]):
        return bool(_words(track.name) & GREEK_TITLE_WORDS)
    return False


def is_english(track: Track) -> bool:
    if track.language in ("eng", "en"):
        return True
    ietf = track.language_ietf
    return ietf == "en" or ietf.startswith("en-")


def matches_language(track: Track, code: Optional[str]) -> bool:
    """Does the track's language match TMDB's original language (ISO 639-1, e.g. 'fr')?"""
    if not code:
        return False
    code = code.lower()
    if track.language_ietf.split("-")[0] == code:
        return True
    return track.language in _alpha3(code)


def _alpha3(code: str) -> set[str]:
    try:
        from babelfish import Language  # installed with guessit
        lang = Language.fromalpha2(code)
    except Exception:
        return set()
    out = {lang.alpha3}
    try:
        out.add(lang.alpha3b)
    except Exception:
        pass
    return out


def _is_undetermined(tag: str) -> bool:
    return tag in ("", "und", "mul", "zxx", "mis")


def _is_score_track(track: Track) -> bool:
    return (track.language == "zxx" or track.language_ietf == "zxx"
            or bool(SCORE_WORDS.search(track.name)))


def _words(text: str) -> set[str]:
    return {w for w in re.split(r"[\W_]+", text.casefold()) if w}


# -- reference choice (Step 4) ------------------------------------------------

def reference_level(track: Track) -> Optional[int]:
    """Level of an eligible text track, or None if it can't be a text reference."""
    return _language_level(track) if track.is_text else None


def image_reference_level(track: Track) -> Optional[int]:
    """Level of an eligible image track (PGS, VobSub), or None. Same rules as text."""
    return _language_level(track) if track.is_image else None


def _language_level(track: Track) -> Optional[int]:
    if track.forced or track.is_commentary:
        return None
    if is_english(track):
        if track.is_sdh:
            return ENGLISH_SDH
        name = track.name.casefold().strip()
        if not name or name in PLAIN_ENGLISH_NAMES:
            return PLAIN_ENGLISH
        return OTHER_ENGLISH
    return OTHER_LANGUAGE


def pick_reference(tracks: Iterable[Track], original_language: Optional[str] = None) -> Optional[Reference]:
    """The best timing reference, or None if the file has no eligible
    subtitle track and no usable audio track.

    Text tracks first, then image tracks (Decisions log 2026-12-18), then
    audio. Within a level: original language first (other-language level
    only), then most events, then file order.
    """
    tracks = list(tracks)

    def key(item):
        lvl, t = item
        orig = 0 if lvl == OTHER_LANGUAGE and matches_language(t, original_language) else 1
        return (lvl, orig, -(t.events or 0), t.id)

    for level_of, image in ((reference_level, False), (image_reference_level, True)):
        eligible = [(level_of(t), t) for t in tracks]
        eligible = [(lvl, t) for lvl, t in eligible if lvl is not None]
        if eligible:
            lvl, best = min(eligible, key=key)
            return Reference(best, lvl, image)
    audio = pick_audio_reference(tracks, original_language)
    return Reference(audio, AUDIO) if audio else None


def pick_audio_reference(tracks: Iterable[Track], original_language: Optional[str] = None) -> Optional[Track]:
    """Audio fallback: not commentary, not a score-only track; original
    language first, then the default track, then file order."""
    audio = [t for t in tracks if t.type == "audio" and not t.is_commentary]
    speech = [t for t in audio if not _is_score_track(t)] or audio
    if not speech:
        return None
    return min(speech, key=lambda t: (not matches_language(t, original_language), not t.default, t.id))


def missing_event_counts(tracks: Iterable[Track]) -> bool:
    """True if an eligible track that could be the reference lacks an event
    count (file not muxed by mkvmerge). The run can then fill them in with
    count_events. Image tracks matter only when there is no text track."""
    return any(t.events is None for t in _counted(list(tracks)))


def _counted(tracks: list[Track]) -> list[Track]:
    text = [t for t in tracks if reference_level(t) is not None]
    return text or [t for t in tracks if image_reference_level(t) is not None]


def count_events(mkv: Path, track_id: int, timeout: int = 600) -> Optional[int]:
    """Count a subtitle track's events with ffprobe (reads the whole file)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", str(track_id), "-count_packets",
             "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(mkv)],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return int(out.stdout.strip().splitlines()[0])
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        log.warning("Could not count events of track %s in %s", track_id, mkv.name)
        return None


def with_event_counts(mkv: Path, inspection: Inspection) -> Inspection:
    """Fill in missing event counts of the eligible tracks that compete to be the reference."""
    if not missing_event_counts(inspection.tracks):
        return inspection
    counted = {t.id for t in _counted(list(inspection.tracks))}
    filled = []
    for t in inspection.tracks:
        if t.events is None and t.id in counted:
            t = Track(**{**t.__dict__, "events": count_events(mkv, t.id)})
        filled.append(t)
    return Inspection(tuple(filled), inspection.duration_seconds, inspection.fps)
