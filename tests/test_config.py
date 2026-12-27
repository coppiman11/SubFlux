from pathlib import Path

import pytest

from subflux.config import ConfigError, load_config


def test_defaults_match_spec():
    c = load_config({})
    assert c.media_dir == Path("/unforged")
    assert c.subs_dir == Path("/subs")
    assert c.subs_out_dir == Path("/subs-out")
    assert c.movies_dir == Path("/movies")
    assert c.exclude_dirs == ("cross-seed",)
    assert c.status_dirs == ("!!!Ready", "!!!to review", "!!!needs attention", "!!!needs dub")
    assert c.smb_root == r"\\crucible\unforged"
    assert c.winner_prefix == "WINNER_"
    assert c.schedule_cron == "0 3 */2 * *"
    assert c.settle_minutes == 30
    assert c.tz == "Europe/Athens"
    assert c.score_threshold == 0.85
    assert c.disagree_tolerance_sec == 0.2
    assert c.max_candidates_per_source == 5
    assert c.subs4free_delay_sec == (10.0, 30.0)
    assert c.tmdb_api_key is None
    assert c.notify_urls == ()
    assert c.retry_days == 30
    assert c.history_months == 6
    assert c.dry_run is False
    assert c.dashboard_port == 8687
    assert c.db_path == Path("/config/subflux.db")
    assert c.logs_dir == Path("/config/logs")
    assert c.work_dir == Path("/config/work")


def test_values_from_env():
    c = load_config({
        "DRY_RUN": "1",
        "SCORE_THRESHOLD": "0.85",
        "EXCLUDE_DIRS": "cross-seed, Temp* ,",
        "NOTIFY_URLS": "ntfy://a,ntfy://b",
        "SUBS4FREE_DELAY_SEC": "5-8",
        "REVIEW_DIR": "!!!check",
        "SMB_ROOT": "\\\\nas\\media\\",
    })
    assert c.dry_run is True
    assert c.score_threshold == 0.85
    assert c.exclude_dirs == ("cross-seed", "Temp*")
    assert c.notify_urls == ("ntfy://a", "ntfy://b")
    assert c.subs4free_delay_sec == (5.0, 8.0)
    assert c.review_dir == "!!!check"
    assert c.smb_root == r"\\nas\media"


def test_empty_values_mean_default():
    c = load_config({"SCORE_THRESHOLD": "", "TMDB_API_KEY": "  "})
    assert c.score_threshold == 0.85
    assert c.tmdb_api_key is None


def test_empty_exclude_dirs_means_no_exclusions():
    assert load_config({"EXCLUDE_DIRS": ""}).exclude_dirs == ()


def test_single_delay_value():
    assert load_config({"SUBS4FREE_DELAY_SEC": "15"}).subs4free_delay_sec == (15.0, 15.0)


@pytest.mark.parametrize("env", [
    {"SCORE_THRESHOLD": "80"},
    {"SCORE_THRESHOLD": "high"},
    {"SETTLE_MINUTES": "-1"},
    {"DRY_RUN": "maybe"},
    {"SUBS4FREE_DELAY_SEC": "30-10"},
    {"READY_DIR": "Ready"},
    {"DUB_DIR": "!!!a/b"},
    {"MAX_CANDIDATES_PER_SOURCE": "0"},
])
def test_bad_values_are_rejected(env):
    with pytest.raises(ConfigError):
        load_config(env)


def test_secrets_hidden_in_description():
    c = load_config({"TMDB_API_KEY": "secret123", "OPENSUBTITLES_PASS": "pw"})
    text = str(c.describe())
    assert "secret123" not in text and "pw'" not in text
    assert c.describe()["tmdb_api_key"] == "set"
