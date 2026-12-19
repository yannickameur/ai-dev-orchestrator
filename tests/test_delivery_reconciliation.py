"""Reconciliation of a candidate merged by hand after a base-branch divergence.

Fictitious project, real Git and SQLite, fake worker and provider.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from orchestrator import delivery_reconciliation
from orchestrator.delivery_reconciliation import RUN_LOCK_FILENAME, project_lock
from orchestrator.engine import EngineError
from orchestrator.execution_store import ExecutionStore
from orchestrator.git_governance import GitWorkItemStore
from orchestrator.project_state import ProjectStateStore
from orchestrator.engine import OrchestratorEngine
from tests.test_engine import _commit_action, _FakeAdapter, _ScriptedRalphRunner, _write_config

REASON = "merged by hand after review"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=e2e@example.invalid", "-c", "user.name=E2E", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _engine(tmp_path: Path, *, two_items: bool = False):
    config = _write_config(tmp_path)
    if two_items:
        text = config.read_text()
        second = "  - id: wi-2\n    title: Do the next thing\n    required_capabilities: [development]\nqa:"
        config.write_text(text.replace("qa:", second, 1))
    names = ("feature.py", "next.py") if two_items else ("feature.py",)
    steps = []
    for name in names:
        steps += [
            {"topic": "work.completed", "mutate": _commit_action(name, "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ]
    engine = OrchestratorEngine.open(
        str(config), provider_adapters={"anthropic": _FakeAdapter(available=True)},
        subprocess_runner=_ScriptedRalphRunner(steps),
    )
    return engine, tmp_path / "proj"


def _blocked(tmp_path: Path, *, advance: str = "empty", two_items: bool = False):
    """A QA-passed candidate whose base moved before the fast-forward."""
    engine, repo = _engine(tmp_path, two_items=two_items)
    state = tmp_path / "state"

    def diverge(event):
        if event.kind != "qa.started" or _git(repo, "log", "-1", "--format=%s", "main") == "base moved":
            return
        if advance == "empty":
            work = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
            _git(repo, "switch", "main")
            _git(repo, "commit", "--allow-empty", "-m", "base moved")
            _git(repo, "switch", work)
        else:
            work = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
            _git(repo, "switch", "main")
            (repo / advance).parent.mkdir(exist_ok=True)
            (repo / advance).write_text("base side\n")
            _git(repo, "add", "-f", advance)
            _git(repo, "commit", "-m", "base moved")
            _git(repo, "switch", work)

    with pytest.raises(EngineError):
        engine.run(on_event=diverge)
    record = _record(state)
    assert record.status.value == "conflict"
    _git(repo, "switch", "main")
    return engine, repo, state, record.current_head_sha


def _merge(repo: Path) -> str:
    _git(repo, "merge", "--no-ff", "-m", "manual merge", "work/wi-1")
    return _git(repo, "rev-parse", "main")


def _record(state: Path, work_item_id: str = "wi-1"):
    store = GitWorkItemStore(state / "git_governance.sqlite3", read_only=True)
    try:
        return store.get(work_item_id)
    finally:
        store.close()


def _snapshot(state: Path, repo: Path):
    """Everything a refusal must leave untouched."""
    databases = {}
    for path in sorted(state.glob("*.sqlite3")):
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        databases[path.name] = "\n".join(conn.iterdump())
        conn.close()
    return databases, _git(repo, "for-each-ref"), _git(repo, "status", "--porcelain")


def _refused(engine, state, repo, match: str, **kwargs):
    before = _snapshot(state, repo)
    with pytest.raises(EngineError, match=match):
        engine.reconcile_delivery("wi-1", reason=REASON, **kwargs)
    assert _snapshot(state, repo) == before


def _sql(path: Path, statement: str) -> None:
    conn = sqlite3.connect(path)
    with conn:
        conn.execute(statement)
    conn.close()


def test_preflight_writes_nothing_then_apply_closes_and_is_idempotent(tmp_path):
    engine, repo, state, candidate = _blocked(tmp_path)
    merged = _merge(repo)
    (state / RUN_LOCK_FILENAME).unlink()
    before = _snapshot(state, repo)
    files = sorted(p.name for p in state.iterdir())

    preflight = engine.reconcile_delivery("wi-1", dry_run=True)

    assert (preflight.outcome, preflight.candidate_sha, preflight.integrated_sha) == ("ready", candidate, merged)
    assert _snapshot(state, repo) == before
    assert sorted(p.name for p in state.iterdir()) == files

    result = engine.reconcile_delivery("wi-1", reason=REASON)

    assert result.outcome == "reconciled"
    assert result.qa_sha == candidate
    record = _record(state)
    assert (record.status.value, record.merged_sha, record.current_head_sha) == ("merged", merged, candidate)
    assert record.conflict_reason.startswith("base branch advanced incompatibly")
    assert _git(repo, "rev-parse", "feature/wi-1/done") == merged
    assert engine.status().work_items[0].status == "completed"
    store = GitWorkItemStore(state / "git_governance.sqlite3", read_only=True)
    audit = [json.loads(detail) for kind, detail, _ in store.list_events("wi-1") if kind == "reconciled"]
    store.close()
    assert len(audit) == 1
    assert audit[0]["reason"] == REASON
    assert audit[0]["candidate_sha"] == audit[0]["qa_sha"] == candidate
    assert audit[0]["integrated_sha"] == merged

    closed = _snapshot(state, repo)
    assert engine.reconcile_delivery("wi-1", reason=REASON).outcome == "already_integrated"
    assert _snapshot(state, repo) == closed


def test_next_work_item_runs_after_reconciliation(tmp_path):
    engine, repo, state, _ = _blocked(tmp_path, two_items=True)
    _merge(repo)
    engine.reconcile_delivery("wi-1", reason=REASON)

    result = engine.run()

    assert result.all_terminal
    assert [w.status for w in result.work_items] == ["completed", "completed"]
    assert _record(state, "wi-2").status.value == "merged"


@pytest.mark.parametrize("step", ["create_tag", "mark_work_item_completed"])
def test_interrupted_reconciliation_is_finished_by_a_second_call(tmp_path, monkeypatch, step):
    engine, repo, state, _ = _blocked(tmp_path)
    merged = _merge(repo)
    owner = delivery_reconciliation.LocalGitWorkspace if step == "create_tag" else ProjectStateStore

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(owner, step, stop)
        with pytest.raises(KeyboardInterrupt):
            engine.reconcile_delivery("wi-1", reason=REASON)
    assert _record(state).status.value == "merged"

    assert engine.reconcile_delivery("wi-1", reason=REASON).outcome == "reconciled"
    assert engine.status().work_items[0].status == "completed"
    assert _git(repo, "rev-parse", "feature/wi-1/done") == merged


def test_reason_is_required(tmp_path):
    engine, repo, state, _ = _blocked(tmp_path)
    _merge(repo)
    before = _snapshot(state, repo)
    with pytest.raises(EngineError, match="reason"):
        engine.reconcile_delivery("wi-1")
    assert _snapshot(state, repo) == before


def test_refuses_an_unmerged_candidate(tmp_path):
    engine, repo, state, _ = _blocked(tmp_path)
    _refused(engine, state, repo, "not merged")


def test_refuses_a_moved_work_branch(tmp_path):
    engine, repo, state, _ = _blocked(tmp_path)
    _merge(repo)
    _git(repo, "switch", "work/wi-1")
    _git(repo, "commit", "--allow-empty", "-m", "later work")
    _git(repo, "switch", "main")
    _refused(engine, state, repo, "evaluated candidate")


@pytest.mark.parametrize("name", ["pyproject.toml", "untracked.txt"])
def test_refuses_a_dirty_checkout(tmp_path, name):
    engine, repo, state, _ = _blocked(tmp_path)
    _merge(repo)
    (repo / name).write_text("local edit\n")
    _refused(engine, state, repo, "not clean")


@pytest.mark.parametrize("statement, match", [
    ("DELETE FROM qa_runs", "no terminal final QA run"),
    ("UPDATE qa_runs SET verdict_status = 'fail'", "did not pass"),
    ("UPDATE qa_runs SET status = 'interrupted'", "no terminal final QA run"),
    ("UPDATE qa_runs SET expected_head_sha = expected_base_sha", "no terminal final QA run"),
])
def test_refuses_missing_or_failing_qa_evidence(tmp_path, statement, match):
    engine, repo, state, _ = _blocked(tmp_path)
    _merge(repo)
    _sql(state / "qa_runs.sqlite3", statement)
    _refused(engine, state, repo, match)


@pytest.mark.parametrize("database, statement, match", [
    ("git_governance.sqlite3", "UPDATE git_work_items SET conflict_reason = 'other incident'", "not a base-branch"),
    ("git_governance.sqlite3", "UPDATE git_work_items SET status = 'failed'", "no recorded conflict"),
    ("project.sqlite3", "UPDATE work_items SET status = 'blocked'", "not waiting for integration"),
])
def test_refuses_other_incidents_and_statuses(tmp_path, database, statement, match):
    engine, repo, state, _ = _blocked(tmp_path)
    _merge(repo)
    _sql(state / database, statement)
    _refused(engine, state, repo, match)


def test_refuses_while_a_run_holds_the_lock(tmp_path):
    engine, repo, state, _ = _blocked(tmp_path)
    _merge(repo)
    with project_lock(state, exclusive=False):
        _refused(engine, state, repo, "another run or reconciliation")
        with pytest.raises(EngineError, match="another run"):
            engine.reconcile_delivery("wi-1", dry_run=True)


def test_run_is_refused_during_a_reconciliation(tmp_path):
    engine, repo, state, _ = _blocked(tmp_path)
    with project_lock(state, exclusive=True):
        with pytest.raises(EngineError, match="another run or reconciliation"):
            engine.run()


def test_refuses_while_an_execution_is_recorded_running(tmp_path):
    engine, repo, state, _ = _blocked(tmp_path)
    _merge(repo)
    _sql(state / "executions.sqlite3", "UPDATE executions SET status = 'running', finished_at = NULL")
    _refused(engine, state, repo, "still recorded as running")


def test_tracking_files_alone_need_no_new_qa(tmp_path):
    engine, repo, _, candidate = _blocked(tmp_path, advance=".ralph/notes.md")
    _merge(repo)
    result = engine.reconcile_delivery("wi-1", reason=REASON)
    assert result.outcome == "reconciled"
    assert result.differing_files == (".ralph/notes.md",)
    assert result.qa_sha == candidate


def test_a_protected_file_is_never_mere_tracking(tmp_path):
    engine, repo, _, _ = _blocked(tmp_path, advance=".ralph/notes.md")
    _merge(repo)
    engine._config.qa_protected_paths = (".ralph/notes.md",)
    assert engine.reconcile_delivery("wi-1", dry_run=True).outcome == "requalification_required"


def test_other_differences_require_and_then_record_a_new_qa(tmp_path):
    engine, repo, state, candidate = _blocked(tmp_path, advance="extra.py")
    merged = _merge(repo)

    assert engine.reconcile_delivery("wi-1", dry_run=True).outcome == "requalification_required"
    _refused(engine, state, repo, "new QA run is required")

    result = engine.reconcile_delivery("wi-1", reason=REASON, requalify_with_merged_checks=True)

    assert (result.outcome, result.qa_sha, result.integrated_sha) == ("reconciled", merged, merged)
    conn = sqlite3.connect(state / "qa_runs.sqlite3")
    runs = conn.execute("SELECT expected_head_sha, verdict_status FROM qa_runs ORDER BY created_at").fetchall()
    conn.close()
    assert runs == [(candidate, "pass"), (merged, "pass")]


def _failing_qa(engine) -> None:
    command = engine._config.qa_commands[0]
    engine._config.qa_commands = (type(command)(
        validation_id=command.validation_id, kind=command.kind,
        argv=(sys.executable, "-c", "raise SystemExit(1)"), required=True,
    ),)


def test_a_failing_requalification_leaves_the_work_item_blocked(tmp_path):
    engine, repo, state, candidate = _blocked(tmp_path, advance="extra.py")
    _merge(repo)
    _failing_qa(engine)
    project_before = _snapshot(state, repo)[0]["project.sqlite3"]

    with pytest.raises(EngineError, match="did not pass"):
        engine.reconcile_delivery("wi-1", reason=REASON, requalify_with_merged_checks=True)

    assert _snapshot(state, repo)[0]["project.sqlite3"] == project_before
    assert _record(state).status.value == "conflict"
    assert engine.reconcile_delivery("wi-1", dry_run=True).candidate_sha == candidate


@pytest.mark.parametrize("how", ["ours", "revert"])
def test_refuses_a_merge_that_dropped_the_candidate(tmp_path, how):
    engine, repo, state, _ = _blocked(tmp_path)
    if how == "ours":
        _git(repo, "merge", "--no-ff", "-s", "ours", "-m", "manual merge", "work/wi-1")
    else:
        _merge(repo)
        _git(repo, "revert", "--no-edit", "-m", "1", "HEAD")
    _refused(engine, state, repo, "missing from", requalify_with_merged_checks=True)


def test_a_killed_requalification_does_not_block(tmp_path):
    engine, repo, state, _ = _blocked(tmp_path)
    _merge(repo)
    _sql(
        state / "qa_runs.sqlite3",
        "INSERT INTO qa_runs SELECT 'killed', project_id, mvp_id, work_item_id, engine_id, phase, "
        "expected_base_sha, expected_base_sha, policy_json, manifest_json, 'running', created_at, updated_at, "
        "NULL, NULL, NULL, NULL, NULL FROM qa_runs",
    )
    assert engine.reconcile_delivery("wi-1", dry_run=True).outcome == "ready"


def test_normal_fast_forward_is_unchanged(tmp_path):
    engine, repo = _engine(tmp_path)
    result = engine.run()
    assert result.all_terminal
    before = _snapshot(tmp_path / "state", repo)
    assert engine.reconcile_delivery("wi-1", reason=REASON).outcome == "already_integrated"
    assert _snapshot(tmp_path / "state", repo) == before
