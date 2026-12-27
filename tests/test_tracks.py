"""Track inspection: Greek detection, commentary/forced exclusion, reference
choice, silent-movie signal (SPEC §5 Steps 0, 1, 4; §17).

Most cases are built from samples/track-tags.txt (real mkvmerge output).
"""
import json
from pathlib import Path

import pytest

from subflux import tracks as T
from subflux.tracks import Track

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures"

CODEC_IDS = {"SubRip/SRT": "S_TEXT/UTF8", "HDMV PGS": "S_HDMV/PGS"}


def load_samples() -> dict[str, T.Inspection]:
    """samples/track-tags.txt -> {release name: Inspection}."""
    movies, current = {}, None
    for line in (ROOT / "samples" / "track-tags.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("== "):
            current = line[3:].split("   (")[0].strip()
            movies[current] = []
        elif current and "\t" in line:
            kind, codec, lang, ietf, name, forced = line.split("\t")
            movies[current].append(Track(
                id=len(movies[current]), type=kind, codec=codec,
                codec_id=CODEC_IDS.get(codec, ""),
                language="" if lang == "und" else lang,
                language_ietf="" if ietf == "und" else ietf,
                name=name, forced=forced == "true",
            ))
    return {k: T.Inspection(tuple(v)) for k, v in movies.items()}


SAMPLES = load_samples()


def sample(prefix: str) -> T.Inspection:
    [name] = [n for n in SAMPLES if n.startswith(prefix)]
    return SAMPLES[name]


def sub(lang="", ietf="", name="", forced=False, codec_id="S_TEXT/UTF8", events=None, id=0):
    return Track(id=id, type="subtitles", codec="x", codec_id=codec_id, language=lang,
                 language_ietf=ietf, name=name, forced=forced, events=events)


def audio(lang="", ietf="", name="", default=False, id=0):
    return Track(id=id, type="audio", codec="x", language=lang, language_ietf=ietf,
                 name=name, default=default)


def test_all_samples_loaded():
    assert len(SAMPLES) == 9


# -- Greek detection ----------------------------------------------------------

@pytest.mark.parametrize("track", [
    sub(lang="gre"),
    sub(lang="ell"),
    sub(ietf="el"),
    sub(ietf="el-GR"),
    sub(lang="und", name="Greek"),
    sub(name="Ελληνικά"),
    sub(name="GR"),
    sub(lang="und", ietf="und", name="Gre / PGS"),
    sub(lang="eng", ietf="el"),        # either tag is enough
])
def test_greek(track):
    assert T.is_greek(track)


@pytest.mark.parametrize("track", [
    sub(lang="grc"),
    sub(ietf="grc"),
    sub(lang="grc", name="Greek"),
    sub(lang="eng", name="Greek"),     # title only counts when the language is unknown
    sub(name="Green"),
    sub(name="Gregory commentary"),
    sub(lang="ger"),
])
def test_not_greek(track):
    assert not T.is_greek(track)


@pytest.mark.parametrize("movie, expected", [
    ("Amadeus", True),
    ("Memoirs", True),
    ("Se7en", True),
    ("One.False.Move", True),
    ("Scarlet.Street", False),
    ("The Uprising", False),
    ("Nashville", False),
    ("Ikiru", False),
    ("Kwaidan", False),
])
def test_full_greek_subs_in_samples(movie, expected):
    assert sample(movie).has_full_greek_subs is expected


def test_greek_pgs_counts_as_full_greek_subs():
    assert T.Inspection((sub(lang="gre", ietf="el", name="PGS", codec_id="S_HDMV/PGS"),)).has_full_greek_subs


def test_forced_or_commentary_greek_is_not_full_subs():
    i = T.Inspection((
        sub(lang="gre", forced=True),
        sub(lang="gre", name="Commentary #1 / PGS", codec_id="S_HDMV/PGS"),
        sub(name="Ελληνικά", forced=True),
    ))
    assert not i.has_full_greek_subs


def test_greek_audio():
    assert T.Inspection((audio(lang="gre"),)).has_greek_audio
    assert T.Inspection((audio(ietf="el-GR"),)).has_greek_audio
    assert not T.Inspection((audio(lang="gre", name="Commentary"),)).has_greek_audio
    assert not T.Inspection((audio(lang="grc"),)).has_greek_audio
    assert not any(s.has_greek_audio for s in SAMPLES.values())


# -- reference choice ---------------------------------------------------------

@pytest.mark.parametrize("movie, level, name", [
    ("Scarlet.Street", T.PLAIN_ENGLISH, "American English"),
    ("The Uprising", T.PLAIN_ENGLISH, ""),
    ("Nashville", T.PLAIN_ENGLISH, "American English"),
    ("One.False.Move", T.PLAIN_ENGLISH, "American"),
    ("Ikiru", T.PLAIN_ENGLISH, "American English"),
    ("Kwaidan", T.PLAIN_ENGLISH, "American English"),
    ("Amadeus", T.PLAIN_ENGLISH, ""),
    ("Memoirs", T.PLAIN_ENGLISH, "American"),   # not the forced SRT, not PGS, not SDH
    ("Se7en", T.PLAIN_ENGLISH, ""),
])
def test_reference_in_samples(movie, level, name):
    ref = sample(movie).reference()
    assert (ref.level, ref.track.name, ref.track.codec_id) == (level, name, "S_TEXT/UTF8")


def test_most_events_wins_within_level():
    i = T.Inspection((
        sub(lang="eng", name="American", events=900, id=1),
        sub(lang="eng", name="British", events=1100, id=2),
        sub(lang="eng", name="SDH", events=1500, id=3),
        sub(lang="eng", name="Commentary #1", events=3000, id=4),
    ))
    assert i.reference().track.id == 2


def test_sdh_only_when_no_plain_english():
    i = T.Inspection((
        sub(lang="eng", name="American / SDH", events=1500, id=1),
        sub(lang="fre", name="", events=1200, id=2),
    ))
    assert i.reference().level == T.ENGLISH_SDH


def test_unusual_english_name_ranks_after_plain_before_sdh():
    alt = sub(lang="eng", name="Alternate", id=1)
    plain = sub(lang="eng", name="British", id=2)
    sdh = sub(lang="eng", name="SDH", id=3)
    assert T.pick_reference([alt, sdh, plain]).track.id == 2
    assert T.pick_reference([alt, sdh]).track.id == 1


def test_english_by_ietf_only():
    assert T.pick_reference([sub(ietf="en-US", name="")]).level == T.PLAIN_ENGLISH


def test_other_language_prefers_original_language():
    tracks = [
        sub(lang="spa", events=1500, id=1),
        sub(lang="fre", ietf="fr-FR", events=1000, id=2),
        sub(lang="fra", events=900, id=3),
        sub(lang="eng", forced=True, id=4),
        sub(lang="eng", codec_id="S_HDMV/PGS", id=5),
    ]
    assert T.pick_reference(tracks, "fr").track.id == 2
    assert T.pick_reference(tracks).track.id == 1          # no TMDB info: most events
    assert T.pick_reference(tracks[2:], "fr").track.id == 3  # legacy "fra" matches too


def test_ass_and_webvtt_are_text():
    assert T.pick_reference([sub(lang="eng", codec_id="S_TEXT/ASS")]).kind == "text"
    assert T.pick_reference([sub(lang="eng", codec_id="S_TEXT/WEBVTT")]).kind == "text"


def test_image_track_when_no_text_track():
    """Decisions log 2026-12-18: same order as text tracks, after every text track."""
    pgs = dict(codec_id="S_HDMV/PGS")
    tracks = [
        audio(lang="eng", id=1),
        sub(lang="eng", name="SDH", events=2536, id=5, **pgs),
        sub(lang="eng", name="Commentary", events=3000, id=6, **pgs),
        sub(lang="eng", forced=True, events=4000, id=7, **pgs),
        sub(lang="fre", events=2000, id=8, **pgs),
        sub(lang="eng", events=1740, id=4, **pgs),
    ]
    ref = T.pick_reference(tracks)
    assert (ref.kind, ref.level, ref.track.id) == ("image", T.PLAIN_ENGLISH, 4)
    assert ref.describe().startswith("image subtitles, plain English")
    assert T.pick_reference(tracks[:2] + tracks[4:5]).track.id == 5   # SDH before other languages
    assert T.pick_reference(tracks + [sub(lang="spa", id=9)]).kind == "text"  # any text track first
    assert T.pick_reference([sub(lang="eng", codec_id="S_VOBSUB")]).kind == "image"


def test_audio_fallback_when_no_eligible_subtitle_track():
    tracks = [
        audio(lang="eng", name="Commentary by the director", id=1),
        audio(lang="zxx", name="Isolated Score", id=2),
        audio(lang="jpn", name="Japanese", id=3),
        audio(lang="eng", name="English dub", default=True, id=4),
        sub(lang="eng", codec_id="S_HDMV/PGS", forced=True, id=5),
        sub(lang="eng", codec_id="S_HDMV/PGS", name="Commentary", id=6),
    ]
    ref = T.pick_reference(tracks, "ja")
    assert (ref.kind, ref.track.id) == ("audio", 3)
    assert T.pick_reference(tracks).track.id == 4  # no original language: default track


def test_no_reference_at_all():
    assert T.pick_reference([sub(lang="eng", codec_id="S_HDMV/PGS", forced=True)]) is None


def test_event_counts_needed_for_image_tracks_only_without_text():
    pgs = sub(lang="eng", codec_id="S_HDMV/PGS", id=5)
    assert T.missing_event_counts([pgs])
    assert not T.missing_event_counts([pgs, sub(lang="eng", events=900, id=3)])


# -- silent-movie signal ------------------------------------------------------

def test_silent_signal():
    assert T.Inspection((audio(lang="zxx"),)).silent_audio_signal
    assert T.Inspection((audio(name="Orchestral Score"), audio(name="Organ music"))).silent_audio_signal
    assert T.Inspection((audio(lang="zxx"), audio(lang="eng", name="Commentary"))).silent_audio_signal
    assert not T.Inspection((audio(lang="eng"),)).silent_audio_signal
    assert not T.Inspection(()).silent_audio_signal


def test_amadeus_isolated_score_is_not_silent():
    """A zxx score track next to normal English audio: all tracks must qualify."""
    assert not sample("Amadeus").silent_audio_signal
    assert not any(s.silent_audio_signal for s in SAMPLES.values())


# -- real mkvmerge output -----------------------------------------------------

def test_parse_real_mkvmerge_json():
    data = json.loads((FIXTURES / "mkvmerge.json").read_text(encoding="utf-8"))
    i = T.parse_mkvmerge(data)
    by_id = {t.id: t for t in i.tracks}
    assert [t.type for t in i.tracks] == ["video", "audio", "subtitles", "subtitles", "subtitles", "subtitles"]
    assert by_id[2].language == "eng" and by_id[2].language_ietf == "en"
    assert by_id[2].events == 3
    assert by_id[3].is_sdh
    assert T.is_greek(by_id[4]) and not by_id[4].forced
    assert T.is_greek(by_id[5]) and by_id[5].forced
    assert i.reference().track.id == 2
    assert i.has_full_greek_subs
    assert i.duration_seconds == 8.021              # running time, for the TMDB tiebreaker
