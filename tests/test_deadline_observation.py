"""The opt-in, observation-only record near the end of a development attempt."""

from __future__ import annotations

import asyncio
import json
import sys
import threading

from orchestrator.deadline_observation import dev_deadline_observation
from orchestrator.posix_subprocess import TimedObservation, run_in_new_process_group

EXECUTION_ID = "a" * 32


def _workspace(tmp_path):
    workspace = tmp_path / "project"
    (workspace / ".git").mkdir(parents=True)
    return workspace


def test_disabled_without_an_absolute_directory_or_outside_development(tmp_path, monkeypatch):
    monkeypatch.delenv("AIDO_DEV_DEADLINE_DIR", raising=False)
    assert dev_deadline_observation("dev_a", EXECUTION_ID, tmp_path) is None
    monkeypatch.setenv("AIDO_DEV_DEADLINE_DIR", "relative")
    assert dev_deadline_observation("dev_a", EXECUTION_ID, tmp_path) is None
    monkeypatch.setenv("AIDO_DEV_DEADLINE_DIR", str(tmp_path))
    assert dev_deadline_observation("qa", EXECUTION_ID, tmp_path) is None
    assert dev_deadline_observation("dev_a", "../escape", tmp_path) is None


def test_writes_one_record_outside_the_worktree(tmp_path, monkeypatch):
    journal = tmp_path / "journal"
    journal.mkdir()
    monkeypatch.setenv("AIDO_DEV_DEADLINE_DIR", str(journal))
    observation = dev_deadline_observation("dev_a", EXECUTION_ID, _workspace(tmp_path))

    observation.observe(840.1234)

    record = json.loads((journal / f"{EXECUTION_ID}.json").read_text())
    assert record["elapsed_seconds"] == 840.123
    assert record["phase"] == "dev_a"


def test_refuses_a_directory_inside_the_worktree(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    journal = workspace / "journal"
    journal.mkdir()
    monkeypatch.setenv("AIDO_DEV_DEADLINE_DIR", str(journal))

    dev_deadline_observation("dev_b", EXECUTION_ID, workspace).observe(840.0)

    assert list(journal.iterdir()) == []


def test_supervision_fires_the_observation_once_without_extending_anything(tmp_path):
    seen: list[float] = []
    fired = threading.Event()

    def observe(elapsed: float) -> None:
        seen.append(elapsed)
        fired.set()

    exit_code, _, _ = asyncio.run(run_in_new_process_group(
        (sys.executable, "-c", "import time; time.sleep(0.6)"), tmp_path, 30,
        inactivity_timeout=20, observation=TimedObservation(0.1, observe),
    ))

    assert exit_code == 0
    assert fired.wait(2)
    assert len(seen) == 1 and seen[0] >= 0.1
