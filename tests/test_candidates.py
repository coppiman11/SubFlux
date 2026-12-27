"""Official classification, machine-translated exclusion and ranking (SPEC §5 Step 2, §17)."""
from pathlib import Path

import pytest

from subflux import candidates as C
from subflux import db
from subflux import subtitles as S
from subflux.fsops import FileOps

GREEK = [
    "Άκουσέ με προσεκτικά, δεν έχουμε πολύ χρόνο.",
    "Έλα μαζί μου, πριν έρθουν οι φρουροί.",
    "Όλα θα πάνε καλά, σου το υπόσχομαι.",
    "Πού είναι ο πατέρας σου; Τον είδες σήμερα;",
    "Ναι, ήταν στο λιμάνι με τους ψαράδες.",
    "<i>Μας επιτίθενται! Ανάψτε φωτιά!</i>",
]

# The author's real SubRip credit lines (SPEC §5 Step 2)
ANTILOP = '{\\an8}<font face="Arno Pro Light Display">SubRip <font color="#ff0000">Antilop7</font></font>'
JUNE = "<i>SUBRIP-ΔΙΟΡΘΩΣΕΙΣ-ΣΥΓΧΡΟΝΙΣΜΟΣ june</i>"


def srt(lines):
    return "\n".join(f"{i + 1}\n00:{i // 20:02d}:{i % 20 * 3:02d},000 --> 00:{i // 20:02d}:{i % 20 * 3 + 2:02d},000\n{line}\n"
                     for i, line in enumerate(lines))


def prepared(tmp_path, lines, name="a.srt"):
    p = tmp_path / name
    p.write_text(srt(lines), encoding="utf-8")
    [out] = S.prepare(p, tmp_path / "work")
    return out


def body(n=40, variant=""):
    return [f"{GREEK[i % len(GREEK)]} {variant}{i}" for i in range(n)]


def cand(tmp_path, source="collection", lines=None, priority=1, name=None, **kw):
    name = name or f"{source}-{priority}-{len(lines or [])}.srt"
    prep = prepared(tmp_path, lines if lines is not None else body(), name) if lines is not False else None
    return C.Candidate(source=source, name=name, prepared=prep, match_priority=priority, **kw)


SIGNALS = list(C.DEFAULT_SIGNALS)


# -- Official classification ------------------------------------------------------------

@pytest.mark.parametrize("line,where", [
    (ANTILOP, "start"),
    (JUNE, "end"),
])
def test_real_subrip_credit_lines_make_official(tmp_path, line, where):
    lines = [line] + body() if where == "start" else body() + [line]
    c = C.classify(cand(tmp_path, lines=lines), SIGNALS)
    assert c.cls == C.OFFICIAL
    assert c.signal.startswith("content line")
    assert "<font" not in c.signal and "{\\an8}" not in c.signal


def test_antilop_signal_text_is_clean(tmp_path):
    c = C.classify(cand(tmp_path, lines=[ANTILOP] + body()), SIGNALS)
    assert c.signal == 'content line "SubRip Antilop7"'


def test_signal_in_the_middle_is_ignored(tmp_path):
    lines = body(20) + [JUNE] + body(20, "x")
    assert C.classify(cand(tmp_path, lines=lines), SIGNALS).cls == C.UNKNOWN


def test_fifth_and_tenth_from_end_count(tmp_path):
    first = body(4) + [ANTILOP] + body(30, "x")
    last = body(30) + [JUNE] + body(9, "x")
    assert C.classify(cand(tmp_path, lines=first, name="f.srt"), SIGNALS).cls == C.OFFICIAL
    assert C.classify(cand(tmp_path, lines=last, name="l.srt"), SIGNALS).cls == C.OFFICIAL


def test_sixth_event_does_not_count(tmp_path):
    lines = body(5) + [ANTILOP] + body(30, "x")
    assert C.classify(cand(tmp_path, lines=lines), SIGNALS).cls == C.UNKNOWN


@pytest.mark.parametrize("text", ["Sub Rip by nikos", "sub.rip", "SUB-RIP", "subripper"])
def test_spacing_variants(text):
    assert C.find_signal(text, SIGNALS)


@pytest.mark.parametrize("text", ["Subtitles by nikos", "club rip", "Υπότιτλοι: Νίκος"])
def test_no_false_signal(text):
    assert C.find_signal(text, SIGNALS) is None


def test_no_signal_is_unknown(tmp_path):
    c = C.classify(cand(tmp_path), SIGNALS)
    assert c.cls == C.UNKNOWN and c.signal is None and c.describe_class() == "Unknown"


def test_listing_checked_before_content(tmp_path):
    c = C.Candidate(source="subs4free", name="x.srt",
                    listing={"release name": "Movie.2019.1080p.BluRay-subrip"})
    c = C.classify(c, SIGNALS)
    assert c.cls == C.OFFICIAL
    assert c.describe_class() == 'Official: release name "Movie.2019.1080p.BluRay-subrip"'


def test_custom_keyword_ignores_case_and_accents(tmp_path):
    line = "ΥΠΟΤΙΤΛΙΣΜΟΣ VIDEOPRESS S.A."
    c = C.classify(cand(tmp_path, lines=body() + [line]), ["Υποτιτλισμός Videopress"])
    assert c.cls == C.OFFICIAL


def test_signals_file_written_once_and_read(config):
    ops = FileOps.from_config(config)
    C.ensure_signals_file(config.config_dir, ops)
    assert C.load_signals(config.config_dir) == list(C.DEFAULT_SIGNALS)
    path = config.config_dir / C.SIGNALS_FILE
    path.write_text("- subrip\n- Videopress\n", encoding="utf-8")
    C.ensure_signals_file(config.config_dir, ops)
    assert C.load_signals(config.config_dir) == ["subrip", "Videopress"]


def test_signals_file_broken_falls_back(config):
    (config.config_dir / C.SIGNALS_FILE).write_text("subrip: [", encoding="utf-8")
    assert C.load_signals(config.config_dir) == list(C.DEFAULT_SIGNALS)


# -- exclusions -------------------------------------------------------------------------

def test_machine_translated_excluded(tmp_path):
    mt = C.Candidate(source="opensubtitles", name="mt.srt", machine_translated=True)
    ok = C.Candidate(source="opensubtitles", name="ok.srt")
    r = C.rank([mt, ok], cap=5)
    assert [c.name for c in r.order] == ["ok.srt"]
    assert [(s.candidate.name, s.reason) for s in r.skipped] == [("mt.srt", C.SKIP_MACHINE)]


def test_machine_translated_official_still_excluded():
    mt = C.Candidate(source="opensubtitles", name="mt.srt", machine_translated=True,
                     listing={"description": "subrip"})
    assert C.rank([C.classify(mt, SIGNALS)], cap=5).order == []


def test_not_greek_excluded(tmp_path):
    english = cand(tmp_path, lines=["Listen to me carefully, we have no time."] * 40, name="en.srt")
    r = C.rank([english], cap=5)
    assert r.order == [] and r.skipped[0].reason == C.SKIP_NOT_GREEK


def test_rejected_hash_excluded_even_if_renamed(tmp_path):
    a = cand(tmp_path, name="old.srt")
    b = cand(tmp_path, source="folder", name="renamed.srt", priority=0)
    r = C.rank([a, b], cap=5, rejected={a.text_hash})
    assert r.order == []
    assert {s.reason for s in r.skipped} == {C.SKIP_REJECTED}


def test_rejected_list_by_movie(config):
    conn = db.connect(config.db_path)
    key = C.movie_key(603)
    conn.execute("INSERT INTO rejected VALUES (?, ?, ?)", (key, "abc", "2026-12-15T00:00:00Z"))
    assert C.rejected_hashes(conn, key) == {"abc"}
    assert C.rejected_hashes(conn, C.movie_key(604)) == set()
    assert C.movie_key(None, "Ástin sem eftir er", 2022) == C.movie_key(None, "astin  SEM eftir er", 2022)


# -- dedup ----------------------------------------------------------------------------------

def test_duplicate_tried_once_best_copy_kept(tmp_path):
    coll = cand(tmp_path, source="collection", name="coll.srt", priority=2)
    folder = cand(tmp_path, source="folder", name="folder.srt", priority=0)
    r = C.rank([coll, folder], cap=5)
    assert [c.name for c in r.order] == ["folder.srt"]
    assert r.skipped[0].candidate.name == "coll.srt" and r.skipped[0].reason == C.SKIP_DUPLICATE


def test_retimed_copy_is_a_duplicate(tmp_path):
    a = cand(tmp_path, name="a.srt")
    shifted = srt(body()).replace("00:00:", "00:10:")
    p = tmp_path / "b.srt"
    p.write_text(shifted, encoding="utf-8")
    [prep] = S.prepare(p, tmp_path / "work")
    b = C.Candidate(source="collection", name="b.srt", prepared=prep, match_priority=1)
    assert len(C.rank([a, b], cap=5).order) == 1


def test_duplicate_of_official_is_official(tmp_path):
    local = C.classify(cand(tmp_path, source="collection", name="local.srt"), SIGNALS)
    online = C.Candidate(source="subs4free", name="s4f.srt", prepared=local.prepared,
                         listing={"description": "SubRip από Blu-ray"})
    online = C.classify(online, SIGNALS)
    assert local.cls == C.UNKNOWN and online.cls == C.OFFICIAL
    r = C.rank([online, local], cap=5)
    [kept] = r.order
    assert kept.name == "local.srt" and kept.group == 1
    assert "same text on Subs4Free" in kept.signal


# -- ranking ----------------------------------------------------------------------------------

def test_group_order(tmp_path):
    lo = C.classify(cand(tmp_path, source="collection", lines=[ANTILOP] + body(variant="a"), name="lo.srt"), SIGNALS)
    lu = cand(tmp_path, source="collection", lines=body(variant="b"), name="lu.srt")
    oo = C.classify(C.Candidate(source="opensubtitles", name="oo.srt", listing={"description": "subrip"}), SIGNALS)
    ou = C.Candidate(source="podnapisi", name="ou.srt")
    r = C.rank([ou, lu, oo, lo], cap=5)
    assert [c.name for c in r.order] == ["lo.srt", "oo.srt", "lu.srt", "ou.srt"]
    assert [c.group for c in r.order] == [1, 2, 3, 4]


def test_within_group_match_priority_then_source(tmp_path):
    """Decisions log 2026-12-21: release match before site; OpenSubtitles.com before Subs4Free."""
    c3 = cand(tmp_path, source="collection", lines=body(variant="c"), priority=3, name="c3.srt")
    c1 = cand(tmp_path, source="collection", lines=body(variant="d"), priority=1, name="c1.srt")
    f = cand(tmp_path, source="folder", lines=body(variant="e"), priority=0, name="f.srt")
    os_ = C.Candidate(source="opensubtitles", name="os.srt", match_priority=1)
    s4f = C.Candidate(source="subs4free", name="s4f.srt", match_priority=3)
    s4f1 = C.Candidate(source="subs4free", name="s4f1.srt", match_priority=1)
    r = C.rank([os_, c3, s4f, c1, f, s4f1], cap=5)
    assert [c.name for c in r.order] == ["f.srt", "c1.srt", "c3.srt", "os.srt", "s4f1.srt", "s4f.srt"]


def test_cap_per_source(tmp_path):
    coll = [cand(tmp_path, source="collection", lines=body(variant=f"v{i}"), priority=1 + i % 5,
                 name=f"c{i}.srt") for i in range(7)]
    online = [C.Candidate(source="opensubtitles", name=f"o{i}.srt") for i in range(3)]
    r = C.rank(coll + online, cap=2)
    assert [c.name for c in r.order] == ["c0.srt", "c5.srt", "o0.srt", "o1.srt"]
    assert sum(s.reason == C.SKIP_CAP for s in r.skipped) == 6


def test_cap_counts_official_first(tmp_path):
    unknown = cand(tmp_path, source="collection", lines=body(variant="u"), priority=1, name="u.srt")
    official = C.classify(cand(tmp_path, source="collection", lines=[JUNE] + body(variant="o"),
                               priority=4, name="o.srt"), SIGNALS)
    r = C.rank([unknown, official], cap=1)
    assert [c.name for c in r.order] == ["o.srt"]


def test_when_to_search_online(tmp_path):
    unknown = cand(tmp_path, source="collection", lines=body(variant="u"), name="u.srt")
    official = C.classify(cand(tmp_path, source="folder", lines=[ANTILOP] + body(variant="o"),
                               priority=0, name="o.srt"), SIGNALS)
    assert C.search_online_first(C.rank([unknown], cap=5))
    assert C.search_online_first(C.rank([], cap=5))
    assert not C.search_online_first(C.rank([unknown, official], cap=5))
