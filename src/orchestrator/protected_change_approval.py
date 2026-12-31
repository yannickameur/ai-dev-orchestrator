"""Operator approval of one exact change to one protected test.

A protected test may have to change because a product rule changed. The operator
approves that change after reading it: one WorkItem, one declared file, the
content before (on the WorkItem's base) and after (in a given commit). Final QA
compares both digests, so any other edit of the file is still refused.

The approval lives in the engine state, outside the repository a worker edits,
and recording it needs the exclusive project lock, never free during a run.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from orchestrator.delivery_reconciliation import project_lock
from orchestrator.git_governance import GitWorkItemStatus, GitWorkItemStore, LocalGitWorkspace
from orchestrator.project_config import ProjectConfig
from orchestrator.project_runtime import STORE_FILENAMES
from orchestrator.project_state import ProjectStateStore, WorkItemStatus
from orchestrator.qa import QARunStore
from orchestrator.qa_protection import ApprovedTestChange

_CLOSED = (WorkItemStatus.COMPLETED, WorkItemStatus.CANCELLED)
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


class ProtectedChangeApprovalError(Exception):
    """A refusal. Nothing was written."""


@dataclass(frozen=True, slots=True)
class ProtectedChangeApproval:
    """``outcome`` is ``ready`` (preflight only) or ``approved``. ``diff`` is
    the whole change the approval covers, to be read before approving."""

    work_item_id: str
    outcome: str
    path: str
    base_sha: str
    commit_sha: str
    digest_before: str
    digest_after: str
    diff: str


def approve(
    config: ProjectConfig, work_item_id: str, *, path: str, commit_sha: str, reason: str | None, dry_run: bool,
) -> ProtectedChangeApproval:
    if not dry_run and not (reason and reason.strip()):
        raise ProtectedChangeApprovalError("an operator reason is required")
    if not _FULL_SHA.fullmatch(commit_sha):
        raise ProtectedChangeApprovalError("the commit must be a full 40-character lowercase SHA")
    if path not in config.qa_protected_paths:
        raise ProtectedChangeApprovalError(f"{path!r} is not one of the declared protected tests")
    state_dir = config.project.state_dir
    if not (state_dir / STORE_FILENAMES["project"]).is_file():
        raise ProtectedChangeApprovalError("this project has no recorded run state")

    with project_lock(state_dir, exclusive=True, create=not dry_run):
        base_sha, work_branch = _governed_work(config, work_item_id)
        workspace = LocalGitWorkspace(config.project.workspace)
        if workspace.try_rev_parse(f"{commit_sha}^{{commit}}") != commit_sha:
            raise ProtectedChangeApprovalError(f"unknown commit {commit_sha}")
        if not workspace.is_ancestor(commit_sha, work_branch):
            raise ProtectedChangeApprovalError(f"{commit_sha} is not on {work_branch!r}")
        before = workspace.read_blob(base_sha, path)
        after = workspace.read_blob(commit_sha, path)
        if before is None or after is None:
            raise ProtectedChangeApprovalError(f"only a modification can be approved, {path!r} was added or deleted")
        if before == after:
            raise ProtectedChangeApprovalError(f"{commit_sha} does not change {path!r}")
        if workspace.read_blob(work_branch, path) != after:
            raise ProtectedChangeApprovalError(f"{path!r} changed again on {work_branch!r} after {commit_sha}")

        result = ProtectedChangeApproval(
            work_item_id=work_item_id, outcome="ready" if dry_run else "approved", path=path,
            base_sha=base_sha, commit_sha=commit_sha,
            digest_before=hashlib.sha256(before).hexdigest(), digest_after=hashlib.sha256(after).hexdigest(),
            diff=_diff(path, before, after),
        )
        if not dry_run:
            store = QARunStore(state_dir / STORE_FILENAMES["qa_runs"])
            try:
                store.record_approved_test_change(ApprovedTestChange(
                    work_item_id=work_item_id, path=path, base_sha=base_sha, commit_sha=commit_sha,
                    digest_before=result.digest_before, digest_after=result.digest_after,
                    justification=reason.strip(), approved_at=datetime.now(timezone.utc),
                ))
            finally:
                store.close()
        return result


def _governed_work(config: ProjectConfig, work_item_id: str) -> tuple[str, str]:
    """``(base_sha, work_branch)`` of an open WorkItem of this milestone."""
    state_dir = config.project.state_dir
    projects = ProjectStateStore(state_dir / STORE_FILENAMES["project"], read_only=True)
    try:
        item = projects.get_work_item(work_item_id)
        if item.mvp_id != config.mvp.id or projects.get_mvp(item.mvp_id).project_id != config.project.id:
            raise ProtectedChangeApprovalError(f"{work_item_id!r} is not in the current milestone")
        if item.status in _CLOSED:
            raise ProtectedChangeApprovalError(f"{work_item_id!r} is already {item.status.value}")
    finally:
        projects.close()
    record = None
    git_path = state_dir / STORE_FILENAMES["git_governance"]
    if git_path.is_file():
        git = GitWorkItemStore(git_path, read_only=True)
        try:
            record = git.try_get(work_item_id)
        finally:
            git.close()
    if record is None or record.status in (GitWorkItemStatus.MERGED, GitWorkItemStatus.ABANDONED):
        raise ProtectedChangeApprovalError(f"{work_item_id!r} has no open work branch")
    return record.base_sha, record.work_branch


def _diff(path: str, before: bytes, after: bytes) -> str:
    return "\n".join(difflib.unified_diff(
        before.decode("utf-8", "backslashreplace").splitlines(),
        after.decode("utf-8", "backslashreplace").splitlines(),
        f"a/{path}", f"b/{path}", lineterm="",
    ))
