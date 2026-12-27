import logging
from datetime import datetime, timedelta

from subflux.logs import RunLog, prune_run_logs


def test_run_log_captures_lines(tmp_path):
    logging.getLogger().setLevel(logging.INFO)
    with RunLog(tmp_path, run_id=7) as run:
        logging.getLogger("subflux").info("hello from run 7")
    logging.getLogger("subflux").info("after the run")
    text = run.path.read_text()
    assert "hello from run 7" in text
    assert "after the run" not in text


def test_old_run_logs_are_pruned(tmp_path):
    start = datetime(2026, 1, 1)
    for i in range(5):
        (tmp_path / f"run-{start + timedelta(days=i):%Y-%m-%d_%H%M%S}-{i}.log").write_text("x")
    prune_run_logs(tmp_path, keep=2)
    assert sorted(p.name.split("-")[-1] for p in tmp_path.glob("run-*.log")) == ["3.log", "4.log"]
