"""Git/PR/merge governance — the orchestrator owns the code lifecycle (Slice 20).

This module answers exactly one question per WorkItem: "on what governed
branch is this work happening, what is its base/current SHA, and is it
currently safe to merge?" Ralph remains the execution engine (it still
runs the worker and may still auto-commit — this module never replaces
that mechanism); workers still work in Git — but they never decide when a
governed branch is created, which branch is protected, when to merge, or
whether their own work is mergeable. Those are exclusively this module's
decisions, and every one of them is deterministic and durable — never an
LLM call.

Design invariants:

- No Git reimplementation: every mutation goes through the real ``git``
  CLI via ``subprocess`` with an explicit argv list (never ``shell=True``,
  never a string-concatenated command). See ``LocalGitWorkspace``.
- FAIL CLOSED, always: a dirty tracked working tree, a missing expected
  branch, a HEAD that drifted from what the store expects with no known
  execution to explain it, or a base branch that has advanced
  incompatibly with the work branch — every one of these raises, never
  guesses "probably fine". See the module's exception hierarchy.
- NEVER DESTRUCTIVE BY DEFAULT: no automatic ``git stash``, ``reset
  --hard``, ``clean -fd``, rebase, or force-push anywhere in this module.
  The default merge strategy is fast-forward-only, which by construction
  can never rewrite or discard a commit — a merge that is not a clean
  fast-forward is refused, never resolved automatically.
- SHA-BOUND EVIDENCE: quality-gate and review evidence is only valid for
  the exact ``head_sha`` it was produced against. A new commit on the work
  branch after either silently invalidates the old evidence for merge
  purposes — ``compute_merge_eligibility`` re-checks the SHA every time,
  never trusting "it passed before".
- MERGE ELIGIBILITY IS NEVER AN LLM DECISION: ``compute_merge_eligibility``
  is a pure function of already-persisted facts (WorkItem status, the
  governed branch record, the latest quality-gate result, the latest
  review) — same inputs, same output, always.
- RESTART-SAFE: after a cold restart, ``GitGovernanceService.reconcile``
  reconstructs state from ``GitWorkItemStore`` plus the real repository —
  never from "whatever branch happens to be checked out right now".
- The product never hardcodes a contribution identity (author/committer)
  anywhere in this module — that is this project's *own* contribution
  rule for commits to ai-dev-orchestrator itself, not something the
  orchestrator imposes on a target repository it governs. Every git
  operation here relies on the target repository's own configuration (or
  a future configurable policy), never a literal name/email.
- No general-purpose worktree manager: each WorkItem's development work
  happens on a single governed branch inside the workspace
  ``RalphExecutionEngine`` already uses (Ralph's own parallel-loop
  worktrees, if ever used, are a distinct, unrelated mechanism this
  module does not touch or duplicate). An isolated, disposable detached
  worktree (once used to run an independent-review execution outside the
  governed target workspace) existed here historically, under the
  now-removed ``GOVERNED_FULL`` pipeline — see ROADMAP.md's dated removal
  entry; WorkItem Flow's DEV B corrective review runs directly in the
  governed workspace, like DEV A.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Sequence

Clock = Callable[[], datetime]
IdFactory = Callable[[], str]

DEFAULT_GIT_BINARY = "git"
DEFAULT_BASE_BRANCH = "main"

#: The single canonical source of truth for "Ralph's own runtime
#: bookkeeping, never product content" in this codebase (found via a real
#: external-project pilot: these files were becoming TRACKED in a
#: governed product repository's own history). ``MVPManager`` references
#: this exact tuple (never redefines it) wherever it needs the same
#: concept for content-based noise tolerance
#: (``_same_up_to_noise``/``reconcile``/``compute_merge_eligibility``/
#: ``merge``). Distinct from ``internal_qa_engine._RUNTIME_NOISE_SEGMENTS``
#: (a broader, segment-based match used only for QA-authoring's own
#: unauthorized-file diff check, which also tolerates generic Python
#: noise like ``__pycache__`` — a different, compatible purpose, not
#: duplicated here).
RALPH_RUNTIME_NOISE_PREFIXES: tuple[str, ...] = (".ralph/",)
_WORK_BRANCH_PREFIX = "work/"


def _require_non_empty_str(value: object, *, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")


def _require_aware(moment: datetime, *, field_name: str) -> None:
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime, got {moment!r}")


def _default_id_factory() -> str:
    return uuid.uuid4().hex


# --- branch naming ----------------------------------------------------------

_UNSAFE_BRANCH_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_branch_component(raw: str) -> str:
    """Turns an arbitrary WorkItem id into a safe, deterministic branch component.

    Deterministic (same id -> same output, always — a resumed/retried
    WorkItem must reuse the exact same branch, never recreate a new one),
    collision-resistant enough for one project's WorkItem ids (they are
    already unique), and satisfies git's own ref-name rules (no
    whitespace/control chars, no "..", cannot start with "-" or end with
    "." or "/", cannot be empty).
    """
    candidate = _UNSAFE_BRANCH_CHARS.sub("-", raw.strip())
    candidate = re.sub(r"-{2,}", "-", candidate).strip("-.")
    while ".." in candidate:
        candidate = candidate.replace("..", ".")
    if not candidate:
        candidate = "item"
    return candidate.lower()


def work_branch_name(work_item_id: str) -> str:
    return f"{_WORK_BRANCH_PREFIX}{sanitize_branch_component(work_item_id)}"


# --- LocalGitWorkspace: thin, explicit-argv wrapper around the git CLI ------


class GitCommandError(Exception):
    """Raised when a git subprocess call fails unexpectedly (non-zero exit,
    for a call that is not itself the "does this exist?" kind of probe)."""

    def __init__(self, argv: Sequence[str], returncode: int, stderr: str) -> None:
        super().__init__(f"git command failed ({returncode}): {list(argv)!r}\n{stderr}")
        self.argv = tuple(argv)
        self.returncode = returncode
        self.stderr = stderr


class NotAGitRepositoryError(Exception):
    """Raised when the configured repository path is not a git working tree."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"not a git repository: {path}")
        self.path = path


@dataclass(frozen=True, slots=True)
class WorkingTreeStatus:
    """The result of inspecting the working tree once, in one ``git status`` call.

    ``tracked_dirty`` (modified/added/deleted/renamed tracked files) is
    what governance actually fails closed on. ``untracked`` is reported
    for visibility only — untracked files (build artifacts, freshly
    created source not yet added) are normal before a worker has even
    started and are never, by themselves, a reason to refuse preparing a
    governed branch; they are never auto-stashed, auto-added, or
    auto-cleaned either way.
    """

    tracked_dirty: tuple[str, ...] = ()
    untracked: tuple[str, ...] = ()

    @property
    def is_clean_for_governance(self) -> bool:
        return not self.tracked_dirty


class LocalGitWorkspace:
    """Runs real ``git`` subprocess commands against one repository path.

    Every method is a small, explicit operation with an explicit argv list
    — never ``shell=True``, never a string-built command. This class knows
    nothing about WorkItems, policies, or merge eligibility; it only
    answers factual questions about the repository and performs the
    specific, narrow mutations governance needs (branch create/checkout,
    ff-only merge). It never stashes, resets, or cleans anything.
    """

    def __init__(self, repository_path: str | Path, *, git_binary: str = DEFAULT_GIT_BINARY) -> None:
        self._repository_path = Path(repository_path)
        self._git_binary = git_binary

    @property
    def repository_path(self) -> Path:
        return self._repository_path

    def _run(self, args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [self._git_binary, *args],
            cwd=str(self._repository_path),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if check and result.returncode != 0:
            raise GitCommandError(args, result.returncode, result.stderr)
        return result

    def is_git_repository(self) -> bool:
        result = self._run(["rev-parse", "--is-inside-work-tree"], check=False)
        return result.returncode == 0 and result.stdout.strip() == "true"

    def _require_repository(self) -> None:
        if not self.is_git_repository():
            raise NotAGitRepositoryError(self._repository_path)

    def current_branch(self) -> str:
        self._require_repository()
        result = self._run(["rev-parse", "--abbrev-ref", "HEAD"])
        return result.stdout.strip()

    def head_sha(self, ref: str = "HEAD") -> str:
        self._require_repository()
        result = self._run(["rev-parse", ref])
        return result.stdout.strip()

    def read_blob(self, ref: str, path: str) -> bytes | None:
        """Raw bytes of ``path`` exactly as they existed at ``ref`` (``git
        show <ref>:<path>``) — never the current working tree. Returns
        ``None`` when the path did not exist at that ref (e.g. added
        later). Deliberately its own raw ``subprocess.run`` (not
        ``self._run``, which decodes with ``text=True``) so the returned
        bytes hash identically to ``qa_protection.hash_file``'s
        ``path.read_bytes()`` on the current working tree — a text-mode
        round-trip could otherwise introduce a newline-translation
        mismatch."""
        self._require_repository()
        result = subprocess.run(
            [self._git_binary, "show", f"{ref}:{path}"], cwd=str(self._repository_path),
            capture_output=True, timeout=30,
        )
        return result.stdout if result.returncode == 0 else None

    def try_rev_parse(self, ref: str) -> str | None:
        """Like ``head_sha`` but returns ``None`` instead of raising for an
        unknown ref — the primitive missing-branch/drift detection needs."""
        self._require_repository()
        result = self._run(["rev-parse", "--verify", "--quiet", ref], check=False)
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def parent_sha(self, ref: str) -> str | None:
        return self.try_rev_parse(f"{ref}^")

    def changed_files(self, from_ref: str, to_ref: str) -> tuple[str, ...]:
        """Read-only ``git diff --name-only`` between two refs — used to
        independently verify *what* actually changed across an unexpected
        HEAD drift, never to trust a claim about it."""
        self._require_repository()
        result = self._run(["diff", "--name-only", "--no-renames", from_ref, to_ref])
        return tuple(line for line in result.stdout.splitlines() if line)

    def restore_marker_commit(self, marker_sha: str, candidate_sha: str, *, work_item_id: str) -> str:
        """Revert a verified marker-only commit, retaining both commits in history."""
        self._require_repository()
        if self.head_sha() != marker_sha or self.changed_files(candidate_sha, marker_sha) != ("ROADMAP.md",):
            raise GitGovernanceError("human-review marker is no longer the branch tip")
        self._run(["revert", "--no-edit", marker_sha])
        restored = self.head_sha()
        if self.changed_files(candidate_sha, restored):
            raise GitGovernanceError("marker revert did not restore the candidate tree")
        return restored

    def file_mode(self, ref: str, path: str) -> str | None:
        """Git mode of ``path`` at ``ref`` (``100644``, ``100755``, ``120000``...)."""
        self._require_repository()
        output = self._run(["ls-tree", ref, "--", path]).stdout
        return output.split()[0] if output else None

    def branch_exists(self, name: str) -> bool:
        self._require_repository()
        result = self._run(["show-ref", "--verify", "--quiet", f"refs/heads/{name}"], check=False)
        return result.returncode == 0

    def working_tree_status(self) -> WorkingTreeStatus:
        self._require_repository()
        result = self._run(["status", "--porcelain=v1"])
        tracked: list[str] = []
        untracked: list[str] = []
        for line in result.stdout.splitlines():
            if not line:
                continue
            code, _, path = line.partition(" ")
            # Normalize: porcelain lines are "XY <path>" with a 2-char code;
            # partition on the first space above is imprecise for codes
            # containing a space (e.g. " M"), so re-derive from fixed width.
            code = line[:2]
            path = line[3:]
            if code == "??":
                untracked.append(path)
            else:
                tracked.append(path)
        return WorkingTreeStatus(tracked_dirty=tuple(tracked), untracked=tuple(untracked))

    def create_branch(self, name: str, *, from_ref: str) -> None:
        self._require_repository()
        self._run(["branch", name, from_ref])

    def switch(self, name: str) -> None:
        self._require_repository()
        self._run(["switch", name])

    def preserve_and_restore(self, branch: str, *, refused_sha: str, approved_sha: str, ref: str) -> None:
        """Preserve a stranded tip before restoring its branch to approved evidence."""
        self._require_repository()
        status = self.working_tree_status()
        if status.tracked_dirty or status.untracked:
            raise DirtyWorkingTreeError((*status.tracked_dirty, *status.untracked))
        branch_sha = self.head_sha(branch)
        if branch_sha not in (refused_sha, approved_sha) or not self.is_ancestor(approved_sha, refused_sha):
            raise GitGovernanceError("branch head or recovery lineage changed; refusing audited recovery")
        existing = self.try_rev_parse(ref)
        if existing not in (None, refused_sha):
            raise GitGovernanceError(f"recovery ref already points elsewhere: {ref}")
        if existing is None:
            self._run(["update-ref", ref, refused_sha, "0" * 40])
        if branch_sha == refused_sha:
            self._run(["switch", "--detach", refused_sha])
            self._run(["update-ref", f"refs/heads/{branch}", approved_sha, refused_sha])
            self.switch(branch)
        elif self.current_branch() != branch:
            self.switch(branch)

    def discard_tracked_changes(self, paths: Sequence[str]) -> None:
        """``git checkout -- <paths>`` — reverts specific TRACKED, modified
        files to their last-committed content. Never touches any path not
        explicitly listed, never a broad ``git checkout .``/``git clean``."""
        if not paths:
            return
        self._require_repository()
        self._run(["checkout", "--", *paths])

    def stage_and_commit(self, paths: Sequence[str], *, message: str) -> str:
        """``git add -- <exact paths>`` then ``git commit -m <message>`` —
        never ``git add -A``/``git add .``: only the exact, already-vetted
        paths the caller passes are ever staged. Used for an
        orchestrator-controlled promotion commit (e.g. QA Test Authoring's
        allowed change-set) — the worker itself never decides what gets
        committed or writes the commit message. Returns the new HEAD sha.
        The caller is responsible for having already verified there is a
        genuine, non-empty change at exactly these paths — this method
        does not itself re-derive that (``git commit`` fails loudly with a
        non-zero exit / ``GitCommandError`` if there is nothing to
        commit)."""
        if not paths:
            raise ValueError("stage_and_commit: paths must be non-empty")
        self._require_repository()
        self._run(["add", "--", *paths])
        self._run(["commit", "-m", message])
        return self.head_sha()

    def create_tag(self, name: str, *, sha: str) -> None:
        """``git tag <name> <sha>`` — a plain, lightweight tag, never
        ``-f`` (never silently overwrites an existing tag of the same
        name; a genuine collision raises ``GitCommandError``)."""
        self._require_repository()
        self._run(["tag", name, sha])

    def is_ancestor(self, ancestor_ref: str, descendant_ref: str) -> bool:
        self._require_repository()
        result = self._run(["merge-base", "--is-ancestor", ancestor_ref, descendant_ref], check=False)
        if result.returncode not in (0, 1):
            raise GitCommandError(
                ["merge-base", "--is-ancestor", ancestor_ref, descendant_ref], result.returncode, result.stderr
            )
        return result.returncode == 0

    def merge_ff_only(self, source_branch: str) -> str:
        """Merges a branch or commit into the currently checked-out branch,
        fast-forward only. Never rebases, never forces, never resolves a
        conflict — a non-fast-forward situation raises ``MergeRefusedError``
        and leaves the repository exactly as it was (``git merge --ff-only``
        itself never partially applies)."""
        self._require_repository()
        result = self._run(["merge", "--ff-only", source_branch], check=False)
        if result.returncode != 0:
            raise MergeRefusedError(
                source_branch, reason=f"git merge --ff-only failed: {result.stderr.strip()}"
            )
        return self.head_sha()

    def git_common_dir(self) -> Path:
        """``git rev-parse --git-common-dir`` — the ONE directory shared by
        this repository and every linked worktree of it (unlike the
        per-worktree ``.git`` file/dir). Installing something under here
        (e.g. ``info/exclude``) applies to the repository AND every linked
        worktree of it, with no extra wiring needed. Resolved to an
        absolute path regardless of whether git reports it relative to
        this repository's own path."""
        self._require_repository()
        result = self._run(["rev-parse", "--git-common-dir"])
        raw = Path(result.stdout.strip())
        return raw if raw.is_absolute() else (self._repository_path / raw).resolve()

    def tracked_files_under(self, prefix: str) -> tuple[str, ...]:
        """``git ls-files -- <prefix>`` — real, already-committed-or-staged
        tracked files under a path prefix. Never guesses from a
        ``.gitignore``/exclude file's own content."""
        self._require_repository()
        result = self._run(["ls-files", "--", prefix])
        return tuple(line for line in result.stdout.splitlines() if line)



class MergeStrategy(str, Enum):
    FF_ONLY = "ff_only"


@dataclass(frozen=True, slots=True)
class GitGovernancePolicy:
    """Conservative-by-default governance rules — intentionally small.

    ``merge_strategy`` defaults to fast-forward-only: the current
    architecture is a single sequential worker per WorkItem producing a
    linear commit chain on its own branch, so a clean fast-forward is
    always achievable when nothing else touched ``base_branch`` meanwhile
    — no merge commit, no rewritten history, a divergence is simply
    refused rather than resolved automatically. ``auto_merge`` defaults to
    ``False`` so governance itself is validated (and observable via
    ``MERGE_READY``) before the orchestrator is ever allowed to advance a
    protected branch on its own.
    """

    base_branch: str = DEFAULT_BASE_BRANCH
    protected_branches: frozenset[str] = frozenset({DEFAULT_BASE_BRANCH})
    require_clean_worktree: bool = True
    require_review: bool = True
    require_required_gates: bool = True
    merge_strategy: MergeStrategy = MergeStrategy.FF_ONLY
    auto_merge: bool = False
    remote_pr_enabled: bool = False

    def __post_init__(self) -> None:
        _require_non_empty_str(self.base_branch, field_name="GitGovernancePolicy.base_branch")
        object.__setattr__(self, "protected_branches", frozenset(self.protected_branches) | {self.base_branch})
        if not isinstance(self.merge_strategy, MergeStrategy):
            raise TypeError(
                f"GitGovernancePolicy.merge_strategy must be a MergeStrategy, got {type(self.merge_strategy)!r}"
            )


# --- durable state --------------------------------------------------------


class GitWorkItemStatus(str, Enum):
    """A governed WorkItem's git lifecycle — deliberately small.

    PREPARED: branch created/reused, base_sha captured, no development
    execution has landed a commit yet.
    IN_PROGRESS: at least one head has been captured on the work branch;
    also the state a WorkItem *returns to* if a new commit lands after it
    had reached MERGE_READY (e.g. a rework cycle) — new evidence always
    invalidates old merge-readiness.
    MERGE_READY: ``compute_merge_eligibility`` currently says PASS for the
    exact current head.
    MERGED: the fast-forward-only merge into ``base_branch`` has happened
    — terminal, permanent history.
    CONFLICT: a divergence (base branch advanced incompatibly with the
    work branch) was detected — never auto-resolved; recoverable only by
    an explicit future action (out of scope for this slice), so a fresh
    head capture is still allowed to move it back to IN_PROGRESS.
    FAILED: an unexpected git-level error occurred.
    ABANDONED: an explicit terminal give-up (e.g. the WorkItem itself is
    permanently BLOCKED without ever merging) — never reached implicitly.
    """

    PREPARED = "prepared"
    IN_PROGRESS = "in_progress"
    MERGE_READY = "merge_ready"
    MERGED = "merged"
    CONFLICT = "conflict"
    FAILED = "failed"
    ABANDONED = "abandoned"


_GIT_WORK_ITEM_TRANSITIONS: dict[GitWorkItemStatus, frozenset[GitWorkItemStatus]] = {
    GitWorkItemStatus.PREPARED: frozenset(
        {GitWorkItemStatus.IN_PROGRESS, GitWorkItemStatus.FAILED, GitWorkItemStatus.ABANDONED}
    ),
    GitWorkItemStatus.IN_PROGRESS: frozenset(
        {
            GitWorkItemStatus.IN_PROGRESS,
            GitWorkItemStatus.MERGE_READY,
            GitWorkItemStatus.CONFLICT,
            GitWorkItemStatus.FAILED,
            GitWorkItemStatus.ABANDONED,
        }
    ),
    GitWorkItemStatus.MERGE_READY: frozenset(
        {
            GitWorkItemStatus.IN_PROGRESS,  # a new commit landed after merge-readiness was computed
            GitWorkItemStatus.MERGED,
            GitWorkItemStatus.CONFLICT,
            GitWorkItemStatus.FAILED,
            GitWorkItemStatus.ABANDONED,
        }
    ),
    GitWorkItemStatus.CONFLICT: frozenset(
        {GitWorkItemStatus.IN_PROGRESS, GitWorkItemStatus.FAILED, GitWorkItemStatus.ABANDONED}
    ),
    GitWorkItemStatus.MERGED: frozenset(),
    GitWorkItemStatus.FAILED: frozenset({GitWorkItemStatus.ABANDONED}),
    GitWorkItemStatus.ABANDONED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class GitWorkItemRecord:
    """The durable, current git state of one governed WorkItem."""

    git_work_id: str
    project_id: str
    mvp_id: str
    work_item_id: str
    repository_path: str
    base_branch: str
    work_branch: str
    base_sha: str
    status: GitWorkItemStatus
    created_at: datetime
    updated_at: datetime
    current_head_sha: str | None = None
    merged_at: datetime | None = None
    merged_sha: str | None = None
    pull_request_number: int | None = None
    pull_request_url: str | None = None
    conflict_reason: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "git_work_id", "project_id", "mvp_id", "work_item_id", "repository_path",
            "base_branch", "work_branch", "base_sha",
        ):
            _require_non_empty_str(getattr(self, name), field_name=f"GitWorkItemRecord.{name}")
        if not isinstance(self.status, GitWorkItemStatus):
            raise TypeError(f"GitWorkItemRecord.status must be a GitWorkItemStatus, got {type(self.status)!r}")
        _require_aware(self.created_at, field_name="GitWorkItemRecord.created_at")
        _require_aware(self.updated_at, field_name="GitWorkItemRecord.updated_at")
        if self.merged_at is not None:
            _require_aware(self.merged_at, field_name="GitWorkItemRecord.merged_at")
        for name in ("current_head_sha", "merged_sha", "pull_request_url", "conflict_reason"):
            value = getattr(self, name)
            if value is not None:
                _require_non_empty_str(value, field_name=f"GitWorkItemRecord.{name}")
        if self.pull_request_number is not None and (
            not isinstance(self.pull_request_number, int) or isinstance(self.pull_request_number, bool)
        ):
            raise TypeError("GitWorkItemRecord.pull_request_number must be an int or None")


class GitGovernanceError(Exception):
    """Base for git-governance domain errors."""


class UnknownGitWorkItemError(GitGovernanceError):
    def __init__(self, work_item_id: str) -> None:
        super().__init__(f"no governed git record for work item: {work_item_id!r}")
        self.work_item_id = work_item_id


class DuplicateGitWorkItemError(GitGovernanceError):
    def __init__(self, work_item_id: str) -> None:
        super().__init__(f"governed git record already exists for work item: {work_item_id!r}")
        self.work_item_id = work_item_id


class InvalidGitWorkItemTransitionError(GitGovernanceError):
    def __init__(self, work_item_id: str, current: GitWorkItemStatus, attempted: GitWorkItemStatus) -> None:
        super().__init__(
            f"governed work item {work_item_id!r} cannot move from {current.value!r} to {attempted.value!r}"
        )
        self.work_item_id = work_item_id
        self.current = current
        self.attempted = attempted


class DirtyWorkingTreeError(GitGovernanceError):
    """Raised when a governed branch cannot be prepared because tracked
    files are modified — never auto-stashed, reset, or cleaned."""

    def __init__(self, dirty_files: Sequence[str]) -> None:
        super().__init__(f"working tree has uncommitted changes: {list(dirty_files)!r}")
        self.dirty_files = tuple(dirty_files)


class TrackedRuntimeArtifactError(GitGovernanceError):
    """Raised when a Ralph runtime artifact (e.g. under ``.ralph/``) is
    already TRACKED in the target repository before
    ``ensure_runtime_exclusion`` ever gets a chance to keep it out — never
    silently fixed with ``git rm``/``git rm --cached``/``reset``/``clean``.
    Whether that file is genuinely meant to be versioned (however
    unlikely for a Ralph runtime path) is a decision for whoever owns
    that repository, never this module guessing on their behalf."""

    def __init__(self, tracked_paths: Sequence[str]) -> None:
        super().__init__(
            "runtime artifact(s) already tracked; explicit migration required: "
            f"{list(tracked_paths)!r}"
        )
        self.tracked_paths = tuple(tracked_paths)


class ProtectedBranchError(GitGovernanceError):
    """Raised if a governed WorkItem's worker would otherwise run directly
    on a protected branch — this must never happen."""

    def __init__(self, branch: str) -> None:
        super().__init__(f"refusing to run a governed WorkItem directly on protected branch: {branch!r}")
        self.branch = branch


class GitBranchMissingError(GitGovernanceError):
    """Raised when the store expects a work branch that no longer exists.

    Never silently recreated (that could happen at the wrong SHA) — a
    human/business decision is required.
    """

    def __init__(self, work_item_id: str, work_branch: str) -> None:
        super().__init__(f"work branch {work_branch!r} for {work_item_id!r} is missing")
        self.work_item_id = work_item_id
        self.work_branch = work_branch


class GitHeadDriftError(GitGovernanceError):
    """Raised when the branch's real HEAD does not match what the store
    expects, and no known persisted execution explains the difference."""

    def __init__(self, work_item_id: str, expected_sha: str | None, actual_sha: str) -> None:
        super().__init__(
            f"head drift for {work_item_id!r}: store expects {expected_sha!r}, branch is at {actual_sha!r}"
        )
        self.work_item_id = work_item_id
        self.expected_sha = expected_sha
        self.actual_sha = actual_sha


class MergeRefusedError(GitGovernanceError):
    """Raised when a fast-forward-only merge cannot be performed cleanly —
    the base branch has diverged from the work branch. Never auto-resolved
    (no rebase, no force, no automatic conflict resolution)."""

    def __init__(self, work_branch: str, *, reason: str) -> None:
        super().__init__(f"merge refused for {work_branch!r}: {reason}")
        self.work_branch = work_branch
        self.reason = reason


class PendingMergeBlockedError(GitGovernanceError):
    """A required merge could not be performed. The next run retries
    delivery with persisted evidence. ``__cause__`` keeps the technical error."""

    def __init__(self, work_item_id: str, reason: str) -> None:
        super().__init__(f"work item {work_item_id!r}: required merge is pending: {reason}")
        self.work_item_id = work_item_id
        self.reason = reason


class NotMergeableError(GitGovernanceError):
    """Raised by ``merge()`` when called while eligibility is not currently PASS."""

    def __init__(self, work_item_id: str, reason: str) -> None:
        super().__init__(f"work item {work_item_id!r} is not mergeable: {reason}")
        self.work_item_id = work_item_id
        self.reason = reason


class PreExistingUntrackedFileError(GitGovernanceError):
    """Raised when a commit on the work branch adds a path that was untracked
    before the WorkItem was freshly prepared. This prevents an operator's
    local files (e.g. ``.claude/settings.local.json``) from being swept into
    the governed history by a worker's ``git add -A``.

    The check is based on a snapshot of untracked paths recorded at fresh
    preparation time (not on resume/reconcile). A directory entry ending in
    ``/`` in the snapshot matches by prefix. Files created by the WorkItem's
    own earlier executions are not in the snapshot and are never refused, so
    resume works. Ignored files are never staged by git and thus never
    detected (they are not in the snapshot either).

    This is a FAIL CLOSED check — a single matching path is enough to refuse
    merge eligibility. The caller must resolve the situation (e.g. by
    discarding the offending commit or moving the file to .gitignore before
    the WorkItem starts) before re-attempting.
    """

    def __init__(self, work_item_id: str, matching_paths: Sequence[str]) -> None:
        super().__init__(
            f"work item {work_item_id!r}: commit adds pre-existing untracked path(s): {list(matching_paths)!r}"
        )
        self.work_item_id = work_item_id
        self.matching_paths = tuple(matching_paths)


#: Incidents that only mean "the base branch moved": the sole ones an
#: explicit reconciliation may close (``orchestrator.delivery_reconciliation``).
DIVERGENCE_INCIDENT_PREFIXES = ("base branch advanced incompatibly", "git merge --ff-only failed")
RECONCILED_EVENT = "reconciled"


# --- GitWorkItemStore: sqlite3, mutable current-state row + insert-only audit log --


_CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS git_work_items (
    work_item_id TEXT PRIMARY KEY,
    git_work_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    mvp_id TEXT NOT NULL,
    repository_path TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    work_branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    current_head_sha TEXT,
    merged_at TEXT,
    merged_sha TEXT,
    pull_request_number INTEGER,
    pull_request_url TEXT,
    conflict_reason TEXT
);
CREATE TABLE IF NOT EXISTS git_governance_events (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_item_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

_COLUMNS = (
    "work_item_id", "git_work_id", "project_id", "mvp_id", "repository_path",
    "base_branch", "work_branch", "base_sha", "status", "created_at", "updated_at",
    "current_head_sha", "merged_at", "merged_sha", "pull_request_number",
    "pull_request_url", "conflict_reason",
)


def _encode(record: GitWorkItemRecord) -> tuple:
    return (
        record.work_item_id, record.git_work_id, record.project_id, record.mvp_id,
        record.repository_path, record.base_branch, record.work_branch, record.base_sha,
        record.status.value, record.created_at.isoformat(), record.updated_at.isoformat(),
        record.current_head_sha,
        None if record.merged_at is None else record.merged_at.isoformat(),
        record.merged_sha, record.pull_request_number, record.pull_request_url,
        record.conflict_reason,
    )


def _decode_row(row: sqlite3.Row) -> GitWorkItemRecord:
    return GitWorkItemRecord(
        work_item_id=row["work_item_id"], git_work_id=row["git_work_id"],
        project_id=row["project_id"], mvp_id=row["mvp_id"],
        repository_path=row["repository_path"], base_branch=row["base_branch"],
        work_branch=row["work_branch"], base_sha=row["base_sha"],
        status=GitWorkItemStatus(row["status"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        current_head_sha=row["current_head_sha"],
        merged_at=None if row["merged_at"] is None else datetime.fromisoformat(row["merged_at"]),
        merged_sha=row["merged_sha"], pull_request_number=row["pull_request_number"],
        pull_request_url=row["pull_request_url"], conflict_reason=row["conflict_reason"],
    )


class GitWorkItemStore:
    """Synchronous, sqlite3-backed store: one current-state row per WorkItem,
    plus an insert-only audit event log (``list_events``) — durable enough
    to answer, after a cold restart, exactly who/what prepared the branch,
    which head was reviewed/tested, why a merge was authorized, and what
    incident (if any) occurred."""

    def __init__(self, db_path: str | Path, *, clock: Clock | None = None, read_only: bool = False) -> None:
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if read_only:
            self._conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
        else:
            self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        if not read_only:
            with self._conn:
                self._conn.executescript(_CREATE_TABLES_SQL)

    def close(self) -> None:
        self._conn.close()

    def create(self, record: GitWorkItemRecord) -> GitWorkItemRecord:
        try:
            with self._conn:
                self._conn.execute(
                    f"INSERT INTO git_work_items ({', '.join(_COLUMNS)}) "
                    f"VALUES ({', '.join('?' for _ in _COLUMNS)})",
                    _encode(record),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateGitWorkItemError(record.work_item_id) from exc
        self._log_event(record.work_item_id, "branch_prepared", f"work_branch={record.work_branch!r}")
        return record

    def get(self, work_item_id: str) -> GitWorkItemRecord:
        row = self._conn.execute(
            "SELECT * FROM git_work_items WHERE work_item_id = ?", (work_item_id,)
        ).fetchone()
        if row is None:
            raise UnknownGitWorkItemError(work_item_id)
        return _decode_row(row)

    def try_get(self, work_item_id: str) -> GitWorkItemRecord | None:
        row = self._conn.execute(
            "SELECT * FROM git_work_items WHERE work_item_id = ?", (work_item_id,)
        ).fetchone()
        return None if row is None else _decode_row(row)

    def list_for_mvp(self, mvp_id: str) -> list[GitWorkItemRecord]:
        rows = self._conn.execute(
            "SELECT * FROM git_work_items WHERE mvp_id = ? ORDER BY work_item_id ASC", (mvp_id,)
        ).fetchall()
        return [_decode_row(row) for row in rows]

    def update_head(self, work_item_id: str, head_sha: str) -> GitWorkItemRecord:
        current = self.get(work_item_id)
        new_status = (
            GitWorkItemStatus.IN_PROGRESS
            if current.status in (GitWorkItemStatus.PREPARED, GitWorkItemStatus.IN_PROGRESS,
                                   GitWorkItemStatus.MERGE_READY, GitWorkItemStatus.CONFLICT)
            else current.status
        )
        if new_status != current.status:
            self._transition(work_item_id, new_status)
        return self._update(
            work_item_id, current_head_sha=head_sha,
            event=("head_captured", f"current_head_sha={head_sha!r}"),
        )

    def mark_merge_ready(self, work_item_id: str) -> GitWorkItemRecord:
        self._transition(work_item_id, GitWorkItemStatus.MERGE_READY)
        return self._update(work_item_id, event=("merge_ready", "eligibility PASS"))

    def mark_merged(self, work_item_id: str, *, merged_sha: str, merged_at: datetime | None = None) -> GitWorkItemRecord:
        return self._update(
            work_item_id, status=GitWorkItemStatus.MERGED, merged_sha=merged_sha, merged_at=merged_at or self._now(),
            event=("merged", f"merged_sha={merged_sha!r}"),
        )

    def mark_conflict(self, work_item_id: str, *, reason: str) -> GitWorkItemRecord:
        _require_non_empty_str(reason, field_name="reason")
        return self._update(
            work_item_id, status=GitWorkItemStatus.CONFLICT, conflict_reason=reason, event=("merge_conflict", reason),
        )

    def mark_reconciled(
        self, work_item_id: str, *, candidate_sha: str, merged_sha: str, detail: str,
    ) -> GitWorkItemRecord:
        """CONFLICT -> MERGED for a merge verified by an explicit
        reconciliation, with its audit event in the same transaction. Not part
        of ``_GIT_WORK_ITEM_TRANSITIONS``: no automatic path may do this. The
        incident stays in ``conflict_reason`` and in the event log."""
        now = self._now().isoformat()
        with self._conn:
            cursor = self._conn.execute(
                "UPDATE git_work_items SET status = ?, merged_sha = ?, merged_at = ?, updated_at = ? "
                "WHERE work_item_id = ? AND status = ? AND current_head_sha = ?",
                (GitWorkItemStatus.MERGED.value, merged_sha, now, now,
                 work_item_id, GitWorkItemStatus.CONFLICT.value, candidate_sha),
            )
            if cursor.rowcount != 1:
                raise InvalidGitWorkItemTransitionError(
                    work_item_id, self.get(work_item_id).status, GitWorkItemStatus.MERGED,
                )
            self._conn.execute(
                "INSERT INTO git_governance_events (work_item_id, event_type, detail, created_at) "
                "VALUES (?, ?, ?, ?)",
                (work_item_id, RECONCILED_EVENT, detail, now),
            )
        return self.get(work_item_id)

    def mark_failed(self, work_item_id: str, *, reason: str) -> GitWorkItemRecord:
        _require_non_empty_str(reason, field_name="reason")
        self._transition(work_item_id, GitWorkItemStatus.FAILED)
        return self._update(work_item_id, conflict_reason=reason, event=("failed", reason))

    def mark_abandoned(self, work_item_id: str, *, reason: str) -> GitWorkItemRecord:
        _require_non_empty_str(reason, field_name="reason")
        self._transition(work_item_id, GitWorkItemStatus.ABANDONED)
        return self._update(work_item_id, event=("abandoned", reason))

    def record_pull_request(self, work_item_id: str, *, number: int | None, url: str) -> GitWorkItemRecord:
        self.get(work_item_id)  # raises UnknownGitWorkItemError if absent
        return self._update(
            work_item_id, pull_request_number=number, pull_request_url=url,
            event=("pull_request_created", f"number={number!r} url={url!r}"),
        )

    def list_events(self, work_item_id: str) -> list[tuple[str, str, datetime]]:
        """Insert-only audit trail: ``(event_type, detail, created_at)``, oldest first."""
        rows = self._conn.execute(
            "SELECT event_type, detail, created_at FROM git_governance_events "
            "WHERE work_item_id = ? ORDER BY row_id ASC",
            (work_item_id,),
        ).fetchall()
        return [(r["event_type"], r["detail"], datetime.fromisoformat(r["created_at"])) for r in rows]

    def _now(self) -> datetime:
        value = self._clock()
        _require_aware(value, field_name="GitWorkItemStore clock()")
        return value

    def _transition(self, work_item_id: str, new_status: GitWorkItemStatus) -> None:
        current = self.get(work_item_id)
        if new_status == current.status:
            return  # idempotent self-transition (e.g. repeated head capture)
        allowed = _GIT_WORK_ITEM_TRANSITIONS.get(current.status, frozenset())
        if new_status not in allowed:
            raise InvalidGitWorkItemTransitionError(work_item_id, current.status, new_status)
        with self._conn:
            self._conn.execute(
                "UPDATE git_work_items SET status = ?, updated_at = ? WHERE work_item_id = ?",
                (new_status.value, self._now().isoformat(), work_item_id),
            )

    def _update(
        self, work_item_id: str, *, event: tuple[str, str], status: GitWorkItemStatus | None = None, **fields,
    ) -> GitWorkItemRecord:
        current = self.get(work_item_id)
        if (status is not None and status is not current.status
                and status not in _GIT_WORK_ITEM_TRANSITIONS[current.status]):
            raise InvalidGitWorkItemTransitionError(work_item_id, current.status, status)
        updated = replace(current, status=status or current.status, updated_at=self._now(), **fields)
        with self._conn:
            self._conn.execute(
                "UPDATE git_work_items SET status = COALESCE(?, status), updated_at = ?, current_head_sha = ?, merged_at = ?, "
                "merged_sha = ?, pull_request_number = ?, pull_request_url = ?, conflict_reason = ? "
                "WHERE work_item_id = ?",
                (
                    status.value if status is not None else None, updated.updated_at.isoformat(), updated.current_head_sha,
                    None if updated.merged_at is None else updated.merged_at.isoformat(),
                    updated.merged_sha, updated.pull_request_number, updated.pull_request_url,
                    updated.conflict_reason, work_item_id,
                ),
            )
        self._log_event(work_item_id, event[0], event[1])
        return updated

    def _log_event(self, work_item_id: str, event_type: str, detail: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO git_governance_events (work_item_id, event_type, detail, created_at) "
                "VALUES (?, ?, ?, ?)",
                (work_item_id, event_type, detail, self._now().isoformat()),
            )


# --- merge eligibility (deterministic, never LLM) --------------------------


@dataclass(frozen=True, slots=True)
class MergeEligibilityResult:
    """A deterministic, explainable merge/no-merge verdict for one exact head SHA."""

    work_item_id: str
    head_sha: str | None
    mergeable: bool
    reason: str | None
    evaluated_at: datetime

    def __post_init__(self) -> None:
        _require_non_empty_str(self.work_item_id, field_name="MergeEligibilityResult.work_item_id")
        _require_aware(self.evaluated_at, field_name="MergeEligibilityResult.evaluated_at")
        if not self.mergeable and not self.reason:
            raise ValueError("MergeEligibilityResult.reason is required when mergeable is False")


# --- optional pull-request abstraction --------------------------------------


@dataclass(frozen=True, slots=True)
class PullRequestRecord:
    """A structured result from creating a remote pull/merge request —
    never itself a merge authorization (that stays exclusively
    ``compute_merge_eligibility``'s decision)."""

    provider: str
    number: int | None
    url: str
    head_branch: str
    base_branch: str
    head_sha: str
    state: str
    created_at: datetime

    def __post_init__(self) -> None:
        for name in ("provider", "url", "head_branch", "base_branch", "head_sha", "state"):
            _require_non_empty_str(getattr(self, name), field_name=f"PullRequestRecord.{name}")
        _require_aware(self.created_at, field_name="PullRequestRecord.created_at")


GhSubprocessRunner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess"]


def _default_gh_subprocess_runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([*argv], cwd=str(cwd), capture_output=True, text=True, timeout=30)


class PullRequestPublisher:
    """Abstract: creates a remote pull request for a governed work branch.

    A PR existing is purely informational for humans — it must never be
    read anywhere as merge authorization; only
    ``GitGovernanceService.compute_merge_eligibility``/``merge`` decide
    that, and neither ever consults a PR's existence or state.
    """

    def create_pull_request(
        self, *, repository_path: Path, base_branch: str, head_branch: str, head_sha: str,
        title: str, body: str,
    ) -> PullRequestRecord:
        raise NotImplementedError


class GitHubCliPullRequestPublisher(PullRequestPublisher):
    """Wraps the ``gh`` CLI (no GitHub SDK, no token handling here — ``gh``
    manages its own auth outside this module). Every call is a fixed,
    explicit argv list; the subprocess runner is injectable so tests never
    make a real network call."""

    def __init__(
        self, *, gh_binary: str = "gh", clock: Clock | None = None,
        subprocess_runner: GhSubprocessRunner | None = None,
    ) -> None:
        self._gh_binary = gh_binary
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._run_subprocess = subprocess_runner or _default_gh_subprocess_runner

    def create_pull_request(
        self, *, repository_path: Path, base_branch: str, head_branch: str, head_sha: str,
        title: str, body: str,
    ) -> PullRequestRecord:
        argv = [
            self._gh_binary, "pr", "create",
            "--base", base_branch,
            "--head", head_branch,
            "--title", title,
            "--body", body,
        ]
        result = self._run_subprocess(argv, repository_path)
        if result.returncode != 0:
            raise GitGovernanceError(f"gh pr create failed: {result.stderr.strip()}")
        url = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
        number = _pr_number_from_url(url)
        return PullRequestRecord(
            provider="github", number=number, url=url, head_branch=head_branch,
            base_branch=base_branch, head_sha=head_sha, state="open", created_at=self._clock(),
        )


def _pr_number_from_url(url: str) -> int | None:
    match = re.search(r"/pull/(\d+)", url)
    return int(match.group(1)) if match else None


# --- GitGovernanceService: the orchestration-facing composition root -------


class GitGovernanceService:
    """Composes ``LocalGitWorkspace`` + ``GitWorkItemStore`` + ``GitGovernancePolicy``
    into the operations ``MVPManager`` needs, in the same opt-in style as
    the rest of this codebase: supplying this service to ``MVPManager``
    enables git governance; omitting it preserves prior behavior exactly
    (no branch, no SHA-binding, workers run directly in ``project.workspace``
    on whatever branch it already has checked out — unchanged).
    """

    def __init__(
        self,
        store: GitWorkItemStore,
        *,
        policy: GitGovernancePolicy | None = None,
        clock: Clock | None = None,
        id_factory: IdFactory | None = None,
        git_binary: str = DEFAULT_GIT_BINARY,
        pull_request_publisher: PullRequestPublisher | None = None,
    ) -> None:
        self._store = store
        self._policy = policy or GitGovernancePolicy()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._id_factory = id_factory or _default_id_factory
        self._git_binary = git_binary
        self._pull_request_publisher = pull_request_publisher

    @staticmethod
    def _same_up_to_noise(
        ws: "LocalGitWorkspace", from_sha: str, to_sha: str, noise_path_prefixes: tuple[str, ...],
    ) -> bool:
        """Whether ``to_sha`` differs from ``from_sha`` by nothing but
        noise (Slice 24 fix): a real execution outside this module's
        direct control — Ralph's own internal bookkeeping commit during
        any real execution, including one this module never expected to
        touch git at all — can advance a branch tip without ever being a
        legitimate content change. Content-verified via ``git diff
        --name-only`` between the two exact SHAs, never trusted from a
        role label or commit message: a single non-noise file anywhere in
        that range means they are NOT the same, no matter how many
        commits separate them or what any of them claim to be."""
        if from_sha == to_sha:
            return True
        if not noise_path_prefixes:
            return (
                ws.try_rev_parse(from_sha) is not None
                and ws.try_rev_parse(to_sha) is not None
                and not ws.changed_files(from_sha, to_sha)
            )
        changed = ws.changed_files(from_sha, to_sha)
        return all(f.startswith(noise_path_prefixes) for f in changed)

    @property
    def policy(self) -> GitGovernancePolicy:
        return self._policy

    def _workspace(self, repository_path: str | Path) -> LocalGitWorkspace:
        return LocalGitWorkspace(repository_path, git_binary=self._git_binary)

    # --- runtime/product git history boundary -------------------------

    def ensure_runtime_exclusion(
        self, repository_path: str | Path, *, noise_path_prefixes: tuple[str, ...] = RALPH_RUNTIME_NOISE_PREFIXES,
    ) -> None:
        """Installs a LOCAL, never-committed git exclusion
        (``$GIT_COMMON_DIR/info/exclude``) for Ralph's own runtime
        bookkeeping (default: ``.ralph/``) in a governed external
        repository — so ``git add -A`` (used internally by Ralph's own
        auto-commit mechanism) can never stage it in the first place.
        Found via a real external-project pilot: once such a file becomes
        tracked (e.g. absorbed into a WorkItem's very first, pre-branch
        commit), it can propagate into every subsequent commit, into a
        real merge, and eventually into ``main`` itself — this closes
        that gap at the source instead of tolerating it after the fact.

        ``prepare_work_item``'s own ``require_clean_worktree`` check is
        deliberately NEVER weakened by this — a working tree that is
        *actually* dirty (tracked, non-excluded changes) must still fail
        closed exactly as before. This method only ever prevents new
        runtime noise from becoming trackable in the first place.

        FAIL CLOSED, never auto-migrated: if a path matching
        ``noise_path_prefixes`` is already tracked (``git ls-files``),
        raises ``TrackedRuntimeArtifactError`` and installs nothing —
        never ``git rm``/``git rm --cached``/``reset``/``clean``, since
        that file might have been deliberately, explicitly committed by
        whoever owns this repository; only they can decide.

        Idempotent: only ever APPENDS patterns that are not already
        present as an exact line anywhere in the exclude file — never
        reorders, deduplicates, or touches any other line (including a
        repository owner's own pre-existing local exclusions, and git's
        own default template comments in a freshly-initialized repo).
        Applies to every linked worktree of this same repository too, with
        no extra wiring: ``info/exclude`` lives under the repository's
        shared common dir, not any single worktree.
        """
        ws = self._workspace(repository_path)
        ws._require_repository()  # noqa: SLF001 - same module, deliberate reuse

        already_tracked: list[str] = []
        for prefix in noise_path_prefixes:
            already_tracked.extend(ws.tracked_files_under(prefix))
        if already_tracked:
            raise TrackedRuntimeArtifactError(already_tracked)

        exclude_path = ws.git_common_dir() / "info" / "exclude"
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing_text = exclude_path.read_text() if exclude_path.exists() else ""
        existing_lines = set(existing_text.splitlines())

        missing = [prefix for prefix in noise_path_prefixes if prefix not in existing_lines]
        if not missing:
            return  # already fully installed — nothing to append

        addition = "\n".join(
            ["", "# ai-dev-orchestrator: Ralph runtime artifacts (local only, never product content)", *missing, ""]
        )
        with exclude_path.open("a") as fh:
            fh.write(addition)

    def try_get(self, work_item_id: str) -> GitWorkItemRecord | None:
        """Thin, read-only passthrough to the underlying store — lets a
        caller (e.g. to fetch ``merged_sha`` for tagging right after a
        merge) read the current governed record without needing its own
        separate handle on ``GitWorkItemStore``."""
        return self._store.try_get(work_item_id)

    # --- preparation -----------------------------------------------------

    def _get_untracked_snapshot_from_events(self, work_item_id: str) -> tuple[str, ...]:
        """Read the untracked snapshot from the governance events log.
        
        Returns the snapshot captured at fresh preparation time, or an empty
        tuple if no such event exists (e.g., for WorkItems prepared before
        this feature was added).
        """
        events = self._store.list_events(work_item_id)
        for event_type, detail, _ in events:
            if event_type == "untracked_snapshot_captured":
                # Detail is "untracked_paths=<json>" where <json> is a JSON
                # array of untracked paths captured at fresh preparation.
                try:
                    prefix = "untracked_paths="
                    if detail.startswith(prefix):
                        paths_json = detail[len(prefix):]
                        return tuple(json.loads(paths_json))
                except (json.JSONDecodeError, ValueError):
                    pass
        return ()

    def _archive_existing_tasks(
        self, workspace: Path, work_item_id: str
    ) -> None:
        """Archive the existing tasks.jsonl file for a fresh WorkItem preparation.

        Moves ``.ralph/agent/tasks.jsonl`` to
        ``.ralph/agent/archive/<work_item_id>-<UTC timestamp>.jsonl``.
        Never deletes the file. If the move fails, raises an error with a
        clear message. Resumes and recoveries of the same WorkItem keep
        their task list (this is only called for fresh preparations).
        """
        tasks_file = workspace / ".ralph" / "agent" / "tasks.jsonl"
        if not tasks_file.exists():
            return  # No existing tasks to archive

        archive_dir = workspace / ".ralph" / "agent" / "archive"
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise GitGovernanceError(
                f"failed to create tasks archive directory {archive_dir}: {exc}"
            ) from exc

        # Use UTC timestamp with seconds precision for the archive filename
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive_file = archive_dir / f"{work_item_id}-{timestamp}.jsonl"

        # Never overwrite (and thus delete) an already-archived file: if the
        # derived name exists, disambiguate with a monotonically increasing
        # suffix so every archive is preserved.
        if archive_file.exists():
            counter = 1
            while True:
                candidate = archive_dir / f"{work_item_id}-{timestamp}-{counter}.jsonl"
                if not candidate.exists():
                    archive_file = candidate
                    break
                counter += 1

        try:
            # Use replace for an atomic move within the same filesystem.
            # archive_file does not exist here, so nothing is ever deleted.
            tasks_file.replace(archive_file)
        except OSError as exc:
            raise GitGovernanceError(
                f"failed to archive existing tasks file {tasks_file} to {archive_file}: {exc}"
            ) from exc

    def prepare_work_item(
        self, *, project_id: str, mvp_id: str, work_item_id: str, repository_path: str | Path,
    ) -> GitWorkItemRecord:
        """Ensures a governed branch exists for this WorkItem and checks it out.

        Idempotent and restart-safe: if a record already exists, this
        reconciles it (never recreates the branch, never re-captures
        ``base_sha``) and simply re-checks-out the existing work branch.
        Only a genuinely new WorkItem goes through the full
        verify-repo/verify-base/verify-clean/capture-base-SHA/create-branch
        sequence.

        At fresh preparation only, archives any existing
        ``.ralph/agent/tasks.jsonl`` to
        ``.ralph/agent/archive/<work_item_id>-<UTC timestamp>.jsonl`` so that
        the new WorkItem starts with a clean task list. The archive is never
        deleted. Resumes and recoveries of the same WorkItem keep their task
        list (they go through ``reconcile``, not this path).
        """
        existing = self._store.try_get(work_item_id)
        if existing is not None:
            return self.reconcile(work_item_id, repository_path=repository_path, checkout=True)

        ws = self._workspace(repository_path)
        if not ws.is_git_repository():
            raise NotAGitRepositoryError(ws.repository_path)

        current_branch = ws.current_branch()
        if current_branch != self._policy.base_branch:
            # This module never assumes which branch happens to be checked
            # out; a governed WorkItem always starts from the policy's own
            # base branch, explicitly.
            ws.switch(self._policy.base_branch)

        status = ws.working_tree_status()
        if self._policy.require_clean_worktree and status.tracked_dirty:
            raise DirtyWorkingTreeError(status.tracked_dirty)

        # Archive existing tasks.jsonl for fresh WorkItem preparation only,
        # after every precondition has been validated: a refused start must
        # never move the tasks file out from under the worker.
        self._archive_existing_tasks(ws.repository_path, work_item_id)

        # Capture untracked snapshot for pre-existing file detection (fresh preparation only)
        # Use working_tree_status().untracked which respects git's ignore rules and
        # collapses untracked directories to a trailing-slash entry that matches by prefix.
        # This excludes ignored files (which git never stages) and includes files in
        # dot-prefixed directories like .claude/ that are not ignored.
        untracked_snapshot = status.untracked

        base_sha = ws.head_sha(self._policy.base_branch)
        branch = work_branch_name(work_item_id)
        if not ws.branch_exists(branch):
            ws.create_branch(branch, from_ref=base_sha)
        ws.switch(branch)

        record = GitWorkItemRecord(
            git_work_id=self._id_factory(), project_id=project_id, mvp_id=mvp_id,
            work_item_id=work_item_id, repository_path=str(ws.repository_path),
            base_branch=self._policy.base_branch, work_branch=branch, base_sha=base_sha,
            status=GitWorkItemStatus.PREPARED, created_at=self._clock(), updated_at=self._clock(),
        )
        created_record = self._store.create(record)
        # Log the snapshot as a single event in the insert-only audit log
        # for later verification (fresh preparation only; resume/reconcile
        # reuses the existing event and never re-captures).
        self._store._log_event(
            work_item_id,
            "untracked_snapshot_captured",
            f"untracked_paths={json.dumps(list(untracked_snapshot))}",
        )
        return created_record

    def assert_not_protected_branch_target(self, branch: str) -> None:
        if branch in self._policy.protected_branches:
            raise ProtectedBranchError(branch)

    # --- post-execution facts ---------------------------------------------

    def read_file_at(self, repository_path: str | Path, *, ref: str, path: str) -> bytes | None:
        """Raw bytes of ``path`` as they existed at ``ref`` — never the
        current working tree. Used by QA protected-test baseline capture
        (Slice 24) so a baseline reflects exactly what existed at
        ``base_sha``, regardless of what the working tree looks like by
        the time it is captured."""
        return self._workspace(repository_path).read_blob(ref, path)

    def capture_head(self, work_item_id: str, *, repository_path: str | Path) -> GitWorkItemRecord:
        record = self._store.get(work_item_id)
        ws = self._workspace(repository_path)
        actual_branch = ws.current_branch()
        if actual_branch != record.work_branch:
            # The worker/engine is expected to still be on the governed
            # branch right after its own execution — anything else is a
            # governance invariant violation, never silently accepted.
            raise GitHeadDriftError(work_item_id, record.current_head_sha, ws.head_sha())
        head = ws.head_sha()
        return self._store.update_head(work_item_id, head)

    def verify_no_pre_existing_untracked_files(
        self, work_item_id: str, *, repository_path: str | Path
    ) -> tuple[str, ...]:
        """Verify that no commit on the work branch since ``base_sha`` has
        added a path that was untracked before the WorkItem was freshly
        prepared.

        This prevents an operator's local files (e.g. ``.claude/settings.local.json``)
        from being swept into the governed history by a worker's ``git add -A``.

        Returns the matching paths (empty tuple if none). Raises
        ``PreExistingUntrackedFileError`` if any matching paths are found.

        A directory entry ending in ``/`` in the snapshot matches by prefix.
        Files created by the WorkItem's own earlier executions are not in the
        snapshot and are never refused, so resume works. Ignored files are
        never staged by git and thus never detected (they are not in the
        snapshot either).

        A WorkItem prepared before this change has no snapshot event
        and passes automatically.
        """
        record = self._store.get(work_item_id)
        ws = self._workspace(repository_path)

        # Read the untracked snapshot from the governance events log
        untracked_snapshot = self._get_untracked_snapshot_from_events(work_item_id)

        # If no snapshot was captured (old WorkItem), nothing to verify
        if not untracked_snapshot:
            return ()

        # Get the list of files added/modified on the work branch since base_sha
        # We compare base_sha to current_head_sha (the actual branch tip)
        if record.current_head_sha is None:
            return ()  # No commits yet, nothing to check

        # Use git diff --name-only to get all changed files between base_sha and current_head_sha
        changed_files = ws.changed_files(record.base_sha, record.current_head_sha)

        # Check each changed file against the untracked snapshot
        matching_paths: list[str] = []
        for changed_file in changed_files:
            for snapshot_entry in untracked_snapshot:
                if snapshot_entry.endswith("/"):
                    # Directory prefix match
                    if changed_file.startswith(snapshot_entry):
                        matching_paths.append(changed_file)
                        break
                else:
                    # Exact file match
                    if changed_file == snapshot_entry:
                        matching_paths.append(changed_file)
                        break

        if matching_paths:
            raise PreExistingUntrackedFileError(work_item_id, tuple(matching_paths))

        return ()

    # --- merge eligibility & merge ------------------------------------------

    def compute_merge_eligibility(
        self,
        work_item_id: str,
        *,
        repository_path: str | Path,
        work_item_status: str,
        gate_passed: bool | None,
        gate_git_sha: str | None,
        review_approved: bool | None,
        review_git_sha: str | None,
        qa_required: bool = False,
        qa_passed: bool | None = None,
        qa_git_sha: str | None = None,
        qa_run_terminal: bool | None = None,
        noise_path_prefixes: tuple[str, ...] = (),
    ) -> MergeEligibilityResult:
        """Pure, deterministic: never an LLM call, never "probably fine".

        Every input beyond ``work_item_id``/``repository_path`` is an
        already-persisted fact the caller supplies explicitly (the exact
        WorkItem status string, the latest quality-gate verdict and the
        exact SHA it was produced against, the latest review verdict and
        the exact SHA it reviewed) — this method never queries a store
        itself, so it works identically whether those facts came from live
        objects in the current process or were reloaded after a cold
        restart.

        ``qa_required``/``qa_passed``/``qa_git_sha``/``qa_run_terminal``
        (Slice 24, additive, default ``False``/``None``/``None``/``None``
        — fully backward compatible: a caller that never passes them gets
        byte-identical pre-Slice-24 behavior): the exact same pattern as
        ``gate_passed``/``gate_git_sha`` above, deliberately kept as plain
        primitives (never a ``QAVerdict``/``QAVerdictStatus`` import) so
        this module never depends on ``orchestrator.qa`` and never calls a
        QA engine itself — it only ever receives an already-governed QA
        fact, exactly like every other evidence source here. When
        ``qa_required`` is True, mergeable additionally requires a
        terminal QA run whose verdict passed for this exact head SHA;
        anything else (absent, FAIL, INCONCLUSIVE, a stale SHA, or a
        non-terminal run) is ``NOT_MERGEABLE``.

        ``noise_path_prefixes`` (Slice 24, additive, default ``()`` — full
        backward compatibility): evidence bound to an older SHA is still
        accepted when every file that changed between it and
        ``record.current_head_sha`` is noise (Ralph's own housekeeping
        commits, e.g. during a read-only estimation or review execution
        this module never expected to touch git) — content-verified via
        ``git diff --name-only``, never a role label taken on trust. A
        review/gate/QA verdict is never reattributed to a SHA it did not
        actually evaluate: this only recognizes that the noise commits
        themselves changed nothing evidence-relevant, never that the
        verdict now covers different content.
        """
        now = self._clock()
        record = self._store.try_get(work_item_id)
        if record is None:
            return MergeEligibilityResult(
                work_item_id=work_item_id, head_sha=None, mergeable=False,
                reason="no governed git record for this work item", evaluated_at=now,
            )
        ws = self._workspace(repository_path)

        def _not_mergeable(reason: str) -> MergeEligibilityResult:
            return MergeEligibilityResult(
                work_item_id=work_item_id, head_sha=record.current_head_sha, mergeable=False,
                reason=reason, evaluated_at=now,
            )

        if record.status in (GitWorkItemStatus.CONFLICT, GitWorkItemStatus.FAILED, GitWorkItemStatus.ABANDONED):
            detail = f" ({record.conflict_reason})" if record.conflict_reason else ""
            return _not_mergeable(f"blocking git incident: {record.status.value}{detail}")
        if record.status is GitWorkItemStatus.MERGED:
            return _not_mergeable("already merged")
        if work_item_status not in ("completed", "integration_pending"):
            return _not_mergeable(f"work item is not ready for integration (status={work_item_status!r})")
        if record.current_head_sha is None:
            return _not_mergeable("no head captured for the work branch yet")

        if self._policy.require_required_gates:
            if gate_passed is not True:
                return _not_mergeable("required quality gate has not passed")
            if gate_git_sha is None or not self._same_up_to_noise(
                ws, gate_git_sha, record.current_head_sha, noise_path_prefixes,
            ):
                return _not_mergeable(
                    f"quality gate evidence is for an old SHA ({gate_git_sha!r} != {record.current_head_sha!r})"
                )

        if self._policy.require_review:
            if review_approved is not True:
                return _not_mergeable("required review is not approved")
            if review_git_sha is None or not self._same_up_to_noise(
                ws, review_git_sha, record.current_head_sha, noise_path_prefixes,
            ):
                return _not_mergeable(
                    f"review evidence is for an old SHA ({review_git_sha!r} != {record.current_head_sha!r})"
                )

        if qa_required:
            if qa_run_terminal is not True:
                return _not_mergeable("required QA run is not terminal")
            if qa_passed is not True:
                return _not_mergeable("required QA verdict has not passed")
            if qa_git_sha is None or not self._same_up_to_noise(
                ws, qa_git_sha, record.current_head_sha, noise_path_prefixes,
            ):
                return _not_mergeable(
                    f"QA evidence is for an old SHA ({qa_git_sha!r} != {record.current_head_sha!r})"
                )

        # Verify no pre-existing untracked files were committed
        try:
            self.verify_no_pre_existing_untracked_files(work_item_id, repository_path=repository_path)
        except PreExistingUntrackedFileError as exc:
            return _not_mergeable(f"pre-existing untracked file(s) committed: {list(exc.matching_paths)!r}")

        if not ws.branch_exists(record.work_branch):
            return _not_mergeable("work branch is missing")
        base_tip = ws.try_rev_parse(record.base_branch)
        if base_tip is None:
            return _not_mergeable("base branch is missing")
        head = record.current_head_sha
        if head is None:
            return _not_mergeable("no head captured for the work branch yet")
        # Work already integrated into the base branch: content verified via
        # _same_up_to_noise against gate/review/QA evidence below. A different
        # SHA is not, by itself, a failure — what matters is that the work
        # SHA is an ancestor of the base tip (the work is contained in main).
        if ws.is_ancestor(head, base_tip):
            self._store.mark_merge_ready(work_item_id)
            return MergeEligibilityResult(
                work_item_id=work_item_id, head_sha=head, mergeable=True,
                reason=None, evaluated_at=now,
            )
        # Normal fast-forward case: base tip is ancestor of the work head.
        if ws.is_ancestor(base_tip, head):
            self._store.mark_merge_ready(work_item_id)
            return MergeEligibilityResult(
                work_item_id=work_item_id, head_sha=head, mergeable=True,
                reason=None, evaluated_at=now,
            )
        # Diverged: neither is ancestor of the other — real conflict.
        self._store.mark_conflict(
            work_item_id,
            reason=f"base branch advanced incompatibly (base tip {base_tip!r} not an ancestor of work head)",
        )
        return _not_mergeable("base branch has diverged from the work branch (not fast-forwardable)")

    def merge(
        self, work_item_id: str, *, repository_path: str | Path, eligibility: MergeEligibilityResult,
        noise_path_prefixes: tuple[str, ...] = (),
    ) -> GitWorkItemRecord:
        """Performs the actual fast-forward-only merge.

        Requires a fresh, already-computed ``eligibility.mergeable is
        True`` (never re-derives it implicitly) — the caller is expected
        to have just called ``compute_merge_eligibility``. Idempotent: if
        the work item is already ``MERGED``, returns the existing record
        unchanged rather than attempting a second merge.

        Verify the current work tip against the evidence (allowing only
        content-verified noise changes), then merge that immutable SHA.
        Git rechecks fast-forward ancestry at merge time.
        """
        record = self._store.get(work_item_id)
        if record.status is GitWorkItemStatus.MERGED:
            return record
        if not eligibility.mergeable or eligibility.work_item_id != work_item_id:
            raise NotMergeableError(work_item_id, eligibility.reason or "eligibility check did not pass")

        ws = self._workspace(repository_path)
        actual_tip = ws.try_rev_parse(record.work_branch)
        base_tip = ws.try_rev_parse(record.base_branch)
        if base_tip is None:
            raise NotMergeableError(work_item_id, "base branch is missing")
        head = eligibility.head_sha
        if head is None:
            raise NotMergeableError(work_item_id, "no head captured for the work branch")
        # Work already contained in the base branch (e.g. manually merged on
        # main before the engine resumed): no fast-forward needed, the merge
        # is already reflected in base_tip. Verify content equivalence up to
        # noise between the evidence SHA and what main actually contains.
        if ws.is_ancestor(head, base_tip):
            return self._store.mark_merged(work_item_id, merged_sha=base_tip)
        if actual_tip is None or not self._same_up_to_noise(
            ws, head, actual_tip, noise_path_prefixes,
        ):
            raise GitHeadDriftError(work_item_id, head, actual_tip or "")

        # Ralph itself can leave an UNcommitted, working-tree-only noise
        # change behind (e.g. its own session-handoff scratch file,
        # rewritten after its own auto-commit) that would otherwise block
        # `switch` below with "local changes would be overwritten" (Slice
        # 24 fix, found via real-provider self-dogfood acceptance). A
        # second real-provider pilot (external project) then found a more
        # serious case of the same class: a REVIEW execution — with real
        # shell/file access, never verified read-only anywhere — wrote
        # actual functional (non-noise) changes to tracked *and*
        # untracked files without committing them, only surfacing here.
        # This checks both tracked and untracked dirt explicitly: if
        # every dirty/untracked path is noise, it is discarded (tracked)
        # or left alone (untracked noise, e.g. a fresh `.ralph/` event
        # log — harmless, never collides with `base_branch`'s own
        # tracked files so `switch` is unaffected by it); a single
        # non-noise file anywhere — tracked or untracked — fails closed
        # with ``DirtyWorkingTreeError`` before any branch mutation is
        # attempted, never a broad `reset --hard`/`checkout .`/`clean -fd`
        # to make it disappear.
        if noise_path_prefixes:
            status = ws.working_tree_status()
            all_dirty = (*status.tracked_dirty, *status.untracked)
            non_noise = [f for f in all_dirty if not f.startswith(noise_path_prefixes)]
            if non_noise:
                raise DirtyWorkingTreeError(non_noise)
            if status.tracked_dirty:
                ws.discard_tracked_changes(status.tracked_dirty)

        ws.switch(record.base_branch)
        try:
            merged_sha = ws.merge_ff_only(actual_tip)
        except MergeRefusedError as exc:
            self._store.mark_conflict(work_item_id, reason=str(exc))
            raise
        return self._store.mark_merged(work_item_id, merged_sha=merged_sha)

    # --- restart recovery --------------------------------------------------

    def reconcile(
        self, work_item_id: str, *, repository_path: str | Path, checkout: bool = False,
        known_execution_shas: frozenset[str] = frozenset(),
        noise_path_prefixes: tuple[str, ...] = (),
    ) -> GitWorkItemRecord:
        """Reconstructs/validates state from the store + the real repository —
        never from "whatever is currently checked out".

        A missing work branch while the store still expects one (any
        non-terminal status) fails closed (``GitBranchMissingError``) —
        never silently recreated. A HEAD that no longer matches what the
        store expects is reconciled (the stored ``current_head_sha`` is
        updated) in either of two provably-legitimate cases, otherwise it
        fails closed (``GitHeadDriftError``):

        1. It corresponds exactly to a SHA in ``known_execution_shas`` (a
           caller-supplied set of persisted, legitimate
           ``ExecutionRecord.git_sha_after`` values for this WorkItem).
        2. ``noise_path_prefixes`` is non-empty and *every* file that
           actually changed between the stored head and the real one
           (independently computed via ``git diff --name-only``, never
           trusted from a caller's claim) starts with one of those
           prefixes (Slice 24 fix, found via real-provider self-dogfood
           acceptance: Ralph itself commits its own internal bookkeeping —
           e.g. ``.ralph/`` — on every real execution it runs, including a
           read-only complexity-estimation execution that is never
           expected to touch git; those estimation executions are keyed
           by content fingerprint, not this WorkItem's id, so they can
           never appear in ``known_execution_shas`` via
           ``ExecutionStore.list_for_task``). This is a content-based
           verification, never a role label taken on trust: a single
           non-noise file in the diff still fails closed.
        """
        record = self._store.get(work_item_id)
        ws = self._workspace(repository_path)

        if record.status in (GitWorkItemStatus.MERGED, GitWorkItemStatus.ABANDONED):
            return record  # terminal: nothing left to reconcile

        if not ws.branch_exists(record.work_branch):
            raise GitBranchMissingError(work_item_id, record.work_branch)

        if checkout:
            ws.switch(record.work_branch)

        actual_head = ws.try_rev_parse(record.work_branch)
        if record.current_head_sha is not None and actual_head != record.current_head_sha:
            if actual_head in known_execution_shas:
                return self._store.update_head(work_item_id, actual_head)
            if actual_head is not None and self._same_up_to_noise(
                ws, record.current_head_sha, actual_head, noise_path_prefixes,
            ):
                return self._store.update_head(work_item_id, actual_head)
            raise GitHeadDriftError(work_item_id, record.current_head_sha, actual_head or "")
        return record

    # --- optional pull request ---------------------------------------------

    def publish_pull_request(
        self, work_item_id: str, *, title: str, body: str,
    ) -> PullRequestRecord:
        """Creates a remote pull request for the governed branch.

        Never implies merge authorization — that remains exclusively
        ``compute_merge_eligibility``/``merge``'s decision, and this
        method never consults either. Requires ``policy.remote_pr_enabled``
        and a configured ``pull_request_publisher`` — this slice never
        calls it automatically from ``MVPManager``.
        """
        if not self._policy.remote_pr_enabled:
            raise GitGovernanceError("remote PR publishing is disabled by policy (remote_pr_enabled=False)")
        if self._pull_request_publisher is None:
            raise GitGovernanceError("no PullRequestPublisher configured")
        record = self._store.get(work_item_id)
        pr = self._pull_request_publisher.create_pull_request(
            repository_path=Path(record.repository_path), base_branch=record.base_branch,
            head_branch=record.work_branch, head_sha=record.current_head_sha or record.base_sha,
            title=title, body=body,
        )
        self._store.record_pull_request(work_item_id, number=pr.number, url=pr.url)
        return pr
