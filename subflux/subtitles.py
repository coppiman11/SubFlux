"""Subtitle normalization (SPEC §5 Step 2 Greek check and dedup, Step 3).

Every candidate, wherever it came from, goes through prepare():

- archives (zip, rar, 7z) are unpacked into the work folder; each subtitle
  file inside is a separate candidate; the archive itself is never changed
- the text is decoded (Greek subs are often Windows-1253 or ISO-8859-7) and
  kept as UTF-8
- other formats (ASS, SSA, WebVTT, MicroDVD) are converted to SRT
- the text must be mostly Greek letters (sources mislabel languages)
- a hash of the text alone (timing ignored) identifies the subtitle, so the
  same sub found twice, or re-timed, is recognized as one

Only reads source files; anything written goes to the work folder.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pysubs2
from charset_normalizer import from_bytes

log = logging.getLogger("subflux.subtitles")

SUBTITLE_SUFFIXES = {".srt", ".ass", ".ssa", ".vtt", ".sub"}
ARCHIVE_SUFFIXES = {".zip", ".rar", ".7z"}
MAX_SUBTITLE_BYTES = 5 * 1024 * 1024        # a feature film's SRT is ~100 KB
MAX_ARCHIVE_FILES = 200
MAX_ARCHIVE_UNPACKED = 50 * 1024 * 1024    # security audit 2026-12-27: no zip bombs
MIN_GREEK_SHARE = 0.5                       # of all letters in the dialogue
MIN_GREEK_LETTERS = 100                     # a few lines are not a movie's subs

_GREEK_ENCODINGS = ("cp1253", "iso-8859-7")
_SRT_TIME_COMMA = re.compile(r"\d{1,2}:\d{2}:\d{2},\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2},\d{1,3}")
_MIDWORD_FINAL_SIGMA = re.compile(r"ς(?=[^\W\d_])")   # real Greek uses ς only at the end of a word
_SRT_TIME = re.compile(r"\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}")
_TAGS = re.compile(r"\{[^}]*\}|<[^>]*>")    # ASS overrides {\an8}, HTML <i>, <font ...>


class NormalizeError(Exception):
    """The file cannot be used as a subtitle (unreadable, empty, unknown format)."""


@dataclass(frozen=True)
class Prepared:
    source: Path                    # the file or archive the candidate came from
    name: str                       # original file name (inside the archive, if any)
    archive_member: Optional[str]   # path inside the archive, when from one
    encoding: str                   # what the original was in, e.g. cp1253, utf-8
    original_format: str            # srt, ass, ssa, vtt, sub
    srt: str                        # UTF-8 SRT text
    greek_share: float
    greek_letters: int
    text_hash: str
    file: Optional[Path] = None     # the file actually read (an archive member: its extracted copy)

    @property
    def is_greek(self) -> bool:
        return self.greek_share >= MIN_GREEK_SHARE and self.greek_letters >= MIN_GREEK_LETTERS

    @property
    def converted(self) -> bool:
        """True when the encoding or the format changed (for 'what changed', SPEC §10)."""
        return self.encoding not in PLAIN_UTF8 or self.original_format != "srt"

    def describe_conversion(self) -> Optional[str]:
        parts = []
        if self.encoding not in PLAIN_UTF8:
            parts.append(f"Converted from {ENCODING_NAMES.get(self.encoding, self.encoding)} to UTF-8")
        if self.original_format != "srt":
            parts.append(f"Converted from {self.original_format.upper()} to SRT")
        return "; ".join(parts) or None


# Already UTF-8 (a BOM is only a marker; dropping it is not worth reporting)
PLAIN_UTF8 = ("utf-8", "ascii", "utf-8-sig")

ENCODING_NAMES = {
    "cp1253": "Windows-1253",
    "iso-8859-7": "ISO-8859-7",
    "utf-16": "UTF-16",
}


# -- entry point ----------------------------------------------------------------

def prepare(path: Path, work_dir: Path, fps: Optional[float] = None) -> list[Prepared]:
    """All usable subtitle candidates in a file or archive.

    Raises NormalizeError for a single file that cannot be used. For an
    archive, unusable members are logged and left out.
    fps: the movie's frame rate, needed only for frame-based MicroDVD .sub.
    """
    suffix = path.suffix.lower()
    if suffix in ARCHIVE_SUFFIXES:
        out = []
        for member, rel in extract(path, work_dir):
            try:
                out.append(_prepare_file(member, source=path, name=member.name, archive_member=rel, fps=fps))
            except NormalizeError as exc:
                log.info("Skipping %s in %s: %s", rel, path.name, exc)
        return out
    if suffix not in SUBTITLE_SUFFIXES:
        raise NormalizeError(f"not a subtitle file ({path.suffix or 'no extension'})")
    return [_prepare_file(path, source=path, name=path.name, archive_member=None, fps=fps)]


def _prepare_file(path: Path, source: Path, name: str, archive_member: Optional[str],
                  fps: Optional[float]) -> Prepared:
    size = path.stat().st_size
    if size == 0:
        raise NormalizeError("empty file")
    if size > MAX_SUBTITLE_BYTES:
        raise NormalizeError(f"too large for a subtitle ({size // 1024} KB)")
    text, encoding = decode(path.read_bytes())
    fmt = path.suffix.lower().lstrip(".")
    srt = to_srt(text, fmt, fps)
    share, letters = greek_share(srt)
    return Prepared(
        source=source, name=name, archive_member=archive_member, encoding=encoding,
        original_format=fmt, srt=srt, greek_share=share, greek_letters=letters,
        text_hash=text_hash(srt), file=path,
    )


# -- encoding -------------------------------------------------------------------

def decode(raw: bytes) -> tuple[str, str]:
    """Text and the encoding it was in.

    UTF-8 (with or without BOM) and UTF-16 with BOM are taken as they are.
    Otherwise the two Greek code pages are tried and the one that reads as
    more Greek wins: they differ mainly in the accented capitals (Ά is 0xA2
    in Windows-1253 and 0xB6 in ISO-8859-7, where Windows-1253 has ¶).
    Anything else falls back to charset detection; the Greek check later
    rejects it if it is not Greek.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace"), "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace"), "utf-16"
    try:
        text = raw.decode("utf-8")
        return text, "ascii" if text.isascii() else "utf-8"
    except UnicodeDecodeError:
        pass

    best: Optional[tuple[float, str, str]] = None
    for enc in _GREEK_ENCODINGS:
        text = raw.decode(enc, errors="replace")
        if "\ufffd" in text:     # a byte this code page does not define: not Greek in it
            continue
        score = _greek_reading_score(text)
        if best is None or score > best[0]:
            best = (score, text, enc)
    if best is not None and best[0] > 0:
        return best[1], best[2]

    guess = from_bytes(raw).best()
    if guess is not None:
        return str(guess), guess.encoding
    return raw.decode("cp1253", errors="replace"), "cp1253"


def _greek_reading_score(text: str) -> float:
    """Greek letters, minus heavy penalties for what a wrong code page leaves:
    ¶ standing in for Ά, stray C1 control codes, and ς inside a word (in
    Windows-1251 Cyrillic the same byte is т, so Russian read as Greek is
    full of them)."""
    greek = sum(1 for c in text if _is_greek_letter(c))
    bad = sum(1 for c in text if c == "¶" or "\x80" <= c <= "\x9f")
    bad += len(_MIDWORD_FINAL_SIGMA.findall(text))
    return greek - 20 * bad


# -- format ---------------------------------------------------------------------

def to_srt(text: str, fmt: str, fps: Optional[float] = None) -> str:
    """SRT text. SRT files keep their text exactly (only line endings are
    unified); other formats are converted with pysubs2."""
    text = text.lstrip("\ufeff")
    head = text[:2000]
    looks_srt = (_SRT_TIME_COMMA.search(head) and "[Script Info]" not in head
                 and not head.lstrip().startswith("WEBVTT"))
    if fmt == "srt" or (fmt != "sub" and looks_srt):
        if not _SRT_TIME.search(text):
            raise NormalizeError("no subtitle timings found")
        return _unify_newlines(text)
    try:
        subs = pysubs2.SSAFile.from_string(text, fps=fps) if fps else pysubs2.SSAFile.from_string(text)
    except pysubs2.exceptions.UnknownFPSError:
        raise NormalizeError("frame-based subtitle and the movie's frame rate is unknown")
    except Exception as exc:  # pysubs2 raises a range of errors on bad input
        raise NormalizeError(f"cannot read as a subtitle ({exc.__class__.__name__})")
    subs.events = [e for e in subs.events if not e.is_comment and e.plaintext.strip()]
    if not subs.events:
        raise NormalizeError("no subtitle lines found")
    return _unify_newlines(subs.to_string("srt"))


def _unify_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


# -- Greek check and identity ------------------------------------------------------

def dialogue_lines(srt: str) -> list[str]:
    """The text lines of an SRT, without numbers, timings or formatting."""
    out = []
    for line in srt.split("\n"):
        s = line.strip()
        if not s or s.isdigit() or _SRT_TIME.search(s):
            continue
        s = _TAGS.sub("", s).strip()
        if s:
            out.append(s)
    return out


def _is_greek_letter(c: str) -> bool:
    return ("\u0370" <= c <= "\u03ff" or "\u1f00" <= c <= "\u1fff") and c.isalpha()


def greek_share(srt: str) -> tuple[float, int]:
    """Share of Greek among all letters of the dialogue, and the Greek letter
    count. Text that is not real Greek (ς inside words) counts as none."""
    greek = letters = 0
    lines = dialogue_lines(srt)
    sigmas = sum(len(_MIDWORD_FINAL_SIGMA.findall(line)) for line in lines)
    words = sum(len(line.split()) for line in lines)
    if words and sigmas > max(3, words * 0.02):
        return 0.0, 0
    for line in lines:
        for c in line:
            if c.isalpha():
                letters += 1
                if _is_greek_letter(c):
                    greek += 1
    return (greek / letters if letters else 0.0), greek


def text_hash(srt: str) -> str:
    """Identity of a subtitle's text, ignoring timing, numbering, formatting,
    case and spacing: a re-timed or re-encoded copy has the same hash."""
    lines = []
    for line in dialogue_lines(srt):
        norm = unicodedata.normalize("NFC", line).casefold()
        norm = " ".join(norm.split())
        if norm:
            lines.append(norm)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def file_hash(srt: str) -> str:
    """Identity of a subtitle's words and timings, ignoring numbering,
    formatting, case, spacing and encoding: a re-timed copy differs, a
    renamed or re-encoded one does not (Decisions log 2026-12-18)."""
    rows = []
    for e in pysubs2.SSAFile.from_string(srt, format_="srt").events:
        words = [" ".join(unicodedata.normalize("NFC", line).casefold().split())
                 for line in dialogue_lines(e.text.replace("\\N", "\n"))]
        words = [w for w in words if w]
        if words:
            rows.append(f"{e.start}|{e.end}|" + "\n".join(words))
    rows.sort()
    return hashlib.sha256("\n\n".join(rows).encode("utf-8")).hexdigest()


# -- archives ---------------------------------------------------------------------

def archive_size(archive: Path) -> Optional[int]:
    """Total unpacked size the archive declares (lsar, part of unar), or None if
    it can't be read (unar then decides; the size is checked again after)."""
    try:
        out = subprocess.run(["lsar", "-j", str(archive)], capture_output=True, text=True, timeout=60, check=False)
        data = json.loads(out.stdout)
        return sum(int(e.get("XADFileSize") or 0) for e in data.get("lsarContents", []))
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, AttributeError):
        return None

def extract(archive: Path, work_dir: Path) -> list[tuple[Path, str]]:
    """Unpack an archive into its own folder under work_dir and return the
    subtitle files in it (path, path inside the archive). The archive is only
    read, so this is safe for /subs. Everything else unpacked is left in the
    work folder, which is emptied after each unit."""
    declared = archive_size(archive)
    if declared is not None and declared > MAX_ARCHIVE_UNPACKED:
        log.warning("Not unpacking %s: it would unpack to %d MB (limit %d MB)", archive.name,
                    declared // 2**20, MAX_ARCHIVE_UNPACKED // 2**20)
        return []
    dest = work_dir / "archives" / f"{archive.stem}-{hashlib.sha1(str(archive).encode()).hexdigest()[:8]}"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    try:
        out = subprocess.run(
            ["unar", "-quiet", "-force-overwrite", "-no-directory", "-output-directory", str(dest), str(archive)],
            capture_output=True, text=True, timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("Could not unpack %s: %s", archive.name, exc)
        return []
    if out.returncode != 0:
        log.warning("Could not unpack %s: %s", archive.name, (out.stderr or out.stdout).strip()[:200])
        return []

    unpacked = sum(p.stat().st_size for p in dest.rglob("*") if p.is_file() and not p.is_symlink())
    if unpacked > MAX_ARCHIVE_UNPACKED:     # the archive understated its size
        log.warning("Not using %s: it unpacked to %d MB (limit %d MB)", archive.name,
                    unpacked // 2**20, MAX_ARCHIVE_UNPACKED // 2**20)
        shutil.rmtree(dest, ignore_errors=True)
        return []
    root = dest.resolve()
    found: list[tuple[Path, str]] = []
    for p in sorted(dest.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        real = p.resolve()
        if root not in real.parents:      # never follow anything out of the folder
            continue
        if p.suffix.lower() in SUBTITLE_SUFFIXES:
            found.append((p, str(p.relative_to(dest))))
        if len(found) >= MAX_ARCHIVE_FILES:
            log.warning("%s holds more than %d subtitles; using the first ones", archive.name, MAX_ARCHIVE_FILES)
            break
    return found
