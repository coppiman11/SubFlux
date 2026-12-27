from pathlib import Path

import pytest

from subflux.config import Config


@pytest.fixture
def config(tmp_path: Path) -> Config:
    """A Config whose folders all live in a temporary directory."""
    for name in ("unforged", "subs", "subs-out", "config", "movies"):
        (tmp_path / name).mkdir()
    return Config(
        media_dir=tmp_path / "unforged",
        subs_dir=tmp_path / "subs",
        subs_out_dir=tmp_path / "subs-out",
        config_dir=tmp_path / "config",
        movies_dir=tmp_path / "movies",
    )


@pytest.fixture(autouse=True)
def _no_online(monkeypatch):
    """Tests never reach OpenSubtitles or Podnapisi: runs get no online
    sources unless a test passes its own (test_online.py)."""
    from subflux import online
    monkeypatch.setattr(online.Online, "from_config", classmethod(lambda cls, config, conn: online.NoOnline()))
