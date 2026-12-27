"""Local collection: names, index, matching, in-folder subs (SPEC §7, §17)."""
from pathlib import Path

import pytest

from subflux import collection as C, db
from subflux.names import Release, parse_release, release_type
from subflux.tmdb import Movie

SAMPLES = Path(__file__).parent.parent / "samples" / "subs-listing.txt"


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def index(conn, names):
    C.index_names(conn, names)


# -- names ----------------------------------------------------------------------

@pytest.mark.parametrize("filename,stem", [
    ("Garden.State.2004.720p.BluRay.x264-GRPDD.srt", "Garden.State.2004.720p.BluRay.x264-GRPDD"),
    ("Movie.2020.1080p.BluRay.x264-GrpA.ell.srt", "Movie.2020.1080p.BluRay.x264-GrpA"),
    ("Movie.2020.1080p.BluRay.x264-GrpA (1).srt", "Movie.2020.1080p.BluRay.x264-GrpA"),
    ("Movie.2020.1080p.BluRay.x264-GrpA.ell (1).srt", "Movie.2020.1080p.BluRay.x264-GrpA"),
    ("Movie.2020.1080p.BluRay.x264-GrpA (2).gr.srt", "Movie.2020.1080p.BluRay.x264-GrpA"),
    ("Fahrenheit 451 1966 720p BluRay FLAC x264-GRPEE.srt", "Fahrenheit 451 1966 720p BluRay FLAC x264-GRPEE"),
    ("Movie.2020.ass", "Movie.2020"),
])
def test_release_stem(filename, stem):
    assert C.release_stem(filename) == stem


def test_sub_name_parts():
    r = C.parse_sub_name("The.Great.Escape.1963.1080p.BluRay.DTS.x264-GrpA.ell (1).srt")
    assert r.titles[0] == "The Great Escape" and r.year == 1963 and r.group == "GrpA"
    assert r.source == "Blu-ray" and not r.is_episode


@pytest.mark.parametrize("filename", [
    "Friends.S07E23.720p.BluRay.DD5.1.x264-GrpF.srt",
    "5x02 The House of Black and White.srt",
    "Twin.Peaks.S02E11.Masked.Ball.720p.BluRay.DD5.1.x264-GRPDD.srt",
])
def test_episodes_recognized(filename):
    assert C.parse_sub_name(filename).is_episode


def test_sample_listing_parses():
    paths = [l.split("/mnt/user/subs/", 1)[1] for l in SAMPLES.read_text("utf-8").splitlines()
             if l.startswith("/mnt/user/subs/")]
    parsed = [C.parse_sub_name(Path(p).name) for p in paths]
    movies = [r for r in parsed if not r.is_episode]
    assert len(paths) > 25
    assert all(r.titles for r in movies)
    assert sum(1 for r in movies if r.year) > len(movies) * 0.9


# -- matching -----------------------------------------------------------------------

def folder(name):
    return parse_release(name)


def test_priority_group_then_source_then_other(conn):
    index(conn, [
        "24/The.Great.Escape.1963.1080p.BluRay.DTS.x264-GrpA.srt",
        "3/The.Great.Escape.1963.720p.BluRay.x264-GRPDD.srt",
        "5/The.Great.Escape.1963.1080p.WEB-DL.DD2.0.H.264-GRP.srt",
        "6/The.Great.Escape.srt",
        "7/The.Great.Escape.1985.720p.BluRay.x264-GRPDD.srt",      # another film, another year
        "8/The.Great.Escapade.1963.720p.BluRay.x264-GRPDD.srt",    # almost the same title: last
    ])
    m = C.find(conn, Path("/subs"), folder("The.Great.Escape.1963.1080p.BluRay.x265-GrpA"))
    assert [(x.rel_path.split("/")[0], x.priority) for x in m] == [
        ("24", C.SAME_GROUP), ("3", C.SAME_SOURCE), ("5", C.OTHER), ("6", C.NO_YEAR), ("8", C.SIMILAR)]
    assert m[0].path == Path("/subs/24/The.Great.Escape.1963.1080p.BluRay.DTS.x264-GrpA.srt")
    assert m[0].reason == "same title, year and release group"


def test_group_match_ignores_case(conn):
    index(conn, ["1/Movie.Name.2020.1080p.BluRay.x264-grpa.srt"])
    [m] = C.find(conn, Path("/subs"), folder("Movie.Name.2020.1080p.BluRay.x264-GrpA"))
    assert m.priority == C.SAME_GROUP


def test_uhd_is_its_own_release_type():
    """Decisions log 2026-12-21: UHD no longer counts as the same source as Blu-ray."""
    assert not C.same_source("Ultra HD Blu-ray", "Blu-ray")
    assert C.same_source("Ultra HD Blu-ray", "Ultra HD Blu-ray") and C.same_source("Blu-ray", "Blu-ray")
    assert not C.same_source("Web", "Blu-ray") and not C.same_source(None, None)
    assert C.same_source("Camera", "camera") and not C.same_source("Camera", "Telecine")


@pytest.mark.parametrize("name, kind", [
    ("Movie.2019.2160p.UHD.BluRay.x265-GRP", "uhd"),
    ("Movie.2019.2160p.BluRay.REMUX-GRP", "uhd"),
    ("Movie 2019 UHDBD 2160p", "uhd"),
    ("Movie.2019.1080p.BluRay.x264-GRP", "bluray"),
    ("Movie.2019.BDRip.x264-GRP", "bluray"),
    ("Movie.2019.BRRip.x264-GRP", "bluray"),
    ("Movie.2019.BDRemux-GRP", "bluray"),
    ("Inception 2010 1080p BrRip x264 GRPP (DVD)", "bluray"),
    ("Movie.2019.1080p.WEB-DL.H264-GRP", "web"),
    ("Movie.2019.WEBRip.x264-GRP", "web"),
    ("Movie.2019.DVDRip.XviD-GRP", "dvd"),
    ("Movie.2019.HDTV.x264-GRP", "hdtv"),
    ("Movie.2019.HDRip.x264-GRP", "other"),
    ("Movie.2019", "other"),
])
def test_release_types(name, kind):
    assert release_type(parse_release(name).source) == kind


def test_uhd_folder_prefers_uhd_subs(conn):
    index(conn, ["1/Movie.Name.2020.1080p.BluRay.x264-AAA.srt", "2/Movie.Name.2020.2160p.UHD.BluRay.x265-BBB.srt"])
    m = C.find(conn, Path("/subs"), folder("Movie.Name.2020.2160p.UHD.BluRay.x265-GrpA"))
    assert [(x.rel_path[0], x.priority) for x in m] == [("2", C.SAME_SOURCE), ("1", C.OTHER)]


def test_alternate_titles_from_tmdb(conn):
    # Folder in Icelandic, collection file under the English title
    index(conn, ["9/Beautiful.Beings.2022.1080p.BluRay.x264-GRP.srt"])
    movie = Movie(879901, "Beautiful Beings", "Berdreymi", 2022, "is")
    assert C.find(conn, Path("/subs"), folder("Berdreymi.2022.1080p.BluRay.DD+5.1.x264-GrpA")) == []
    [m] = C.find(conn, Path("/subs"), folder("Berdreymi.2022.1080p.BluRay.DD+5.1.x264-GrpA"), [movie])
    assert m.priority == C.SAME_SOURCE      # both BluRay


def test_tmdb_year_also_accepted(conn):
    # Folder says 2021, TMDB and the collection file say 2022
    index(conn, ["2/Costa.Brava.Lebanon.2022.1080p.BluRay.x264-GRP.srt"])
    movie = Movie(796164, "Costa Brava, Lebanon", "كوستا برافا", 2022, "ar")
    assert len(C.find(conn, Path("/subs"), folder("Costa.Brava.Lebanon.2021.1080p.BluRay.DDP5.1.x264-GrpD"), [movie])) == 1


def test_ambiguous_lookup_covers_every_candidate(conn):
    index(conn, ["1/Blaze.2022.1080p.BluRay.x264-A.srt", "2/Brasier.2022.1080p.WEB-DL.x264-B.srt"])
    blaze = Movie(767254, "Blaze", "Blaze", 2022, "en")
    brasier = Movie(949261, "Blaze", "Brasier", 2022, "fr")
    m = C.find(conn, Path("/subs"), folder("Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC"), [blaze, brasier])
    assert len(m) == 2


def test_apostrophes_and_aka_in_collection_names(conn):
    index(conn, ["12/Smokin' Aces 2006 1080p BluRay DTS x264-GrpE.srt",
                 "4/Sterben.AKA.Dying.2024.1080p.BluRay.x264-GRPFF.srt"])
    assert len(C.find(conn, Path("/subs"), folder("Smokin.Aces.2006.720p.BluRay.x264-GRP"))) == 1
    assert len(C.find(conn, Path("/subs"), folder("Dying.2024.2160p.WEB-DL.x265-GRP"))) == 1


def test_episodes_never_match(conn):
    index(conn, ["25/Friends.S07E23.720p.BluRay.DD5.1.x264-GrpF.srt"])
    assert C.find(conn, Path("/subs"), folder("Friends.2004.1080p.BluRay.x264-GRP")) == []


def test_duplicate_and_ell_files_both_found(conn):
    index(conn, ["1/Movie.Name.2020.1080p.BluRay.x264-GrpA.ell.srt",
                 "1/Movie.Name.2020.1080p.BluRay.x264-GrpA.ell (1).srt"])
    m = C.find(conn, Path("/subs"), folder("Movie.Name.2020.1080p.BluRay.x264-GrpA"))
    assert len(m) == 2 and {x.priority for x in m} == {C.SAME_GROUP}


def test_no_titles_no_matches(conn):
    index(conn, ["1/Movie.2020.srt"])
    assert C.find(conn, Path("/subs"), Release()) == []


# -- index on disk -------------------------------------------------------------------

def test_refresh_index_tracks_changes(conn, tmp_path):
    subs = tmp_path / "subs"
    (subs / "1").mkdir(parents=True)
    a = subs / "1" / "Movie.One.2020.1080p.BluRay.x264-GrpA.srt"
    b = subs / "1" / "Movie.Two.2021.720p.BluRay.x264-GRPDD.ell.srt"
    a.write_text("x")
    b.write_text("x")
    (subs / "1" / "notes.txt").write_text("not a subtitle")
    assert C.refresh_index(conn, subs) == {"files": 2, "added_or_changed": 2, "removed": 0}
    assert C.refresh_index(conn, subs) == {"files": 2, "added_or_changed": 0, "removed": 0}
    b.unlink()
    (subs / "1" / "Movie.Three.2022.srt").write_text("x")
    assert C.refresh_index(conn, subs) == {"files": 2, "added_or_changed": 1, "removed": 1}
    [m] = C.find(conn, subs, folder("Movie.One.2020.1080p.BluRay.x264-GRP"))
    assert m.path == a and m.rel_path == "1/Movie.One.2020.1080p.BluRay.x264-GrpA.srt"
    assert C.find(conn, subs, folder("Movie.Two.2021.1080p.BluRay.x264-GRP")) == []


# -- subtitles in the unit folder --------------------------------------------------

def test_folder_subs_leave_out_subflux_files(tmp_path):
    unit = tmp_path / "Movie.2020.1080p.BluRay.x264-GrpA"
    (unit / "Subs").mkdir(parents=True)
    (unit / "Sample").mkdir()
    for name in ["Movie.2020.1080p.BluRay.x264-GrpA.mkv",
                 "Movie.2020.1080p.BluRay.x264-GrpA.srt",          # came with the release
                 "Subs/Greek.srt",                                 # in a Subs folder
                 "Movie.2020.1080p.BluRay.x264-GrpA.el.srt",       # SubFlux's result
                 "WINNER_Movie.2020.1080p.BluRay.x264-GrpA.srt",   # SubFlux's winner copy
                 "Other.Candidate.srt",                            # a candidate copy SubFlux wrote
                 "Sample/sample.srt",
                 "movie.nfo"]:
        (unit / name).write_text("x")
    own = ["Other.Candidate.srt", "Movie.2020.1080p.BluRay.x264-GrpA.el.srt"]
    found = C.folder_subs(unit, "WINNER_", own_names=own)
    assert [p.relative_to(unit).as_posix() for p in found] == [
        "Movie.2020.1080p.BluRay.x264-GrpA.srt", "Subs/Greek.srt"]
    # Not written by SubFlux: an .el.srt that came with the release is a candidate
    found = C.folder_subs(unit, "WINNER_", own_names=own[:1])
    assert "Movie.2020.1080p.BluRay.x264-GrpA.el.srt" in [p.name for p in found]


# -- almost the same title (Decisions log 2026-12-15) --------------------------------

def test_misspelled_collection_file_found_last(conn):
    index(conn, ["13/Vicky.Christina.Barcelona.2008.1080p.BluRay.x264-GrpE.srt",
                 "12/Chun gwong cha sit 1997 1080p BluRay DD5.1 x264-GrpE.srt"])
    [m] = C.find(conn, Path("/subs"), folder("Vicky.Cristina.Barcelona.2008.2160p.UHD.BluRay.x265-GRP"))
    assert m.priority == C.SIMILAR and m.reason == "almost the same title, same year"
    [m] = C.find(conn, Path("/subs"), folder("Chun.gwong.ja.sit.1997.AKA.Happy.Together.1080p.BluRay.x264-GRP"))
    assert m.priority == C.SIMILAR


@pytest.mark.parametrize("sub,movie_folder", [
    ("35/Saint.Maud.2019.1080p.BluRay.DD+5.1.x264-GrpD.ell.srt", "Saint.Frances.2019.1080p.BluRay.DD+5.1.x264-GrpG"),
    ("35/Men.2022.2160p.UHD.BluRay.x265-GRPH.srt", "Enys.Men.2022.1080p.BluRay.DDP5.1.x264-GRPI"),
    ("1/Driven.2011.1080p.BluRay.x264-GRP.srt", "Drive.2011.1080p.BluRay.x264-GRPDD"),
    ("2/Vicky.Christina.Barcelona.2009.1080p.BluRay.x264-GrpE.srt", "Vicky.Cristina.Barcelona.2008.1080p.BluRay.x264-GRP"),
])
def test_similar_titles_that_must_not_match(conn, sub, movie_folder):
    index(conn, [sub])
    assert C.find(conn, Path("/subs"), folder(movie_folder)) == []


def test_exact_match_not_repeated_as_similar(conn):
    index(conn, ["1/Vicky.Cristina.Barcelona.2008.1080p.BluRay.x264-GrpE.srt"])
    [m] = C.find(conn, Path("/subs"), folder("Vicky.Cristina.Barcelona.2008.1080p.BluRay.x265-GRP"))
    assert m.priority == C.SAME_SOURCE
