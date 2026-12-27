"""Settings from environment variables (SPEC §14)."""
from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Mapping, Optional


class ConfigError(ValueError):
    """An environment variable has a value SubFlux cannot use."""


@dataclass(frozen=True)
class Config:
    media_dir: Path = Path("/unforged")
    subs_dir: Path = Path("/subs")
    subs_out_dir: Path = Path("/subs-out")
    config_dir: Path = Path("/config")
    movies_dir: Path = Path("/movies")
    exclude_dirs: tuple[str, ...] = ("cross-seed",)
    ready_dir: str = "!!!Ready"
    review_dir: str = "!!!to review"
    attention_dir: str = "!!!needs attention"
    dub_dir: str = "!!!needs dub"
    smb_root: str = "\\\\crucible\\unforged"
    winner_prefix: str = "WINNER_"
    schedule_cron: str = "0 3 */2 * *"
    settle_minutes: int = 30
    tz: str = "Europe/Athens"
    score_threshold: float = 0.85
    disagree_tolerance_sec: float = 0.2
    max_candidates_per_source: int = 5
    subs4free_delay_sec: tuple[float, float] = (10.0, 30.0)
    opensubtitles_user: Optional[str] = None
    opensubtitles_pass: Optional[str] = None
    opensubtitles_api_key: Optional[str] = None
    tmdb_api_key: Optional[str] = None
    notify_urls: tuple[str, ...] = ()
    retry_days: int = 30
    history_months: int = 6
    dry_run: bool = False
    dashboard_port: int = 8687
    dashboard_hosts: tuple[str, ...] = ()

    # Derived paths inside /config (SPEC §3)
    @property
    def db_path(self) -> Path:
        return self.config_dir / "subflux.db"

    @property
    def logs_dir(self) -> Path:
        return self.config_dir / "logs"

    @property
    def work_dir(self) -> Path:
        return self.config_dir / "work"

    @property
    def status_dirs(self) -> tuple[str, ...]:
        """SubFlux's four folders inside media_dir."""
        return (self.ready_dir, self.review_dir, self.attention_dir, self.dub_dir)

    def describe(self) -> dict[str, str]:
        """All settings as text for the startup log, with secrets hidden."""
        secret = {"opensubtitles_pass", "opensubtitles_api_key", "tmdb_api_key", "notify_urls"}
        out = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name in secret:
                out[f.name] = "set" if value else "not set"
            else:
                out[f.name] = str(value)
        return out


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build a Config from environment variables. Unset or empty means default."""
    env = os.environ if env is None else env
    d = Config()

    def get(name: str) -> Optional[str]:
        value = env.get(name, "").strip()
        return value or None

    def as_int(name: str, default: int, minimum: int = 0) -> int:
        raw = get(name)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError:
            raise ConfigError(f"{name} must be a whole number, got {raw!r}") from None
        if value < minimum:
            raise ConfigError(f"{name} must be at least {minimum}, got {value}")
        return value

    def as_float(name: str, default: float, low: float, high: float) -> float:
        raw = get(name)
        if raw is None:
            return default
        try:
            value = float(raw)
        except ValueError:
            raise ConfigError(f"{name} must be a number, got {raw!r}") from None
        if not low <= value <= high:
            raise ConfigError(f"{name} must be between {low} and {high}, got {value}")
        return value

    def as_bool(name: str, default: bool) -> bool:
        raw = get(name)
        if raw is None:
            return default
        if raw.lower() in ("1", "true", "yes", "on"):
            return True
        if raw.lower() in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"{name} must be 1 or 0, got {raw!r}")

    def as_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
        raw = env.get(name)
        if raw is None:
            return default
        return tuple(item.strip() for item in raw.split(",") if item.strip())

    def as_dir_name(name: str, default: str) -> str:
        value = get(name) or default
        if "/" in value or not value.startswith("!!!"):
            raise ConfigError(f"{name} must be a folder name starting with !!!, got {value!r}")
        return value

    return Config(
        media_dir=Path(get("MEDIA_DIR") or d.media_dir),
        subs_dir=Path(get("SUBS_DIR") or d.subs_dir),
        subs_out_dir=Path(get("SUBS_OUT_DIR") or d.subs_out_dir),
        config_dir=Path(get("CONFIG_DIR") or d.config_dir),
        movies_dir=Path(get("MOVIES_DIR") or d.movies_dir),
        exclude_dirs=as_list("EXCLUDE_DIRS", d.exclude_dirs),
        ready_dir=as_dir_name("READY_DIR", d.ready_dir),
        review_dir=as_dir_name("REVIEW_DIR", d.review_dir),
        attention_dir=as_dir_name("ATTENTION_DIR", d.attention_dir),
        dub_dir=as_dir_name("DUB_DIR", d.dub_dir),
        smb_root=(get("SMB_ROOT") or d.smb_root).rstrip("\\"),
        winner_prefix=get("WINNER_PREFIX") or d.winner_prefix,
        schedule_cron=get("SCHEDULE_CRON") or d.schedule_cron,
        settle_minutes=as_int("SETTLE_MINUTES", d.settle_minutes),
        tz=get("TZ") or d.tz,
        score_threshold=as_float("SCORE_THRESHOLD", d.score_threshold, 0.0, 1.0),
        disagree_tolerance_sec=as_float("DISAGREE_TOLERANCE_SEC", d.disagree_tolerance_sec, 0.0, 60.0),
        max_candidates_per_source=as_int("MAX_CANDIDATES_PER_SOURCE", d.max_candidates_per_source, 1),
        subs4free_delay_sec=_parse_delay(get("SUBS4FREE_DELAY_SEC"), d.subs4free_delay_sec),
        opensubtitles_user=get("OPENSUBTITLES_USER"),
        opensubtitles_pass=get("OPENSUBTITLES_PASS"),
        opensubtitles_api_key=get("OPENSUBTITLES_API_KEY"),
        tmdb_api_key=get("TMDB_API_KEY"),
        notify_urls=as_list("NOTIFY_URLS", d.notify_urls),
        retry_days=as_int("RETRY_DAYS", d.retry_days, 1),
        history_months=as_int("HISTORY_MONTHS", d.history_months, 1),
        dry_run=as_bool("DRY_RUN", d.dry_run),
        dashboard_port=as_int("DASHBOARD_PORT", d.dashboard_port, 1),
        dashboard_hosts=as_list("DASHBOARD_HOSTS", d.dashboard_hosts),
    )


def _parse_delay(raw: Optional[str], default: tuple[float, float]) -> tuple[float, float]:
    """'10-30' -> (10, 30); '15' -> (15, 15)."""
    if raw is None:
        return default
    try:
        parts = [float(p) for p in raw.split("-")]
    except ValueError:
        parts = []
    if len(parts) == 1:
        parts = parts * 2
    if len(parts) != 2 or parts[0] < 0 or parts[0] > parts[1]:
        raise ConfigError(f"SUBS4FREE_DELAY_SEC must look like 10-30, got {raw!r}")
    return (parts[0], parts[1])
