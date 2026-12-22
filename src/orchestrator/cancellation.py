"""Explicit, audited cancellation of a WorkItem that must not run again.

A WorkItem whose work was delivered or dropped outside the engine stays open
for ever: the next ``run()`` would recover its orphaned execution and start a
new worker. This module is the one supported way to close it. It never
launches a worker and never touches Git: branches, commits and worktrees stay
as they are.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from orchestrator.delivery_reconciliation import project_lock
from orchestrator.execution_store import ExecutionStatus, ExecutionStore
from orchestrator.git_governance import GitWorkItemStatus, GitWorkItemStore
from orchestrator.project_config import ProjectConfig
from orchestrator.project_runtime import STORE_FILENAMES
from orchestrator.project_state import ProjectStateStore, WorkItemStatus
from orchestrator.qa import QARunStatus, QARunStore
from orchestrator.wait import WaitStatus, WaitStore

_OPEN_QA_RUNS = (QARunStatus.CREATED, QARunStatus.RUNNING)


class CancellationError(Exception):
    """A refusal. Nothing was written."""


@dataclass(frozen=True, slots=True)
class WorkItemCancellation:
    """``outcome`` is ``ready`` (preflight only), ``cancelled`` or
    ``already_cancelled``. The counts are the open records the cancellation
    closes; ``work_branch`` is kept, never deleted."""

    work_item_id: str
    outcome: str
    previous_status: str
    executions_closed: int = 0
    qa_runs_closed: int = 0
    waits_closed: int = 0
    work_branch: str | None = None


def cancel(
    config: ProjectConfig, work_item_id: str, *, reason: str | None, dry_run: bool,
) -> WorkItemCancellation:
    state_dir = config.project.state_dir
    if not dry_run and not (reason and reason.strip()):
        raise CancellationError("an operator reason is required")
    paths = {name: state_dir / filename for name, filename in STORE_FILENAMES.items()}
    if not paths["project"].is_file():
        raise CancellationError("this project has no recorded run state")

    # The exclusive lock proves no run is alive: every record still open is orphaned.
    with project_lock(state_dir, exclusive=True, create=not dry_run):
        result = _apply(config, paths, work_item_id, reason=None)
        if dry_run or result.outcome == "already_cancelled":
            return result
        return replace(_apply(config, paths, work_item_id, reason=reason.strip()), outcome="cancelled")


def _apply(
    config: ProjectConfig, paths: dict[str, Path], work_item_id: str, *, reason: str | None,
) -> WorkItemCancellation:
    """Without a ``reason``: every check, on read-only connections. With one:
    closes the open records, the WorkItem last so a second call finishes an
    interrupted cancellation."""
    read_only = reason is None
    opened = []

    def open_store(store_type, name: str):
        if not paths[name].is_file():
            return None
        store = store_type(paths[name], read_only=read_only)
        opened.append(store)
        return store

    try:
        projects = open_store(ProjectStateStore, "project")
        item = projects.get_work_item(work_item_id)
        if projects.get_mvp(item.mvp_id).project_id != config.project.id:
            raise CancellationError(f"{work_item_id!r} belongs to another project")
        if item.status is WorkItemStatus.CANCELLED:
            return WorkItemCancellation(work_item_id, "already_cancelled", item.status.value)
        if item.status is WorkItemStatus.COMPLETED:
            raise CancellationError(f"{work_item_id!r} is already completed")
        dependents = sorted(
            other.work_item_id for other in projects.list_work_items(item.mvp_id)
            if work_item_id in other.dependencies and other.status is not WorkItemStatus.CANCELLED
        )
        if dependents:
            raise CancellationError(f"cancel the WorkItems that depend on it first: {dependents!r}")

        git = open_store(GitWorkItemStore, "git_governance")
        record = git.try_get(work_item_id) if git else None
        if record is not None and record.status is GitWorkItemStatus.MERGED:
            raise CancellationError(
                f"{work_item_id!r} is already merged: run the project again or use reconcile"
            )

        executions = open_store(ExecutionStore, "executions")
        running = [
            e for e in (executions.list_for_task(work_item_id) if executions else ())
            if e.status is ExecutionStatus.RUNNING
        ]
        qa = open_store(QARunStore, "qa_runs")
        qa_runs = [r for r in (qa.list_for_work_item(work_item_id) if qa else ()) if r.status in _OPEN_QA_RUNS]
        waits = open_store(WaitStore, "waits")
        pending = [
            w for w in (waits.list_for_mvp(item.mvp_id) if waits else ())
            if w.work_item_id == work_item_id and w.status is WaitStatus.PENDING
        ]

        if reason is not None:
            now = datetime.now(timezone.utc)
            for execution in running:
                executions.mark_interrupted(execution.execution_id, finished_at=now)
            for run in qa_runs:
                qa.update_status(run.run_id, QARunStatus.INTERRUPTED)
            for wait in pending:
                waits.resolve(wait.wait_id, resolution="cancelled")
            if record is not None and record.status is not GitWorkItemStatus.ABANDONED:
                git.mark_abandoned(work_item_id, reason=reason)
            projects.mark_work_item_cancelled(
                work_item_id, reason=f"cancelled from {item.status.value}: {reason}",
            )

        return WorkItemCancellation(
            work_item_id, "ready", item.status.value,
            executions_closed=len(running), qa_runs_closed=len(qa_runs), waits_closed=len(pending),
            work_branch=record.work_branch if record is not None else None,
        )
    finally:
        for store in opened:
            store.close()
