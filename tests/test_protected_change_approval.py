"""Operator approval of one exact protected-test change, through the real
``OrchestratorEngine.run()`` path. Real Git and SQLite, fake workers."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from orchestrator.delivery_reconciliation import project_lock
from orchestrator.engine import EngineError, OrchestratorEngine
from orchestrator.execution_store import ExecutionStore
from orchestrator.qa import QARunStore
from test_engine import _commit_action, _FakeAdapter, _init_git_repo, _ScriptedRalphRunner, _write_config

BEFORE = "assert price == 1\n"
APPROVED = "assert price == 0\n"
REASON = "the product rule changed"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _engine(config: Path, *steps: dict) -> tuple[OrchestratorEngine, _ScriptedRalphRunner]:
    runner = _ScriptedRalphRunner(list(steps))
    return OrchestratorEngine.open(
        str(config), provider_adapters={"anthropic": _FakeAdapter()}, subprocess_runner=runner,
    ), runner


def _edit(path: str, content: str) -> dict:
    return {"topic": "work.completed", "mutate": _commit_action(path, content, f"edit {path}")}


FAILED_REVIEW = {"topic": "work.failed", "exit_code": 1}
REVIEW_OK = {"topic": "work.completed"}


@pytest.fixture
def failed(tmp_path: Path) -> tuple[Path, Path, str]:
    """DEV A changed ``rights.py`` and committed, then DEV B failed."""
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "rights.py").write_text(BEFORE)
    (repo / "other.py").write_text(BEFORE)
    config = _write_config(tmp_path)
    second = (
        "  - id: wi-2\n    title: Next\n    required_capabilities: [development]\n"
        "    dependencies: [wi-1]\nqa:"
    )
    config.write_text(
        config.read_text().replace("qa:", second, 1) + "\nqa_protected_paths: [rights.py, other.py]\n"
    )
    engine, _ = _engine(config, _edit("rights.py", APPROVED), FAILED_REVIEW)
    assert engine.run(max_cycles=1).work_items[0].status == "failed"
    return config, repo, _git(repo, "rev-parse", "work/wi-1")


def _verdicts(config: Path, work_item_id: str = "wi-1") -> list[tuple[str, str]]:
    store = QARunStore(config.parent / "state" / "qa_runs.sqlite3", read_only=True)
    try:
        return [(r.verdict.status.value, r.verdict.reason) for r in store.list_for_work_item(work_item_id)]
    finally:
        store.close()


def _events(config: Path) -> list[str]:
    store = QARunStore(config.parent / "state" / "qa_runs.sqlite3", read_only=True)
    try:
        return [e[1] for r in store.list_for_work_item("wi-1") for e in store.list_events(r.run_id)
                if e[0] == "protected_test_change_approved"]
    finally:
        store.close()


def _state(config: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (config.parent / "state").glob("*.sqlite3")}


def _assert_refused_by_qa(config: Path) -> None:
    status, reason = _verdicts(config)[0]
    assert status == "fail" and "protected test changed" in reason


def _resume(config: Path, *steps: dict) -> tuple[OrchestratorEngine, _ScriptedRalphRunner]:
    engine, runner = _engine(config, *steps)
    engine.reopen_work_item("wi-1", reason="worker outage, work reviewed")
    engine.run(max_cycles=1)
    return engine, runner


def test_approved_change_passes_after_an_independent_review_only(failed):
    config, repo, commit = failed
    engine, _ = _engine(config)
    before = _state(config)
    preflight = engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, dry_run=True)
    assert preflight.outcome == "ready" and _state(config) == before
    assert "-assert price == 1" in preflight.diff and "+assert price == 0" in preflight.diff

    result = engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, reason=REASON)
    assert result.outcome == "approved"
    assert result.digest_after == hashlib.sha256(APPROVED.encode()).hexdigest()

    engine, runner = _resume(config, REVIEW_OK)

    assert len(runner.calls) == 1  # DEV B only: the recorded DEV A work is not redone
    assert _verdicts(config)[0][0] == "pass"
    assert engine.status().work_items[0].status == "completed"
    assert _git(repo, "show", "main:rights.py") == APPROVED.strip()
    (event,) = _events(config)
    assert commit in event and REASON in event
    store = ExecutionStore(config.parent / "state" / "executions.sqlite3", read_only=True)
    try:
        author, *_, reviewer = store.list_for_task("wi-1")
    finally:
        store.close()
    assert author.worker_id != reviewer.worker_id and author.model != reviewer.model


def test_without_approval_the_change_is_refused(failed):
    config, _, _ = failed
    _resume(config, REVIEW_OK)
    _assert_refused_by_qa(config)
    assert _events(config) == []


@pytest.mark.parametrize("path,content", [
    ("rights.py", "assert True\n"),   # same file, another content
    ("other.py", "assert True\n"),    # another protected file, on top of the approved change
])
def test_a_reviewer_edit_beyond_the_approval_is_refused(failed, path, content):
    config, _, commit = failed
    engine, _ = _engine(config)
    engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, reason=REASON)
    _resume(config, _edit(path, content))
    _assert_refused_by_qa(config)


def test_deleting_the_approved_file_is_refused(failed):
    config, _, commit = failed
    engine, _ = _engine(config)
    engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, reason=REASON)

    def delete(cwd: Path) -> None:
        _git(cwd, "rm", "-q", "rights.py")
        _git(cwd, "-c", "user.email=e@example.invalid", "-c", "user.name=E", "commit", "-q", "-m", "delete")

    _resume(config, {"topic": "work.completed", "mutate": delete})
    _assert_refused_by_qa(config)


def test_approval_never_serves_another_work_item(failed):
    config, _, commit = failed
    engine, _ = _engine(config)
    engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, reason=REASON)
    engine, _ = _resume(config, REVIEW_OK, _edit("rights.py", BEFORE), REVIEW_OK)
    assert _verdicts(config)[0][0] == "pass"

    engine.run(max_cycles=1)  # wi-2 changes the same file, without its own approval

    status, reason = _verdicts(config, "wi-2")[0]
    assert status == "fail" and "protected test changed" in reason


@pytest.mark.parametrize("column,value", [
    ("work_item_id", "wi-2"), ("digest_before", "0" * 64), ("digest_after", "0" * 64), ("commit_sha", "0" * 40),
])
def test_qa_checks_every_recorded_field(failed, column, value):
    import sqlite3

    config, _, commit = failed
    engine, _ = _engine(config)
    engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, reason=REASON)
    with sqlite3.connect(config.parent / "state" / "qa_runs.sqlite3") as db:
        db.execute(f"UPDATE approved_test_changes SET {column} = ?", (value,))
    _resume(config, REVIEW_OK)
    _assert_refused_by_qa(config)


def test_a_commit_outside_the_candidate_history_is_refused_by_qa(failed):
    import sqlite3

    config, repo, commit = failed
    engine, _ = _engine(config)
    engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, reason=REASON)
    unrelated = _git(
        repo, "-c", "user.email=e@example.invalid", "-c", "user.name=E",
        "commit-tree", f"{commit}^{{tree}}", "-m", "same content, other history",
    )
    with sqlite3.connect(config.parent / "state" / "qa_runs.sqlite3") as db:
        db.execute("UPDATE approved_test_changes SET commit_sha = ?", (unrelated,))
    _resume(config, REVIEW_OK)
    _assert_refused_by_qa(config)


def test_a_later_approval_never_rewrites_a_recorded_verdict(failed):
    config, _, commit = failed
    engine, _ = _resume(config, REVIEW_OK)
    before = _verdicts(config)
    assert before[0][0] == "fail"
    engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, reason=REASON)
    assert _verdicts(config) == before


def test_recording_refusals_write_nothing(failed):
    config, repo, commit = failed
    base = _git(repo, "rev-parse", "main")
    engine, _ = _engine(config)
    before = _state(config)
    good = dict(path="rights.py", commit_sha=commit, reason=REASON)
    for work_item_id, change, message in [
        ("wi-1", {"reason": " "}, "reason is required"),
        ("wi-1", {"path": "*.py"}, "not one of the declared"),
        ("wi-1", {"path": "./rights.py"}, "not one of the declared"),
        ("wi-1", {"path": "pyproject.toml"}, "not one of the declared"),
        ("wi-1", {"path": "other.py"}, "does not change"),
        ("wi-1", {"commit_sha": commit[:12]}, "full 40-character"),
        ("wi-1", {"commit_sha": "work/wi-1"}, "full 40-character"),
        ("wi-1", {"commit_sha": "0" * 40}, "unknown commit"),
        ("wi-1", {"commit_sha": base}, "does not change"),
        ("wi-2", {}, "no open work branch"),
        ("wi-9", {}, "wi-9"),
    ]:
        with pytest.raises(EngineError, match=message):
            engine.approve_test_change(work_item_id, **{**good, **change})
    _git(repo, "branch", "elsewhere", "main")
    _git(repo, "switch", "-q", "elsewhere")
    _commit_action("rights.py", "assert True\n", "outside")(repo)
    outside = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "work/wi-1")
    with pytest.raises(EngineError, match="is not on 'work/wi-1'"):
        engine.approve_test_change("wi-1", **{**good, "commit_sha": outside})
    _commit_action("rights.py", "assert True\n", "again")(repo)
    with pytest.raises(EngineError, match="changed again"):
        engine.approve_test_change("wi-1", **good)
    assert _state(config) == before


def test_neither_approval_nor_reopen_is_possible_during_a_run(failed):
    config, _, commit = failed
    engine, _ = _engine(config)
    with project_lock(config.parent / "state", exclusive=False):  # what run() holds
        with pytest.raises(EngineError, match="active"):
            engine.approve_test_change("wi-1", path="rights.py", commit_sha=commit, reason=REASON)
        with pytest.raises(EngineError, match="active"):
            engine.reopen_work_item("wi-1", reason="too early")
    assert engine.status().work_items[0].status == "failed"
