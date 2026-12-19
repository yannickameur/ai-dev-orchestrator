"""Explicit, audited recognition of a delivery that was merged outside the engine.

A WorkItem whose candidate passed final QA can stay ``integration_pending``
forever when its base branch moved before the fast-forward: the recorded
``conflict`` incident is checked before ancestry, even after somebody merged
the candidate by hand. This module is the one supported way out. It never
launches a worker, never touches Git history, and never reattributes a QA
verdict: the candidate keeps its own PASS, and any other commit needs its own.
"""

from __future__ import annotations

import fcntl
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from orchestrator.execution_store import ExecutionStore
from orchestrator.git_governance import (
    DIVERGENCE_INCIDENT_PREFIXES,
    RECONCILED_EVENT,
    GitWorkItemStatus,
    GitWorkItemStore,
    LocalGitWorkspace,
)
from orchestrator.project_config import ProjectConfig
from orchestrator.project_runtime import STORE_FILENAMES
from orchestrator.project_state import ProjectStateStore, WorkItemStatus
from orchestrator.qa import QAPhase, QARunStatus, QARunStore, QAVerdictStatus

RUN_LOCK_FILENAME = "run.lock"

#: The only files a merge may add on top of the evaluated candidate without a
#: new QA run: the engine's own non-executable run records.
_TRACKING_PREFIX = ".ralph/"
_TRACKING_SUFFIXES = (".md", ".json", ".jsonl", ".txt")
_REGULAR_FILE_MODE = "100644"


class DeliveryReconciliationError(Exception):
    """A refusal. Nothing was changed, except a recorded failing QA run when
    requalification itself did not pass."""


class ProjectBusyError(DeliveryReconciliationError):
    pass


@dataclass(frozen=True, slots=True)
class DeliveryReconciliation:
    """``outcome`` is one of ``ready`` (preflight only), ``requalification_required``
    (preflight only), ``reconciled`` or ``already_integrated``."""

    work_item_id: str
    outcome: str
    candidate_sha: str
    integrated_sha: str
    differing_files: tuple[str, ...] = ()
    changed_checks: tuple[str, ...] = ()
    qa_sha: str | None = None
    incident: str | None = None


@contextmanager
def project_lock(state_dir: Path, *, exclusive: bool, create: bool = True) -> Iterator[None]:
    """Runs share the lock; a reconciliation needs it alone. ``create=False``
    keeps a preflight strictly read-only."""
    path = state_dir / RUN_LOCK_FILENAME
    if not create and not path.is_file():
        yield
        return
    if create:
        state_dir.mkdir(parents=True, exist_ok=True)
    with path.open("a" if create else "r") as handle:
        try:
            fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ProjectBusyError("another run or reconciliation is active for this project") from exc
        yield


@dataclass(frozen=True, slots=True)
class _Facts:
    result: DeliveryReconciliation
    tag_name: str
    base_sha: str
    qa_run_id: str | None
    close_only: bool = False


def _refuse(message: str) -> None:
    raise DeliveryReconciliationError(message)


def _has_running_qa(db_path: Path, work_item_id: str, candidate: str | None) -> bool:
    """A RUNNING run of this WorkItem on another commit than its candidate can
    only be a requalification that was killed: the exclusive lock now held
    proves it is dead."""
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT 1 FROM qa_runs WHERE status = ? AND NOT (work_item_id = ? AND expected_head_sha != ?) LIMIT 1",
            (QARunStatus.RUNNING.value, work_item_id, candidate or ""),
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def _is_tracking_only(ws: LocalGitWorkspace, path: str, refs: tuple[str, str]) -> bool:
    if not path.startswith(_TRACKING_PREFIX) or not path.endswith(_TRACKING_SUFFIXES):
        return False
    return all(ws.file_mode(ref, path) in (None, _REGULAR_FILE_MODE) for ref in refs)


def _require_clean(ws: LocalGitWorkspace) -> None:
    status = ws.working_tree_status()
    dirty = [f for f in (*status.tracked_dirty, *status.untracked) if not f.startswith(_TRACKING_PREFIX)]
    if dirty:
        _refuse(f"the checkout is not clean: {dirty!r}")


def _inspect(config: ProjectConfig, work_item_id: str) -> _Facts:
    """Every check, on read-only connections."""
    state_dir = config.project.state_dir
    paths = {name: state_dir / filename for name, filename in STORE_FILENAMES.items()}
    if not all(paths[name].is_file() for name in ("project", "git_governance", "executions", "qa_runs")):
        _refuse("this project has no recorded run state")

    project_store = ProjectStateStore(paths["project"], read_only=True)
    git_store = GitWorkItemStore(paths["git_governance"], read_only=True)
    execution_store = ExecutionStore(paths["executions"], read_only=True)
    qa_store = QARunStore(paths["qa_runs"], read_only=True)
    try:
        record = git_store.try_get(work_item_id)
        work_item = next(
            (w for w in project_store.list_work_items(config.mvp.id) if w.work_item_id == work_item_id), None,
        )
        if record is None or work_item is None:
            _refuse(f"{work_item_id!r} is not a governed WorkItem of the current milestone")
        workspace = Path(config.project.workspace).resolve()
        if Path(record.repository_path).resolve() != workspace or record.base_branch != config.git.base_branch:
            _refuse("the recorded repository or base branch differs from the project configuration")
        if execution_store.list_running() or _has_running_qa(paths["qa_runs"], work_item_id, record.current_head_sha):
            _refuse("a worker execution or a QA run is still recorded as running")

        ws = LocalGitWorkspace(workspace)
        _require_clean(ws)
        candidate = record.current_head_sha
        base_tip = ws.try_rev_parse(record.base_branch)
        if candidate is None or base_tip is None:
            _refuse("the candidate commit or the base branch is missing")
        tag_name = f"feature/{work_item_id}/done"
        tagged = ws.try_rev_parse(f"refs/tags/{tag_name}")

        audit = [detail for kind, detail, _ in git_store.list_events(work_item_id) if kind == RECONCILED_EVENT]
        if record.status is GitWorkItemStatus.MERGED:
            merged = record.merged_sha
            if merged is None or not ws.is_ancestor(merged, base_tip):
                _refuse("the recorded merge is not part of the base branch")
            if tagged not in (None, merged):
                _refuse(f"tag {tag_name!r} already points to another commit")
            done = work_item.status is WorkItemStatus.COMPLETED and tagged == merged
            if not done and not audit:
                _refuse("this merge was recorded by a normal run; run the project again to close it")
            return _Facts(
                DeliveryReconciliation(
                    work_item_id, "already_integrated" if done else "ready", candidate, merged,
                    incident=record.conflict_reason,
                ),
                tag_name, record.base_sha, None, close_only=not done,
            )

        if work_item.status not in (WorkItemStatus.INTEGRATION_PENDING, WorkItemStatus.COMPLETED):
            _refuse(f"the WorkItem is {work_item.status.value}, not waiting for integration")
        if record.status is not GitWorkItemStatus.CONFLICT:
            _refuse(f"no recorded conflict to reconcile (git status: {record.status.value})")
        incident = record.conflict_reason or ""
        if not incident.startswith(DIVERGENCE_INCIDENT_PREFIXES):
            _refuse(f"the incident is not a base-branch divergence: {incident!r}")

        runs = [
            run for run in qa_store.list_for_work_item(work_item_id)
            if run.phase is QAPhase.FINAL_VERIFICATION and run.expected_head_sha == candidate
        ]
        run = runs[-1] if runs else None
        if run is None or run.status is not QARunStatus.COMPLETED or run.verdict is None:
            _refuse("no terminal final QA run for the candidate commit")
        if run.verdict.status is not QAVerdictStatus.PASS:
            _refuse(f"final QA did not pass for the candidate ({run.verdict.status.value})")
        result = qa_store.get_result(run.run_id)
        if result is None or result.observed_head_sha != candidate:
            _refuse("the QA evidence was not observed on the candidate commit")

        work_tip = ws.try_rev_parse(f"refs/heads/{record.work_branch}")
        if work_tip != candidate:
            _refuse("the work branch is missing or no longer points to the evaluated candidate")
        if not ws.is_ancestor(candidate, base_tip):
            _refuse(f"the candidate is not merged into {record.base_branch!r}")
        if tagged not in (None, base_tip):
            _refuse(f"tag {tag_name!r} already points to another commit")

        differing = ws.changed_files(candidate, base_tip)
        uncovered = tuple(f for f in differing if not _is_tracking_only(ws, f, (candidate, base_tip)))
        changed_checks = tuple(f for f in differing if f in config.qa_protected_paths)
        # Targeted pytest commands are selected per change; every other command
        # of the evaluated manifest is the project's configured QA.
        evaluated = {c for c in run.manifest.deterministic_commands if " -m pytest -q " not in c}
        configured = {" ".join(c.argv) for c in config.qa_commands if " -m pytest -q " not in " ".join(c.argv)}
        if evaluated != configured:
            changed_checks += ("<QA commands>",)
        return _Facts(
            DeliveryReconciliation(
                work_item_id, "requalification_required" if uncovered or changed_checks else "ready",
                candidate, base_tip, differing_files=differing, changed_checks=changed_checks,
                qa_sha=candidate, incident=incident,
            ),
            tag_name, record.base_sha, run.run_id,
        )
    finally:
        project_store.close()
        git_store.close()
        execution_store.close()
        qa_store.close()


def _close(config: ProjectConfig, facts: _Facts) -> None:
    """Tag then close the WorkItem; both steps are safe to repeat."""
    work_item_id = facts.result.work_item_id
    ws = LocalGitWorkspace(config.project.workspace)
    if ws.try_rev_parse(f"refs/tags/{facts.tag_name}") != facts.result.integrated_sha:
        ws.create_tag(facts.tag_name, sha=facts.result.integrated_sha)
    store = ProjectStateStore(config.project.state_dir / STORE_FILENAMES["project"])
    try:
        if store.get_work_item(work_item_id).status is not WorkItemStatus.COMPLETED:
            store.mark_work_item_completed(work_item_id)
        store.refresh_readiness(config.mvp.id)
    finally:
        store.close()


def reconcile(
    config: ProjectConfig, work_item_id: str, *, reason: str | None, dry_run: bool,
    requalify: Callable[[str], str] | None = None, accept_changed_checks: bool = False,
) -> DeliveryReconciliation:
    """``requalify(head_sha)`` runs the final QA on that exact commit and
    returns the passing run id, or raises ``DeliveryReconciliationError``."""
    state_dir = config.project.state_dir
    if not dry_run and not (reason and reason.strip()):
        _refuse("an operator reason is required")
    if not state_dir.is_dir():
        _refuse("this project has no recorded run state")

    with project_lock(state_dir, exclusive=True, create=not dry_run):
        facts = _inspect(config, work_item_id)
        result = facts.result
        if dry_run or result.outcome == "already_integrated":
            return result

        qa_run_id, qa_sha = facts.qa_run_id, result.qa_sha
        if result.outcome == "requalification_required":
            if requalify is None:
                _refuse(
                    f"the merged commit differs from the evaluated candidate by {list(result.differing_files)!r} "
                    f"(changed checks: {list(result.changed_checks)!r}); a new QA run is required"
                )
            if result.changed_checks and not accept_changed_checks:
                _refuse(
                    f"QA checks changed since the candidate was evaluated: {list(result.changed_checks)!r}; "
                    "review them, then accept them explicitly to requalify with the merged checks"
                )
            ws = LocalGitWorkspace(config.project.workspace)
            if ws.current_branch() != config.git.base_branch:
                _refuse(f"requalification runs on {config.git.base_branch!r}: check it out first")
            qa_run_id, qa_sha = requalify(result.integrated_sha), result.integrated_sha
            _require_clean(ws)
            if ws.try_rev_parse(config.git.base_branch) != result.integrated_sha:
                _refuse("the base branch moved during requalification")

        if not facts.close_only:
            detail = json.dumps(
                {
                    "reason": reason.strip(), "incident": result.incident,
                    "candidate_sha": result.candidate_sha, "integrated_sha": result.integrated_sha,
                    "differing_files": result.differing_files, "changed_checks": result.changed_checks,
                    "qa_sha": qa_sha, "qa_run_id": qa_run_id,
                },
                sort_keys=True,
            )
            store = GitWorkItemStore(state_dir / STORE_FILENAMES["git_governance"])
            try:
                store.mark_reconciled(
                    work_item_id, candidate_sha=result.candidate_sha,
                    merged_sha=result.integrated_sha, detail=detail,
                )
            finally:
                store.close()
        _close(config, facts)
        return DeliveryReconciliation(
            work_item_id, "reconciled", result.candidate_sha, result.integrated_sha,
            differing_files=result.differing_files, changed_checks=result.changed_checks,
            qa_sha=qa_sha, incident=result.incident,
        )
