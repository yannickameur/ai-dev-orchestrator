"""Cancellation of a WorkItem left open by an interrupted run.

Fictitious project, real Git and SQLite, fake worker and provider.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchestrator.delivery_reconciliation import RUN_LOCK_FILENAME, project_lock
from orchestrator.engine import EngineError, OrchestratorEngine
from orchestrator.execution_store import ExecutionStatus, ExecutionStore
from orchestrator.git_governance import GitWorkItemStatus, GitWorkItemStore
from orchestrator.project_state import ProjectStateStore, WorkItemStatus
from test_engine import _commit_action, _FakeAdapter, _ScriptedRalphRunner, _write_config

REASON = "delivered outside the engine"


def _config(tmp_path: Path, *, dependent: bool = False) -> Path:
    config = _write_config(tmp_path)
    if dependent:
        second = (
            "  - id: wi-2\n    title: Do the next thing\n    required_capabilities: [development]\n"
            "    dependencies: [wi-1]\nqa:"
        )
        config.write_text(config.read_text().replace("qa:", second, 1))
    return config


def _engine(config: Path, *steps: dict) -> tuple[OrchestratorEngine, _ScriptedRalphRunner]:
    runner = _ScriptedRalphRunner(list(steps))
    engine = OrchestratorEngine.open(
        str(config), provider_adapters={"anthropic": _FakeAdapter(available=True)},
        subprocess_runner=runner,
    )
    return engine, runner


class _Killed(BaseException):
    """The run process dies while the developer is still working."""


def _abandoned_run(tmp_path: Path, *, dependent: bool = False):
    def die(cwd: Path) -> None:
        raise _Killed

    config = _config(tmp_path, dependent=dependent)
    engine, _ = _engine(config, {"topic": "work.completed", "mutate": die})
    with pytest.raises(_Killed):
        engine.run()
    state = tmp_path / "state"
    assert _item(state).status is WorkItemStatus.RUNNING
    assert [e.status for e in _executions(state)] == [ExecutionStatus.RUNNING]
    return config, state


def _item(state: Path, work_item_id: str = "wi-1"):
    store = ProjectStateStore(state / "project.sqlite3", read_only=True)
    try:
        return store.get_work_item(work_item_id)
    finally:
        store.close()


def _executions(state: Path):
    store = ExecutionStore(state / "executions.sqlite3", read_only=True)
    try:
        return store.list_for_task("wi-1")
    finally:
        store.close()


def _git_record(state: Path):
    store = GitWorkItemStore(state / "git_governance.sqlite3", read_only=True)
    try:
        return store.get("wi-1")
    finally:
        store.close()


def _refs(repo: Path) -> str:
    return subprocess.run(
        ["git", "for-each-ref"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout


def _files(state: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(state.glob("*.sqlite3"))}


def test_preflight_writes_nothing_then_cancel_closes_every_open_record(tmp_path):
    config, state = _abandoned_run(tmp_path)
    engine, _ = _engine(config)
    before, refs = _files(state), _refs(tmp_path / "proj")

    preflight = engine.cancel_work_item("wi-1", dry_run=True)

    assert (preflight.outcome, preflight.previous_status, preflight.executions_closed) == ("ready", "running", 1)
    assert _files(state) == before

    result = engine.cancel_work_item("wi-1", reason=REASON)

    assert (result.outcome, result.previous_status, result.executions_closed) == ("cancelled", "running", 1)
    item = _item(state)
    assert item.status is WorkItemStatus.CANCELLED
    assert item.blocked_reason == f"cancelled from running: {REASON}"
    assert [e.status for e in _executions(state)] == [ExecutionStatus.INTERRUPTED]
    assert _git_record(state).status is GitWorkItemStatus.ABANDONED
    assert _refs(tmp_path / "proj") == refs
    assert engine.status().mvp.status is not None
    assert engine.status().work_items[0].status == "cancelled"
    assert engine.cancel_work_item("wi-1", reason=REASON).outcome == "already_cancelled"


def test_run_after_cancellation_starts_no_worker(tmp_path):
    config, _ = _abandoned_run(tmp_path)
    engine, runner = _engine(config)
    engine.cancel_work_item("wi-1", reason=REASON)

    result = engine.run()

    assert runner.calls == []
    assert result.all_terminal
    assert [w.status for w in result.work_items] == ["cancelled"]


def test_dependents_are_cancelled_first(tmp_path):
    config, state = _abandoned_run(tmp_path, dependent=True)
    engine, _ = _engine(config)

    with pytest.raises(EngineError, match="depend on it first.*wi-2"):
        engine.cancel_work_item("wi-1", reason=REASON)
    assert _item(state).status is WorkItemStatus.RUNNING

    assert engine.cancel_work_item("wi-2", reason=REASON).outcome == "cancelled"
    assert engine.cancel_work_item("wi-1", reason=REASON).outcome == "cancelled"


def test_an_interrupted_cancellation_is_finished_by_a_second_call(tmp_path, monkeypatch):
    config, state = _abandoned_run(tmp_path)
    engine, _ = _engine(config)

    def stop(*args, **kwargs):
        raise _Killed

    with monkeypatch.context() as patch:
        patch.setattr(ProjectStateStore, "mark_work_item_cancelled", stop)
        with pytest.raises(_Killed):
            engine.cancel_work_item("wi-1", reason=REASON)
    assert _item(state).status is WorkItemStatus.RUNNING

    assert engine.cancel_work_item("wi-1", reason=REASON).outcome == "cancelled"
    assert _item(state).status is WorkItemStatus.CANCELLED


def test_refuses_a_completed_work_item(tmp_path):
    config = _config(tmp_path)
    engine, _ = _engine(
        config,
        {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
        {"topic": "work.completed"},
    )
    engine.run()

    with pytest.raises(EngineError, match="already completed"):
        engine.cancel_work_item("wi-1", reason=REASON)


def test_refuses_while_a_run_holds_the_lock(tmp_path):
    config, state = _abandoned_run(tmp_path)
    engine, _ = _engine(config)
    assert (state / RUN_LOCK_FILENAME).is_file()

    with project_lock(state, exclusive=False):
        with pytest.raises(EngineError, match="active"):
            engine.cancel_work_item("wi-1", reason=REASON)

    assert _item(state).status is WorkItemStatus.RUNNING


@pytest.mark.parametrize("work_item_id, reason, match", [
    ("wi-1", "  ", "reason is required"),
    ("wi-9", REASON, "wi-9"),
])
def test_refuses_a_missing_reason_or_work_item(tmp_path, work_item_id, reason, match):
    config, _ = _abandoned_run(tmp_path)
    engine, _ = _engine(config)

    with pytest.raises(EngineError, match=match):
        engine.cancel_work_item(work_item_id, reason=reason)


def test_refuses_a_project_without_state(tmp_path):
    engine, _ = _engine(_config(tmp_path))

    with pytest.raises(EngineError, match="no recorded run state"):
        engine.cancel_work_item("wi-1", dry_run=True)
    assert not (tmp_path / "state").exists()
