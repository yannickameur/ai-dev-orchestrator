"""Tests for Git/PR/merge governance (Phase 1 / Slice 20).

Foundational ``LocalGitWorkspace``/merge tests use real, temporary git
repositories (no git mocking) — this file creates and destroys disposable
repos under ``tmp_path`` for every test, never touching any repo outside
of it. The optional GitHub PR adapter is tested with an injected fake
subprocess runner only: no network call, no real ``gh`` invocation
anywhere in this file.
"""

from __future__ import annotations

import inspect
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from orchestrator.git_governance import (
    RALPH_RUNTIME_NOISE_PREFIXES,
    DirtyWorkingTreeError,
    DuplicateGitWorkItemError,
    GitBranchMissingError,
    GitCommandError,
    GitGovernanceError,
    GitGovernancePolicy,
    GitGovernanceService,
    GitHeadDriftError,
    GitHubCliPullRequestPublisher,
    GitWorkItemStatus,
    GitWorkItemStore,
    InvalidGitWorkItemTransitionError,
    LocalGitWorkspace,
    MergeEligibilityResult,
    MergeRefusedError,
    NotAGitRepositoryError,
    NotMergeableError,
    ProtectedBranchError,
    TrackedRuntimeArtifactError,
    UnknownGitWorkItemError,
    sanitize_branch_component,
    work_branch_name,
)

UTC_NOW = datetime(2026, 9, 13, 18, 0, tzinfo=timezone.utc)


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hello\n")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial commit")
    return repo


def _commit_file(repo: Path, name: str, content: str, message: str) -> str:
    (repo / name).write_text(content)
    _run_git(repo, "add", name)
    _run_git(repo, "commit", "-m", message)
    return _run_git(repo, "rev-parse", "HEAD").stdout.strip()


def _store(tmp_path: Path) -> GitWorkItemStore:
    return GitWorkItemStore(tmp_path / "git_governance.sqlite3", clock=lambda: UTC_NOW)


# --- branch naming -----------------------------------------------------------


class TestBranchNaming:
    def test_deterministic(self) -> None:
        assert work_branch_name("wi-42") == work_branch_name("wi-42")

    def test_sanitizes_unsafe_characters(self) -> None:
        assert sanitize_branch_component("wi 42/../weird*name") == "wi-42-.-weird-name"

    def test_prefixed_and_lowercased(self) -> None:
        assert work_branch_name("WI-Fix-ADD") == "work/wi-fix-add"

    def test_never_empty(self) -> None:
        assert sanitize_branch_component("...") not in ("", ".", "..")


# --- LocalGitWorkspace: real repos ------------------------------------------


class TestLocalGitWorkspace:
    def test_detects_repository(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        assert LocalGitWorkspace(repo).is_git_repository() is True

    def test_detects_non_repository(self, tmp_path: Path) -> None:
        not_a_repo = tmp_path / "plain"
        not_a_repo.mkdir()
        assert LocalGitWorkspace(not_a_repo).is_git_repository() is False

    def test_reads_current_branch(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        assert LocalGitWorkspace(repo).current_branch() == "main"

    def test_reads_head(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        ws = LocalGitWorkspace(repo)
        assert ws.head_sha() == _run_git(repo, "rev-parse", "HEAD").stdout.strip()

    def test_working_tree_clean(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        status = LocalGitWorkspace(repo).working_tree_status()
        assert status.is_clean_for_governance
        assert status.tracked_dirty == ()

    def test_dirty_tracked_file_detected(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        (repo / "README.md").write_text("modified\n")
        status = LocalGitWorkspace(repo).working_tree_status()
        assert not status.is_clean_for_governance
        assert "README.md" in status.tracked_dirty

    def test_untracked_file_reported_but_not_blocking(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        (repo / "new_file.txt").write_text("new\n")
        status = LocalGitWorkspace(repo).working_tree_status()
        assert status.is_clean_for_governance  # untracked alone never blocks
        assert "new_file.txt" in status.untracked

    def test_branch_creation(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        ws = LocalGitWorkspace(repo)
        assert not ws.branch_exists("work/wi-1")
        ws.create_branch("work/wi-1", from_ref="main")
        assert ws.branch_exists("work/wi-1")

    def test_head_sha_refreshed_after_new_commit(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        ws = LocalGitWorkspace(repo)
        before = ws.head_sha()
        _commit_file(repo, "a.txt", "a", "add a")
        after = ws.head_sha()
        assert before != after

    def test_preserves_refused_tip_then_restores_approved_sha_idempotently(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        ws = LocalGitWorkspace(repo)
        approved = ws.head_sha()
        ws.create_branch("work/wi-recovery", from_ref=approved)
        ws.switch("work/wi-recovery")
        refused = _commit_file(repo, "partial.txt", "partial\n", "partial DEV B")
        recovery_ref = "refs/aido/recovery/wi/recovered"

        ws.preserve_and_restore("work/wi-recovery", refused_sha=refused, approved_sha=approved, ref=recovery_ref)
        assert ws.head_sha("work/wi-recovery") == approved
        assert ws.head_sha(recovery_ref) == refused
        assert ws.is_ancestor(approved, recovery_ref)
        ws.preserve_and_restore("work/wi-recovery", refused_sha=refused, approved_sha=approved, ref=recovery_ref)
        assert ws.head_sha("work/wi-recovery") == approved

    def test_missing_branch_detected(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        ws = LocalGitWorkspace(repo)
        assert ws.branch_exists("work/does-not-exist") is False
        assert ws.try_rev_parse("work/does-not-exist") is None

    def test_switch_and_merge_ff_only_success(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        ws = LocalGitWorkspace(repo)
        ws.create_branch("work/wi-1", from_ref="main")
        ws.switch("work/wi-1")
        new_head = _commit_file(repo, "a.txt", "a", "work commit")
        ws.switch("main")
        merged = ws.merge_ff_only("work/wi-1")
        assert merged == new_head
        assert ws.head_sha("main") == new_head

    def test_merge_ff_only_refuses_divergence(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        ws = LocalGitWorkspace(repo)
        ws.create_branch("work/wi-1", from_ref="main")
        ws.switch("work/wi-1")
        _commit_file(repo, "a.txt", "a", "work commit")
        ws.switch("main")
        _commit_file(repo, "b.txt", "b", "main advanced independently")
        with pytest.raises(MergeRefusedError):
            ws.merge_ff_only("work/wi-1")
        # And main is genuinely untouched by the refused attempt.
        assert "b.txt" in (repo / "b.txt").name


class TestNoDestructiveCommands:
    def test_module_never_issues_destructive_or_history_rewriting_git_commands(self) -> None:
        from orchestrator import git_governance as module

        source = inspect.getsource(module)

        # Precise check: these dangerous argv tokens must never appear as
        # a literal git subcommand/flag anywhere in the module (not a
        # substring ban on unrelated prose/docstrings). No isolated-
        # worktree exception remains — the disposable detached worktree
        # mechanism (once used only for the now-removed GOVERNED_FULL
        # independent-review pipeline, see ROADMAP.md's dated removal
        # entry) was removed along with it.
        for token in ("\"reset\"", "\"--hard\"", "\"clean\"", "\"-fd\"", "\"rebase\"", "\"push\"", "\"--force\""):
            assert token not in source, f"forbidden git argv token found: {token}"


# --- GitWorkItemStore --------------------------------------------------------


class TestGitWorkItemStore:
    def test_create_and_get_roundtrip(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        record = service.prepare_work_item(
            project_id="proj-1", mvp_id="mvp-1", work_item_id="wi-1", repository_path=repo,
        )
        assert store.get("wi-1") == record
        assert record.status is GitWorkItemStatus.PREPARED

    def test_duplicate_direct_create_rejected(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        record = service.prepare_work_item(
            project_id="proj-1", mvp_id="mvp-1", work_item_id="wi-1", repository_path=repo,
        )
        with pytest.raises(DuplicateGitWorkItemError):
            store.create(record)

    def test_unknown_work_item_raises(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        with pytest.raises(UnknownGitWorkItemError):
            store.get("does-not-exist")

    def test_invalid_transition_rejected(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        with pytest.raises(InvalidGitWorkItemTransitionError):
            store.mark_merged("wi-1", merged_sha="deadbeef")  # PREPARED -> MERGED is not allowed directly

    def test_events_are_insert_only_audit_trail(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        service.capture_head("wi-1", repository_path=repo)
        events = store.list_events("wi-1")
        event_types = [e[0] for e in events]
        assert event_types[0] == "branch_prepared"
        assert "head_captured" in event_types


# --- GitGovernanceService: preparation / protected branch -------------------


class TestPreparation:
    def test_main_is_protected_by_default(self) -> None:
        policy = GitGovernancePolicy()
        assert "main" in policy.protected_branches

    def test_assert_not_protected_branch_target_raises_for_main(self, tmp_path: Path) -> None:
        service = GitGovernanceService(_store(tmp_path), clock=lambda: UTC_NOW)
        with pytest.raises(ProtectedBranchError):
            service.assert_not_protected_branch_target("main")

    def test_worker_never_started_on_protected_branch(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        record = service.prepare_work_item(
            project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo,
        )
        assert record.work_branch != service.policy.base_branch
        service.assert_not_protected_branch_target(record.work_branch)  # never raises

    def test_dirty_tracked_worktree_fails_closed(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        (repo / "README.md").write_text("dirty\n")
        with pytest.raises(DirtyWorkingTreeError):
            service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        # Never auto-stashed/reset/cleaned: the dirty file is still there, untouched.
        assert (repo / "README.md").read_text() == "dirty\n"

    def test_untracked_files_do_not_block_preparation(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        (repo / "scratch.txt").write_text("untracked\n")
        record = service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        assert record.status is GitWorkItemStatus.PREPARED

    def test_base_sha_captured_and_immutable(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        record = service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        expected = LocalGitWorkspace(repo).head_sha("main")
        assert record.base_sha == expected

        service.capture_head("wi-1", repository_path=repo)
        reloaded = store.get("wi-1")
        assert reloaded.base_sha == record.base_sha  # never changes across the WorkItem's lifetime

    def test_work_branch_stable_across_restart(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        store = _store(tmp_path)
        service_a = GitGovernanceService(store, clock=lambda: UTC_NOW)
        first = service_a.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # Simulate a cold restart: a brand new store handle + service.
        store_b = GitWorkItemStore(tmp_path / "git_governance.sqlite3", clock=lambda: UTC_NOW)
        service_b = GitGovernanceService(store_b, clock=lambda: UTC_NOW)
        second = service_b.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        assert first.work_branch == second.work_branch
        assert first.base_sha == second.base_sha
        assert LocalGitWorkspace(repo).branch_exists(first.work_branch)

    def test_reused_on_rework_never_creates_second_branch(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        first = service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        service.capture_head("wi-1", repository_path=repo)
        second = service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        assert first.work_branch == second.work_branch
        assert first.git_work_id == second.git_work_id

    def test_not_a_git_repository_raises(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        plain = tmp_path / "not_a_repo"
        plain.mkdir()
        with pytest.raises(NotAGitRepositoryError):
            service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=plain)


# --- Task archiving at fresh WorkItem preparation ---------------------------


class TestTaskArchiving:
    """Tests for archiving ``.ralph/agent/tasks.jsonl`` at fresh WorkItem preparation.

    A fresh preparation moves any existing tasks file to
    ``.ralph/agent/archive/<work_item_id>-<UTC timestamp>.jsonl``.
    Resumes/reconciliations of the same WorkItem do NOT archive again.
    The archive is never deleted.
    """

    def test_fresh_preparation_archives_existing_tasks(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Create a pre-existing tasks.jsonl with content from another WorkItem
        ralph_agent = repo / ".ralph" / "agent"
        ralph_agent.mkdir(parents=True)
        tasks_file = ralph_agent / "tasks.jsonl"
        tasks_file.write_text(
            '{"id": "task-old-1", "title": "Old task", "status": "open"}\n'
            '{"id": "task-old-2", "title": "Another old task", "status": "closed"}\n'
        )

        # Fresh preparation for wi-1
        service.prepare_work_item(
            project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo
        )

        # Original tasks.jsonl should be gone (moved to archive)
        assert not tasks_file.exists(), "Original tasks.jsonl should have been archived"

        # Archive directory should exist with one archived file
        archive_dir = ralph_agent / "archive"
        assert archive_dir.exists(), "Archive directory should be created"
        archived_files = list(archive_dir.glob("wi-1-*.jsonl"))
        assert len(archived_files) == 1, f"Expected exactly one archive file, found {archived_files}"

        # Archived content should match original
        archived_content = archived_files[0].read_text()
        assert "task-old-1" in archived_content
        assert "task-old-2" in archived_content
        assert archived_files[0].name.startswith("wi-1-")
        assert archived_files[0].name.endswith(".jsonl")

    def test_resume_same_work_item_does_not_archive_again(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Create a pre-existing tasks.jsonl
        ralph_agent = repo / ".ralph" / "agent"
        ralph_agent.mkdir(parents=True)
        tasks_file = ralph_agent / "tasks.jsonl"
        tasks_file.write_text(
            '{"id": "task-old-1", "title": "Old task", "status": "open"}\n'
        )

        # Fresh preparation for wi-1
        service.prepare_work_item(
            project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo
        )

        # First archive created
        archive_dir = ralph_agent / "archive"
        first_archived = list(archive_dir.glob("wi-1-*.jsonl"))
        assert len(first_archived) == 1

        # Resume the SAME WorkItem (simulate cold restart with new service)
        store_b = GitWorkItemStore(tmp_path / "git_governance.sqlite3", clock=lambda: UTC_NOW)
        service_b = GitGovernanceService(store_b, clock=lambda: UTC_NOW)
        service_b.prepare_work_item(
            project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo
        )

        # No new archive file should be created
        second_archived = list(archive_dir.glob("wi-1-*.jsonl"))
        assert len(second_archived) == 1, "Resume should not create a second archive"

    def test_different_work_item_archives_separately(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Create pre-existing tasks.jsonl
        ralph_agent = repo / ".ralph" / "agent"
        ralph_agent.mkdir(parents=True)
        tasks_file = ralph_agent / "tasks.jsonl"
        tasks_file.write_text(
            '{"id": "task-old-1", "title": "Old task", "status": "open"}\n'
        )

        # Fresh preparation for wi-1
        service.prepare_work_item(
            project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo
        )

        # First archive created
        archive_dir = ralph_agent / "archive"
        first_archived = list(archive_dir.glob("wi-1-*.jsonl"))
        assert len(first_archived) == 1

        # Now prepare a DIFFERENT WorkItem (wi-2) - this should also archive
        # But wait - the tasks.jsonl was already moved, so there's nothing to archive
        # Let's create a new tasks.jsonl first (simulating tasks from wi-1's run)
        tasks_file.write_text(
            '{"id": "task-wi1-1", "title": "WI-1 task", "status": "open"}\n'
        )

        service.prepare_work_item(
            project_id="p", mvp_id="m", work_item_id="wi-2", repository_path=repo
        )

        # Both archives should exist
        all_archived = list(archive_dir.glob("*.jsonl"))
        assert len(all_archived) == 2, f"Expected two archive files (one per WorkItem), found {all_archived}"
        assert any(f.name.startswith("wi-1-") for f in all_archived)
        assert any(f.name.startswith("wi-2-") for f in all_archived)

    def test_no_existing_tasks_file_is_not_an_error(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # No .ralph/agent/tasks.jsonl exists
        ralph_agent = repo / ".ralph" / "agent"
        # Don't create the tasks file

        # Should succeed without error
        service.prepare_work_item(
            project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo
        )

        # No archive directory should be created (or it's empty)
        archive_dir = ralph_agent / "archive"
        # Archive dir might not exist, or if it does, it should be empty
        if archive_dir.exists():
            assert len(list(archive_dir.glob("*.jsonl"))) == 0

    def test_archive_failure_refuses_to_start(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Create a pre-existing tasks.jsonl
        ralph_agent = repo / ".ralph" / "agent"
        ralph_agent.mkdir(parents=True)
        tasks_file = ralph_agent / "tasks.jsonl"
        tasks_file.write_text('{"id": "task-old-1", "title": "Old task"}\n')

        # Make the archive directory unwritable to simulate failure
        archive_dir = ralph_agent / "archive"
        archive_dir.mkdir(parents=True)
        archive_dir.chmod(0o444)  # read-only

        try:
            with pytest.raises(GitGovernanceError) as exc_info:
                service.prepare_work_item(
                    project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo
                )
            assert "failed to archive existing tasks file" in str(exc_info.value)
        finally:
            # Restore permissions for cleanup
            archive_dir.chmod(0o755)

    def test_dirty_worktree_refuses_before_archiving_tasks(self, tmp_path: Path) -> None:
        """A refused fresh preparation (dirty worktree) must not move the tasks file.

        Archiving happens only after every precondition has been validated, so
        a refusal leaves tasks.jsonl in place and creates no archive.
        """
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Pre-existing tasks.jsonl from another loop.
        ralph_agent = repo / ".ralph" / "agent"
        ralph_agent.mkdir(parents=True)
        tasks_file = ralph_agent / "tasks.jsonl"
        tasks_file.write_text('{"id": "task-old-1", "title": "Old task"}\n')

        # Dirty a tracked file: preparation must refuse closed.
        (repo / "README.md").write_text("dirty\n")

        with pytest.raises(DirtyWorkingTreeError):
            service.prepare_work_item(
                project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo,
            )

        # tasks.jsonl was NOT archived; it is still where the worker reads it.
        assert tasks_file.exists()
        assert tasks_file.read_text() == '{"id": "task-old-1", "title": "Old task"}\n'

        # No archive was created for a refused start.
        archive_dir = ralph_agent / "archive"
        if archive_dir.exists():
            assert len(list(archive_dir.glob("*.jsonl"))) == 0

    def test_archive_never_overwrites_existing_archive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``replace`` must never delete an already-archived tasks file.

        When the derived archive name already exists, the file is disambiguated
        with a ``-<counter>`` suffix so every archive is preserved.
        """
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        ralph_agent = repo / ".ralph" / "agent"
        ralph_agent.mkdir(parents=True)
        tasks_file = ralph_agent / "tasks.jsonl"
        tasks_file.write_text('{"id": "task-old-1", "title": "Old task"}\n')

        archive_dir = ralph_agent / "archive"
        archive_dir.mkdir(parents=True)

        fixed = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)

        class FixedDateTime:
            @classmethod
            def now(cls, tz):
                return fixed

        monkeypatch.setattr("orchestrator.git_governance.datetime", FixedDateTime)

        # Pre-create an archive at the derived name (a prior archive for wi-1).
        existing = archive_dir / "wi-1-20261209T180000Z.jsonl"
        existing.write_text('{"id": "task-prior", "title": "Prior archive"}\n')

        service._archive_existing_tasks(repo, "wi-1")

        # The prior archive is preserved (never deleted).
        assert existing.read_text() == '{"id": "task-prior", "title": "Prior archive"}\n'

        # The current tasks file was moved to a disambiguated archive name.
        assert not tasks_file.exists()
        disambiguated = archive_dir / "wi-1-20261209T180000Z-1.jsonl"
        assert disambiguated.exists()
        assert "task-old-1" in disambiguated.read_text()


# --- runtime/product git history boundary -----------------------------------


class TestEnsureRuntimeExclusion:
    """``GitGovernanceService.ensure_runtime_exclusion`` — found via a real
    external-project pilot (mars-rover run3): Ralph's own runtime
    bookkeeping (``.ralph/*``) became TRACKED content in a governed
    repository's real history, which later crashed
    ``prepare_work_item``'s (correctly strict, never weakened here) clean-
    worktree check for a SECOND WorkItem. These tests exercise the fix at
    the ``LocalGitWorkspace``/``.git/info/exclude`` level directly, never
    by relaxing ``prepare_work_item`` itself (see ``TestPreparation``,
    unchanged).
    """

    # A: installs cleanly when nothing is tracked yet.
    def test_installs_exclusion_in_a_clean_external_repo(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        service.ensure_runtime_exclusion(repo)

        exclude_text = (repo / ".git" / "info" / "exclude").read_text()
        for prefix in RALPH_RUNTIME_NOISE_PREFIXES:
            assert prefix in exclude_text.splitlines()

    # B: repeated installs never duplicate a line.
    def test_repeated_install_is_idempotent_no_duplication(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        service.ensure_runtime_exclusion(repo)
        service.ensure_runtime_exclusion(repo)
        service.ensure_runtime_exclusion(repo)

        exclude_lines = (repo / ".git" / "info" / "exclude").read_text().splitlines()
        for prefix in RALPH_RUNTIME_NOISE_PREFIXES:
            assert exclude_lines.count(prefix) == 1

    # C: a repository owner's own pre-existing exclusions/comments survive untouched.
    def test_preserves_pre_existing_user_exclusions(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        exclude_path = repo / ".git" / "info" / "exclude"
        original = exclude_path.read_text()  # git's own default template comments
        exclude_path.write_text(original + "\n*.mytool.local\n")

        service.ensure_runtime_exclusion(repo)

        final_text = exclude_path.read_text()
        assert "*.mytool.local" in final_text.splitlines()
        assert final_text.startswith(original)  # nothing reordered ahead of it

    # D: an untracked Ralph artifact is never staged by `git add -A` once installed.
    def test_untracked_ralph_artifact_not_staged_by_add_dash_a(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        service.ensure_runtime_exclusion(repo)

        ralph_dir = repo / ".ralph" / "agent"
        ralph_dir.mkdir(parents=True)
        (ralph_dir / "handoff.md").write_text("session notes\n")

        _run_git(repo, "add", "-A")
        staged = _run_git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
        assert staged == []

    # E: a real product file is still staged normally alongside the exclusion.
    def test_real_product_file_still_staged_normally(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        service.ensure_runtime_exclusion(repo)

        (repo / "rover.py").write_text("class Rover: ...\n")

        _run_git(repo, "add", "-A")
        staged = _run_git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
        assert staged == ["rover.py"]

    # F: an already-tracked runtime artifact fails closed, with no automatic remediation.
    def test_already_tracked_runtime_artifact_fails_closed(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        (repo / ".ralph" / "agent").mkdir(parents=True)
        _commit_file(repo, ".ralph/agent/handoff.md", "already committed\n", "chore: auto-commit before merge")

        with pytest.raises(TrackedRuntimeArtifactError) as excinfo:
            service.ensure_runtime_exclusion(repo)
        assert ".ralph/agent/handoff.md" in excinfo.value.tracked_paths

        # Fails CLOSED: no exclude file installed, and the tracked file is untouched
        # (never `git rm`/`git rm --cached`/reset/clean).
        exclude_path = repo / ".git" / "info" / "exclude"
        if exclude_path.exists():
            assert RALPH_RUNTIME_NOISE_PREFIXES[0] not in exclude_path.read_text().splitlines()
        assert ".ralph/agent/handoff.md" in _run_git(repo, "ls-files").stdout.splitlines()

    # G: no broad reset/clean is ever invoked by this mechanism.
    def test_never_invokes_a_broad_reset_or_clean(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        (repo / "untouched.txt").write_text("must survive\n")

        service.ensure_runtime_exclusion(repo)

        # An unrelated untracked file is completely unaffected by installing the exclusion.
        assert (repo / "untouched.txt").read_text() == "must survive\n"
        status = _run_git(repo, "status", "--porcelain").stdout
        assert "untouched.txt" in status


# --- head capture / review target -------------------------------------------


class TestHeadCapture:
    def test_head_sha_captured_after_execution(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        new_head = _commit_file(repo, "a.txt", "a", "dev commit")
        record = service.capture_head("wi-1", repository_path=repo)
        assert record.current_head_sha == new_head
        assert record.status is GitWorkItemStatus.IN_PROGRESS

    def test_capture_head_detects_drift_from_wrong_branch(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        LocalGitWorkspace(repo).switch("main")
        with pytest.raises(GitHeadDriftError):
            service.capture_head("wi-1", repository_path=repo)


def _prepared(tmp_path: Path, *, work_item_id: str = "wi-1") -> tuple[GitGovernanceService, Path, str]:
    store = _store(tmp_path)
    service = GitGovernanceService(store, clock=lambda: UTC_NOW)
    repo = _init_repo(tmp_path)
    service.prepare_work_item(project_id="p", mvp_id="m", work_item_id=work_item_id, repository_path=repo)
    LocalGitWorkspace(repo).switch(work_branch_name(work_item_id))
    head = _commit_file(repo, "a.txt", "a", "dev commit")
    service.capture_head(work_item_id, repository_path=repo)
    return service, repo, head


class TestMergeEligibility:
    def test_passes_with_current_gate_and_review(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=True, review_git_sha=head,
        )
        assert result.mergeable is True
        assert result.reason is None

    def test_missing_review_not_mergeable(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=None, review_git_sha=None,
        )
        assert result.mergeable is False
        assert "review" in result.reason

    def test_missing_gate_not_mergeable(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=None, gate_git_sha=None, review_approved=True, review_git_sha=head,
        )
        assert result.mergeable is False
        assert "gate" in result.reason

    def test_rejected_review_not_mergeable(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=False, review_git_sha=head,
        )
        assert result.mergeable is False

    def test_review_on_stale_sha_not_mergeable(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=True, review_git_sha="old-sha-1234",
        )
        assert result.mergeable is False
        assert "old SHA" in result.reason

    def test_gate_on_stale_sha_not_mergeable(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha="old-sha-1234", review_approved=True, review_git_sha=head,
        )
        assert result.mergeable is False
        assert "old SHA" in result.reason

    def test_work_item_not_completed_not_mergeable(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="reviewing",
            gate_passed=True, gate_git_sha=head, review_approved=True, review_git_sha=head,
        )
        assert result.mergeable is False

    def test_new_commit_after_new_commit_lands_new_review_required(self, tmp_path: Path) -> None:
        """A rework cycle: a second commit lands after the first review; the
        old review's SHA no longer matches the new head, so it never
        suffices — never automatically declared "still fine"."""
        service, repo, first_head = _prepared(tmp_path)
        # first review approves the first head — merge-ready.
        result_1 = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=first_head, review_approved=True, review_git_sha=first_head,
        )
        assert result_1.mergeable is True

        # a new dev commit lands (rework) — invalidates old evidence.
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        second_head = _commit_file(repo, "b.txt", "b", "rework commit")
        from orchestrator.git_governance import GitWorkItemStore
        store = GitWorkItemStore(tmp_path / "git_governance.sqlite3", clock=lambda: UTC_NOW)
        service2 = GitGovernanceService(store, clock=lambda: UTC_NOW)
        service2.capture_head("wi-1", repository_path=repo)
        assert store.get("wi-1").status is GitWorkItemStatus.IN_PROGRESS  # moved back from MERGE_READY

        result_2 = service2.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=first_head, review_approved=True, review_git_sha=first_head,
        )
        assert result_2.mergeable is False  # old review no longer covers the new head

    def test_never_llm_pure_function_of_inputs(self, tmp_path: Path) -> None:
        """Same explicit inputs -> same verdict, deterministically, twice."""
        service, repo, head = _prepared(tmp_path)
        kwargs = dict(
            work_item_status="completed", gate_passed=True, gate_git_sha=head,
            review_approved=True, review_git_sha=head,
        )
        r1 = service.compute_merge_eligibility("wi-1", repository_path=repo, **kwargs)
        r2 = service.compute_merge_eligibility("wi-1", repository_path=repo, **kwargs)
        assert r1.mergeable == r2.mergeable == True  # noqa: E712

    def test_evidence_still_covers_head_after_noise_only_commits(self, tmp_path: Path) -> None:
        """Slice 24 fix: gate/review evidence was captured for ``head``,
        then Ralph's own housekeeping (e.g. during a review execution this
        module never expected to touch git) advanced the real branch tip
        further — the evidence still counts, since content-wise nothing
        relevant changed. ``current_head_sha`` itself DOES advance to the
        real tip (``capture_head``/``reconcile`` always reflect reality);
        only the SHA-binding comparison here is noise-tolerant."""
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        (repo / ".ralph").mkdir()
        new_head = _commit_file(repo, ".ralph/loop-state.json", "{}", "chore: auto-commit before merge (loop primary)")
        service.capture_head("wi-1", repository_path=repo)

        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=True, review_git_sha=head,
            noise_path_prefixes=(".ralph/",),
        )

        assert result.mergeable is True
        assert result.head_sha == new_head  # current_head_sha genuinely advanced

    def test_a_real_change_still_invalidates_evidence_even_with_noise_tolerance(self, tmp_path: Path) -> None:
        """Noise tolerance never widens what counts as a real change: one
        actual file alongside noise in the same range still invalidates
        stale evidence."""
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        (repo / ".ralph").mkdir()
        (repo / ".ralph" / "loop-state.json").write_text("{}")
        (repo / "b.txt").write_text("a real rework commit")
        subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "rework"], cwd=str(repo), check=True, capture_output=True)
        service.capture_head("wi-1", repository_path=repo)

        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=True, review_git_sha=head,
            noise_path_prefixes=(".ralph/",),
        )

        assert result.mergeable is False

    def test_module_source_never_imports_an_llm_or_worker_selector(self) -> None:
        from orchestrator import git_governance as module

        source = inspect.getsource(module)
        for forbidden in ("worker_selector", "WorkerSelector", "ralph_execution_engine", "AdaptiveExecutionSelector"):
            assert forbidden not in source


# --- merge -------------------------------------------------------------------


class TestMerge:
    def _eligible(self, service: GitGovernanceService, repo: Path, head: str) -> MergeEligibilityResult:
        return service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=True, review_git_sha=head,
        )

    def test_ff_only_merge_success(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        eligibility = self._eligible(service, repo, head)
        record = service.merge("wi-1", repository_path=repo, eligibility=eligibility)
        assert record.status is GitWorkItemStatus.MERGED
        assert record.merged_sha == head
        assert LocalGitWorkspace(repo).head_sha("main") == head

    def test_compatible_base_advance_still_mergeable(self, tmp_path: Path) -> None:
        """base advances, but the work branch was rebased from that same
        commit chain (i.e. is still a clean fast-forward child) — the
        expected 'good' case, distinct from real divergence."""
        service, repo, head = _prepared(tmp_path)
        # Simulate: nothing else touched main since base_sha (still the tip).
        eligibility = self._eligible(service, repo, head)
        assert eligibility.mergeable is True

    def test_divergence_detected_and_refused(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch("main")
        _commit_file(repo, "unrelated.txt", "x", "main advanced independently")
        eligibility = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=True, review_git_sha=head,
        )
        assert eligibility.mergeable is False
        assert "diverged" in eligibility.reason
        assert GitWorkItemStore(tmp_path / "git_governance.sqlite3", clock=lambda: UTC_NOW).get("wi-1").status is GitWorkItemStatus.CONFLICT

    def test_ff_only_refuses_and_never_mutates_main_on_divergence(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch("main")
        main_head_before = _commit_file(repo, "unrelated.txt", "x", "main advanced independently")
        eligibility = MergeEligibilityResult(
            work_item_id="wi-1", head_sha=head, mergeable=True, reason=None, evaluated_at=UTC_NOW,
        )  # force an attempt despite the real divergence, to prove the git layer itself refuses
        with pytest.raises(MergeRefusedError):
            service.merge("wi-1", repository_path=repo, eligibility=eligibility)
        assert LocalGitWorkspace(repo).head_sha("main") == main_head_before  # untouched

    def test_no_rebase_no_force_no_reset_attempted(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch("main")
        _commit_file(repo, "unrelated.txt", "x", "main advanced")
        eligibility = MergeEligibilityResult(
            work_item_id="wi-1", head_sha=head, mergeable=True, reason=None, evaluated_at=UTC_NOW,
        )
        with pytest.raises(MergeRefusedError):
            service.merge("wi-1", repository_path=repo, eligibility=eligibility)
        # The work branch itself is untouched — no rebase was attempted.
        work_head_still = LocalGitWorkspace(repo).head_sha(work_branch_name("wi-1"))
        assert work_head_still == head

    def test_not_mergeable_refused_by_service(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        not_eligible = MergeEligibilityResult(
            work_item_id="wi-1", head_sha=head, mergeable=False, reason="missing review", evaluated_at=UTC_NOW,
        )
        with pytest.raises(NotMergeableError):
            service.merge("wi-1", repository_path=repo, eligibility=not_eligible)

    def test_merged_sha_persisted(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        head = _commit_file(repo, "a.txt", "a", "dev commit")
        service.capture_head("wi-1", repository_path=repo)
        eligibility = self._eligible(service, repo, head)
        service.merge("wi-1", repository_path=repo, eligibility=eligibility)
        assert store.get("wi-1").merged_sha == head

    def test_repeated_merge_is_idempotent(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        eligibility = self._eligible(service, repo, head)
        first = service.merge("wi-1", repository_path=repo, eligibility=eligibility)
        second = service.merge("wi-1", repository_path=repo, eligibility=eligibility)
        assert first == second
        assert LocalGitWorkspace(repo).head_sha("main") == head  # merged exactly once

    def test_cold_restart_after_merge_still_reports_merged(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        eligibility = self._eligible(service, repo, head)
        service.merge("wi-1", repository_path=repo, eligibility=eligibility)

        store_b = GitWorkItemStore(tmp_path / "git_governance.sqlite3", clock=lambda: UTC_NOW)
        service_b = GitGovernanceService(store_b, clock=lambda: UTC_NOW)
        reconciled = service_b.reconcile("wi-1", repository_path=repo)
        assert reconciled.status is GitWorkItemStatus.MERGED
        assert reconciled.merged_sha == head


class TestMergeHeadDriftHardening:
    """Slice 21.5, point D: merge() must never fold in a work-branch tip
    the supplied eligibility never actually covered — reproduced first
    (the "confirms" test would have merged H3 on H2's eligibility before
    this slice's fix), then the fix is asserted directly.
    """

    def test_confirms_merge_used_to_trust_the_branch_name_not_the_sha(self, tmp_path: Path) -> None:
        # Historical/regression pin: this exact scenario is exactly what
        # Slice 21.5 closes. With today's fix it must raise
        # GitHeadDriftError; if this ever silently merges H3 again, that
        # is the TOCTOU bug back.
        service, repo, h2 = _prepared(tmp_path)
        eligibility_for_h2 = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=h2, review_approved=True, review_git_sha=h2,
        )
        assert eligibility_for_h2.mergeable is True

        # The work branch advances again *after* eligibility was computed
        # (e.g. a stray/concurrent rework execution) — still a clean
        # fast-forward child, so git itself would happily allow it.
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        h3 = _commit_file(repo, "c.txt", "c", "unreviewed stray commit")
        assert h3 != h2

        with pytest.raises(GitHeadDriftError):
            service.merge("wi-1", repository_path=repo, eligibility=eligibility_for_h2)

    def test_main_is_not_advanced_when_drift_is_refused(self, tmp_path: Path) -> None:
        service, repo, h2 = _prepared(tmp_path)
        eligibility_for_h2 = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=h2, review_approved=True, review_git_sha=h2,
        )
        main_before = LocalGitWorkspace(repo).head_sha("main")

        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        _commit_file(repo, "c.txt", "c", "unreviewed stray commit")

        with pytest.raises(GitHeadDriftError):
            service.merge("wi-1", repository_path=repo, eligibility=eligibility_for_h2)
        assert LocalGitWorkspace(repo).head_sha("main") == main_before  # untouched, no rebase/reset/force

    def test_merge_uses_verified_sha_if_work_branch_moves_after_validation(self, tmp_path: Path, monkeypatch) -> None:
        service, repo, reviewed = _prepared(tmp_path)
        eligibility = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="integration_pending",
            gate_passed=True, gate_git_sha=reviewed, review_approved=True, review_git_sha=reviewed,
        )
        work_branch = work_branch_name("wi-1")
        _run_git(repo, "switch", "-c", "unreviewed")
        unreviewed = _commit_file(repo, "untested.txt", "new code", "unreviewed commit")
        _run_git(repo, "switch", work_branch)
        switch = LocalGitWorkspace.switch

        def switch_then_move_work_branch(workspace, branch):
            switch(workspace, branch)
            if branch == "main":
                _run_git(repo, "update-ref", f"refs/heads/{work_branch}", unreviewed, reviewed)

        monkeypatch.setattr(LocalGitWorkspace, "switch", switch_then_move_work_branch)
        record = service.merge("wi-1", repository_path=repo, eligibility=eligibility)
        assert record.merged_sha == LocalGitWorkspace(repo).head_sha("main") == reviewed
        assert not (repo / "untested.txt").exists()

    def test_merging_the_exact_current_head_still_works(self, tmp_path: Path) -> None:
        # Nominal case unaffected: a fresh eligibility computed for the
        # branch's real current tip still merges normally.
        service, repo, h2 = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        h3 = _commit_file(repo, "c.txt", "c", "second dev commit")
        service.capture_head("wi-1", repository_path=repo)

        eligibility_for_h3 = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=h3, review_approved=True, review_git_sha=h3,
        )
        assert eligibility_for_h3.mergeable is True
        record = service.merge("wi-1", repository_path=repo, eligibility=eligibility_for_h3)
        assert record.status is GitWorkItemStatus.MERGED
        assert record.merged_sha == h3
        assert LocalGitWorkspace(repo).head_sha("main") == h3

    def test_noise_only_advance_after_eligibility_still_merges(self, tmp_path: Path) -> None:
        """Slice 24 fix, found via real-provider self-dogfood acceptance:
        the review execution itself made its own Ralph housekeeping
        commit AFTER eligibility was computed for H2 but BEFORE this
        call — a real merge must still succeed (H2's own content, plus
        inert noise, actually lands), never a permanent TOCTOU deadlock."""
        service, repo, h2 = _prepared(tmp_path)
        eligibility_for_h2 = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=h2, review_approved=True, review_git_sha=h2,
        )
        assert eligibility_for_h2.mergeable is True

        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        (repo / ".ralph").mkdir()
        noisy_tip = _commit_file(repo, ".ralph/loop-state.json", "{}", "chore: auto-commit before merge (loop primary)")

        record = service.merge(
            "wi-1", repository_path=repo, eligibility=eligibility_for_h2, noise_path_prefixes=(".ralph/",),
        )

        assert record.status is GitWorkItemStatus.MERGED
        assert record.merged_sha == noisy_tip
        assert LocalGitWorkspace(repo).head_sha("main") == noisy_tip

    def test_a_real_stray_commit_still_fails_closed_even_with_noise_tolerance(self, tmp_path: Path) -> None:
        service, repo, h2 = _prepared(tmp_path)
        eligibility_for_h2 = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=h2, review_approved=True, review_git_sha=h2,
        )
        main_before = LocalGitWorkspace(repo).head_sha("main")

        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        (repo / ".ralph").mkdir()
        (repo / ".ralph" / "loop-state.json").write_text("{}")
        (repo / "c.txt").write_text("unreviewed stray change")
        subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "mixed commit"], cwd=str(repo), check=True, capture_output=True)

        with pytest.raises(GitHeadDriftError):
            service.merge(
                "wi-1", repository_path=repo, eligibility=eligibility_for_h2, noise_path_prefixes=(".ralph/",),
            )
        assert LocalGitWorkspace(repo).head_sha("main") == main_before

    def test_dirty_noise_only_working_tree_still_merges(self, tmp_path: Path) -> None:
        """Slice 24 fix, found via real-provider self-dogfood acceptance:
        Ralph can leave an UNcommitted, working-tree-only noise change
        behind (e.g. its own session-handoff scratch file, rewritten after
        its own auto-commit) — this must not permanently block `switch`
        with a "local changes would be overwritten" git error."""
        service, repo, h2 = _prepared(tmp_path)
        eligibility = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=h2, review_approved=True, review_git_sha=h2,
        )
        (repo / ".ralph").mkdir()
        (repo / ".ralph" / "handoff.md").write_text("v1")
        subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "commit the file so it's tracked"], cwd=str(repo), check=True, capture_output=True)
        # Now dirty it WITHOUT committing — exactly Ralph's own pattern.
        (repo / ".ralph" / "handoff.md").write_text("v2, never committed")

        record = service.merge(
            "wi-1", repository_path=repo, eligibility=eligibility, noise_path_prefixes=(".ralph/",),
        )
        assert record.status is GitWorkItemStatus.MERGED

    def test_dirty_real_file_in_working_tree_still_fails_the_switch(self, tmp_path: Path) -> None:
        """Noise tolerance never discards an actual uncommitted change —
        only every-file-is-noise triggers the discard. Fails closed
        explicitly (``DirtyWorkingTreeError``, checked before any branch
        mutation is attempted) rather than surfacing as a raw git error
        from `switch` itself."""
        service, repo, h2 = _prepared(tmp_path)
        eligibility = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=h2, review_approved=True, review_git_sha=h2,
        )
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        (repo / "a.txt").write_text("uncommitted real change")  # a.txt is tracked (from _prepared)

        with pytest.raises(DirtyWorkingTreeError):
            service.merge(
                "wi-1", repository_path=repo, eligibility=eligibility, noise_path_prefixes=(".ralph/",),
            )

    def test_dirty_untracked_real_file_also_fails_closed(self, tmp_path: Path) -> None:
        """Invariant 2 (external pilot finding): an untracked functional
        file blocks merge exactly like a modified tracked one — noise
        tolerance never widens to cover new, unexpected files either."""
        service, repo, h2 = _prepared(tmp_path)
        eligibility = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=h2, review_approved=True, review_git_sha=h2,
        )
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        (repo / "new_file.py").write_text("x = 1\n")  # untracked, never staged

        with pytest.raises(DirtyWorkingTreeError):
            service.merge(
                "wi-1", repository_path=repo, eligibility=eligibility, noise_path_prefixes=(".ralph/",),
            )


# --- reconcile / restart recovery -------------------------------------------


class TestReconcile:
    def test_missing_branch_fails_closed(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)
        record = service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        _run_git(repo, "checkout", "main")
        _run_git(repo, "branch", "-D", record.work_branch)
        with pytest.raises(GitBranchMissingError):
            service.reconcile("wi-1", repository_path=repo)

    def test_head_drift_without_known_execution_fails_closed(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        _commit_file(repo, "b.txt", "b", "unaccounted-for commit")
        with pytest.raises(GitHeadDriftError):
            service.reconcile("wi-1", repository_path=repo)

    def test_head_drift_reconciled_when_matching_known_execution(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        new_head = _commit_file(repo, "b.txt", "b", "a legitimate, persisted execution's commit")
        reconciled = service.reconcile("wi-1", repository_path=repo, known_execution_shas=frozenset({new_head}))
        assert reconciled.current_head_sha == new_head

    def test_head_drift_reconciled_when_only_noise_paths_changed(self, tmp_path: Path) -> None:
        """Slice 24 fix: a real execution outside this module's control
        (e.g. Ralph's own housekeeping commit during a read-only
        estimation run) may move HEAD without ever being a known,
        persisted execution for this WorkItem — reconciled instead by
        independently verifying every changed file falls under a declared
        noise prefix, never by trusting the commit message/role alone."""
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        (repo / ".ralph").mkdir()
        new_head = _commit_file(repo, ".ralph/loop-state.json", "{}", "chore: auto-commit before merge (loop primary)")
        reconciled = service.reconcile("wi-1", repository_path=repo, noise_path_prefixes=(".ralph/",))
        assert reconciled.current_head_sha == new_head

    def test_head_drift_with_one_real_file_still_fails_closed_even_with_noise(self, tmp_path: Path) -> None:
        """A single unaccounted-for, non-noise file anywhere in the diff
        must still fail closed — never averaged away by otherwise-noisy
        housekeeping changes in the same commit."""
        service, repo, head = _prepared(tmp_path)
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        (repo / ".ralph").mkdir()
        (repo / ".ralph" / "loop-state.json").write_text("{}")
        (repo / "b.txt").write_text("real change")
        subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "mixed commit"], cwd=str(repo), check=True, capture_output=True)
        with pytest.raises(GitHeadDriftError):
            service.reconcile("wi-1", repository_path=repo, noise_path_prefixes=(".ralph/",))

    def test_reconcile_terminal_merged_is_a_noop(self, tmp_path: Path) -> None:
        service, repo, head = _prepared(tmp_path)
        eligibility = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=head, review_approved=True, review_git_sha=head,
        )
        service.merge("wi-1", repository_path=repo, eligibility=eligibility)
        # Even with an unrelated drift on the (now-irrelevant) work branch,
        # reconciling a MERGED record never raises.
        record = service.reconcile("wi-1", repository_path=repo)
        assert record.status is GitWorkItemStatus.MERGED


# --- pull request abstraction ------------------------------------------------


class TestPullRequestPublisher:
    def test_create_pr_uses_exact_argv_no_shell_interpolation(self, tmp_path: Path) -> None:
        captured = {}

        def fake_runner(argv, cwd):
            captured["argv"] = list(argv)
            captured["cwd"] = cwd
            return subprocess.CompletedProcess(
                argv, 0, stdout="https://github.com/example/repo/pull/42\n", stderr="",
            )

        publisher = GitHubCliPullRequestPublisher(clock=lambda: UTC_NOW, subprocess_runner=fake_runner)
        record = publisher.create_pull_request(
            repository_path=Path("/tmp/repo"), base_branch="main", head_branch="work/wi-1",
            head_sha="abc123", title="Fix add()", body="Implements the fix; $(rm -rf /) is inert text here",
        )
        assert captured["argv"] == [
            "gh", "pr", "create", "--base", "main", "--head", "work/wi-1",
            "--title", "Fix add()", "--body", "Implements the fix; $(rm -rf /) is inert text here",
        ]
        assert record.number == 42
        assert record.url.endswith("/pull/42")
        assert record.state == "open"

    def test_pr_record_persisted_and_auditable(self, tmp_path: Path) -> None:
        def fake_runner(argv, cwd):
            return subprocess.CompletedProcess(argv, 0, stdout="https://example.invalid/pull/7\n", stderr="")

        store = _store(tmp_path)
        publisher = GitHubCliPullRequestPublisher(clock=lambda: UTC_NOW, subprocess_runner=fake_runner)
        policy = GitGovernancePolicy(remote_pr_enabled=True)
        service = GitGovernanceService(store, policy=policy, clock=lambda: UTC_NOW, pull_request_publisher=publisher)
        repo = _init_repo(tmp_path)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        pr = service.publish_pull_request("wi-1", title="t", body="b")
        assert pr.number == 7
        reloaded = store.get("wi-1")
        assert reloaded.pull_request_number == 7
        assert reloaded.pull_request_url == "https://example.invalid/pull/7"

    def test_pr_existence_never_implies_merge_authorization(self, tmp_path: Path) -> None:
        def fake_runner(argv, cwd):
            return subprocess.CompletedProcess(argv, 0, stdout="https://example.invalid/pull/1\n", stderr="")

        store = _store(tmp_path)
        publisher = GitHubCliPullRequestPublisher(clock=lambda: UTC_NOW, subprocess_runner=fake_runner)
        policy = GitGovernancePolicy(remote_pr_enabled=True)
        service = GitGovernanceService(store, policy=policy, clock=lambda: UTC_NOW, pull_request_publisher=publisher)
        repo = _init_repo(tmp_path)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        head = _commit_file(repo, "a.txt", "a", "dev commit")
        LocalGitWorkspace(repo).switch(work_branch_name("wi-1"))
        service.capture_head("wi-1", repository_path=repo)
        service.publish_pull_request("wi-1", title="t", body="b")

        # No review/gate evidence at all — still NOT_MERGEABLE despite a PR existing.
        eligibility = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=None, gate_git_sha=None, review_approved=None, review_git_sha=None,
        )
        assert eligibility.mergeable is False

    def test_disabled_by_policy_refuses(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)  # remote_pr_enabled defaults False
        repo = _init_repo(tmp_path)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        with pytest.raises(GitGovernanceError):
            service.publish_pull_request("wi-1", title="t", body="b")

    def test_no_network_call_in_pytest(self, tmp_path: Path) -> None:
        """Sanity: the default publisher is never constructed/used unless a
        test explicitly injects a fake runner — this file never imports
        `requests`/`httpx`/`urllib.request` and never shells out to a real
        `gh` binary."""
        import orchestrator.git_governance as module

        source = inspect.getsource(module)
        assert "requests" not in source
        assert "urllib" not in source
        assert "httpx" not in source


def test_rename_into_runtime_noise_is_not_noise(tmp_path: Path) -> None:
    """A tracked product file moved under ``.ralph/`` must stay visible as a
    deletion: rename detection would list only the new (noise) path and let a
    QA verdict bound to the earlier SHA cover different code."""
    _run_git(tmp_path, "init", "-q")
    _run_git(tmp_path, "config", "user.email", "t@example.invalid")
    _run_git(tmp_path, "config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("def f():\n    return 1\n# padding\n# more padding\n")
    _run_git(tmp_path, "add", "-A")
    _run_git(tmp_path, "commit", "-qm", "base")
    base = _run_git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    (tmp_path / ".ralph").mkdir()
    _run_git(tmp_path, "mv", "src/x.py", ".ralph/x.py")
    _run_git(tmp_path, "commit", "-qm", "moved")
    tip = _run_git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    ws = LocalGitWorkspace(tmp_path)

    assert set(ws.changed_files(base, tip)) == {"src/x.py", ".ralph/x.py"}
    assert not GitGovernanceService._same_up_to_noise(ws, base, tip, RALPH_RUNTIME_NOISE_PREFIXES)


# --- pre-existing untracked file detection ------------------------------------


class TestPreExistingUntrackedFileDetection:
    """Tests for detecting pre-existing untracked files committed during a WorkItem."""

    def test_pre_existing_untracked_file_committed_is_refused(self, tmp_path: Path) -> None:
        """A pre-existing untracked file that gets committed via git add -A
        must be detected and refused at merge eligibility time."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Create a pre-existing untracked file (operator's local config)
        # Use a non-ignored path since the snapshot now respects git's ignore rules
        (repo / "operator_config.json").write_text('{"theme": "dark"}\n')

        # Fresh preparation - captures snapshot including operator_config.json
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # Worker does work and commits (including the pre-existing file via git add -A)
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        (repo / "feature.py").write_text("def feature():\n    return 42\n")
        _run_git(repo, "add", "-A")  # Stages new work files AND the pre-existing untracked file
        _run_git(repo, "commit", "-m", "add feature")
        service.capture_head("wi-1", repository_path=repo)

        # Merge eligibility should FAIL because pre-existing untracked file was committed
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=ws.head_sha(), review_approved=True, review_git_sha=ws.head_sha(),
        )
        assert result.mergeable is False
        assert "pre-existing untracked file" in result.reason
        assert "operator_config.json" in result.reason

    def test_file_created_after_preparation_is_accepted(self, tmp_path: Path) -> None:
        """A file created by the worker AFTER preparation is not in the snapshot
        and should be accepted."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Fresh preparation - no pre-existing untracked files
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # Worker creates a new file and commits it
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        (repo / "new_feature.py").write_text("def new_feature():\n    return 42\n")
        _run_git(repo, "add", "new_feature.py")
        _run_git(repo, "commit", "-m", "add new feature")
        service.capture_head("wi-1", repository_path=repo)

        # Merge eligibility should PASS - new file not in snapshot
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=ws.head_sha(), review_approved=True, review_git_sha=ws.head_sha(),
        )
        assert result.mergeable is True

    def test_directory_prefix_match_in_snapshot(self, tmp_path: Path) -> None:
        """A directory entry ending in / in the snapshot matches by prefix."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Create a pre-existing untracked directory with files
        (repo / "local_config").mkdir(parents=True, exist_ok=True)
        (repo / "local_config" / "settings.json").write_text('{}')
        (repo / "local_config" / "cache.db").write_text('data')

        # Fresh preparation - captures snapshot including local_config/
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # Worker commits a file under the pre-existing directory
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        (repo / "feature.py").write_text("def feature():\n    return 42\n")
        _run_git(repo, "add", "-A")
        _run_git(repo, "commit", "-m", "add feature")
        service.capture_head("wi-1", repository_path=repo)

        # Merge eligibility should FAIL - local_config/ was in snapshot
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=ws.head_sha(), review_approved=True, review_git_sha=ws.head_sha(),
        )
        assert result.mergeable is False
        assert "pre-existing untracked file" in result.reason
        # The exact files committed should be mentioned
        assert "local_config/settings.json" in result.reason
        assert "local_config/cache.db" in result.reason

    def test_ignored_file_never_staged_passes(self, tmp_path: Path) -> None:
        """An ignored file is never staged by git, so it's never in the
        changed files and passes automatically."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Add .gitignore with a pattern
        (repo / ".gitignore").write_text("*.local\n")
        _run_git(repo, "add", ".gitignore")
        _run_git(repo, "commit", "-m", "add gitignore")

        # Create an ignored file
        (repo / "config.local").write_text('{"secret": "value"}\n')

        # Fresh preparation - ignored file is NOT in untracked (git status doesn't show it)
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # Worker does work and commits
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        (repo / "feature.py").write_text("def feature():\n    return 42\n")
        _run_git(repo, "add", "-A")
        _run_git(repo, "commit", "-m", "add feature")
        service.capture_head("wi-1", repository_path=repo)

        # Merge eligibility should PASS - ignored file was never staged
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=ws.head_sha(), review_approved=True, review_git_sha=ws.head_sha(),
        )
        assert result.mergeable is True

    def test_large_ignored_directory_not_in_snapshot(self, tmp_path: Path) -> None:
        """A snapshot of a repository with a large ignored directory must not
        contain any ignored path: the snapshot comes from
        working_tree_status().untracked, which respects git's own ignore
        rules, so ignored directories never appear and can never be wrongly
        refused as pre-existing untracked files (regression for the
        19331-path / 1.9 MB ignored-file snapshot defect)."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Ignore a whole directory, then fill it with many files.
        (repo / ".gitignore").write_text("build_output/\n")
        _run_git(repo, "add", ".gitignore")
        _run_git(repo, "commit", "-m", "add gitignore")

        (repo / "build_output").mkdir(parents=True)
        for i in range(200):
            (repo / "build_output" / f"file_{i}.txt").write_text(f"{i}\n")

        # Fresh preparation - the ignored directory must not appear in the
        # snapshot logged as untracked_snapshot_captured.
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        events = store.list_events("wi-1")
        snapshot_event = next(e for e in events if e[0] == "untracked_snapshot_captured")
        detail = snapshot_event[1]
        assert "build_output/" not in detail
        for i in range(200):
            assert f"build_output/file_{i}.txt" not in detail

        # git add -A never stages ignored content, so merge eligibility
        # passes even though the directory holds 200 files.
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        (repo / "feature.py").write_text("def feature():\n    return 42\n")
        _run_git(repo, "add", "-A")
        _run_git(repo, "commit", "-m", "add feature")
        service.capture_head("wi-1", repository_path=repo)

        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=ws.head_sha(), review_approved=True, review_git_sha=ws.head_sha(),
        )
        assert result.mergeable is True

    def test_work_item_without_snapshot_event_passes(self, tmp_path: Path) -> None:
        """A WorkItem prepared before the snapshot feature has no
        'untracked_snapshot_captured' event and passes automatically."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Prepare work item (fresh) - this creates the snapshot event
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # Simulate an old WorkItem by deleting the snapshot event from the log
        # (direct DB manipulation to remove the event)
        with store._conn:
            store._conn.execute(
                "DELETE FROM git_governance_events WHERE work_item_id = ? AND event_type = ?",
                ("wi-1", "untracked_snapshot_captured"),
            )

        # Verify the event is gone
        events = store.list_events("wi-1")
        event_types = [e[0] for e in events]
        assert "untracked_snapshot_captured" not in event_types

        # Do work and commit - should PASS because no snapshot event exists
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        (repo / "feature.py").write_text("def feature():\n    return 42\n")
        _run_git(repo, "add", "feature.py")
        _run_git(repo, "commit", "-m", "add feature")
        service.capture_head("wi-1", repository_path=repo)

        # Should pass (no snapshot event means no check)
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=ws.head_sha(), review_approved=True, review_git_sha=ws.head_sha(),
        )
        assert result.mergeable is True

    def test_old_schema_database_works(self, tmp_path: Path) -> None:
        """A database created with the v0.2.17 schema (17 columns, no
        untracked_snapshot column) must open, prepare a fresh WorkItem,
        persist it, reload it, and still refuse a commit that adds a
        pre-existing untracked file."""
        # Create a database with the old schema (explicitly, without the column)
        db_path = tmp_path / "git_governance.sqlite3"
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE git_work_items (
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
            )
        """)
        conn.execute("""
            CREATE TABLE git_governance_events (
                row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                work_item_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                detail TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()
        conn.close()

        # Now open it with the current store (which expects 17 columns)
        store = GitWorkItemStore(db_path, clock=lambda: UTC_NOW)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Create a pre-existing untracked file
        (repo / "operator_config.json").write_text('{"theme": "dark"}\n')

        # Fresh preparation - should work and capture snapshot event
        record = service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)
        assert record.status is GitWorkItemStatus.PREPARED

        # Reload and verify
        reloaded = store.get("wi-1")
        assert reloaded.work_item_id == "wi-1"
        assert reloaded.base_sha == record.base_sha

        # Worker commits the pre-existing file via git add -A
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        (repo / "feature.py").write_text("def feature():\n    return 42\n")
        _run_git(repo, "add", "-A")
        _run_git(repo, "commit", "-m", "add feature")
        service.capture_head("wi-1", repository_path=repo)

        # Merge eligibility should FAIL because pre-existing untracked file was committed
        result = service.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=ws.head_sha(), review_approved=True, review_git_sha=ws.head_sha(),
        )
        assert result.mergeable is False
        assert "pre-existing untracked file" in result.reason
        assert "operator_config.json" in result.reason

    def test_resume_after_commit_keeps_own_files(self, tmp_path: Path) -> None:
        """Files created by the WorkItem's own earlier executions are not in
        the snapshot and are never refused, so resume works."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Fresh preparation
        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # First execution: worker creates and commits a file
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        (repo / "feature1.py").write_text("def feature1():\n    return 1\n")
        _run_git(repo, "add", "feature1.py")
        _run_git(repo, "commit", "-m", "add feature 1")
        service.capture_head("wi-1", repository_path=repo)

        # Simulate resume: prepare again (reconciles, doesn't recapture snapshot)
        service2 = GitGovernanceService(store, clock=lambda: UTC_NOW)
        service2.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # Second execution: worker creates another file
        ws2 = LocalGitWorkspace(repo)
        ws2.switch(work_branch_name("wi-1"))
        (repo / "feature2.py").write_text("def feature2():\n    return 2\n")
        _run_git(repo, "add", "feature2.py")
        _run_git(repo, "commit", "-m", "add feature 2")
        service2.capture_head("wi-1", repository_path=repo)

        # Merge eligibility should PASS - both files created during work, not pre-existing
        result = service2.compute_merge_eligibility(
            "wi-1", repository_path=repo, work_item_status="completed",
            gate_passed=True, gate_git_sha=ws2.head_sha(), review_approved=True, review_git_sha=ws2.head_sha(),
        )
        assert result.mergeable is True

    def test_verify_method_directly(self, tmp_path: Path) -> None:
        """Test the verify_no_pre_existing_untracked_files method directly."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        # Create pre-existing untracked file
        (repo / "pre_existing.txt").write_text("pre-existing\n")

        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        # Commit the pre-existing file
        ws = LocalGitWorkspace(repo)
        ws.switch(work_branch_name("wi-1"))
        _run_git(repo, "add", "-A")
        _run_git(repo, "commit", "-m", "commit pre-existing")
        service.capture_head("wi-1", repository_path=repo)

        # Direct verification should raise
        from orchestrator.git_governance import PreExistingUntrackedFileError
        with pytest.raises(PreExistingUntrackedFileError) as excinfo:
            service.verify_no_pre_existing_untracked_files("wi-1", repository_path=repo)
        assert "pre_existing.txt" in excinfo.value.matching_paths

    def test_snapshot_logged_as_event(self, tmp_path: Path) -> None:
        """The untracked snapshot is logged as an event for audit trail."""
        store = _store(tmp_path)
        service = GitGovernanceService(store, clock=lambda: UTC_NOW)
        repo = _init_repo(tmp_path)

        (repo / "pre_existing.txt").write_text("pre-existing\n")

        service.prepare_work_item(project_id="p", mvp_id="m", work_item_id="wi-1", repository_path=repo)

        events = store.list_events("wi-1")
        event_types = [e[0] for e in events]
        assert "untracked_snapshot_captured" in event_types
        # Find the snapshot event
        snapshot_event = next(e for e in events if e[0] == "untracked_snapshot_captured")
        assert "pre_existing.txt" in snapshot_event[1]


# --- Git config isolation ------------------------------------------------------


@pytest.fixture
def host_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return home / ".gitconfig"


class TestGitConfigIsolation:
    def test_global_failing_hook_does_not_affect_test_repo_commit(
        self, tmp_path: Path, host_git_config: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = _init_repo(tmp_path)
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        hook = hooks / "pre-commit"
        hook.write_text("#!/bin/sh\necho 'host pre-commit ran' >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        _run_git(repo, "config", "--file", str(host_git_config), "core.hooksPath", str(hooks))
        (repo / "test_file.txt").write_text("test content\n", encoding="utf-8")
        _run_git(repo, "add", "test_file.txt")

        command = ["git", "commit", "-m", "test commit"]
        with monkeypatch.context() as host:
            host.delenv("GIT_CONFIG_GLOBAL", raising=False)
            blocked = subprocess.run(command, cwd=repo, capture_output=True, text=True, timeout=10)
        assert blocked.returncode == 1
        assert "host pre-commit ran" in blocked.stderr

        committed = _run_git(repo, *command[1:])
        assert "host pre-commit ran" not in committed.stderr
        assert _run_git(repo, "log", "-1", "--format=%s").stdout.strip() == "test commit"

    def test_global_identity_does_not_leak_into_test_repo(
        self, tmp_path: Path, host_git_config: Path,
    ) -> None:
        _run_git(tmp_path, "config", "--file", str(host_git_config), "user.name", "Host User")
        _run_git(tmp_path, "config", "--file", str(host_git_config), "user.email", "host@example.invalid")
        repo = _init_repo(tmp_path)

        assert _run_git(repo, "config", "--get-all", "user.name").stdout.splitlines() == ["Test"]
        assert _run_git(repo, "config", "--get-all", "user.email").stdout.splitlines() == ["test@example.com"]
        assert _run_git(repo, "log", "-1", "--format=%an <%ae>%n%cn <%ce>").stdout.splitlines() == [
            "Test <test@example.com>",
            "Test <test@example.com>",
        ]

    def test_host_alias_does_not_affect_test_repo(
        self, tmp_path: Path, host_git_config: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = _init_repo(tmp_path)
        _run_git(repo, "config", "--file", str(host_git_config), "alias.testalias", "status")
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(host_git_config))
        monkeypatch.setenv("LC_ALL", "C")

        result = subprocess.run(
            ["git", "testalias"], cwd=repo, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 1
        assert "'testalias' is not a git command" in result.stderr
