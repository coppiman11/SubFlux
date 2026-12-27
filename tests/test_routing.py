"""Step 1 and Step 7 routing rules (SPEC §5, §17)."""
import pytest

from subflux import routing as R
from subflux.routing import ATTENTION, DUB, READY, REVIEW, STAY


def facts(anim=False, lang="fr", dub=False, subs=False):
    return R.Facts(is_animation=anim, original_language=lang, has_greek_audio=dub, has_full_greek_subs=subs)


# -- Step 1 / no-search rows ------------------------------------------------------

@pytest.mark.parametrize("anim", [False, True, None])
@pytest.mark.parametrize("dub", [False, True])
def test_greek_original_language_always_ready(anim, dub):
    r = R.before_search(facts(anim=anim, lang="el", dub=dub))
    assert (r.destination, r.reason, r.search) == (READY, "greek_language", False)


@pytest.mark.parametrize("anim", [False, None])
def test_greek_audio_on_non_animation_is_greek_movie(anim):
    r = R.before_search(facts(anim=anim, dub=True))
    assert (r.destination, r.reason) == (READY, "greek_audio")


def test_greek_audio_on_foreign_animation_is_not_greek_movie():
    assert R.before_search(facts(anim=True, dub=True)).search


@pytest.mark.parametrize("anim,dub,dest", [
    (False, False, READY),
    (None, False, READY),        # unknown counts as not animation
    (True, True, READY),
    (True, False, DUB),
])
def test_embedded_greek_subs(anim, dub, dest):
    r = R.before_search(facts(anim=anim, dub=dub, subs=True))
    assert r.destination == dest and not r.search


def test_greek_movie_wins_over_embedded_subs():
    assert R.before_search(facts(lang="el", anim=True, subs=True)).reason == "greek_language"


@pytest.mark.parametrize("anim,dub", [(False, False), (None, False), (True, False), (True, True)])
def test_otherwise_search(anim, dub):
    r = R.before_search(facts(anim=anim, dub=dub))
    assert r.search and r.destination == STAY


def test_no_tmdb_info_at_all():
    f = R.Facts(is_animation=None, original_language=None, has_greek_audio=False, has_full_greek_subs=False)
    assert R.before_search(f).search


# -- Step 7 rows after a search ------------------------------------------------

@pytest.mark.parametrize("anim,dub,result,dest", [
    # A candidate passed
    (False, False, R.PASSED, REVIEW),
    (None, False, R.PASSED, REVIEW),
    (True, True, R.PASSED, REVIEW),
    (True, False, R.PASSED, DUB),
    # Failed verification: subtitle problems first, whatever the dub
    (False, False, R.FAILED, ATTENTION),
    (True, True, R.FAILED, ATTENTION),
    (True, False, R.FAILED, ATTENTION),
    # Nothing found
    (False, False, R.NOTHING_FOUND, STAY),
    (None, False, R.NOTHING_FOUND, STAY),
    (True, True, R.NOTHING_FOUND, READY),
    (True, False, R.NOTHING_FOUND, STAY),
])
def test_after_search(anim, dub, result, dest):
    assert R.after_search(facts(anim=anim, dub=dub), result).destination == dest


def test_unknown_result():
    with pytest.raises(ValueError):
        R.after_search(facts(), "maybe")


def test_every_reason_has_a_message():
    assert all(R.Route(READY, code).message for code in R.REASONS)
