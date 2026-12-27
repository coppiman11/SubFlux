"""TMDB lookup, tested against real responses recorded with scripts/record_tmdb.py."""
import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import guessit
import pytest

from subflux import db, tmdb
from subflux.tmdb import AMBIGUOUS, MATCH, NONE

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "tmdb" / "recorded.json").read_text("utf-8"))
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


class Recorded:
    """Answers from recorded.json; counts calls; fails on unrecorded requests."""

    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, path, params):
        query = urllib.parse.urlencode(sorted(params.items()))
        key = f"GET {path}?{query}" if query else f"GET {path}"
        self.calls.append(key)
        if key not in RECORDED:
            raise AssertionError(f"not recorded: {key}")
        r = RECORDED[key]
        return r["status"], r["body"]


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


@pytest.fixture
def transport():
    return Recorded()


@pytest.fixture
def client(transport):
    return tmdb.Client("k", transport)


def look(client, conn, folder, runtime_min=None, now=NOW):
    g = guessit.guessit(folder)
    return tmdb.lookup(client, conn, folder, g.get("title"), g.get("year"),
                       runtime_min * 60 if runtime_min else None, now=now)


# -- key ----------------------------------------------------------------------

def test_valid_key(client):
    client.validate()


def test_rejected_key():
    r = RECORDED["GET /authentication?<invalid key>"]
    client = tmdb.Client("bad", lambda p, q: (r["status"], r["body"]))
    with pytest.raises(tmdb.TmdbKeyRejected):
        client.validate()


def test_missing_key():
    with pytest.raises(tmdb.TmdbKeyRejected):
        tmdb.Client(None).validate()


def test_tmdb_down():
    def down(path, params):
        raise tmdb.TmdbUnavailable("no network")
    with pytest.raises(tmdb.TmdbUnavailable):
        tmdb.Client("k", down).validate()


def test_server_error_is_unavailable(conn):
    client = tmdb.Client("k", lambda p, q: (503, None))
    with pytest.raises(tmdb.TmdbUnavailable):
        look(client, conn, "Cloud.2024.1080p.BluRay.x264-GRP")


# -- titles --------------------------------------------------------------------

@pytest.mark.parametrize("a,b", [
    ("Costa Brava, Lebanon", "Costa Brava Lebanon"),
    ("Ástin sem eftir er", "astin sem eftir er"),
    ("Hustle & Flow", "Hustle and Flow"),
    ("Κυνόδοντας", "κυνοδοντας"),
])
def test_normalize_title(a, b):
    assert tmdb.normalize_title(a) == tmdb.normalize_title(b)


def test_normalize_keeps_other_scripts():
    assert tmdb.normalize_title("Гамлет") == "гамлет"
    assert tmdb.normalize_title("CLOUD クラウド") == tmdb.normalize_title("cloud クラウド") != "cloud"


# -- matching -------------------------------------------------------------------

def test_punctuation_and_year_off_by_one(client, conn):
    r = look(client, conn, "Costa.Brava.Lebanon.2021.1080p.BluRay.DDP5.1.x264-GrpD")
    assert r.status == MATCH
    assert r.movie.tmdb_id == 796164 and r.movie.year == 2022
    assert r.movie.original_language == "ar"
    assert r.is_animation is False


def test_common_title_year_decides(client, conn):
    r = look(client, conn, "Cloud.2024.1080p.BluRay.DDP5.1.x264-GrpB")
    assert r.status == MATCH and r.movie.tmdb_id == 1244244
    assert r.movie.imdb_id and r.movie.link.startswith("https://www.imdb.com/title/tt")


def test_non_ascii_original_title(client, conn):
    r = look(client, conn, "Ástin.sem.eftir.er.2025.1080p.BluRay.DD+5.1.x264-GrpA")
    assert r.status == MATCH and r.movie.title == "The Love That Remains"
    assert r.movie.original_language == "is"


def test_original_title_differs_from_english(client, conn):
    r = look(client, conn, "Berdreymi.2022.1080p.BluRay.DD+5.1.x264-GrpA")
    assert r.status == MATCH and r.movie.title == "Beautiful Beings"
    assert "Beautiful Beings" in r.movie.titles and "Berdreymi" in r.movie.titles


def test_spec_example_alternate_language(client, conn):
    r = look(client, conn, "Les.enfants.vont.bien.2025.1080p.WEB-DL.x264-GRP")
    assert r.status == MATCH and r.movie.title == "Out of Love"


def test_greek_film_by_either_title(client, conn):
    a = look(client, conn, "Dogtooth.2009.1080p.BluRay.x264-GRP")
    b = look(client, conn, "Kynodontas.2009.1080p.BluRay.x264-GRP")
    assert a.movie.tmdb_id == b.movie.tmdb_id == 38810
    assert a.original_language == "el"


def test_silent_film_keyword(client, conn):
    r = look(client, conn, "The.General.1926.1080p.BluRay.x264-GRP")
    assert r.status == MATCH and r.movie.tmdb_id == 961
    assert r.is_silent is True


def test_not_silent(client, conn):
    assert look(client, conn, "Cloud.2024.1080p.BluRay.x264-GRP").is_silent is False


def test_two_films_same_title_and_year_runtime_decides(client, conn):
    # Blaze (2022, 101 min) and Brasier aka Blaze (2022 short, 19 min)
    r = look(client, conn, "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC", runtime_min=100)
    assert r.status == MATCH and r.movie.tmdb_id == 767254 and r.decided_by == "runtime"


def test_two_films_same_title_and_year_no_runtime_is_ambiguous(client, conn):
    r = look(client, conn, "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC")
    # Blaze (101 min), Brasier aka Blaze (19 min), FUEGO (alternate title Blaze, no runtime)
    assert r.status == AMBIGUOUS
    assert {m.tmdb_id for m in r.candidates} == {767254, 949261, 1558156}
    assert r.is_animation is None                 # routing treats as unknown
    assert {m.tmdb_id for m in r.search_movies} == {767254, 949261, 1558156}   # search covers all


def test_runtime_fits_neither_is_ambiguous(client, conn):
    r = look(client, conn, "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC", runtime_min=60)
    assert r.status == AMBIGUOUS


def test_animation_found_by_runtime_among_four_flows(client, conn):
    r = look(client, conn, "Flow.2024.1080p.BluRay.x264-GRP", runtime_min=85)
    assert r.status == MATCH and r.movie.tmdb_id == 823219
    assert r.is_animation is True


def test_four_flows_without_runtime_is_ambiguous(client, conn):
    r = look(client, conn, "Flow.2024.1080p.BluRay.x264-GRP")
    assert r.status == AMBIGUOUS and len(r.candidates) >= 2
    assert all(m.year == 2024 for m in r.candidates)


def test_no_year_many_matches_is_ambiguous(client, conn):
    r = tmdb.lookup(client, conn, "Hamlet", "Hamlet", None, now=NOW)
    assert r.status == AMBIGUOUS and len(r.candidates) > 2


def test_no_match(client, conn):
    r = look(client, conn, "Zzqx.Nonexistent.Film.2023.1080p.WEB-DL.x264-GRP")
    assert r.status == NONE and r.movie is None and r.is_animation is None
    assert r.search_movies == []


def test_no_title(client, conn):
    assert tmdb.lookup(client, conn, "x", None, 2020, now=NOW).status == NONE


# -- cache -----------------------------------------------------------------------

def test_match_is_cached_per_folder(client, conn, transport):
    folder = "Cloud.2024.1080p.BluRay.x264-GRP"
    look(client, conn, folder)
    n = len(transport.calls)
    r = look(client, conn, folder, now=NOW + timedelta(days=100))
    assert len(transport.calls) == n
    assert r.status == MATCH and r.movie.tmdb_id == 1244244


def test_cache_expires_after_six_months(client, conn, transport):
    folder = "Cloud.2024.1080p.BluRay.x264-GRP"
    look(client, conn, folder)
    n = len(transport.calls)
    look(client, conn, folder, now=NOW + timedelta(days=200))
    assert len(transport.calls) > n


def test_no_match_retried_every_run(client, conn, transport):
    folder = "Zzqx.Nonexistent.Film.2023.1080p.WEB-DL.x264-GRP"
    look(client, conn, folder)
    n = len(transport.calls)
    look(client, conn, folder)
    assert len(transport.calls) > n


def test_ambiguous_retried_every_run(client, conn, transport):
    folder = "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC"
    look(client, conn, folder)
    n = len(transport.calls)
    look(client, conn, folder)
    assert any("/search/" in c for c in transport.calls[n:])


# -- author's pick ----------------------------------------------------------------

def test_pick_resolves_ambiguous(client, conn):
    folder = "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC"
    tmdb.set_pick(conn, folder, 949261)
    r = look(client, conn, folder)
    assert r.status == MATCH and r.movie.tmdb_id == 949261 and r.picked_by_author


def test_pick_overrides_cached_match(client, conn):
    folder = "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC"
    assert look(client, conn, folder, runtime_min=100).movie.tmdb_id == 767254
    tmdb.set_pick(conn, folder, 949261)
    assert look(client, conn, folder, runtime_min=100).movie.tmdb_id == 949261


def test_pick_is_permanent_and_can_change(client, conn):
    folder = "Flow.2024.1080p.BluRay.x264-GRP"
    tmdb.set_pick(conn, folder, 1281775)
    tmdb.set_pick(conn, folder, 823219)
    r = look(client, conn, folder, now=NOW + timedelta(days=3650))
    assert r.movie.tmdb_id == 823219 and r.picked_by_author


def test_pick_is_per_folder(client, conn):
    tmdb.set_pick(conn, "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC", 949261)
    r = look(client, conn, "Blaze.2022.720p.WEB-DL.x264-OTHER", runtime_min=100)
    assert r.movie.tmdb_id == 767254 and not r.picked_by_author


# -- stored form ----------------------------------------------------------------

def test_lookup_round_trips(client, conn):
    r = look(client, conn, "Blaze.2022.1080p.Bluray.DDP5.1.x264-GrpC")
    assert tmdb.Lookup.from_dict(json.loads(json.dumps(r.to_dict()))) == r


def test_link_falls_back_to_tmdb():
    m = tmdb.Movie(1, "X", "X", 2020, "en")
    assert m.link == "https://www.themoviedb.org/movie/1"


def test_bearer_token_goes_in_header(monkeypatch):
    seen = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *a): return b'{"success": true}'

    def fake_urlopen(req, timeout):
        seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
        return Resp()

    monkeypatch.setattr(tmdb.urllib.request, "urlopen", fake_urlopen)
    tmdb.Client("eyJtoken").validate()
    assert seen["auth"] == "Bearer eyJtoken" and "api_key" not in seen["url"]
    tmdb.Client("short").validate()
    assert seen["auth"] is None and "api_key=short" in seen["url"]


# -- names from the author's library that failed in test lab round 1 ------------

@pytest.mark.parametrize("release,tmdb_title", [
    ("Carlitos Way", "Carlito's Way"),
    ("Kikis Delivery Service", "Kiki's Delivery Service"),
    ("If I Had Legs Id Kick You", "If I Had Legs I'd Kick You"),
    ("You ll Never Find Me", "You'll Never Find Me"),          # matched before; must still match
    ("Matka Joanna od Aniolow", "Matka Joanna od Aniołów"),
    ("Drommer", "Drømmer"),
])
def test_release_spellings_match(release, tmdb_title):
    assert tmdb.title_keys(release) & tmdb.title_keys(tmdb_title)


def test_apostrophe_forms_do_not_loosen_other_titles():
    assert not tmdb.title_keys("Its") & tmdb.title_keys("It")


# -- wrong year in the folder name: any year if the running time confirms ------------

class Lenient(Recorded):
    """Searches not recorded (made-up years) find nothing, as TMDB would."""

    def __call__(self, path, params):
        if path == "/search/movie":
            query = urllib.parse.urlencode(sorted(params.items()))
            if f"GET {path}?{query}" not in RECORDED:
                self.calls.append(f"GET {path}?{query}")
                return 200, {"page": 1, "results": [], "total_results": 0}
        return super().__call__(path, params)


@pytest.fixture
def lenient():
    return tmdb.Client("k", Lenient())


def test_wrong_year_matched_by_runtime(lenient, conn):
    # Dogtooth is 2009 and 98 min; a 10-min 2024 short has the same title
    r = tmdb.lookup(lenient, conn, "Dogtooth.2015.x", "Dogtooth", 2015, 97 * 60, now=NOW)
    assert r.status == MATCH and r.movie.tmdb_id == 38810 and r.decided_by == "runtime_any_year"


def test_wrong_year_runtime_off_by_more_than_5_min(lenient, conn):
    r = tmdb.lookup(lenient, conn, "Dogtooth.2015.x", "Dogtooth", 2015, 106 * 60, now=NOW)
    assert r.status == NONE


def test_wrong_year_without_runtime_stays_unknown(lenient, conn):
    assert tmdb.lookup(lenient, conn, "Dogtooth.2015.x", "Dogtooth", 2015, now=NOW).status == NONE


def test_wrong_year_picks_the_one_film_whose_runtime_fits(lenient, conn):
    r = tmdb.lookup(lenient, conn, "Hamlet.1970.x", "Hamlet", 1970, 130 * 60, now=NOW)
    assert r.status == MATCH and r.movie.tmdb_id == 10264           # Hamlet 1990, 130 min
    r = tmdb.lookup(lenient, conn, "The.General.1950.x", "The General", 1950, 124 * 60, now=NOW)
    assert r.status == MATCH and r.movie.tmdb_id == 16885           # The General 1998, 124 min


def test_wrong_year_two_films_fit_the_runtime(lenient, conn):
    # Hamlet 2000 (112 min) and Hamlet 2026 (113 min)
    r = tmdb.lookup(lenient, conn, "Hamlet.1970.x", "Hamlet", 1970, 112.5 * 60, now=NOW)
    assert r.status == NONE
