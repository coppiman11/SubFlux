"""Subs4Free (SPEC §8; chunk 19).

The catalog's provider runs unchanged, with its two HTTP methods replaced by
pages saved from www.subs4free.info on 2026-12-21 (scripts and styles
removed): tests/fixtures/subs4free. The downloaded zip is made up here.
"""
from pathlib import Path

import pytest

from subflux import candidates as C
from subflux import notify, online
from subflux.names import parse_release, type_rank
from subflux.online import Online, SourceFailed, Subs4Free
from subflux.tmdb import Movie
from subflux.vendor.subs4free import provider as P
from test_online import conn, zip_of  # noqa: F401
from test_search import greek_sub

FIX = Path(__file__).parent / "fixtures" / "subs4free"
INCEPTION = Movie(27205, "Inception", "Inception", 2010, "en")
RELEASE = parse_release("Inception.2010.1080p.BluRay.x264-GRPO")


class Site(P.Subs4FreeProvider):
    """The provider with the site replaced. `post` is what getSub.php
    answers (bytes) or raises (an exception)."""

    def __init__(self, post=None, search_page="search.html", fail=None):
        super().__init__()
        self.post = post          # None: a zip with a different Greek sub each time
        self.search_page = search_page
        self.fail = fail
        self.calls = []

    def _http_get(self, url, timeout=P.HTTP_TIMEOUT_SECONDS, referer=None):
        self.calls.append(("GET", url))
        if self.fail:
            raise self.fail
        if "search_report.php" in url:
            page = self.search_page
        elif "/movie-details/" in url:
            page = "movie.html"
        else:
            page = "subtitle.html"
        return (FIX / page).read_bytes() if page else b"<html><body>Nothing</body></html>"

    def _http_post(self, url, data, timeout=P.HTTP_TIMEOUT_SECONDS, referer=None):
        self.calls.append(("POST", url))
        if isinstance(self.post, Exception):
            raise self.post
        return self.post if self.post is not None else zip_of("inception.srt", greek_sub(f"s4f{len(self.calls)}"))

    def posts(self):
        return sum(1 for m, _ in self.calls if m == "POST")


def source(config, **kw):
    site = Site(**kw)
    pauses = []
    return Subs4Free(config, provider_factory=lambda: site, sleep=pauses.append), site, pauses


# -- listing ------------------------------------------------------------------------------

def test_search_lists_greek_subs_and_leaves_out_multi_cd(config):
    src, site, pauses = source(config)
    items = src.search(RELEASE, [INCEPTION])
    names = [i.release for i in items]
    assert len(items) == 22
    assert "Inception 2010 1080p BluRay H264 AAC-GRPO [SubRip]" in names
    assert not any("2CD" in n.upper() for n in names)                  # two files: skipped (SPEC §8)
    grpp = next(i for i in items if "GRPP" in i.release)
    assert grpp.downloads == 19825
    assert grpp.page_url.startswith("https://www.subs4free.info/greek-subtitles/")
    assert grpp.listing == {"release name": grpp.release}
    assert len({i.id for i in items}) == len(items)


def test_a_pause_comes_before_every_request(config):
    src, site, pauses = source(config)
    src.search(RELEASE, [INCEPTION])
    assert len(pauses) == len(site.calls) >= 1
    assert all(10.0 <= p <= 30.0 for p in pauses)                      # SUBS4FREE_DELAY_SEC default
    src.download(src.search(RELEASE, [INCEPTION])[0])
    assert len(pauses) == len(site.calls)


def test_official_from_the_release_name(config, conn):
    src, _, _ = source(config)
    on = Online(config, conn, [src])
    cands = {c.name: c for c in (on._candidate(i, RELEASE) for i in src.search(RELEASE, [INCEPTION]))}
    assert cands["Inception 2010 1080p BluRay H264 AAC-GRPO [SubRip].srt"].cls == C.OFFICIAL
    dvd = cands["Inception 2010 1080p BrRip x264 GRPP (DVD).srt"]
    assert dvd.cls == C.OFFICIAL and dvd.signal == 'release name "Inception 2010 1080p BrRip x264 GRPP (DVD)"'
    assert cands["Inception 2010 2160p UHD BluRay x265-GrpX.srt"].cls == C.UNKNOWN


@pytest.mark.parametrize("text, found", [
    ("Movie 2019 1080p BluRay x264 *OFFiCiAL*", "*OFFiCiAL*"),
    ("Movie 2019 1080p BluRay x264 *official*", "*OFFiCiAL*"),
    ("Movie 2019 BrRip (DVD)", "(DVD)"),
    ("Movie 2019 DVDRip XviD", None),                  # only the bracketed form counts
    ("Movie 2019 Official Trailer", None),             # only with the asterisks
])
def test_new_default_signals(text, found):
    assert C.find_signal(text, C.DEFAULT_SIGNALS) == found


def test_signals_file_quotes_words_that_start_with_a_symbol(config):
    from subflux.fsops import FileOps
    C.ensure_signals_file(config.config_dir, FileOps.from_config(config))
    text = (config.config_dir / C.SIGNALS_FILE).read_text(encoding="utf-8")
    assert '- "*OFFiCiAL*"' in text and '- "(DVD)"' in text and "- subrip" in text


# -- downloads ----------------------------------------------------------------------------

def test_download_gives_the_archive(config):
    src, site, _ = source(config)
    raw = src.download(src.search(RELEASE, [INCEPTION])[0])
    assert raw.startswith(b"PK\x03\x04")
    assert [m for m, _ in site.calls[-2:]] == ["GET", "POST"]           # subtitle page, then getSub.php


def test_only_the_top_3_are_downloaded_early(config, conn):
    src, site, _ = source(config)
    on = Online(config, conn, [src])
    cands = on.search(RELEASE, [INCEPTION], config.work_dir, None)
    assert site.posts() == 3
    ranking = C.rank(cands, config.max_candidates_per_source)
    s4f = [c for c in ranking.order if c.source == "subs4free"]
    assert len(s4f) == 5
    assert sum(1 for c in s4f if c.prepared is not None) == 3
    late = next(c for c in s4f if c.prepared is None)
    assert on.fetch(late, config.work_dir, None) and site.posts() == 4  # when its turn comes


def test_the_flood_penalty_drops_subs4free_for_the_run(config, conn):
    src, site, _ = source(config, post=b"Refresh timorias [1]")
    on = Online(config, conn, [src])
    on.search(RELEASE, [INCEPTION], config.work_dir, None)
    assert site.posts() == 1                                           # no more tries this run
    assert on.runs["subs4free"].failed == online.S4F_PENALTY
    on.finish()
    state = online.source_state(conn, "subs4free")
    assert (state["label"], state["note"]) == ("Failed last run", online.S4F_PENALTY)


def test_a_broken_site_fails_and_is_flagged_after_3_runs(config, conn):
    for n in (1, 2, 3):
        src, site, _ = source(config, fail=P.ServiceUnavailable("subs4free Anubis challenge could not be solved"))
        on = Online(config, conn, [src])
        assert on.search(RELEASE, [INCEPTION], config.work_dir, None) == []
        on.search(RELEASE, [INCEPTION], config.work_dir, None)
        assert len(site.calls) == 1                                    # not asked again this run
        on.finish()
        assert notify.is_active(conn, "source_subs4free") == (n == 3)
    row = conn.execute("SELECT * FROM notices WHERE key = 'source_subs4free'").fetchone()
    assert row["message"] == "Subs4Free isn't working"
    assert "Last error: Subs4Free's bot check blocked SubFlux." in row["detail"]
    state = online.source_state(conn, "subs4free")
    assert state["state"] == online.NOT_WORKING and state["note"].startswith("Failed 3 runs in a row.")


def test_an_unexpected_page_is_a_failure_not_a_crash(config):
    src, _, _ = source(config, fail=ValueError("subs4free download form id was not found"))
    with pytest.raises(SourceFailed, match="Subs4Free search failed"):
        src.search(RELEASE, [INCEPTION])


def test_no_results_is_not_a_failure(config, conn):
    src, _, _ = source(config, search_page=None)
    on = Online(config, conn, [src])
    assert on.search(RELEASE, [INCEPTION], config.work_dir, None) == []
    on.finish()
    assert online.source_state(conn, "subs4free")["label"] == "Working"


def test_settings_rows(config, conn):
    assert [(r["name"], r["label"]) for r in online.settings(config, conn)["sources"]] == [
        ("Subs4Free", "Not used yet"), ("Podnapisi", "Not used yet")]
    online.save_source_run(conn, "podnapisi", "Podnapisi search failed (ConnectionError: no answer)")
    online.save_source_run(conn, "subs4free", None)
    rows = {r["name"]: r for r in online.settings(config, conn)["sources"]}
    assert rows["Subs4Free"]["label"] == "Working" and rows["Subs4Free"]["note"] == ""
    assert rows["Podnapisi"]["label"] == "Failed last run"
    assert rows["Podnapisi"]["note"] == "Podnapisi search failed (ConnectionError: no answer)."


# -- ranking (Decisions log 2026-12-21) -----------------------------------------------------

def test_release_type_then_downloads_break_ties():
    def cand(name, kind, downloads=0):
        return C.Candidate(source="subs4free", name=name, match_priority=3,
                           type_rank=type_rank(parse_release(kind).source), downloads=downloads)
    order = C.rank([
        cand("other", "Movie.2019.HDRip"),
        cand("dvd", "Movie.2019.DVDRip"),
        cand("web", "Movie.2019.WEB-DL"),
        cand("bluray-few", "Movie.2019.1080p.BluRay", 10),
        cand("bluray-many", "Movie.2019.BDRip", 500),
        cand("uhd", "Movie.2019.2160p.UHD.BluRay"),
    ], cap=10).order
    assert [c.name for c in order] == ["uhd", "bluray-many", "bluray-few", "web", "dvd", "other"]


def test_release_match_comes_before_release_type():
    better_match = C.Candidate(source="subs4free", name="same type", match_priority=2,
                               type_rank=type_rank("DVD"))
    uhd = C.Candidate(source="subs4free", name="uhd", match_priority=3, type_rank=type_rank("Ultra HD Blu-ray"))
    assert [c.name for c in C.rank([uhd, better_match], cap=10).order] == ["same type", "uhd"]


def test_signals_file_with_unquoted_symbols_still_reads(config):
    """The author's file had `- *OFFiCiAL*` unquoted, which YAML can't read."""
    config.config_dir.mkdir(parents=True, exist_ok=True)
    (config.config_dir / C.SIGNALS_FILE).write_text(
        "# words\n- subrip\n- (DVD)\n- *OFFiCiAL*\n- 'Υποτιτλισμός Videopress'\n", encoding="utf-8")
    assert C.load_signals(config.config_dir) == ["subrip", "(DVD)", "*OFFiCiAL*", "Υποτιτλισμός Videopress"]


def test_an_unreadable_signals_file_falls_back_to_the_defaults(config):
    config.config_dir.mkdir(parents=True, exist_ok=True)
    (config.config_dir / C.SIGNALS_FILE).write_text("subrip: [unclosed\n*x", encoding="utf-8")
    assert C.load_signals(config.config_dir) == list(C.DEFAULT_SIGNALS)


@pytest.mark.parametrize("release, kept", [
    ("One Way {Blaze GR} Unrated DVDRip XviD", False),          # lab round 6: Blaze is a subtitler's tag
    ("Jumper {GR} TC Blaze", False),
    ("Blaze 2022 1080p BluRay x264-GrpC", True),
    ("Blaze.Bluray.1080p", True),                               # starts with the title, no year
    ("Love..Amour..2012.BRRip.AC3.HORiZON", False),             # neither (Blaze's year is 2022)
    ("Blazing Saddles", False),                                 # a longer word is another title
])
def test_names_movie(release, kept):
    assert online._names_movie(release, Movie(1, "Blaze", "Blaze", 2022, "en")) is kept


def test_a_matching_year_is_enough():
    assert online._names_movie("Love..Amour..2012.BRRip.AC3.HORiZON", Movie(2, "Amour", "Amour", 2012, "fr"))


PODNAPISI_DNS = ("Podnapisi search failed (ConnectionError: HTTPSConnectionPool(host='www.podnapisi.net', port=443): "
                 "Max retries exceeded with url: /subtitles/search/advanced?keywords=Two+Seasons (Caused by "
                 "NameResolutionError(\"HTTPSConnection(host='www.podnapisi.net', port=443): Failed to resolve "
                 "'www.podnapisi.net' ([Errno -2] Name or service not known)\")))")   # lab round 6


@pytest.mark.parametrize("source, technical, short", [
    ("podnapisi", PODNAPISI_DNS, "Podnapisi didn't answer: www.podnapisi.net can't be found."),
    ("subs4free", "Subs4Free search failed (ServiceUnavailable: subs4free Anubis challenge could not be "
                  "solved after 3 attempts)", "Subs4Free's bot check blocked SubFlux."),
    ("subs4free", "Subs4Free search failed (ServiceUnavailable: subs4free stage=request budget_exhausted)",
     "Subs4Free didn't answer in time."),
    ("opensubtitles", "no answer (ReadTimeout: HTTPSConnectionPool(...): Read timed out. (read timeout=30))",
     "OpenSubtitles.com didn't answer in time."),
    ("opensubtitles", "OpenSubtitles.com search answered 503 Service Unavailable",
     "OpenSubtitles.com answered with an error (503)."),
    ("subs4free", "Subs4Free search failed (HTTPError: HTTP Error 500: subs4free HTTP 500)",
     "Subs4Free answered with an error (500)."),
    ("opensubtitles", "no answer (ConnectionError: Connection refused)", "OpenSubtitles.com didn't answer."),
    ("subs4free", online.S4F_PENALTY, online.S4F_PENALTY),
    ("subs4free", "Subs4Free search failed (KeyError: 'id')", "Subs4Free failed unexpectedly. The log has the details."),
])
def test_short_reasons(source, technical, short):
    assert online.short_reason(source, technical) == short


def test_the_log_keeps_the_full_error(config, conn, caplog):
    src, _, _ = source(config, fail=P.ServiceUnavailable("subs4free Anubis challenge could not be solved"))
    on = Online(config, conn, [src])
    on.search(RELEASE, [INCEPTION], config.work_dir, None)
    assert "ServiceUnavailable: subs4free Anubis challenge could not be solved" in caplog.text
    on.finish()
    assert online.source_state(conn, "subs4free")["note"] == "Subs4Free's bot check blocked SubFlux."
