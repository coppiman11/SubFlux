"""Logging: everything to stdout (Unraid's log view), plus one file per run
in /config/logs, keeping the most recent KEEP_RUN_LOGS files (SPEC §3)."""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
KEEP_RUN_LOGS = 60  # about four months at one run every other day

log = logging.getLogger("subflux")


def setup_logging() -> None:
    logging.basicConfig(format=LOG_FORMAT, level=logging.INFO, stream=sys.stdout, force=True)


class RunLog:
    """Context manager: while open, log lines also go to the run's file."""

    def __init__(self, logs_dir: Path, run_id: int, started: datetime | None = None):
        started = started or datetime.now()
        self.logs_dir = logs_dir
        self.path = logs_dir / f"run-{started:%Y-%m-%d_%H%M%S}-{run_id}.log"
        self._handler: logging.Handler | None = None

    def __enter__(self) -> "RunLog":
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._handler = logging.FileHandler(self.path, encoding="utf-8")
        self._handler.setFormatter(logging.Formatter(LOG_FORMAT))
        logging.getLogger().addHandler(self._handler)
        return self

    def __exit__(self, *exc) -> None:
        if self._handler:
            logging.getLogger().removeHandler(self._handler)
            self._handler.close()
        prune_run_logs(self.logs_dir)


def prune_run_logs(logs_dir: Path, keep: int = KEEP_RUN_LOGS) -> None:
    files = sorted(logs_dir.glob("run-*.log"))  # names sort by start time
    for old in files[:-keep] if keep else files:
        old.unlink(missing_ok=True)
