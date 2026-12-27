"""Subtitle normalization: encodings, formats, archives, Greek check, hash (SPEC §5 Steps 2-3, §17)."""
import subprocess
import zipfile
from pathlib import Path

import pytest

from subflux import subtitles as S

# Enough Greek dialogue to pass the Greek check, with accented capitals
# (Ά, Έ, Ό) that differ between Windows-1253 and ISO-8859-7.
GREEK_LINES = [
    "Άκουσέ με προσεκτικά, δεν έχουμε πολύ χρόνο.",
    "Έλα μαζί μου, πριν έρθουν οι φρουροί.",
    "Όλα θα πάνε καλά, σου το υπόσχομαι.",
    "Πού είναι ο πατέρας σου; Τον είδες σήμερα;",
    "Ναι, ήταν στο λιμάνι με τους ψαράδες.",
    "<i>Μας επιτίθενται! Ανάψτε φωτιά!</i>",
]


def srt(lines, start=1):
    out = []
    for i, line in enumerate(lines):
        s = start + i * 3
        out.append(f"{i + 1}\r\n00:00:{s:02d},000 --> 00:00:{s + 2:02d},500\r\n{line}\r\n")
    return "\r\n".join(out)


GREEK_SRT = srt(GREEK_LINES * 3)


def write(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return p


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    return w


# -- encodings -------------------------------------------------------------------

@pytest.mark.parametrize("encoding,expected", [
    ("cp1253", "cp1253"),
    ("iso-8859-7", "iso-8859-7"),
    ("utf-8", "utf-8"),
    ("utf-8-sig", "utf-8-sig"),
    ("utf-16", "utf-16"),
])
def test_greek_encodings_decoded(tmp_path, work, encoding, expected):
    [p] = S.prepare(write(tmp_path, "a.srt", GREEK_SRT.encode(encoding)), work)
    assert p.encoding == expected
    assert "Άκουσέ με" in p.srt and "Όλα θα πάνε" in p.srt and "Έλα" in p.srt
    assert p.is_greek


def test_windows_1253_and_iso_8859_7_told_apart():
    # Ά is 0xA2 in Windows-1253 but 0xB6 in ISO-8859-7 (¶ in Windows-1253)
    assert S.decode("Άλλο".encode("cp1253") + "ένα".encode("cp1253"))[1] == "cp1253"
    assert S.decode("Άλλο ένα".encode("iso-8859-7"))[1] == "iso-8859-7"


def test_conversion_described(tmp_path, work):
    [p] = S.prepare(write(tmp_path, "a.srt", GREEK_SRT.encode("cp1253")), work)
    assert p.describe_conversion() == "Converted from Windows-1253 to UTF-8"
    for name, enc in (("b.srt", "utf-8"), ("c.srt", "utf-8-sig")):
        [u] = S.prepare(write(tmp_path, name, GREEK_SRT.encode(enc)), work)
        assert u.describe_conversion() is None and not u.converted


def test_srt_text_kept_exactly(tmp_path, work):
    [p] = S.prepare(write(tmp_path, "a.srt", GREEK_SRT.encode("cp1253")), work)
    assert p.srt == GREEK_SRT.replace("\r\n", "\n")


def test_russian_cp1251_is_not_taken_for_greek(tmp_path, work):
    russian = srt(["Послушай меня внимательно, у нас мало времени.",
                   "Пойдём со мной, пока не пришла стража.",
                   "Всё будет хорошо, я тебе обещаю."] * 8)
    [p] = S.prepare(write(tmp_path, "ru.srt", russian.encode("cp1251")), work)
    assert not p.is_greek
    assert "внимательно" in p.srt


def test_english_is_not_greek(tmp_path, work):
    [p] = S.prepare(write(tmp_path, "en.srt", srt(["Listen to me carefully, we don't have much time."] * 20)), work)
    assert not p.is_greek and p.greek_share == 0


def test_a_few_greek_words_are_not_enough(tmp_path, work):
    [p] = S.prepare(write(tmp_path, "short.srt", srt(["Ναι.", "Όχι."])), work)
    assert p.greek_share == 1.0 and not p.is_greek


def test_greek_with_some_english_lines_passes(tmp_path, work):
    lines = GREEK_LINES * 3 + ["♪ Hey Jude, don't make it bad ♪"] * 3
    [p] = S.prepare(write(tmp_path, "mix.srt", srt(lines)), work)
    assert p.is_greek and p.greek_share < 1


# -- formats -----------------------------------------------------------------------

ASS = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
""" + "".join(
    f"Dialogue: 0,0:00:{i * 3 + 1:02d}.00,0:00:{i * 3 + 3:02d}.50,Default,,0,0,0,,{{\\an8}}{line}\\NΔεύτερη γραμμή εδώ.\n"
    for i, line in enumerate(GREEK_LINES * 2)
) + "Comment: 0,0:00:50.00,0:00:51.00,Default,,0,0,0,,σχόλιο που δεν φαίνεται\n"


def test_ass_converted_to_srt(tmp_path, work):
    [p] = S.prepare(write(tmp_path, "a.ass", ASS.encode("cp1253")), work)
    assert p.original_format == "ass" and p.encoding == "cp1253"
    assert p.describe_conversion() == "Converted from Windows-1253 to UTF-8; Converted from ASS to SRT"
    assert "00:00:01,000 --> 00:00:03,500" in p.srt
    assert "Άκουσέ με" in p.srt and "\\an8" not in p.srt and "Δεύτερη γραμμή" in p.srt
    assert "σχόλιο" not in p.srt            # comments are not dialogue
    assert p.is_greek


def test_vtt_converted(tmp_path, work):
    vtt = "WEBVTT\n\n" + "\n".join(
        f"00:00:{i * 3 + 1:02d}.000 --> 00:00:{i * 3 + 3:02d}.000\n{line}\n" for i, line in enumerate(GREEK_LINES * 3))
    [p] = S.prepare(write(tmp_path, "a.vtt", vtt), work)
    assert p.original_format == "vtt" and "00:00:01,000 --> 00:00:03,000" in p.srt


def test_microdvd_needs_the_movie_frame_rate(tmp_path, work):
    sub = "".join(f"{{{i * 72 + 24}}}{{{i * 72 + 60}}}{line}\n" for i, line in enumerate(GREEK_LINES * 3))
    path = write(tmp_path, "a.sub", sub)
    with pytest.raises(S.NormalizeError, match="frame rate"):
        S.prepare(path, work)
    [p] = S.prepare(path, work, fps=24.0)
    assert "00:00:01,000 --> 00:00:02,500" in p.srt


def test_srt_with_wrong_extension_is_read_as_srt(tmp_path, work):
    [p] = S.prepare(write(tmp_path, "a.vtt", GREEK_SRT), work)
    assert p.srt == GREEK_SRT.replace("\r\n", "\n")


@pytest.mark.parametrize("name,data,message", [
    ("empty.srt", b"", "empty"),
    ("junk.srt", "just some text, no timings\n", "no subtitle timings"),
    ("movie.nfo", "info", "not a subtitle"),
])
def test_unusable_files(tmp_path, work, name, data, message):
    with pytest.raises(S.NormalizeError, match=message):
        S.prepare(write(tmp_path, name, data), work)


# -- identity ------------------------------------------------------------------------

def test_hash_ignores_timing_encoding_and_formatting(tmp_path, work):
    a = S.prepare(write(tmp_path, "a.srt", GREEK_SRT.encode("cp1253")), work)[0]
    shifted = srt([l.replace("<i>", "").replace("</i>", "") for l in GREEK_LINES * 3], start=40)
    b = S.prepare(write(tmp_path, "b.srt", shifted), work)[0]
    assert a.text_hash == b.text_hash


def test_hash_changes_with_text(tmp_path, work):
    a = S.prepare(write(tmp_path, "a.srt", GREEK_SRT), work)[0]
    b = S.prepare(write(tmp_path, "b.srt", GREEK_SRT.replace("λιμάνι", "χωριό")), work)[0]
    assert a.text_hash != b.text_hash


# -- archives ------------------------------------------------------------------------

def test_zip_each_subtitle_is_a_candidate(tmp_path, work):
    archive = tmp_path / "subs.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("Movie.2020.CD1.srt", GREEK_SRT.encode("cp1253"))
        z.writestr("extra/Movie.2020.ass", ASS)
        z.writestr("info.nfo", "release info")
        z.writestr("cover.jpg", b"\xff\xd8\xff")
    before = archive.read_bytes()
    found = S.prepare(archive, work)
    assert sorted(p.name for p in found) == ["Movie.2020.CD1.srt", "Movie.2020.ass"]
    assert {p.archive_member for p in found} == {"Movie.2020.CD1.srt", "extra/Movie.2020.ass"}
    assert all(p.source == archive and p.is_greek for p in found)
    assert archive.read_bytes() == before                   # archive untouched (safe for /subs)


def test_7z(tmp_path, work):
    src = tmp_path / "src"
    src.mkdir()
    (src / "Movie.srt").write_bytes(GREEK_SRT.encode("iso-8859-7"))
    archive = tmp_path / "subs.7z"
    subprocess.run(["7z", "a", "-bd", str(archive), str(src / "Movie.srt")], check=True, capture_output=True)
    [p] = S.prepare(archive, work)
    assert p.encoding == "iso-8859-7" and p.is_greek


def test_archive_cannot_write_outside_work_folder(tmp_path, work):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("../../escaped.srt", GREEK_SRT)
        z.writestr("ok.srt", GREEK_SRT)
    found = S.prepare(archive, work)
    assert not (tmp_path / "escaped.srt").exists() and not (tmp_path.parent / "escaped.srt").exists()
    assert all(work in p.parents for p, _ in S.extract(archive, work))
    assert "ok.srt" in {p.name for p in found}


def test_broken_archive_gives_no_candidates(tmp_path, work):
    assert S.prepare(write(tmp_path, "broken.zip", b"PK\x03\x04 not really"), work) == []


def test_unusable_member_skipped(tmp_path, work):
    archive = tmp_path / "subs.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("good.srt", GREEK_SRT)
        z.writestr("empty.srt", b"")
    assert [p.name for p in S.prepare(archive, work)] == ["good.srt"]


def test_archive_that_unpacks_too_big_is_not_unpacked(tmp_path, work, monkeypatch):
    monkeypatch.setattr(S, "MAX_ARCHIVE_UNPACKED", 100_000)
    archive = tmp_path / "bomb.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("ok.srt", GREEK_SRT)
        z.writestr("padding.bin", b"\0" * 200_000)       # compresses to almost nothing
    assert S.archive_size(archive) > 200_000
    assert S.extract(archive, work) == []
    assert not list(work.rglob("padding.bin"))


def test_archive_under_the_limit_is_unpacked(tmp_path, work, monkeypatch):
    monkeypatch.setattr(S, "MAX_ARCHIVE_UNPACKED", 100_000)
    archive = tmp_path / "small.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("ok.srt", GREEK_SRT)
    assert [p.name for p, _ in S.extract(archive, work)] == ["ok.srt"]
