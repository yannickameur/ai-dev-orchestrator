"""Tests for WorkItem Flow — the only WorkItem execution pipeline
MVPManager implements: DEV A -> DEV B corrective review -> a single,
deterministic QA phase -> merge -> tag. No complexity estimation, no
isolated QA Test Authoring/promotion, no separate read-only Review, no
separate Final QA phase.

Uses real, temporary git repositories so branch/SHA/tag bookkeeping is
exercised for real (see also ``test_git_governance.py``, which tests
``GitGovernanceService``'s own primitives, e.g. branch-reuse idempotency,
independently of MVPManager). The QA engine is a small, scriptable fake
satisfying only the ``QAEngine`` Protocol (``.run(request) -> QAResult``)
— deterministic, no LLM/Ralph execution involved in QA at all in this
workflow.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orchestrator.engine_events import EngineEvent
from orchestrator.execution_store import ExecutionRecord, ExecutionStatus, ExecutionStore
from orchestrator.git_governance import (
    DirtyWorkingTreeError,
    GitGovernancePolicy,
    GitGovernanceService,
    GitHeadDriftError,
    GitWorkItemStatus,
    GitWorkItemStore,
    LocalGitWorkspace,
    PendingMergeBlockedError,
)
from orchestrator.handoff import HandoffStore
from orchestrator.internal_qa_engine import InternalQAEngine
from orchestrator.mvp_manager import (
    DEFAULT_TIMEOUT_SECONDS, MVPManager, MVPManagerError, _build_dev_instructions, _build_mvp_context_block,
    _build_dev_b_instructions,
)
from orchestrator.project_state import MVPStatus, ProjectStateStore, WorkItemStatus
from orchestrator.qa import (
    VALIDATION_ENVIRONMENT_CHANGED,
    FailureClassification,
    QAEvidenceManifest,
    QAPhase,
    QAPolicy,
    QARunStatus,
    QARunStore,
    QAResult,
    QAVerdictStatus,
    new_qa_run,
)
from orchestrator.recovery import RecoveryCoordinator
from orchestrator.ralph_execution_engine import ExecutionResult
from orchestrator.stop_cause import StopCause
from orchestrator.validation import (
    QualityGateRunner,
    ValidationCommand,
    ValidationEnvironmentEvidence,
    ValidationKind,
    ValidationResult,
    ValidationStatus,
    ValidationStore,
)
from orchestrator.wait import WaitStore
from orchestrator.worker_health import WorkerHealth
from orchestrator.worker_selector import (
    NoEligibleWorkerError,
    ProviderSelectionDiagnostic,
    Worker,
    WorkerSelectionRequest,
)

UTC_NOW = datetime(2026, 9, 16, 22, 0, tzinfo=timezone.utc)


# --- git repo helpers -------------------------------------------------------


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result


def _checked_out_branch(repo: Path) -> str:
    return _run_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "workspace"
    repo.mkdir()
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hello\n")
    (repo / "ROADMAP.md").write_text("# Roadmap\n")
    _run_git(repo, "add", "README.md", "ROADMAP.md")
    _run_git(repo, "commit", "-m", "initial commit")
    return repo


# The composed objective AIDO Code stores: initial_prompt, milestone objective, sources.
MVP_OBJECTIVE = (
    "PROJECT-RULE: never push and never publish a release.\n\n"
    "--- Current milestone objective (ROADMAP.md, m9) ---\nMILESTONE-GOAL: add a status command\n\n"
    "--- Declared sources (ROADMAP.md, ## Sources) ---\nresources/spec.md"
)


def _stores(tmp_path: Path, repo: Path):
    project_store = ProjectStateStore(tmp_path / "project.sqlite3", clock=lambda: UTC_NOW)
    handoff_store = HandoffStore(tmp_path / "handoff.sqlite3", clock=lambda: UTC_NOW)
    project_store.create_project(project_id="proj-1", name="Demo", workspace=repo)
    project_store.create_mvp(
        mvp_id="mvp-1", project_id="proj-1", objective=MVP_OBJECTIVE,
        acceptance_criteria=("MILESTONE-CRITERION: the CLI prints a status line",),
    )
    return project_store, handoff_store


def _git_service(tmp_path: Path, *, policy: GitGovernancePolicy | None = None) -> tuple[GitGovernanceService, GitWorkItemStore]:
    store = GitWorkItemStore(tmp_path / "git_governance.sqlite3", clock=lambda: UTC_NOW)
    service = GitGovernanceService(
        store, policy=policy or GitGovernancePolicy(auto_merge=True, require_review=False, require_required_gates=False),
        clock=lambda: UTC_NOW, id_factory=_counting_id_factory(),
    )
    return service, store


def _counting_id_factory():
    counter = {"n": 0}

    def id_factory() -> str:
        counter["n"] += 1
        return f"id-{counter['n']}"

    return id_factory


def _worker(worker_id: str, *, provider: str = "anthropic", backend: str = "claude_code", priority: int = 0) -> Worker:
    return Worker.with_single_profile(
        worker_id=worker_id, display_name=worker_id.title(), provider=provider, backend=backend,
        model=f"m-{worker_id}", capabilities=frozenset({"developer"}), priority=priority,
    )


class ScriptedWorkerSelector:
    """A minimal, ordered script of outcomes (a ``Worker`` or an
    ``Exception`` instance to raise) — no quota/provider machinery, used
    only for the wait/resume tests where exact control over "who is
    eligible on which call" matters."""

    def __init__(self, script: list) -> None:
        self._script = list(script)
        self.requests: list = []
        self.successes: list[tuple[str, str]] = []

    async def select(self, request):
        self.requests.append(request)
        outcome = self._script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def record_success(self, worker_id: str, provider: str, model: str) -> None:
        self.successes.append((provider, model))


def _real_worker_selector(workers: list[Worker], *, worker_health: WorkerHealth | None = None):
    from orchestrator.providers.adapter import ProviderAdapter
    from orchestrator.providers.contracts import ProviderAvailability, ProviderState
    from orchestrator.quota_manager import QuotaManager, QuotaPolicy
    from orchestrator.worker_selector import WorkerSelector

    class _AlwaysAvailableAdapter(ProviderAdapter):
        def __init__(self, provider: str) -> None:
            self._provider = provider

        async def probe(self) -> ProviderState:
            return ProviderState(
                provider=self._provider,
                availability=ProviderAvailability(available=True, observed_at=UTC_NOW, reason=None),
                observed_at=UTC_NOW,
            )

    manager = QuotaManager(
        {"anthropic": _AlwaysAvailableAdapter("anthropic"), "openai": _AlwaysAvailableAdapter("openai")},
        QuotaPolicy(state_ttl=timedelta(hours=1)), clock=lambda: UTC_NOW,
    )
    return WorkerSelector(workers, manager, worker_health=worker_health)


def _real_worker_selector_with_unavailable(workers: list[Worker], *, unavailable_provider: str):
    """Same real ``WorkerSelector``/``QuotaManager`` wiring as
    ``_real_worker_selector``, except ``unavailable_provider`` reports
    QUOTA_EXHAUSTED (with a known ``reset_at``, like a real probe would).
    Used to prove the worker-pool fallback (>= 2 independent workers per
    participating provider, 2026-09-17 product decision): DEV B selection
    must fall back to a second worker on the *other*, still-available
    provider-mate rather than ever waiting while an eligible worker
    exists — see ROADMAP.md, "Worker pool"."""
    from orchestrator.providers.adapter import ProviderAdapter
    from orchestrator.providers.contracts import (
        ProviderAvailability,
        ProviderState,
        QuotaWindow,
        UnavailabilityReason,
    )
    from orchestrator.quota_manager import QuotaManager, QuotaPolicy
    from orchestrator.worker_selector import WorkerSelector

    class _FixedAdapter(ProviderAdapter):
        def __init__(self, provider: str, *, available: bool) -> None:
            self._provider = provider
            self._available = available

        async def probe(self) -> ProviderState:
            if self._available:
                return ProviderState(
                    provider=self._provider,
                    availability=ProviderAvailability(available=True, observed_at=UTC_NOW, reason=None),
                    observed_at=UTC_NOW,
                )
            return ProviderState(
                provider=self._provider,
                availability=ProviderAvailability(
                    available=False, observed_at=UTC_NOW, reason=UnavailabilityReason.QUOTA_EXHAUSTED,
                ),
                observed_at=UTC_NOW,
                quota_windows=(
                    QuotaWindow(
                        window_type="primary", source="fake", observed_at=UTC_NOW,
                        reset_at=UTC_NOW + timedelta(hours=2),
                    ),
                ),
            )

    manager = QuotaManager(
        {
            "anthropic": _FixedAdapter("anthropic", available=unavailable_provider != "anthropic"),
            "openai": _FixedAdapter("openai", available=unavailable_provider != "openai"),
        },
        QuotaPolicy(state_ttl=timedelta(hours=1)), clock=lambda: UTC_NOW,
    )
    return WorkerSelector(workers, manager)


def _commit_action(filename: str, content: str, message: str):
    def _do(workspace: str | Path) -> None:
        path = Path(workspace) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        _run_git(Path(workspace), "add", filename)
        _run_git(Path(workspace), "commit", "-m", message)

    return _do


def _dirty_untracked_action(filename: str, content: str):
    def _do(workspace: str | Path) -> None:
        (Path(workspace) / filename).write_text(content)  # never staged/committed

    return _do


def _dirty_tracked_file(repo: Path, filename: str = "README.md") -> None:
    """Modifies an already-committed, TRACKED file without staging/
    committing it — the exact condition
    ``WorkingTreeStatus.tracked_dirty``/``DirtyWorkingTreeError`` guard
    against, distinct from ``_dirty_untracked_action`` (a new, untracked
    file) used elsewhere in this file."""
    (repo / filename).write_text("dirtied by the test, never committed\n")


class WorkItemFlowFakeEngine:
    """Every real execution in WorkItem Flow's nominal path has
    ``role == "developer"`` (DEV A, DEV B, and a post-QA-FAIL fix are all
    plain development executions, by design — see
    ``orchestrator.mvp_manager``'s own module docstring) — asserted here
    directly, so any accidental estimator-role execution fails the test
    immediately rather than silently behaving oddly.

    ``dev_actions``: an ordered script, one entry per developer-role
    call — ``None`` means "run but change nothing" (e.g. DEV B agreeing
    the code is fine)."""

    def __init__(self, *, dev_actions: list | None = None) -> None:
        self._dev_actions = list(dev_actions) if dev_actions is not None else []
        self._dev_call_count = 0
        self.requests: list = []

    async def execute(self, request) -> ExecutionResult:
        self.requests.append(request)
        assert request.role == "developer", f"WorkItem Flow must never execute role={request.role!r}"
        sha_before = _run_git(request.workspace, "rev-parse", "HEAD").stdout.strip()
        if self._dev_call_count < len(self._dev_actions):
            action = self._dev_actions[self._dev_call_count]
            if action is not None:
                action(request.workspace)
        self._dev_call_count += 1
        sha_after = _run_git(request.workspace, "rev-parse", "HEAD").stdout.strip()
        record = ExecutionRecord(
            execution_id=request.execution_id, task_id=request.task_id, worker_id=request.worker.worker_id,
            provider=request.worker.provider, backend=request.worker.backend, model=request.model,
            role=request.role, started_at=UTC_NOW, finished_at=UTC_NOW, status=ExecutionStatus.SUCCEEDED,
            git_sha_before=sha_before, git_sha_after=sha_after,
        )
        return ExecutionResult(record=record, exit_code=0)


def _qa_result(*, head_sha: str, regressions: tuple = ()) -> QAResult:
    return QAResult(
        engine_id="fake-qa", observed_head_sha=head_sha, started_at=UTC_NOW, finished_at=UTC_NOW,
        tests_selected=("tests/test_x.py",), tests_executed=("tests/test_x.py",),
        passed_count=0 if regressions else 1, failed_count=len(regressions),
        regressions=regressions, requires_coding_agent=bool(regressions),
        failure_classifications=(FailureClassification.REGRESSION,) if regressions else (),
    )


class DynamicQAEngine:
    """A scriptable ``QAEngine`` Protocol fake — no LLM/Ralph execution
    at all. ``script``: an ordered list of ``QAResult`` (or ``None`` to
    mean "PASS on the request's own head_sha") consumed one per call;
    once exhausted, always PASSes on the request's head_sha."""

    engine_id = "fake-qa"

    def __init__(self, script: list | None = None) -> None:
        self._script = list(script) if script is not None else []
        self.requests: list = []

    def run(self, request) -> QAResult:
        self.requests.append(request)
        if self._script:
            item = self._script.pop(0)
            if callable(item):
                return item(request)
            if item is not None:
                return item
        return _qa_result(head_sha=request.head_sha)


def _manager(
    project_store, handoff_store, selector, engine, *, git_governance_service, qa_engine, qa_run_store,
    wait_store=None, qa_policy=None, execution_store=None,
) -> MVPManager:
    return MVPManager(
        project_store, handoff_store, selector, engine,
        git_governance_service=git_governance_service, qa_engine=qa_engine, qa_policy=qa_policy or QAPolicy(required_invariant_ids=("workitem-qa-check",)),
        qa_run_store=qa_run_store, wait_store=wait_store, execution_store=execution_store,
        clock=lambda: UTC_NOW, id_factory=_counting_id_factory(),
    )


def _new_stack(
    tmp_path: Path, *, workers: list[Worker], dev_actions=None, qa_script=None, qa_policy=None,
    wait_store=None, unavailable_provider: str | None = None, git_policy: GitGovernancePolicy | None = None,
    qa_engine=None, execution_store=None, work_item_options=None,
):
    repo = _git_repo(tmp_path)
    project_store, handoff_store = _stores(tmp_path, repo)
    project_store.create_work_item(
        work_item_id="wi-1", mvp_id="mvp-1", **(work_item_options or {"title": "A"}),
    )
    git_service, git_store = _git_service(tmp_path, policy=git_policy)
    qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
    engine = WorkItemFlowFakeEngine(dev_actions=dev_actions)
    selector = (
        _real_worker_selector(workers) if unavailable_provider is None
        else _real_worker_selector_with_unavailable(workers, unavailable_provider=unavailable_provider)
    )
    qa_engine = qa_engine if qa_engine is not None else DynamicQAEngine(qa_script)
    manager = _manager(
        project_store, handoff_store, selector, engine,
        git_governance_service=git_service, qa_engine=qa_engine, qa_run_store=qa_run_store,
        wait_store=wait_store, qa_policy=qa_policy, execution_store=execution_store,
    )
    return dict(
        repo=repo, project_store=project_store, handoff_store=handoff_store, git_service=git_service,
        git_store=git_store, qa_run_store=qa_run_store, engine=engine, selector=selector, qa_engine=qa_engine,
        manager=manager,
    )


# --- the repository's own guides reach the roles they target ----------------

_GUIDES_ROOT = Path(__file__).resolve().parent.parent
_DEV_A_RECIPE = "Cible la recette manuelle sur les comportements modifiés"
_DEV_B_RECIPE = "sans refaire toute la recette de DEV A"


def _commit_real_guides(repo: Path) -> None:
    for path in ("AGENTS.md", *(f"resources/roles/{r}/AGENTS.md" for r in ("dev", "review", "qa", "ux", "ui"))):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes((_GUIDES_ROOT / path).read_bytes())
    _run_git(repo, "add", "AGENTS.md", "resources")
    _run_git(repo, "commit", "-m", "guides")


class TestRepositoryGuidesReachTheWorkers:
    @pytest.mark.parametrize("scope", ["backend", "frontend"])
    def test_targeted_recipe_guidance_reaches_dev_a_and_dev_b(self, tmp_path: Path, scope: str) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            work_item_options={"title": "A", "instruction_scope": scope},
        )
        _commit_real_guides(stack["repo"])

        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        dev_a, dev_b = (request.instructions for request in stack["engine"].requests)
        assert _DEV_A_RECIPE in dev_a and _DEV_A_RECIPE not in dev_b
        assert _DEV_B_RECIPE in dev_b and _DEV_B_RECIPE not in dev_a
        for instructions in (dev_a, dev_b):
            assert "python3 scripts/run_recipe.py SCRIPT [ARGS]" in instructions and "`exec-out`" in instructions

    def test_screen_work_item_asks_dev_b_for_a_verdict_per_mockup(self, tmp_path: Path) -> None:
        criteria = (
            "Maquettes approuvées : `resources/mockups/accueil.png` (rempli, vide).",
            "DEV B ouvre chaque maquette des écrans touchés et donne un verdict par écran.",
        )
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            work_item_options={"title": "A", "instruction_scope": "frontend", "acceptance_criteria": criteria},
        )
        _commit_real_guides(stack["repo"])

        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        dev_a, dev_b = (request.instructions for request in stack["engine"].requests)
        rule = "conforme, écart accepté (prévu par les critères ou une décision du projet, à citer) ou bloquant"
        assert rule in dev_b and rule not in dev_a
        assert "resources/mockups/accueil.png" in dev_a and "resources/mockups/accueil.png" in dev_b

    def test_a_resumed_worker_gets_the_handoff_with_the_guidance(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[("timeout", None), "ok", "ok"])
        stack["project_store"]._conn.execute(
            "UPDATE work_items SET instruction_scope = 'backend' WHERE work_item_id = 'wi-1'"
        )
        stack["project_store"]._conn.commit()
        _commit_real_guides(stack["repo"])

        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        resumed = stack["engine"].requests[1].instructions
        assert _DEV_A_RECIPE in resumed
        assert "Last observed output" in resumed and "H1 missing permission: refused in logs" in resumed
        assert "Do not redo work already verified." in resumed


# --- A/C/D/F/G/H/I/J/W: the nominal happy path ------------------------------


class TestWorkItemNominalFlow:
    @pytest.mark.parametrize("qa_at_base", [True, False])
    @pytest.mark.parametrize("scope,extra", [("backend", ()), ("frontend", ("ux", "ui"))])
    def test_scoped_guides_use_governed_base_for_each_role(
        self, tmp_path: Path, scope: str, extra: tuple[str, ...], qa_at_base: bool,
    ) -> None:
        qa_path = "resources/roles/qa/AGENTS.md"
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            work_item_options={"title": "A", "instruction_scope": scope},
            dev_actions=[_commit_action(qa_path, "changed after base\n", "change QA guide"), None],
        )
        repo = stack["repo"]
        paths = ("AGENTS.md", "resources/roles/dev/AGENTS.md", "resources/roles/review/AGENTS.md") + tuple(
            f"resources/roles/{role}/AGENTS.md" for role in extra
        )
        if qa_at_base:
            paths += (qa_path,)
        for path in paths:
            file = repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(f"base guide {path}\n")
        _run_git(repo, "add", "AGENTS.md", "resources")
        _run_git(repo, "commit", "-m", "guides")

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        first, second = (request.instructions for request in stack["engine"].requests)
        assert "base guide AGENTS.md" in first and "base guide AGENTS.md" in second
        assert "base guide resources/roles/dev/AGENTS.md" in first
        assert "base guide resources/roles/review/AGENTS.md" in second
        assert qa_path not in first
        assert (qa_path in second) is qa_at_base
        assert (f"base guide {qa_path}" in second) is qa_at_base
        assert "changed after base" not in second
        for role in extra:
            assert f"base guide resources/roles/{role}/AGENTS.md" in first
            assert f"base guide resources/roles/{role}/AGENTS.md" in second

    def test_missing_scoped_guide_stops_before_worker_launch(self, tmp_path: Path) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            work_item_options={"title": "A", "instruction_scope": "backend"},
        )
        with pytest.raises(MVPManagerError, match="AGENTS.md.*governed base"):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert not stack["engine"].requests
        assert stack["project_store"].get_work_item("wi-1").status is WorkItemStatus.READY

    def test_missing_review_guide_stops_before_dev_a(self, tmp_path: Path) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            work_item_options={"title": "A", "instruction_scope": "backend"},
        )
        repo = stack["repo"]
        for path in ("AGENTS.md", "resources/roles/dev/AGENTS.md"):
            file = repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("guide\n")
        _run_git(repo, "add", "AGENTS.md", "resources")
        _run_git(repo, "commit", "-m", "partial guides")
        with pytest.raises(MVPManagerError, match="resources/roles/review/AGENTS.md"):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert not stack["engine"].requests
        assert stack["project_store"].get_work_item("wi-1").status is WorkItemStatus.READY

    def test_unreadable_scoped_guide_stops_before_worker_launch(self, tmp_path: Path) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            work_item_options={"title": "A", "instruction_scope": "backend"},
        )
        repo = stack["repo"]
        (repo / "AGENTS.md").write_bytes(b"\xff")
        _run_git(repo, "add", "AGENTS.md")
        _run_git(repo, "commit", "-m", "bad guide")
        with pytest.raises(MVPManagerError, match="AGENTS.md.*governed base"):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert not stack["engine"].requests

    def test_unscoped_prompts_remain_exactly_historical(self, tmp_path: Path) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "feature"), None],
        )
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        item = stack["project_store"].get_work_item("wi-1")
        first, second = (request.instructions for request in stack["engine"].requests)
        mvp = stack["project_store"].get_mvp("mvp-1")
        assert first == _build_mvp_context_block(mvp) + _build_dev_instructions(item, resume_context=None)
        assert second == _build_mvp_context_block(mvp) + _build_dev_b_instructions(item, dev_a_worker_id="alice")

    @pytest.mark.parametrize("review_has_memory", [True, False])
    def test_local_preference_runs_distinct_dev_executions_with_cloud_available(
        self, tmp_path: Path, review_has_memory: bool,
    ) -> None:
        from orchestrator.providers.adapter import ProviderAdapter
        from orchestrator.providers.contracts import ProviderAvailability, ProviderState
        from orchestrator.providers.ollama_adapter import OllamaAdapter
        from orchestrator.quota_manager import QuotaManager, QuotaPolicy
        from orchestrator.worker_selector import LocalQualification, WorkerResponsibility, WorkerSelectionPolicy, WorkerSelector

        class AvailableAdapter(ProviderAdapter):
            def __init__(self, provider: str) -> None:
                self.provider = provider

            async def probe(self) -> ProviderState:
                return ProviderState(
                    provider=self.provider,
                    availability=ProviderAvailability(available=True, observed_at=UTC_NOW),
                    observed_at=UTC_NOW,
                )

        workers = [
            _worker("qwen_developer", provider="ollama", backend="codex", priority=10),
            _worker("qwen_reviewer", provider="ollama", backend="codex", priority=9),
            _worker("alice", provider="anthropic", backend="claude_code", priority=100),
            _worker("victor", provider="openai", backend="codex", priority=90),
        ]
        missing = _worker("missing_local", provider="ollama", backend="codex", priority=20)
        workers.append(replace(missing, profiles=(replace(missing.profile(), model="absent:35b"),)))

        digest = "a" * 64
        for index, role in enumerate((WorkerResponsibility.DEV, WorkerResponsibility.REVIEW)):
            worker = workers[index]
            qualification = LocalQualification("test", digest, "fixture", frozenset({role}), frozenset(),
                                               frozenset(), 8192, 1024, 90)
            workers[index] = replace(worker, profiles=(replace(worker.profile(), local_qualification=qualification),))
        observed = []

        async def get(url: str, timeout: float) -> tuple[int, bytes]:
            if url.endswith("/telemetry"):
                observed.append(url)
                sample = dict(
                    ollama_url="http://localhost:11434", runtime_id="fixture", observed_at=UTC_NOW.isoformat(),
                    admission_enforced=True, isolated=True, cleanup_enforced=True,
                    context_window=8192, available_bytes=4096 if len(observed) == 1 or review_has_memory else 512,
                    cgroup_max_bytes=4096,
                    cgroup_current_bytes=0, ancestor_headroom_bytes=None, timeout_seconds=90,
                )
                return 200, json.dumps(sample).encode()
            models = [{"name": w.profile().model, "digest": digest} for w in workers[:2]] if url.endswith("/api/tags") else []
            return 200, json.dumps({"models": models}).encode()

        stack = _new_stack(
            tmp_path, workers=workers,
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
            work_item_options={"title": "Fix label", "acceptance_criteria": ("Show label",)},
        )
        quota = QuotaManager(
            {
                "ollama": OllamaAdapter(http_get=get, clock=lambda: UTC_NOW, telemetry_url="http://localhost/telemetry"),
                "anthropic": AvailableAdapter("anthropic"),
                "openai": AvailableAdapter("openai"),
            },
            QuotaPolicy(state_ttl=timedelta(hours=1)), clock=lambda: UTC_NOW,
        )
        class FixtureSupervisor:
            def permits(self, profile):
                return len(observed) == 1 or review_has_memory

        stack["manager"]._max_timeout_extensions = 2
        stack["manager"]._timeout_extension_seconds = 300
        stack["manager"]._worker_selector = WorkerSelector(
            workers, quota, WorkerSelectionPolicy(preferred_provider="ollama"), clock=lambda: UTC_NOW,
            local_supervisor=FixtureSupervisor(),
        )

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        requests = stack["engine"].requests
        assert result.work_item.status is WorkItemStatus.COMPLETED
        # A project budget with extensions never stretches a qualified local limit.
        assert [r.max_extensions for r in requests if r.worker.provider == "ollama"] == [0] * (
            2 if review_has_memory else 1
        )
        assert [r.max_extensions for r in requests if r.worker.provider != "ollama"] == [2] * (
            0 if review_has_memory else 1
        )
        assert [request.worker.worker_id for request in requests] == [
            "qwen_developer", "qwen_reviewer" if review_has_memory else "alice",
        ]
        assert requests[0].execution_id != requests[1].execution_id
        assert len(observed) == 2
        assert requests[0].timeout_seconds == 90
        if review_has_memory:
            assert requests[1].timeout_seconds == 90
        assert len(stack["qa_engine"].requests) == 1
        delivery = stack["git_store"].get("wi-1")
        assert delivery.status is GitWorkItemStatus.MERGED
        assert delivery.merged_sha == stack["qa_engine"].requests[0].head_sha

    def test_unverified_local_cleanup_stops_workitem_without_review_or_qa(self, tmp_path: Path, monkeypatch) -> None:
        stack = _new_stack(tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")])
        scripted = stack["engine"].execute

        async def cleanup_failed(request):
            result = await scripted(request)
            return replace(
                result, record=replace(result.record, status=ExecutionStatus.FAILED),
                events=(), cleanup_unverified=True, last_output="inference unit still contains processes",
            )

        monkeypatch.setattr(stack["engine"], "execute", cleanup_failed)
        manager = stack["manager"]
        result = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert result.work_item.status is WorkItemStatus.FAILED
        assert asyncio.run(manager.run_next_work_item("mvp-1")) is None
        assert len(stack["engine"].requests) == 1
        assert not stack["qa_engine"].requests
        assert stack["git_store"].get("wi-1").status is not GitWorkItemStatus.MERGED

    def test_external_qa_plan_without_keyword_support_still_runs(self, tmp_path: Path) -> None:
        class ExternalQA(DynamicQAEngine):
            def build_plan(self, request, *, phase):
                return object()

            def build_manifest(self, plan):
                return QAEvidenceManifest(required_invariant_ids=("workitem-qa-check",))

            async def run_async(self, request, plan=None, /):
                assert plan is None  # this external API cannot accept plan=...
                return self.run(request)

        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            qa_engine=ExternalQA(),
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
        )
        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert len(stack["qa_engine"].requests) == 1

    def test_multiple_ready_candidates_pick_ascending_work_item_id_first(self, tmp_path: Path) -> None:
        """``run_next_work_item`` picks among READY/NEEDS_REWORK candidates
        by ascending ``work_item_id`` (module docstring) — asserted
        directly here, independent of creation order, since this specific
        guarantee had only ever been exercised through
        ``test_mvp_manager.py`` (removed with ``GOVERNED_FULL`` — see
        ROADMAP.md's dated removal entry)."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A implementation"), None],
        )
        # wi-1 already created by _new_stack; add two more, deliberately
        # out of ascending order, and make wi-1 depend on nothing so all
        # three are simultaneously READY.
        stack["project_store"].create_work_item(work_item_id="wi-9", mvp_id="mvp-1", title="Z")
        stack["project_store"].create_work_item(work_item_id="wi-2", mvp_id="mvp-1", title="B")
        stack["project_store"].refresh_readiness("mvp-1")

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.work_item_id == "wi-1"

    def test_python_qa_leaves_no_bytecode_and_merges(self, tmp_path: Path) -> None:
        """Real governed QA subprocess importing project code: no untracked
        ``__pycache__/`` may block the dirty-tree check of the merge."""
        validation_store = ValidationStore(tmp_path / "validation.sqlite3", clock=lambda: UTC_NOW)
        validation_store.set_project_commands("proj-1", [ValidationCommand(
            validation_id="qa-01", kind=ValidationKind.UNIT_TEST, argv=(sys.executable, "test_greet.py"),
        )])
        qa_engine = InternalQAEngine(
            validation_store=validation_store, gate_runner=QualityGateRunner(validation_store, clock=lambda: UTC_NOW),
            clock=lambda: UTC_NOW,
        )
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            qa_engine=qa_engine, qa_policy=QAPolicy(),
            dev_actions=[_commit_action("greet.py", "def greet(name):\n    return f'Hello, {name}!'\n", "greet"),
                         _commit_action("test_greet.py", "from greet import greet\nassert greet('Ada') == 'Hello, Ada!'\n", "test")],
        )

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert stack["qa_run_store"].list_for_work_item("wi-1")[-1].verdict.status is QAVerdictStatus.PASS
        assert not (stack["repo"] / "__pycache__").exists()
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED

    def test_workitem_flow_completes_dev_a_dev_b_qa_merge_tag(self, tmp_path: Path) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A implementation"), None],
        )
        manager, engine, qa_engine = stack["manager"], stack["engine"], stack["qa_engine"]

        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        dev_requests = [r for r in engine.requests if r.role == "developer"]
        # C/W: exactly DEV A + DEV B — no complexity-estimation execution,
        # no third/fourth hidden development execution.
        assert len(dev_requests) == 2
        # D: DEV B is a genuinely different worker from DEV A.
        assert dev_requests[0].worker.worker_id == "alice"
        assert dev_requests[1].worker.worker_id == "victor"
        # F/G/H: exactly one QA call, phase FINAL_VERIFICATION — no
        # separate QA Test Authoring, no separate second/Final QA call.
        assert len(qa_engine.requests) == 1
        assert qa_engine.requests[0].phase is QAPhase.FINAL_VERIFICATION
        runs = stack["qa_run_store"].list_for_work_item("wi-1")
        assert len(runs) == 1 and runs[0].phase is QAPhase.FINAL_VERIFICATION
        # I: QA PASS -> real merge.
        record = stack["git_store"].get("wi-1")
        assert record.status is GitWorkItemStatus.MERGED
        assert record.merged_sha == record.current_head_sha
        # J: tagged at exactly the merged SHA.
        tag_sha = _run_git(stack["repo"], "rev-parse", "feature/wi-1/done").stdout.strip()
        assert tag_sha == record.merged_sha
        assert (stack["repo"] / "feature.py").is_file()

    def test_dev_b_can_correct_code_and_the_correction_is_what_gets_merged(self, tmp_path: Path) -> None:
        """E: DEV B is not read-only — its own fix is what actually ships."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[
                _commit_action("feature.py", "x = 1  # buggy\n", "DEV A implementation"),
                _commit_action("feature.py", "x = 2  # fixed by DEV B\n", "DEV B correction"),
            ],
        )
        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert (stack["repo"] / "feature.py").read_text() == "x = 2  # fixed by DEV B\n"
        record = stack["git_store"].get("wi-1")
        assert record.status is GitWorkItemStatus.MERGED

    def test_dev_b_making_no_changes_still_proceeds_straight_to_qa(self, tmp_path: Path) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A implementation"), None],
        )
        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert len(stack["qa_engine"].requests) == 1

    def test_default_git_governance_policy_blocks_merge_despite_real_qa_pass(self, tmp_path: Path) -> None:
        """Regression test for a real defect found integrating Morpion Web
        3D's WI-11 (pilot report, Git history): a caller that wires WorkItem Flow's ``MVPManager`` (no
        ``quality_gate_runner``, no ``review_store`` — DEV B's corrective
        review and the QA phase's own commands stand in for both) but
        constructs ``GitGovernanceService`` with a plain
        ``GitGovernancePolicy(auto_merge=True)`` — leaving
        ``require_review``/``require_required_gates`` at their real
        default of ``True`` — gets a WorkItem stuck ``INTEGRATION_PENDING`` with a
        real QA `PASS` but its git record never reaches `MERGED`,
        because eligibility can never see a gate/review verdict that was
        never produced. This is exactly the trap
        the former pilot harnesses (Git history) fell into before being fixed to
        pass ``require_review=False, require_required_gates=False``
        explicitly (see this file's own ``_git_service`` default, which
        already gets it right — this test guards the *wrong* default from
        silently becoming the *documented* one)."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A implementation"), None],
            git_policy=GitGovernancePolicy(auto_merge=True),
        )
        with pytest.raises(PendingMergeBlockedError, match="required quality gate has not passed"):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        # QA genuinely ran and passed — this is not a QA failure.
        assert stack["project_store"].get_work_item("wi-1").status is WorkItemStatus.INTEGRATION_PENDING
        assert len(stack["qa_engine"].requests) == 1

        # But the merge never happened: eligibility failed closed on the
        # unmet (and, under WorkItem Flow, unmeetable) gate/review requirements.
        record = stack["git_store"].get("wi-1")
        assert record.status is GitWorkItemStatus.IN_PROGRESS
        assert record.merged_sha is None


class TestPendingMergeResume:
    """INTEGRATION_PENDING + git MERGE_READY (merge refused after QA PASS): the next
    run finishes the delivery without replaying DEV A/DEV B/QA."""

    @staticmethod
    def _stack_with_refused_merge(tmp_path: Path):
        def qa_leaving_artifact(request):
            (Path(request.workspace) / "stray.pyc").write_bytes(b"qa artifact")
            return _qa_result(head_sha=request.head_sha)

        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
            qa_script=[qa_leaving_artifact],
        )
        with pytest.raises(PendingMergeBlockedError, match="stray.pyc"):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert stack["project_store"].get_work_item("wi-1").status is WorkItemStatus.INTEGRATION_PENDING
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGE_READY
        return stack

    def test_pending_merge_resumes_merge_and_tag_without_replay(self, tmp_path: Path) -> None:
        stack = self._stack_with_refused_merge(tmp_path)
        (stack["repo"] / "stray.pyc").unlink()
        events: list[EngineEvent] = []

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1", on_event=events.append))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert [e.kind for e in events] == ["git.merge_ready", "git.merge_completed"]
        record = stack["git_store"].get("wi-1")
        assert record.status is GitWorkItemStatus.MERGED
        assert _run_git(stack["repo"], "rev-parse", "feature/wi-1/done").stdout.strip() == record.merged_sha
        assert len(stack["engine"].requests) == 2 and len(stack["qa_engine"].requests) == 1

    def test_repeated_resume_never_merges_or_tags_twice(self, tmp_path: Path) -> None:
        stack = self._stack_with_refused_merge(tmp_path)
        (stack["repo"] / "stray.pyc").unlink()
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        merged_sha = stack["git_store"].get("wi-1").merged_sha

        assert asyncio.run(stack["manager"].run_next_work_item("mvp-1")) is None
        assert stack["git_store"].get("wi-1").merged_sha == merged_sha
        assert _run_git(stack["repo"], "tag", "--list").stdout.split() == ["feature/wi-1/done"]
        assert len(stack["engine"].requests) == 2 and len(stack["qa_engine"].requests) == 1

    def test_really_dirty_tree_still_refuses_the_resumed_merge(self, tmp_path: Path) -> None:
        stack = self._stack_with_refused_merge(tmp_path)
        base_before = _run_git(stack["repo"], "rev-parse", "main").stdout.strip()

        with pytest.raises(PendingMergeBlockedError, match="merge is pending.*stray.pyc"):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGE_READY
        assert _run_git(stack["repo"], "rev-parse", "main").stdout.strip() == base_before
        assert (stack["repo"] / "stray.pyc").exists()
        assert _run_git(stack["repo"], "tag", "--list").stdout.strip() == ""
        assert len(stack["engine"].requests) == 2 and len(stack["qa_engine"].requests) == 1


# --- K/L/M/N: bounded QA fix-and-retry, then HUMAN_REVIEW_REQUIRED ----------


class TestWorkItemQAFailBoundedRetry:
    def test_operator_retries_only_the_original_sha_after_exact_review_marker(self, tmp_path: Path) -> None:
        validation_store = ValidationStore(tmp_path / "validation.sqlite3", clock=lambda: UTC_NOW)
        validation_store.set_project_commands("proj-1", [ValidationCommand(
            validation_id="qa-check", kind=ValidationKind.UNIT_TEST, argv=("qa-check",),
        )])

        class IncidentQA(DynamicQAEngine):
            def run(self, request):
                self.requests.append(request)
                if len(self.requests) <= 3:
                    run_id = f"incident-{len(self.requests)}"
                    validation_store.record_result(
                        run_id, "proj-1", ValidationResult(
                            validation_run_id=run_id, validation_id="qa-check", kind=ValidationKind.UNIT_TEST,
                            required=True, argv=("qa-check",), status=ValidationStatus.FAILED,
                            started_at=UTC_NOW, finished_at=UTC_NOW, exit_code=127,
                            stderr="qa-check: command not found", git_sha=request.head_sha,
                        ), mvp_id=request.mvp_id, work_item_id=request.work_item_id, git_sha=request.head_sha,
                    )
                    return replace(
                        _qa_result(head_sha=request.head_sha, regressions=("qa-check missing",)),
                        engine_run_id=run_id,
                        failure_classifications=(FailureClassification.ENVIRONMENT_FAILURE,),
                    )
                return _qa_result(head_sha=request.head_sha)

        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex"),
                               _worker("wendy", provider="anthropic", backend="claude_code")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None, None, None],
            qa_engine=IncidentQA(),
            execution_store=ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW),
            qa_policy=QAPolicy(max_qa_cycles=3, required_invariant_ids=("workitem-qa-check",)),
        )
        manager = stack["manager"]
        manager._validation_store = validation_store
        for _ in range(3):
            result = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert result.work_item.status is WorkItemStatus.BLOCKED
        failed = stack["qa_run_store"].list_for_work_item("wi-1")[-1]
        candidate_sha = failed.expected_head_sha
        marker_sha = _run_git(stack["repo"], "rev-parse", "work/wi-1").stdout.strip()
        assert marker_sha != candidate_sha
        for handoff in stack["handoff_store"].list_for_work_item("wi-1"):
            if handoff.next_action and ("DEV A succeeded" in handoff.next_action or "DEV B corrective" in handoff.next_action):
                execution_store = stack["manager"]._execution_store
                execution_store.create(
                    execution_id=handoff.execution_id, task_id="wi-1", worker_id=handoff.worker_id,
                    provider="anthropic", backend="claude_code", model="test", role="developer",
                    started_at=UTC_NOW,
                )
                execution_store.mark_succeeded(handoff.execution_id, git_sha_after=handoff.git_sha_after)

        with pytest.raises(ValueError, match="confirmation"):
            asyncio.run(manager.retry_human_review_qa(
                "wi-1", candidate_sha=candidate_sha, reason="repair", confirmed=False,
            ))
        with pytest.raises(ValueError, match="nonblank"):
            asyncio.run(manager.retry_human_review_qa(
                "wi-1", candidate_sha=candidate_sha, reason="  ", confirmed=True,
            ))
        with pytest.raises(ValueError, match="full lowercase Git SHA"):
            asyncio.run(manager.retry_human_review_qa(
                "wi-1", candidate_sha=candidate_sha[:12], reason="repair", confirmed=True,
            ))
        with pytest.raises(ValueError, match="environment-only failure on candidate_sha"):
            asyncio.run(manager.retry_human_review_qa(
                "wi-1", candidate_sha="0" * 40, reason="repair", confirmed=True,
            ))

        stack["project_store"].create_work_item(work_item_id="wi-ready", mvp_id="mvp-1", title="Not blocked")
        with pytest.raises(ValueError, match="not HUMAN_REVIEW_REQUIRED"):
            asyncio.run(manager.retry_human_review_qa(
                "wi-ready", candidate_sha=candidate_sha, reason="repair", confirmed=True,
            ))

        engine_run_id = stack["qa_run_store"].get_result(failed.run_id).engine_run_id
        validation_store.record_result(
            engine_run_id, "proj-1", ValidationResult(
                validation_run_id=engine_run_id,
                validation_id="unexpected-failure", kind=ValidationKind.UNIT_TEST, required=True,
                argv=("unexpected-failure",), status=ValidationStatus.FAILED,
                started_at=UTC_NOW, finished_at=UTC_NOW, exit_code=1, stderr="assertion failed",
                git_sha=candidate_sha,
            ), mvp_id="mvp-1", work_item_id="wi-1", git_sha=candidate_sha,
        )
        with pytest.raises(ValueError, match="corroborated missing-executable"):
            asyncio.run(manager.retry_human_review_qa(
                "wi-1", candidate_sha=candidate_sha, reason="repair", confirmed=True,
            ))
        validation_store._conn.execute("DELETE FROM validation_results WHERE validation_id = ?", ("unexpected-failure",))

        manager._validation_store = None
        with pytest.raises(ValueError, match="validation evidence"):
            asyncio.run(manager.retry_human_review_qa(
                "wi-1", candidate_sha=candidate_sha, reason="repair", confirmed=True,
            ))
        manager._validation_store = validation_store

        retried = asyncio.run(manager.retry_human_review_qa(
            "wi-1", candidate_sha=candidate_sha, reason="installed missing QA command", confirmed=True,
        ))
        assert retried.work_item.status is WorkItemStatus.COMPLETED
        assert stack["qa_engine"].requests[-1].head_sha == candidate_sha
        assert stack["qa_run_store"].operator_retry_used("wi-1")
        subjects = _run_git(stack["repo"], "log", "--format=%s", "work/wi-1").stdout.splitlines()
        assert subjects.count("chore: flag wi-1 for human review") == 1
        assert subjects.count('Revert "chore: flag wi-1 for human review"') == 1
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED
        with pytest.raises(ValueError, match="already used"):
            asyncio.run(manager.retry_human_review_qa(
                "wi-1", candidate_sha=candidate_sha, reason="again", confirmed=True,
            ))

    @staticmethod
    def _sha_mismatch_incident(tmp_path: Path):
        """Original candidate, marker, revert (same tree), observed-vs-expected mismatch, 2nd marker."""
        validation_store = ValidationStore(tmp_path / "validation.sqlite3", clock=lambda: UTC_NOW)
        argv = ("qa-check",)
        validation_store.set_project_commands("proj-1", [ValidationCommand(
            validation_id="qa-check", kind=ValidationKind.UNIT_TEST, argv=argv,
        )])
        repo_ref: dict = {}

        class MismatchQA(DynamicQAEngine):
            def run(self, request):
                self.requests.append(request)
                n = len(self.requests)
                if n > 4:
                    return _qa_result(head_sha=request.head_sha)
                run_id = f"sha-{n}"
                real = _run_git(repo_ref["repo"], "rev-parse", "HEAD").stdout.strip()
                observed = real if n == 4 else request.head_sha
                passed = n == 4
                validation_store.record_manifest(run_id, "proj-1", [ValidationCommand(
                    validation_id="qa-check", kind=ValidationKind.UNIT_TEST, argv=argv)])
                validation_store.record_result(
                    run_id, "proj-1", ValidationResult(
                        validation_run_id=run_id, validation_id="qa-check", kind=ValidationKind.UNIT_TEST,
                        required=True, argv=argv,
                        status=ValidationStatus.PASSED if passed else ValidationStatus.FAILED,
                        started_at=UTC_NOW, finished_at=UTC_NOW, exit_code=0 if passed else 127,
                        stderr="" if passed else "qa-check: command not found", git_sha=observed,
                    ), mvp_id=request.mvp_id, work_item_id=request.work_item_id, git_sha=observed,
                )
                if passed:
                    return replace(_qa_result(head_sha=observed), engine_run_id=run_id,
                                   engine_reported_status="PASS")
                return replace(
                    _qa_result(head_sha=observed, regressions=("qa-check missing",)), engine_run_id=run_id,
                    failure_classifications=(FailureClassification.ENVIRONMENT_FAILURE,),
                )

        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex"),
                               _worker("wendy", provider="anthropic", backend="claude_code")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None, None, None],
            qa_engine=MismatchQA(),
            execution_store=ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW),
            qa_policy=QAPolicy(max_qa_cycles=3, required_invariant_ids=("workitem-qa-check",)),
        )
        repo_ref["repo"] = stack["repo"]
        manager = stack["manager"]
        manager._validation_store = validation_store
        for _ in range(3):
            asyncio.run(manager.run_next_work_item("mvp-1"))
        candidate = stack["qa_run_store"].list_for_work_item("wi-1")[-1].expected_head_sha
        for handoff in stack["handoff_store"].list_for_work_item("wi-1"):
            if handoff.next_action and ("DEV A succeeded" in handoff.next_action or "DEV B corrective" in handoff.next_action):
                manager._execution_store.create(
                    execution_id=handoff.execution_id, task_id="wi-1", worker_id=handoff.worker_id,
                    provider="anthropic", backend="claude_code", model="test", role="developer",
                    started_at=UTC_NOW,
                )
                manager._execution_store.mark_succeeded(handoff.execution_id, git_sha_after=handoff.git_sha_after)
        # Prior retry: QA observes the reverted tip (!= candidate) although the commands pass.
        asyncio.run(manager.retry_human_review_qa(
            "wi-1", candidate_sha=candidate, reason="first", confirmed=True,
        ))
        stack["validation_store"] = validation_store
        return stack, candidate

    def test_technical_sha_mismatch_gets_one_extra_attempt_on_the_actual_tip(self, tmp_path: Path) -> None:
        stack, candidate = self._sha_mismatch_incident(tmp_path)
        manager, repo = stack["manager"], stack["repo"]
        item = stack["project_store"].get_work_item("wi-1")
        assert item.status is WorkItemStatus.BLOCKED
        assert stack["qa_run_store"].operator_retry_used("wi-1")
        observed = stack["qa_run_store"].get_result(
            stack["qa_run_store"].list_for_work_item("wi-1")[-1].run_id).observed_head_sha
        assert observed != candidate
        tree = lambda r: _run_git(repo, "rev-parse", f"{r}^{{tree}}").stdout.strip()
        assert tree(observed) == tree(candidate)
        branch = _run_git(repo, "rev-parse", "work/wi-1").stdout.strip()
        first_revert = _run_git(repo, "rev-parse", f"{branch}^").stdout.strip()
        first_marker = _run_git(repo, "rev-parse", f"{first_revert}^").stdout.strip()
        assert _run_git(repo, "rev-parse", f"{first_marker}^").stdout.strip() == candidate
        assert _run_git(repo, "rev-parse", f"{first_revert}^").stdout.strip() == first_marker
        assert _run_git(repo, "rev-parse", f"{branch}^").stdout.strip() == observed
        assert _run_git(repo, "show", "-s", "--format=%s", first_marker).stdout.strip() == (
            "chore: flag wi-1 for human review")
        assert _run_git(repo, "show", "-s", "--format=%s", first_revert).stdout.strip() == (
            'Revert "chore: flag wi-1 for human review"')
        assert _run_git(repo, "show", "-s", "--format=%s", branch).stdout.strip() == (
            "chore: flag wi-1 for human review")
        assert stack["qa_run_store"].get_operator_retry("wi-1")[1] == candidate
        before_log = _run_git(repo, "log", "--format=%H", "work/wi-1").stdout.split()

        with pytest.raises(ValueError, match="confirmation"):
            asyncio.run(manager.retry_human_review_qa("wi-1", candidate_sha=candidate, reason="r", confirmed=False))
        with pytest.raises(ValueError):  # SHA drift: the observed SHA is not the audited candidate
            asyncio.run(manager.retry_human_review_qa("wi-1", candidate_sha=observed, reason="r", confirmed=True))
        assert not stack["qa_run_store"].technical_sha_retry_used("wi-1")

        retried = asyncio.run(manager.retry_human_review_qa(
            "wi-1", candidate_sha=candidate, reason="bind QA to the actual tip", confirmed=True,
        ))
        assert retried.work_item.status is WorkItemStatus.COMPLETED
        final_request = stack["qa_engine"].requests[-1]
        assert final_request.head_sha not in (candidate, observed)
        final_run = stack["qa_run_store"].list_for_work_item("wi-1")[-1]
        assert final_run.expected_head_sha == final_request.head_sha
        assert stack["qa_run_store"].get_result(final_run.run_id).observed_head_sha == final_request.head_sha
        assert tree(final_request.head_sha) == tree(candidate)
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED
        assert stack["qa_run_store"].get_operator_retry("wi-1")[1] == candidate
        assert stack["qa_run_store"].technical_sha_retry_used("wi-1")
        after_log = _run_git(repo, "log", "--format=%H", "work/wi-1").stdout.split()
        assert set(before_log) <= set(after_log) and {candidate, observed} <= set(after_log)
        assert len(stack["qa_run_store"].list_for_work_item("wi-1")) == 5
        with pytest.raises(ValueError, match="already used"):
            asyncio.run(manager.retry_human_review_qa("wi-1", candidate_sha=candidate, reason="again", confirmed=True))

    def test_technical_sha_retry_fails_closed_on_tampered_lineage(self, tmp_path: Path) -> None:
        stack, candidate = self._sha_mismatch_incident(tmp_path)
        repo = stack["repo"]
        (repo / "ROADMAP.md").write_text((repo / "ROADMAP.md").read_text() + "\nextra\n")
        _run_git(repo, "commit", "-am", "chore: flag wi-1 for human review")
        tip = _run_git(repo, "rev-parse", "HEAD").stdout.strip()
        with pytest.raises(ValueError, match="marker"):
            asyncio.run(stack["manager"].retry_human_review_qa(
                "wi-1", candidate_sha=candidate, reason="r", confirmed=True))
        assert not stack["qa_run_store"].technical_sha_retry_used("wi-1")
        assert _run_git(repo, "rev-parse", "HEAD").stdout.strip() == tip

    def test_technical_sha_retry_refuses_failing_commands(self, tmp_path: Path) -> None:
        stack, candidate = self._sha_mismatch_incident(tmp_path)
        run = stack["qa_run_store"].list_for_work_item("wi-1")[-1]
        stack["validation_store"]._conn.execute("UPDATE validation_results SET status = 'failed'")
        with pytest.raises(ValueError, match="validation evidence"):
            asyncio.run(stack["manager"].retry_human_review_qa(
                "wi-1", candidate_sha=candidate, reason="r", confirmed=True))
        assert not stack["qa_run_store"].technical_sha_retry_used("wi-1")

    def test_technical_sha_retry_refuses_incomplete_validation_manifest(self, tmp_path: Path) -> None:
        stack, candidate = self._sha_mismatch_incident(tmp_path)
        run = stack["qa_run_store"].list_for_work_item("wi-1")[-1]
        engine_run_id = stack["qa_run_store"].get_result(run.run_id).engine_run_id
        stack["validation_store"]._conn.execute(
            "DELETE FROM validation_results WHERE validation_id = ?", ("qa-check",),
        )
        with pytest.raises(ValueError, match="validation evidence"):
            asyncio.run(stack["manager"].retry_human_review_qa(
                "wi-1", candidate_sha=candidate, reason="r", confirmed=True))
        assert not stack["qa_run_store"].technical_sha_retry_used("wi-1")

    @staticmethod
    def _legacy_incident(tmp_path: Path, *, stderr: str, stdout: str = "", exit_code: int = 127,
                         argv=(".venv/bin/python", "-m", "pytest"), extra_failure=None,
                         recorded_argv=None, classes=(FailureClassification.UNKNOWN,), drift=False,
                         manifest=True, result_git_sha="candidate", missing_required=False):
        validation_store = ValidationStore(tmp_path / "validation.sqlite3", clock=lambda: UTC_NOW)
        validation_store.set_project_commands("proj-1", [ValidationCommand(
            validation_id="qa-check", kind=ValidationKind.UNIT_TEST, argv=tuple(argv),
        )])

        def record(run_id, request, vid, vargv, code, err, out):
            validation_store.record_result(
                run_id, "proj-1", ValidationResult(
                    validation_run_id=run_id, validation_id=vid, kind=ValidationKind.UNIT_TEST,
                    required=True, argv=tuple(vargv), status=ValidationStatus.FAILED,
                    started_at=UTC_NOW, finished_at=UTC_NOW, exit_code=code, stdout=out, stderr=err,
                    git_sha=request.head_sha if result_git_sha == "candidate" else result_git_sha,
                ), mvp_id=request.mvp_id, work_item_id=request.work_item_id,
                git_sha=request.head_sha if result_git_sha == "candidate" else result_git_sha,
            )

        class LegacyQA(DynamicQAEngine):
            def run(self, request):
                self.requests.append(request)
                if len(self.requests) <= 3:
                    run_id = f"legacy-{len(self.requests)}"
                    if manifest:
                        commands = [ValidationCommand(
                            validation_id="qa-check", kind=ValidationKind.UNIT_TEST, argv=tuple(argv),
                        )]
                        if missing_required:
                            commands.append(ValidationCommand(
                                validation_id="not-recorded", kind=ValidationKind.UNIT_TEST,
                                argv=(".venv/bin/python", "-m", "pytest", "other"),
                            ))
                        validation_store.record_manifest(run_id, "proj-1", commands)
                    record(run_id, request, "qa-check", recorded_argv or argv, exit_code, stderr, stdout)
                    if extra_failure:
                        record(run_id, request, "other", ("other",), *extra_failure)
                    return replace(
                        _qa_result(head_sha=request.head_sha, regressions=("qa-check",)),
                        engine_run_id=run_id, failure_classifications=classes,
                    )
                return _qa_result(head_sha=request.head_sha)

        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex"),
                               _worker("wendy", provider="anthropic", backend="claude_code")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None, None, None],
            qa_engine=LegacyQA(),
            execution_store=ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW),
            qa_policy=QAPolicy(max_qa_cycles=3, required_invariant_ids=("workitem-qa-check",)),
        )
        manager = stack["manager"]
        manager._validation_store = validation_store
        for _ in range(3):
            asyncio.run(manager.run_next_work_item("mvp-1"))
        failed = stack["qa_run_store"].list_for_work_item("wi-1")[-1]
        for handoff in stack["handoff_store"].list_for_work_item("wi-1"):
            if handoff.next_action and ("DEV A succeeded" in handoff.next_action or "DEV B corrective" in handoff.next_action):
                manager._execution_store.create(
                    execution_id=handoff.execution_id, task_id="wi-1", worker_id=handoff.worker_id,
                    provider="anthropic", backend="claude_code", model="test", role="developer",
                    started_at=UTC_NOW,
                )
                manager._execution_store.mark_succeeded(handoff.execution_id, git_sha_after=handoff.git_sha_after)
        return stack, failed.expected_head_sha

    _GNU = ("env: '.venv/bin/python': No such file or directory\n"
            "env: use -[v]S to pass options in shell scripts\n")
    _GNU_SHEBANG = ("env: '.venv/bin/python': No such file or directory\n"
                    "env: use -[v]S to pass options in shebang lines\n")
    _ENV_ARGV = ("env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider")

    @pytest.mark.parametrize("argv,stderr", [
        (_ENV_ARGV, _GNU),
        (_ENV_ARGV, _GNU_SHEBANG),
        (_ENV_ARGV, _GNU_SHEBANG.rstrip("\n")),
    ])
    def test_legacy_unknown_missing_executable_is_admitted_once_verbatim(
        self, tmp_path: Path, argv, stderr,
    ) -> None:
        extra = {"argv": argv} if argv else {}
        stack, sha = self._legacy_incident(tmp_path, stderr=stderr, **extra)
        manager = stack["manager"]
        stack["validation_store"] = manager._validation_store
        before = stack["qa_run_store"].get_result(stack["qa_run_store"].list_for_work_item("wi-1")[-1].run_id)
        retried = asyncio.run(manager.retry_human_review_qa(
            "wi-1", candidate_sha=sha, reason="legacy missing venv restored", confirmed=True,
        ))
        assert retried.work_item.status is WorkItemStatus.COMPLETED
        assert stack["qa_engine"].requests[-1].head_sha == sha
        assert len(stack["qa_engine"].requests) == 4
        validation = stack["validation_store"].get_gate_result(before.engine_run_id)
        persisted = validation.results[0]
        manifest = stack["validation_store"].get_manifest_for_run(before.engine_run_id)
        assert [(command.validation_id, command.argv) for command in manifest] == [
            ("qa-check", self._ENV_ARGV),
        ]
        assert persisted.argv == self._ENV_ARGV
        assert persisted.exit_code == 127 and persisted.stdout == "" and persisted.stderr == stderr
        assert validation.git_sha == persisted.git_sha == sha
        subjects = _run_git(stack["repo"], "log", "--format=%s", "work/wi-1").stdout.splitlines()
        assert subjects.count("chore: flag wi-1 for human review") == 1
        assert subjects.count('Revert "chore: flag wi-1 for human review"') == 1
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED
        audit_reason = stack["qa_run_store"]._conn.execute(
            "SELECT reason FROM operator_qa_retries WHERE work_item_id = ?", ("wi-1",)
        ).fetchone()[0]
        assert audit_reason.startswith("legacy UNKNOWN verdict; exact configured-command GNU env missing-executable evidence;")
        old = stack["qa_run_store"].list_for_work_item("wi-1")[2]
        assert stack["qa_run_store"].get_result(old.run_id).failure_classifications == before.failure_classifications == (
            FailureClassification.UNKNOWN,)
        with pytest.raises(ValueError, match="already used"):
            asyncio.run(manager.retry_human_review_qa("wi-1", candidate_sha=sha, reason="again", confirmed=True))

    @pytest.mark.parametrize("kwargs", [
        {"stderr": _GNU, "argv": (".venv/bin/python", "-m", "pytest")},
        {"stderr": "env: '.venv/bin/python': No such file or directory\n"},  # no hint
        {"stderr": "No such file or directory"},  # incidental
        {"stderr": _GNU, "exit_code": 1},
        {"stderr": _GNU, "stdout": "collected 1 item"},
        {"stderr": "env: '.venv/bin/python': No such file or directory\ntraceback\n"
                   "env: use -[v]S to pass options in shell scripts\n"},
        {"stderr": _GNU, "extra_failure": (1, "assertion failed", "")},
        {"stderr": _GNU, "extra_failure": (127, "other: command not found", "")},
        {"stderr": _GNU, "recorded_argv": (".venv/bin/python", "-m", "other")},
        {"stderr": _GNU, "classes": (FailureClassification.UNKNOWN, FailureClassification.REGRESSION)},
        {"stderr": "env: 'python': No such file or directory\nenv: use -[v]S to pass options in shell scripts\n"},
        {"stderr": _GNU, "manifest": False},
        {"stderr": _GNU, "result_git_sha": None},
        {"stderr": _GNU, "missing_required": True},
        {"stderr": _GNU, "argv": ("env", "-i", ".venv/bin/python", "-m", "pytest")},
        {"stderr": _GNU, "argv": ("env", "PYTHONPATH=src", "other/python", "-m", "pytest")},
        {"stderr": _GNU, "argv": ("env", "PYTHONPATH=src")},
        {"stderr": _GNU, "argv": ("sh", "-c", ".venv/bin/python")},
        {"stderr": _GNU_SHEBANG.replace("shebang lines", "anything"), "argv": _ENV_ARGV},
    ])
    def test_legacy_unknown_refuses_non_matching_evidence(self, tmp_path: Path, kwargs) -> None:
        stack, sha = self._legacy_incident(tmp_path, **kwargs)
        with pytest.raises(ValueError):
            asyncio.run(stack["manager"].retry_human_review_qa(
                "wi-1", candidate_sha=sha, reason="repair", confirmed=True,
            ))
        assert not stack["qa_run_store"].operator_retry_used("wi-1")

    def test_legacy_unknown_refuses_sha_drift(self, tmp_path: Path) -> None:
        stack, sha = self._legacy_incident(tmp_path, stderr=self._GNU)
        with pytest.raises(ValueError):
            asyncio.run(stack["manager"].retry_human_review_qa(
                "wi-1", candidate_sha="1" * 40, reason="repair", confirmed=True,
            ))

    def test_three_qa_fails_exhaust_attempts_then_human_review_required(self, tmp_path: Path) -> None:
        alice, victor, wendy = (
            _worker("alice"), _worker("victor", provider="openai", backend="codex"),
            _worker("wendy", provider="anthropic", backend="claude_code"),
        )
        fail = _qa_result(head_sha="placeholder", regressions=("tests/test_x.py::test_foo",))

        def _fail_for(request):
            return _qa_result(head_sha=request.head_sha, regressions=("tests/test_x.py::test_foo",))

        stack = _new_stack(
            tmp_path, workers=[alice, victor, wendy],
            dev_actions=[
                _commit_action("feature.py", "x = 1\n", "DEV A"),
                None,  # DEV B: no change
                _commit_action("feature.py", "x = 2\n", "fix attempt 1"),
                _commit_action("feature.py", "x = 3\n", "fix attempt 2"),
            ],
            qa_script=[_fail_for, _fail_for, _fail_for],
            qa_policy=QAPolicy(max_qa_cycles=3, required_invariant_ids=("workitem-qa-check",)),
        )
        manager = stack["manager"]

        first = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert first.work_item.status is WorkItemStatus.NEEDS_REWORK

        second = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert second.work_item.status is WorkItemStatus.NEEDS_REWORK

        third = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert third.work_item.status is WorkItemStatus.BLOCKED
        assert "HUMAN_REVIEW_REQUIRED" in (third.work_item.blocked_reason or "")

        # N: exactly 3 QA attempts total, never a 4th.
        runs = stack["qa_run_store"].list_for_work_item("wi-1")
        assert len(runs) == 3
        assert all(r.phase is QAPhase.FINAL_VERIFICATION for r in runs)

        # O: no merge ever happened.
        record = stack["git_store"].get("wi-1")
        assert record.status is not GitWorkItemStatus.MERGED

        # P: no DONE tag was ever created.
        tags = _run_git(stack["repo"], "tag", "-l").stdout
        assert "feature/wi-1/done" not in tags

        # Q: exactly one ROADMAP.md TODO block was appended (not one per attempt).
        roadmap_text = (stack["repo"] / "ROADMAP.md").read_text()
        assert roadmap_text.count("HUMAN REVIEW REQUIRED — wi-1") == 1
        assert _run_git(stack["repo"], "log", "--oneline", "work/wi-1").stdout.count(
            "flag wi-1 for human review"
        ) == 1

    def test_independent_feature_still_progresses_after_another_is_human_review_required(self, tmp_path: Path) -> None:
        """R: an unrelated, dependency-free WorkItem is not blocked by a
        sibling stuck in HUMAN_REVIEW_REQUIRED."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")

        def _fail_for(request):
            return _qa_result(head_sha=request.head_sha, regressions=("tests/test_x.py::test_foo",))

        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        project_store.create_work_item(work_item_id="wi-2", mvp_id="mvp-1", title="B")
        git_service, git_store = _git_service(tmp_path)
        qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
        engine = WorkItemFlowFakeEngine(dev_actions=[
            _commit_action("wi1.py", "x = 1\n", "DEV A wi-1"), None,
            _commit_action("wi1.py", "x = 2\n", "fix 1"),
            _commit_action("wi1.py", "x = 3\n", "fix 2"),
            _commit_action("wi2.py", "y = 1\n", "DEV A wi-2"), None,
        ])
        selector = _real_worker_selector([alice, victor])
        qa_engine = DynamicQAEngine([_fail_for, _fail_for, _fail_for, None])
        manager = _manager(
            project_store, handoff_store, selector, engine,
            git_governance_service=git_service, qa_engine=qa_engine, qa_run_store=qa_run_store,
            qa_policy=QAPolicy(max_qa_cycles=3, required_invariant_ids=("workitem-qa-check",)),
        )

        asyncio.run(manager.run_next_work_item("mvp-1"))  # wi-1: fail 1
        asyncio.run(manager.run_next_work_item("mvp-1"))  # wi-1: fail 2
        wi1_result = asyncio.run(manager.run_next_work_item("mvp-1"))  # wi-1: fail 3 -> human review
        assert wi1_result.work_item.work_item_id == "wi-1"
        assert wi1_result.work_item.status is WorkItemStatus.BLOCKED

        wi2_result = asyncio.run(manager.run_next_work_item("mvp-1"))  # wi-2 proceeds normally
        assert wi2_result.work_item.work_item_id == "wi-2"
        assert wi2_result.work_item.status is WorkItemStatus.COMPLETED
        assert git_store.get("wi-2").status is GitWorkItemStatus.MERGED


# --- Slice 25: environment drift never silently becomes a trusted PASS -----


class TestEnvironmentDriftNeverMasksAsPass:
    """Regression coverage for a real defect found via a real AIDO Code
    self-dogfood run (WI-02, see
    ``orchestrator.validation.ValidationEnvironmentEvidence``'s own
    docstring for the full forensic account): same head SHA, same QA
    command, a DEV FIX that changes nothing in Git, QA FAIL then QA PASS
    — driven here by two pre-recorded environment fingerprints that
    genuinely differ, exactly like the real "a dependency became
    importable between two attempts" incident. The fixed engine must
    never treat the second attempt as a trusted, mergeable PASS."""

    def test_fail_then_pass_under_a_different_environment_stays_inconclusive(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        git_service, git_store = _git_service(tmp_path)
        qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
        validation_store = ValidationStore(tmp_path / "validation.sqlite3", clock=lambda: UTC_NOW)

        env_without_dependency = ValidationEnvironmentEvidence(
            resolved_executable="/env/bin/pytest", path_value="/env/bin",
            python_executable="/env/bin/python", python_version="3.11.0",
            sys_prefix="/env", packages_fingerprint="fp-without-orchestrator",
        )
        env_with_dependency = ValidationEnvironmentEvidence(
            resolved_executable="/env/bin/pytest", path_value="/env/bin",
            python_executable="/env/bin/python", python_version="3.11.0",
            sys_prefix="/env", packages_fingerprint="fp-with-orchestrator",
        )
        assert env_without_dependency.fingerprint != env_with_dependency.fingerprint

        def _record_validation_run(run_id: str, environment: ValidationEnvironmentEvidence, *, passed: bool) -> None:
            validation_store.set_project_commands(
                f"proj:{run_id}",
                [ValidationCommand(validation_id="qa-tests", kind=ValidationKind.UNIT_TEST, argv=("pytest", "-q"))],
            )
            result = ValidationResult(
                validation_run_id=run_id, validation_id="qa-tests", kind=ValidationKind.UNIT_TEST,
                required=True, argv=("pytest", "-q"),
                status=ValidationStatus.PASSED if passed else ValidationStatus.FAILED,
                started_at=UTC_NOW, finished_at=UTC_NOW, exit_code=0 if passed else 2,
                environment=environment,
            )
            validation_store.record_result(run_id, f"proj:{run_id}", result)

        _record_validation_run("vrun-fail", env_without_dependency, passed=False)
        _record_validation_run("vrun-pass", env_with_dependency, passed=True)

        def _fail_for(request):
            return QAResult(
                engine_id="fake-qa", engine_run_id="vrun-fail", observed_head_sha=request.head_sha,
                started_at=UTC_NOW, finished_at=UTC_NOW,
                tests_executed=("qa-tests",), passed_count=0, failed_count=1,
                regressions=("qa-tests (failed, exit=2)",), requires_coding_agent=True,
                failure_classifications=(FailureClassification.REGRESSION,),
            )

        def _pass_for(request):
            return QAResult(
                engine_id="fake-qa", engine_run_id="vrun-pass", observed_head_sha=request.head_sha,
                started_at=UTC_NOW, finished_at=UTC_NOW,
                tests_executed=("qa-tests",), passed_count=1, failed_count=0,
            )

        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        engine = WorkItemFlowFakeEngine(dev_actions=[
            _commit_action("feature.py", "x = 1\n", "DEV A implementation"),
            None,  # DEV B: no change
            None,  # DEV FIX: no change — exactly the real WI-02 pattern
        ])
        selector = _real_worker_selector([alice, victor])
        qa_engine = DynamicQAEngine([_fail_for, _pass_for])
        manager = MVPManager(
            project_store, handoff_store, selector, engine,
            git_governance_service=git_service, qa_engine=qa_engine,
            qa_policy=QAPolicy(max_qa_cycles=3, required_invariant_ids=("workitem-qa-check",)), qa_run_store=qa_run_store,
            validation_store=validation_store,
            clock=lambda: UTC_NOW, id_factory=_counting_id_factory(),
        )

        first = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert first.work_item.status is WorkItemStatus.NEEDS_REWORK

        second = asyncio.run(manager.run_next_work_item("mvp-1"))

        runs = qa_run_store.list_for_work_item("wi-1")
        assert len(runs) == 2
        assert runs[0].verdict.status is QAVerdictStatus.FAIL
        # The would-be PASS must be downgraded, never a silent merge:
        assert runs[1].verdict.status is QAVerdictStatus.INCONCLUSIVE
        assert VALIDATION_ENVIRONMENT_CHANGED in runs[1].verdict.reason

        assert second.work_item.status is not WorkItemStatus.COMPLETED
        record = git_store.get("wi-1")
        assert record.status is not GitWorkItemStatus.MERGED

    def test_fail_then_pass_under_the_same_environment_still_passes(self, tmp_path: Path) -> None:
        """Control case: identical environment fingerprints must never be
        blocked by this check — a genuine DEV FIX that actually resolves
        the failure still merges normally."""
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        git_service, git_store = _git_service(tmp_path)
        qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
        validation_store = ValidationStore(tmp_path / "validation.sqlite3", clock=lambda: UTC_NOW)

        same_environment = ValidationEnvironmentEvidence(
            resolved_executable="/env/bin/pytest", path_value="/env/bin",
            python_executable="/env/bin/python", python_version="3.11.0",
            sys_prefix="/env", packages_fingerprint="fp-stable",
        )

        def _record_validation_run(run_id: str, *, passed: bool) -> None:
            validation_store.set_project_commands(
                f"proj:{run_id}",
                [ValidationCommand(validation_id="qa-tests", kind=ValidationKind.UNIT_TEST, argv=("pytest", "-q"))],
            )
            result = ValidationResult(
                validation_run_id=run_id, validation_id="qa-tests", kind=ValidationKind.UNIT_TEST,
                required=True, argv=("pytest", "-q"),
                status=ValidationStatus.PASSED if passed else ValidationStatus.FAILED,
                started_at=UTC_NOW, finished_at=UTC_NOW, exit_code=0 if passed else 2,
                environment=same_environment,
            )
            validation_store.record_result(run_id, f"proj:{run_id}", result)

        _record_validation_run("vrun-fail", passed=False)
        _record_validation_run("vrun-pass", passed=True)

        def _fail_for(request):
            return QAResult(
                engine_id="fake-qa", engine_run_id="vrun-fail", observed_head_sha=request.head_sha,
                started_at=UTC_NOW, finished_at=UTC_NOW,
                tests_executed=("qa-tests",), passed_count=0, failed_count=1,
                regressions=("qa-tests (failed, exit=2)",), requires_coding_agent=True,
                failure_classifications=(FailureClassification.REGRESSION,),
            )

        def _pass_for(request):
            return QAResult(
                engine_id="fake-qa", engine_run_id="vrun-pass", observed_head_sha=request.head_sha,
                started_at=UTC_NOW, finished_at=UTC_NOW,
                tests_executed=("qa-tests",), passed_count=1, failed_count=0,
            )

        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        engine = WorkItemFlowFakeEngine(dev_actions=[
            _commit_action("feature.py", "x = 1  # buggy\n", "DEV A implementation"),
            None,  # DEV B: no change
            _commit_action("feature.py", "x = 2  # fixed\n", "DEV FIX"),
        ])
        selector = _real_worker_selector([alice, victor])
        qa_engine = DynamicQAEngine([_fail_for, _pass_for])
        manager = MVPManager(
            project_store, handoff_store, selector, engine,
            git_governance_service=git_service, qa_engine=qa_engine,
            qa_policy=QAPolicy(max_qa_cycles=3, required_invariant_ids=("workitem-qa-check",)), qa_run_store=qa_run_store,
            validation_store=validation_store,
            clock=lambda: UTC_NOW, id_factory=_counting_id_factory(),
        )

        asyncio.run(manager.run_next_work_item("mvp-1"))
        second = asyncio.run(manager.run_next_work_item("mvp-1"))

        runs = qa_run_store.list_for_work_item("wi-1")
        assert runs[1].verdict.status is QAVerdictStatus.PASS
        assert second.work_item.status is WorkItemStatus.COMPLETED
        assert git_store.get("wi-1").status is GitWorkItemStatus.MERGED


# --- S/U: QA never PASSes on a workspace/SHA it cannot trust ----------------


class TestWorkItemQAIntegrityGuards:
    def test_dirty_workspace_before_qa_never_passes(self, tmp_path: Path) -> None:
        """S: a real, non-noise uncommitted file before QA blocks the
        WorkItem outright — QA is never even invoked on untrustworthy
        content."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[
                _commit_action("feature.py", "x = 1\n", "DEV A"),
                _dirty_untracked_action("leftover.txt", "oops\n"),
            ],
        )
        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.BLOCKED
        assert len(stack["qa_engine"].requests) == 0  # QA never even ran
        assert stack["git_store"].get("wi-1").status is not GitWorkItemStatus.MERGED

    def test_qa_reporting_a_mismatched_observed_sha_never_passes(self, tmp_path: Path) -> None:
        """U: even a QA engine bug (reporting evidence for the wrong SHA)
        can never produce a PASS — the exact-SHA check is never bypassed."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")

        def _wrong_sha(request):
            return _qa_result(head_sha="0" * 40)  # never the real requested head_sha

        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
            qa_script=[_wrong_sha],
        )
        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.NEEDS_REWORK  # not COMPLETED
        assert stack["git_store"].get("wi-1").status is not GitWorkItemStatus.MERGED


# --- V: DEV B quota wait / resume -------------------------------------------


class TestWorkItemDevBQuotaWait:
    def test_scoped_review_guide_failure_keeps_wait_resumable(self, tmp_path: Path, monkeypatch) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A", instruction_scope="backend")
        for path in ("AGENTS.md", "resources/roles/dev/AGENTS.md", "resources/roles/review/AGENTS.md"):
            guide = repo / path
            guide.parent.mkdir(parents=True, exist_ok=True)
            guide.write_text(f"base guide {path}\n")
        _run_git(repo, "add", "AGENTS.md", "resources")
        _run_git(repo, "commit", "-m", "guides")
        git_service, _ = _git_service(tmp_path)
        clock_box = {"now": UTC_NOW}
        reset_at = UTC_NOW + timedelta(hours=2)
        quota_error = NoEligibleWorkerError(
            WorkerSelectionRequest(required_capabilities=frozenset({"developer"}), author_worker_id="alice"),
            diagnostics=(ProviderSelectionDiagnostic(
                provider="openai", available=False, reason="quota_exhausted", reset_at=(reset_at,),
            ),),
        )
        engine = WorkItemFlowFakeEngine(dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None])
        manager = MVPManager(
            project_store, handoff_store, ScriptedWorkerSelector([alice, quota_error, victor]), engine,
            git_governance_service=git_service, qa_engine=DynamicQAEngine(),
            qa_policy=QAPolicy(required_invariant_ids=("workitem-qa-check",)),
            qa_run_store=QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW),
            wait_store=WaitStore(tmp_path / "wait.sqlite3", clock=lambda: clock_box["now"]),
            clock=lambda: clock_box["now"], id_factory=_counting_id_factory(),
        )
        first = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert first.work_item.status is WorkItemStatus.WAITING
        clock_box["now"] = reset_at + timedelta(minutes=1)
        original_read = git_service.read_file_at
        monkeypatch.setattr(git_service, "read_file_at", lambda *args, **kwargs: (
            None if kwargs["path"] == "resources/roles/review/AGENTS.md" else original_read(*args, **kwargs)
        ))
        with pytest.raises(MVPManagerError, match="resources/roles/review/AGENTS.md"):
            asyncio.run(manager.run_next_work_item("mvp-1"))
        assert project_store.get_work_item("wi-1").status is WorkItemStatus.WAITING
        assert len(engine.requests) == 1

    def test_no_eligible_dev_b_waits_then_resumes_on_reset(self, tmp_path: Path) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A", instruction_scope="backend")
        _commit_real_guides(repo)
        git_service, git_store = _git_service(tmp_path)
        qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
        branches: list[str] = []
        engine = WorkItemFlowFakeEngine(dev_actions=[
            _commit_action("resources/roles/qa/AGENTS.md", "replacement guide after base\n", "DEV A"),
            lambda repo: branches.append(_checked_out_branch(repo)),
        ])
        clock_box = {"now": UTC_NOW}
        wait_store = WaitStore(tmp_path / "wait.sqlite3", clock=lambda: clock_box["now"])
        reset_at = UTC_NOW + timedelta(hours=2)
        quota_error = NoEligibleWorkerError(
            WorkerSelectionRequest(required_capabilities=frozenset({"developer"}), author_worker_id="alice"),
            diagnostics=(
                ProviderSelectionDiagnostic(
                    provider="openai", available=False, reason="quota_exhausted", reset_at=(reset_at,),
                ),
            ),
        )
        selector = ScriptedWorkerSelector([alice, quota_error, victor])
        qa_engine = DynamicQAEngine()
        manager = MVPManager(
            project_store, handoff_store, selector, engine,
            git_governance_service=git_service, qa_engine=qa_engine, qa_policy=QAPolicy(required_invariant_ids=("workitem-qa-check",)),
            qa_run_store=qa_run_store, wait_store=wait_store,
            clock=lambda: clock_box["now"], id_factory=_counting_id_factory(),
        )

        first = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert first.work_item.status is WorkItemStatus.WAITING
        assert first.wait is not None and first.wait.phase.value == "dev_b_review"

        _run_git(repo, "switch", "main")  # another WorkItem or the operator moved the checkout
        clock_box["now"] = reset_at + timedelta(minutes=1)
        second = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert branches == ["work/wi-1"]
        assert second.work_item.status is WorkItemStatus.COMPLETED
        assert [request.author_worker_id for request in selector.requests] == [None, "alice", "alice"]
        assessment = selector.requests[0].complexity_assessment
        assert assessment is not None
        assert all(request.complexity_assessment == assessment for request in selector.requests)
        dev_requests = [r for r in engine.requests if r.role == "developer"]
        assert dev_requests[0].worker.worker_id == "alice"
        assert dev_requests[1].worker.worker_id == "victor"
        resumed = dev_requests[1].instructions
        assert "Recette du produit (DEV B)" in resumed
        assert "replacement guide after base" not in resumed
        assert resumed.index("Code review:") < resumed.index("Product review:")
        assert git_store.get("wi-1").status is GitWorkItemStatus.MERGED

    def test_structurally_no_second_developer_blocks_not_waits(self, tmp_path: Path) -> None:
        """Only one developer configured at all — a structural gap, never
        a silent same-worker fallback."""
        alice = _worker("alice")
        stack = _new_stack(
            tmp_path, workers=[alice],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A")],
        )
        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.BLOCKED
        assert "DEV B" in (result.work_item.blocked_reason or "")
        assert stack["git_store"].get("wi-1").status is not GitWorkItemStatus.MERGED


# --- Worker pool fallback (2026-09-17): >= 2 independent workers per -------
# --- participating provider, so provider exhaustion never forces a WAIT ----
# --- while another eligible worker exists.                                --
#
# CASE C (both providers available, cross-provider preferred for DEV B) is
# already fully covered by the nominal happy-path tests above (alice/victor,
# via ``_real_worker_selector`` where both providers are always available) —
# not duplicated here.


class TestWorkItemWorkerPoolSameProviderFallback:
    def test_dev_b_falls_back_to_same_provider_when_the_other_provider_is_exhausted_anthropic_only(
        self, tmp_path: Path,
    ) -> None:
        """CASE A: anthropic AVAILABLE, openai QUOTA_EXHAUSTED. DEV A picks
        the higher-priority anthropic worker (alice); DEV B must never wait
        for openai to reset — it falls back to the second anthropic worker
        (bob) instead, and the WorkItem completes straight through QA."""
        alice, bob = _worker("alice", priority=100), _worker("bob", priority=90)
        victor = _worker("victor", provider="openai", backend="codex", priority=100)
        oscar = _worker("oscar", provider="openai", backend="codex", priority=90)
        stack = _new_stack(
            tmp_path, workers=[alice, bob, victor, oscar],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
            unavailable_provider="openai",
        )

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert result.wait is None
        dev_requests = [r for r in stack["engine"].requests if r.role == "developer"]
        assert [r.worker.worker_id for r in dev_requests] == ["alice", "bob"]
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED

    def test_dev_b_falls_back_to_same_provider_when_the_other_provider_is_exhausted_openai_only(
        self, tmp_path: Path,
    ) -> None:
        """CASE B: anthropic QUOTA_EXHAUSTED, openai AVAILABLE — the mirror
        of CASE A. DEV A/DEV B both come from the openai pool (victor/
        oscar); the WorkItem never waits for anthropic to reset."""
        alice, bob = _worker("alice", priority=100), _worker("bob", priority=90)
        victor = _worker("victor", provider="openai", backend="codex", priority=100)
        oscar = _worker("oscar", provider="openai", backend="codex", priority=90)
        stack = _new_stack(
            tmp_path, workers=[alice, bob, victor, oscar],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
            unavailable_provider="anthropic",
        )

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert result.wait is None
        dev_requests = [r for r in stack["engine"].requests if r.role == "developer"]
        assert [r.worker.worker_id for r in dev_requests] == ["victor", "oscar"]
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED


# --- P13.7: a pre-execution preparation failure must never orphan a -------
# --- WorkItem RUNNING with zero ExecutionRecord — the real defect ---------
# --- AIDO Code's own WI-M8-01 revealed (see ROADMAP.md, P13.7). Two ------
# --- independent sites had this shape: _execute_work_item's own -----------
# --- prepare_work_item() call (shared by the fresh-candidate path AND -----
# --- both _try_resume_due_wait/_try_resume_recovery_required, since all ---
# --- three delegate to it), and _resume_dev_b_wait's own ------------------
# --- reconcile()/GitHeadDriftError call.                                  --


class TestPreExecutionFailureNeverOrphansAWorkItem:
    def test_dirty_tracked_tree_leaves_a_ready_workitem_ready_then_recovers_after_cleanup(
        self, tmp_path: Path,
    ) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
        )
        _dirty_tracked_file(stack["repo"])

        with pytest.raises(DirtyWorkingTreeError):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        # Durably READY — never RUNNING, FAILED, or BLOCKED.
        work_item = stack["project_store"].get_work_item("wi-1")
        assert work_item.status is WorkItemStatus.READY
        # No worker execution was ever launched (the fake engine is the
        # only thing that could ever produce an ExecutionRecord here, and
        # it was never called) and no handoff falsely claims one happened.
        assert stack["engine"].requests == []
        assert stack["handoff_store"].latest_for_work_item("wi-1") is None
        # The MVP itself is not prematurely marked RUNNING either — no
        # attempt genuinely started.
        assert stack["project_store"].get_mvp("mvp-1").status is MVPStatus.PLANNED

        # Recovery after cleanup: commit the previously-dirty file, then
        # the exact same WorkItem is selected normally and a real attempt
        # now completes — no manual id/MVP change needed, exactly what
        # should have happened for the real WI-M8-01 case.
        _run_git(stack["repo"], "add", "README.md")
        _run_git(stack["repo"], "commit", "-m", "commit the previously-dirty file")

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        dev_requests = [r for r in stack["engine"].requests if r.role == "developer"]
        assert [r.worker.worker_id for r in dev_requests] == ["alice", "victor"]
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED

    def test_dirty_tracked_tree_leaves_a_needs_rework_workitem_needs_rework(
        self, tmp_path: Path,
    ) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(tmp_path, workers=[alice, victor])
        project_store, handoff_store = stack["project_store"], stack["handoff_store"]
        project_store.mark_work_item_ready("wi-1")
        project_store.mark_work_item_running("wi-1")
        project_store.mark_work_item_needs_rework("wi-1")
        handoff_store.create(
            handoff_id="prior-qa-findings", project_id="proj-1", mvp_id="mvp-1",
            work_item_id="wi-1", objective="A", execution_id="exec-prior", worker_id="alice",
            open_issues="QA found: missing edge case coverage", next_action="fix and re-run QA",
            git_sha_after="deadbeef", created_at=UTC_NOW,
        )
        _dirty_tracked_file(stack["repo"])

        with pytest.raises(DirtyWorkingTreeError):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        # Durably NEEDS_REWORK — the prior QA-findings context (an
        # unrelated dirty tree is not a QA cycle) is neither lost nor
        # incremented; no new execution/handoff was ever recorded.
        work_item = project_store.get_work_item("wi-1")
        assert work_item.status is WorkItemStatus.NEEDS_REWORK
        assert stack["engine"].requests == []
        latest = handoff_store.latest_for_work_item("wi-1")
        assert latest is not None
        assert latest.handoff_id == "prior-qa-findings"
        assert latest.open_issues == "QA found: missing edge case coverage"

    def test_dirty_tracked_tree_leaves_a_recovery_required_workitem_recovery_required(
        self, tmp_path: Path,
    ) -> None:
        """RECOVERY_REQUIRED resume (_try_resume_recovery_required) also
        delegates to _execute_work_item — covered by the same fix, proven
        here directly rather than assumed."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        project_store.mark_work_item_ready("wi-1")
        project_store.mark_work_item_running("wi-1")
        project_store.mark_work_item_recovery_required("wi-1")
        git_service, git_store = _git_service(tmp_path)
        qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
        execution_store = ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW)
        engine = WorkItemFlowFakeEngine(dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None])
        selector = _real_worker_selector([alice, victor])
        qa_engine = DynamicQAEngine()
        manager = MVPManager(
            project_store, handoff_store, selector, engine,
            git_governance_service=git_service, qa_engine=qa_engine,
            qa_policy=QAPolicy(required_invariant_ids=("workitem-qa-check",)),
            qa_run_store=qa_run_store, execution_store=execution_store,
            clock=lambda: UTC_NOW, id_factory=_counting_id_factory(),
        )
        _dirty_tracked_file(repo)

        with pytest.raises(DirtyWorkingTreeError):
            asyncio.run(manager.run_next_work_item("mvp-1"))

        # Durably RECOVERY_REQUIRED — never re-orphaned into a second,
        # indistinguishable RUNNING state.
        work_item = project_store.get_work_item("wi-1")
        assert work_item.status is WorkItemStatus.RECOVERY_REQUIRED
        assert engine.requests == []

        _run_git(repo, "add", "README.md")
        _run_git(repo, "commit", "-m", "commit the previously-dirty file")

        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert git_store.get("wi-1").status is GitWorkItemStatus.MERGED

    def test_git_head_drift_on_dev_b_resume_never_marks_the_workitem_running(
        self, tmp_path: Path,
    ) -> None:
        """The second, independent pre-execution failure site this fix
        covers: _resume_dev_b_wait's own GitHeadDriftError (reconcile()),
        which mark_work_item_running()/wait_coordinator.resolve() used to
        precede. DEV A's own ExecutionRecord already exists here (from
        before the wait), so — unlike the fresh-candidate case —
        RecoveryCoordinator would see a RUNNING WorkItem whose last
        execution is already SUCCEEDED and do nothing
        (recovery.py: "already SUCCEEDED ... out of scope here"): exactly
        the same durable-orphan shape as WI-M8-01, reached a different
        way."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        git_service, git_store = _git_service(tmp_path)
        qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
        engine = WorkItemFlowFakeEngine(dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None])
        clock_box = {"now": UTC_NOW}
        wait_store = WaitStore(tmp_path / "wait.sqlite3", clock=lambda: clock_box["now"])
        reset_at = UTC_NOW + timedelta(hours=2)
        quota_error = NoEligibleWorkerError(
            WorkerSelectionRequest(required_capabilities=frozenset({"developer"}), author_worker_id="alice"),
            diagnostics=(
                ProviderSelectionDiagnostic(
                    provider="openai", available=False, reason="quota_exhausted", reset_at=(reset_at,),
                ),
            ),
        )
        selector = ScriptedWorkerSelector([alice, quota_error, victor])
        qa_engine = DynamicQAEngine()
        manager = MVPManager(
            project_store, handoff_store, selector, engine,
            git_governance_service=git_service, qa_engine=qa_engine,
            qa_policy=QAPolicy(required_invariant_ids=("workitem-qa-check",)),
            qa_run_store=qa_run_store, wait_store=wait_store,
            clock=lambda: clock_box["now"], id_factory=_counting_id_factory(),
        )

        first = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert first.work_item.status is WorkItemStatus.WAITING
        assert first.wait is not None and first.wait.phase.value == "dev_b_review"

        # A real, external, non-noise commit lands on the governed work
        # branch after DEV A's own head was captured — never known to
        # this reconciliation (known_execution_shas/noise_path_prefixes).
        work_branch = git_store.get("wi-1").work_branch
        _run_git(repo, "checkout", work_branch)
        (repo / "external.txt").write_text("drift\n")
        _run_git(repo, "add", "external.txt")
        _run_git(repo, "commit", "-m", "external drift, never known to git governance")
        _run_git(repo, "checkout", "main")

        clock_box["now"] = reset_at + timedelta(minutes=1)
        with pytest.raises(GitHeadDriftError):
            asyncio.run(manager.run_next_work_item("mvp-1"))

        # Durably WAITING — the resume attempt never began, so it was
        # never marked RUNNING, and the wait itself was never consumed
        # (a later, real fix to the drift lets the exact same wait resume
        # cleanly, never a lost/orphaned resume).
        work_item = project_store.get_work_item("wi-1")
        assert work_item.status is WorkItemStatus.WAITING
        due_again = None
        if manager._wait_coordinator is not None:
            due_again = manager._wait_coordinator.find_due(mvp_id="mvp-1")
        assert due_again is not None and due_again.phase.value == "dev_b_review"
        # No new developer execution beyond DEV A's own, already-real one.
        dev_requests = [r for r in engine.requests if r.role == "developer"]
        assert len(dev_requests) == 1
        assert dev_requests[0].worker.worker_id == "alice"


class TestOnEventFineGrainedEvents:
    """P18-02: DEV A/DEV B/DEV FIX/QA/Git live events + metadata, emitted
    by the exact components that own each fact (MVPManager itself —
    never reconstructed by OrchestratorEngine)."""

    def test_full_happy_path_emits_events_in_order_with_real_metadata(self, tmp_path: Path) -> None:
        alice = _worker("alice")  # anthropic/claude_code, profile_id="default", quality_tier=STANDARD, reasoning_effort=None
        victor = Worker.with_single_profile(
            worker_id="victor", display_name="Victor", provider="openai", backend="codex",
            model="m", reasoning_effort="medium", capabilities=frozenset({"developer"}),
        )
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A implementation"), None],
        )
        manager = stack["manager"]
        seen: list[EngineEvent] = []

        result = asyncio.run(manager.run_next_work_item("mvp-1", on_event=seen.append))
        assert result.work_item.status is WorkItemStatus.COMPLETED

        kinds = [e.kind for e in seen]
        assert kinds == [
            "work_item.started",
            "dev_a.selected", "dev_a.started", "dev_a.completed",
            "dev_b.selected", "dev_b.started", "dev_b.completed",
            "qa.started", "qa.pass",
            "git.merge_ready", "git.merge_completed",
        ]
        for event in seen:
            assert event.project_id == "proj-1"
            assert event.mvp_id == "mvp-1"
            assert event.work_item_id == "wi-1"

        by_kind = {e.kind: e for e in seen}

        dev_a_selected = by_kind["dev_a.selected"]
        assert dev_a_selected.phase == "dev_a"
        assert dev_a_selected.worker_id == "alice"
        assert dev_a_selected.worker_display_name == "Alice"
        assert dev_a_selected.provider == "anthropic"
        assert dev_a_selected.backend == "claude_code"
        assert dev_a_selected.profile_id == "default"
        assert dev_a_selected.quality_tier == "STANDARD"
        assert dev_a_selected.model == "m-alice"
        assert dev_a_selected.reasoning_effort is None  # never fabricated
        assert dev_a_selected.execution_id is not None
        assert by_kind["dev_a.started"].execution_id == dev_a_selected.execution_id

        dev_a_completed = by_kind["dev_a.completed"]
        assert dev_a_completed.status == "succeeded"
        assert dev_a_completed.commit_sha is not None

        dev_b_selected = by_kind["dev_b.selected"]
        assert dev_b_selected.phase == "dev_b"
        assert dev_b_selected.worker_id == "victor"  # a genuinely different worker from DEV A
        assert dev_b_selected.provider == "openai"
        assert dev_b_selected.backend == "codex"
        assert dev_b_selected.reasoning_effort == "medium"  # real provenance, never guessed from worker_id

        dev_b_completed = by_kind["dev_b.completed"]
        assert dev_b_completed.status == "succeeded"
        # DEV B made no change (dev_actions[1] is None) -> same head as DEV A.
        assert dev_b_completed.commit_sha == dev_a_completed.commit_sha

        assert by_kind["qa.pass"].status == "pass"

        record = stack["git_store"].get("wi-1")
        merge_completed = by_kind["git.merge_completed"]
        assert merge_completed.commit_sha == record.merged_sha
        assert merge_completed.payload == {"tag": "feature/wi-1/done"}

    def test_qa_fail_then_dev_fix_qa_pass_emits_dev_fix_and_qa_events(self, tmp_path: Path) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")

        def _fail_for(request):
            return _qa_result(head_sha=request.head_sha, regressions=("tests/test_x.py::test_foo",))

        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            work_item_options={"title": "A", "instruction_scope": "frontend"},
            dev_actions=[
                _commit_action("feature.py", "x = 1\n", "DEV A"),
                None,  # DEV B: no change
                _commit_action("feature.py", "x = 2\n", "DEV FIX"),
            ],
            qa_script=[_fail_for],  # first QA fails; the fake defaults to PASS afterwards
        )
        for role in (None, "dev", "review", "qa", "ux", "ui"):
            path = "AGENTS.md" if role is None else f"resources/roles/{role}/AGENTS.md"
            guide = stack["repo"] / path
            guide.parent.mkdir(parents=True, exist_ok=True)
            guide.write_text(f"guide {role}\n")
        _run_git(stack["repo"], "add", "AGENTS.md", "resources")
        _run_git(stack["repo"], "commit", "-m", "guides")
        manager = stack["manager"]

        seen_first: list[EngineEvent] = []
        first = asyncio.run(manager.run_next_work_item("mvp-1", on_event=seen_first.append))
        assert first.work_item.status is WorkItemStatus.NEEDS_REWORK
        assert [e.kind for e in seen_first] == [
            "work_item.started",
            "dev_a.selected", "dev_a.started", "dev_a.completed",
            "dev_b.selected", "dev_b.started", "dev_b.completed",
            "qa.started", "qa.fail",
        ]
        assert [e for e in seen_first if e.kind == "qa.fail"][0].status == "fail"
        # QA FAIL -> never a merge event of any kind.
        assert not any(e.kind.startswith("git.") for e in seen_first)

        seen_second: list[EngineEvent] = []
        second = asyncio.run(manager.run_next_work_item("mvp-1", on_event=seen_second.append))
        assert second.work_item.status is WorkItemStatus.COMPLETED
        assert [e.kind for e in seen_second] == [
            "work_item.started",
            "dev_fix.selected", "dev_fix.started", "dev_fix.completed",
            "qa.started", "qa.pass",
            "git.merge_ready", "git.merge_completed",
        ]
        dev_fix_events = [e for e in seen_second if e.phase == "dev_fix"]
        assert len(dev_fix_events) == 3
        # Rework has no author exclusion (unlike DEV B) -> same selection
        # rule as DEV A, never guessed/hardcoded here.
        assert all(e.worker_id == "alice" for e in dev_fix_events)
        fix_prompt = stack["engine"].requests[2].instructions
        assert "guide dev" in fix_prompt and "guide ux" in fix_prompt and "guide ui" in fix_prompt
        assert "guide review" not in fix_prompt
        assert "guide qa" not in fix_prompt and "Product review:" not in fix_prompt

    def test_on_event_none_is_unaffected(self, tmp_path: Path) -> None:
        """Byte-for-byte pre-P18 behavior when on_event is omitted."""
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        stack = _new_stack(
            tmp_path, workers=[alice, victor],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A implementation"), None],
        )
        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert result.work_item.status is WorkItemStatus.COMPLETED


class CancellableQAEngine:
    """A QAEngine Protocol fake that also exposes ``run_async`` (P18-03) —
    proves ``MVPManager._run_qa_cycle`` prefers it over
    ``asyncio.to_thread(self.run, ...)`` (the synchronous ``.run()`` must
    never be called when ``run_async`` exists), and lets a test drive a
    real ``asyncio.CancelledError`` into a QA attempt genuinely in
    flight."""

    engine_id = "fake-qa"

    def __init__(self, script: list | None = None, *, started_event: "asyncio.Event | None" = None) -> None:
        self._script = list(script) if script is not None else []
        self._started_event = started_event
        self.run_calls = 0
        self.run_async_calls = 0
        self.requests: list = []

    def run(self, request):
        self.run_calls += 1
        raise AssertionError("MVPManager must prefer run_async over the synchronous .run() (P18-03)")

    async def run_async(self, request):
        self.run_async_calls += 1
        self.requests.append(request)
        if self._started_event is not None:
            self._started_event.set()
            await asyncio.sleep(3600)  # blocks until the test cancels the awaiting task
        if self._script:
            item = self._script.pop(0)
            if callable(item):
                return item(request)
            if item is not None:
                return item
        return _qa_result(head_sha=request.head_sha)


class TestQAPhaseInterruption:
    """P18-03: a real cancellation reaching a QA attempt genuinely in
    flight — the gap this whole extension exists to close (a plain
    ``asyncio.to_thread(self.run, ...)`` could never be reached by a real
    cancellation at all, see ``ROADMAP.md``)."""

    def test_cancellation_during_qa_marks_qarun_interrupted_never_completes_never_merges(
        self, tmp_path: Path,
    ) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        started = asyncio.Event()
        qa_engine = CancellableQAEngine(started_event=started)
        stack = _new_stack(
            tmp_path, workers=[alice, victor], qa_engine=qa_engine,
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
        )
        manager = stack["manager"]
        seen: list[EngineEvent] = []

        async def _drive_and_cancel() -> None:
            task = asyncio.ensure_future(manager.run_next_work_item("mvp-1", on_event=seen.append))
            await started.wait()  # QA is genuinely running now, not merely scheduled
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_drive_and_cancel())

        assert qa_engine.run_calls == 0  # never the synchronous fallback
        assert qa_engine.run_async_calls == 1

        runs = stack["qa_run_store"].list_for_work_item("wi-1")
        assert len(runs) == 1
        assert runs[0].status is QARunStatus.INTERRUPTED
        assert runs[0].verdict is None  # never a fabricated PASS/FAIL

        work_item = stack["project_store"].get_work_item("wi-1")
        assert work_item.status is WorkItemStatus.RUNNING  # never COMPLETED

        record = stack["git_store"].get("wi-1")
        assert record.status is not GitWorkItemStatus.MERGED

        kinds = [e.kind for e in seen]
        assert kinds[-3:] == ["run.interruption_requested", "qa.interrupted", "run.interrupted"]
        assert "git.merge_ready" not in kinds
        assert "git.merge_completed" not in kinds


class TestQAOnlyResumeAfterInterruption:
    """P18-03: a WorkItem recovered from a QA-phase interruption resumes
    with a brand-new QA attempt only — DEV A/DEV B are never replayed
    (the gap ``RecoveryCoordinator`` did not originally cover — see
    ``ROADMAP.md``)."""

    def _seed_interrupted_qa_state(self, tmp_path: Path) -> dict:
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        execution_store = ExecutionStore(tmp_path / "exec.sqlite3", clock=lambda: UTC_NOW)
        qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
        git_service, git_store = _git_service(tmp_path)

        # Simulates DEV A -> DEV B corrective review already having
        # really happened and succeeded, exactly via the same real
        # GitGovernanceService calls _run_development itself makes.
        git_service.prepare_work_item(
            project_id="proj-1", mvp_id="mvp-1", work_item_id="wi-1", repository_path=repo,
        )
        _commit_action("feature.py", "x = 1\n", "DEV A+B result")(repo)
        head_record = git_service.capture_head("wi-1", repository_path=repo)
        base_sha, head_sha = head_record.base_sha, head_record.current_head_sha

        execution_store.create(
            execution_id="exec-devb", task_id="wi-1", worker_id="alice",
            provider="anthropic", backend="claude_code", model="sonnet", role="developer",
            started_at=UTC_NOW,
        )
        execution_store.mark_succeeded("exec-devb", git_sha_after=head_sha, finished_at=UTC_NOW)

        # The QA attempt that was actually interrupted mid-flight.
        qa_run = new_qa_run(
            project_id="proj-1", mvp_id="mvp-1", work_item_id="wi-1",
            engine_id="fake-qa", phase=QAPhase.FINAL_VERIFICATION,
            expected_base_sha=base_sha, expected_head_sha=head_sha,
            policy=QAPolicy(required_invariant_ids=("workitem-qa-check",)), manifest=QAEvidenceManifest(),
            clock=lambda: UTC_NOW, id_factory=lambda: "qarun-original",
        )
        qa_run_store.create(qa_run)
        qa_run_store.update_status(qa_run.run_id, QARunStatus.RUNNING)

        project_store.refresh_readiness("mvp-1")
        project_store.mark_work_item_running("wi-1")

        coordinator = RecoveryCoordinator(
            execution_store, handoff_store, project_store, qa_run_store=qa_run_store, clock=lambda: UTC_NOW,
        )
        updated = coordinator.reconcile_work_item(
            project_id="proj-1", mvp_id="mvp-1", work_item=project_store.get_work_item("wi-1"),
        )
        assert updated is not None and updated.status is WorkItemStatus.RECOVERY_REQUIRED
        assert qa_run_store.get(qa_run.run_id).status is QARunStatus.INTERRUPTED

        return dict(
            repo=repo, project_store=project_store, handoff_store=handoff_store,
            execution_store=execution_store, qa_run_store=qa_run_store,
            git_service=git_service, git_store=git_store, base_sha=base_sha, head_sha=head_sha,
        )

    def test_resume_launches_fresh_qa_only_never_replays_dev_and_merges_on_pass(self, tmp_path: Path) -> None:
        seeded = self._seed_interrupted_qa_state(tmp_path)
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        dev_engine = WorkItemFlowFakeEngine(dev_actions=[])  # must never be called
        qa_engine = DynamicQAEngine([])  # defaults to PASS on the request's own head_sha
        selector = _real_worker_selector([alice, victor])
        manager = _manager(
            seeded["project_store"], seeded["handoff_store"], selector, dev_engine,
            git_governance_service=seeded["git_service"], qa_engine=qa_engine,
            qa_run_store=seeded["qa_run_store"], execution_store=seeded["execution_store"],
        )

        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert dev_engine.requests == []  # DEV A/DEV B never replayed
        assert result.work_item.status is WorkItemStatus.COMPLETED
        runs = seeded["qa_run_store"].list_for_work_item("wi-1")
        assert len(runs) == 2  # the original interrupted run + a brand-new one
        assert runs[0].run_id == "qarun-original" and runs[0].status is QARunStatus.INTERRUPTED
        assert runs[-1].status is QARunStatus.COMPLETED
        record = seeded["git_store"].get("wi-1")
        assert record.status is GitWorkItemStatus.MERGED

    def test_resumed_qa_starts_on_the_work_branch_whatever_is_checked_out(self, tmp_path: Path) -> None:
        seeded = self._seed_interrupted_qa_state(tmp_path)
        _run_git(seeded["repo"], "switch", "main")
        branches: list[str] = []

        def record_branch(request):
            branches.append(_checked_out_branch(seeded["repo"]))
            return _qa_result(head_sha=request.head_sha)

        manager = _manager(
            seeded["project_store"], seeded["handoff_store"], _real_worker_selector([_worker("alice")]),
            WorkItemFlowFakeEngine(dev_actions=[]),
            git_governance_service=seeded["git_service"], qa_engine=DynamicQAEngine([record_branch]),
            qa_run_store=seeded["qa_run_store"], execution_store=seeded["execution_store"],
        )

        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert branches == ["work/wi-1"]
        assert result.work_item.status is WorkItemStatus.COMPLETED

    def test_head_drift_since_interruption_fails_closed_no_qa_no_merge(self, tmp_path: Path) -> None:
        seeded = self._seed_interrupted_qa_state(tmp_path)
        # A real, independent change landed on the governed branch after
        # the interrupted QA's own expected_head_sha was recorded.
        _commit_action("unexpected.py", "y = 1\n", "unexpected change")(seeded["repo"])

        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        dev_engine = WorkItemFlowFakeEngine(dev_actions=[])
        qa_engine = DynamicQAEngine([])
        selector = _real_worker_selector([alice, victor])
        manager = _manager(
            seeded["project_store"], seeded["handoff_store"], selector, dev_engine,
            git_governance_service=seeded["git_service"], qa_engine=qa_engine,
            qa_run_store=seeded["qa_run_store"], execution_store=seeded["execution_store"],
        )

        with pytest.raises(GitHeadDriftError):
            asyncio.run(manager.run_next_work_item("mvp-1"))

        assert dev_engine.requests == []
        assert qa_engine.requests == []  # never ran QA against an unverified head
        record = seeded["git_store"].get("wi-1")
        assert record.status is not GitWorkItemStatus.MERGED


class CancellingDevEngine:
    """A fake execution engine whose ``execute()`` raises
    ``asyncio.CancelledError`` on a chosen 0-indexed call — simulates a
    real Ctrl+C reaching a DEV A/DEV B execution in flight (P18-03),
    exactly the boundary ``RalphExecutionEngine.execute()`` itself is
    covered for separately in ``tests/test_ralph_execution_engine.py``."""

    def __init__(self, *, cancel_at_call: int) -> None:
        self._cancel_at_call = cancel_at_call
        self.calls = 0
        self.requests: list = []

    async def execute(self, request):
        self.requests.append(request)
        call_index = self.calls
        self.calls += 1
        if call_index == self._cancel_at_call:
            raise asyncio.CancelledError()
        sha = _run_git(request.workspace, "rev-parse", "HEAD").stdout.strip()
        record = ExecutionRecord(
            execution_id=request.execution_id, task_id=request.task_id, worker_id=request.worker.worker_id,
            provider=request.worker.provider, backend=request.worker.backend, model=request.model,
            role=request.role, started_at=UTC_NOW, finished_at=UTC_NOW, status=ExecutionStatus.SUCCEEDED,
            git_sha_before=sha, git_sha_after=sha,
        )
        return ExecutionResult(record=record, exit_code=0)


class TestDevPhaseInterruption:
    """P18-03: a real cancellation reaching DEV A/DEV B directly, at the
    MVPManager level (``_run_development``'s own event emission)."""

    def _stack(self, tmp_path: Path, *, cancel_at_call: int):
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        git_service, git_store = _git_service(tmp_path)
        qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
        selector = _real_worker_selector([alice, victor])
        engine = CancellingDevEngine(cancel_at_call=cancel_at_call)
        qa_engine = DynamicQAEngine([])
        manager = _manager(
            project_store, handoff_store, selector, engine,
            git_governance_service=git_service, qa_engine=qa_engine, qa_run_store=qa_run_store,
        )
        return dict(
            project_store=project_store, git_store=git_store, engine=engine, qa_engine=qa_engine, manager=manager,
        )

    def test_cancellation_during_dev_a_never_completes_never_calls_qa(self, tmp_path: Path) -> None:
        stack = self._stack(tmp_path, cancel_at_call=0)  # DEV A itself
        seen: list[EngineEvent] = []

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1", on_event=seen.append))

        assert stack["qa_engine"].requests == []  # QA never launched
        work_item = stack["project_store"].get_work_item("wi-1")
        assert work_item.status is WorkItemStatus.RUNNING  # never COMPLETED/FAILED
        record = stack["git_store"].try_get("wi-1")
        assert record is None or record.status is not GitWorkItemStatus.MERGED
        kinds = [e.kind for e in seen]
        assert kinds[-3:] == ["run.interruption_requested", "dev_a.interrupted", "run.interrupted"]

    def test_cancellation_during_dev_b_never_completes_never_calls_qa(self, tmp_path: Path) -> None:
        stack = self._stack(tmp_path, cancel_at_call=1)  # DEV A succeeds, DEV B cancelled
        seen: list[EngineEvent] = []

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1", on_event=seen.append))

        assert stack["engine"].calls == 2  # DEV A ran, DEV B was the one cancelled
        assert stack["qa_engine"].requests == []  # QA never launched
        work_item = stack["project_store"].get_work_item("wi-1")
        assert work_item.status is WorkItemStatus.RUNNING  # never COMPLETED/FAILED
        record = stack["git_store"].try_get("wi-1")
        assert record is not None and record.status is not GitWorkItemStatus.MERGED
        kinds = [e.kind for e in seen]
        assert kinds[-3:] == ["run.interruption_requested", "dev_b.interrupted", "run.interrupted"]


# --- Hotfix #58: recoverable stops, bounded recovery, explicit reopen --------


_MAX_ITER_PAYLOAD = "## Reason\nmax_iterations\n\n## Summary\n- Iterations: 5"


class StopScriptEngine:
    """Scripted per-call outcomes persisted in a real ``ExecutionStore``.

    Each entry is a kind (``ok``, ``max_iter``, ``timeout``, ``explicit_fail``,
    ``silent``, ``stale``, ``cancel``) or ``(kind, workspace_action)``. A
    ``max_iter`` run can commit useful work before stopping."""

    def __init__(self, store: ExecutionStore, script: list) -> None:
        self.store, self.script, self.requests = store, list(script), []

    async def execute(self, request) -> ExecutionResult:
        from orchestrator.ralph_execution_engine import RalphEvent

        self.requests.append(request)
        step = self.script.pop(0)
        kind, action = (step, None) if isinstance(step, str) else step
        sha_before = _run_git(request.workspace, "rev-parse", "HEAD").stdout.strip()
        self.store.create(
            execution_id=request.execution_id, task_id=request.task_id, worker_id=request.worker.worker_id,
            provider=request.worker.provider, backend=request.worker.backend, model=request.model,
            role=request.role, git_sha_before=sha_before, started_at=UTC_NOW,
        )
        if action is not None:
            action(request.workspace)
        sha_after = _run_git(request.workspace, "rev-parse", "HEAD").stdout.strip()

        def event(topic, payload=None):
            return RalphEvent(topic=topic, timestamp=UTC_NOW, payload=payload)

        eid = request.execution_id
        if kind == "quota":
            return ExecutionResult(
                record=self.store.mark_interrupted(eid, finished_at=UTC_NOW),
                interruption_reason="quota_refused", quota_refusal="usage_limit_exceeded",
            )
        if kind == "cancel":
            self.store.mark_interrupted(eid, finished_at=UTC_NOW)
            raise asyncio.CancelledError()
        if kind == "timeout":
            return ExecutionResult(
                record=self.store.mark_interrupted(eid, finished_at=UTC_NOW),
                last_output="H1 missing permission: refused in logs; H2 codec: not tested yet",
                last_output_stream="stdout",
            )
        if kind == "ok":
            record = self.store.mark_succeeded(eid, exit_code=0, git_sha_after=sha_after, finished_at=UTC_NOW)
            return ExecutionResult(record=record, exit_code=0, events=(event("work.completed"),))
        record = self.store.mark_failed(eid, exit_code=0, git_sha_after=sha_after, finished_at=UTC_NOW)
        events = {
            "max_iter": (event("loop.terminate", _MAX_ITER_PAYLOAD),),
            "explicit_fail": (event("work.failed", "tried H1 (config) and H2 (permission): both ruled out"),),
        }.get(kind, ())
        return ExecutionResult(
            record=record, exit_code=0, events=events,
            event_anomaly="stale_events" if kind == "stale" else None,
        )


def _stop_stack(tmp_path: Path, *, workers: list[Worker], script: list, dependent: bool = False,
                selector=None, **manager_kwargs):
    repo = _git_repo(tmp_path)
    project_store, handoff_store = _stores(tmp_path, repo)
    project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
    if dependent:
        project_store.create_work_item(work_item_id="wi-2", mvp_id="mvp-1", title="B", dependencies=["wi-1"])
    git_service, git_store = _git_service(tmp_path)
    qa_run_store = QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW)
    execution_store = ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW)
    engine = StopScriptEngine(execution_store, script)
    qa_engine = DynamicQAEngine()
    kwargs = dict(
        git_governance_service=git_service, qa_engine=qa_engine,
        qa_policy=QAPolicy(required_invariant_ids=("workitem-qa-check",)), qa_run_store=qa_run_store,
        execution_store=execution_store, clock=lambda: UTC_NOW, id_factory=_counting_id_factory(),
    )
    kwargs.update(manager_kwargs)
    manager = MVPManager(
        project_store, handoff_store, selector or _real_worker_selector(workers), engine, **kwargs,
    )
    return dict(
        repo=repo, project_store=project_store, handoff_store=handoff_store, git_store=git_store,
        execution_store=execution_store, engine=engine, qa_engine=qa_engine, manager=manager,
        kwargs=kwargs, git_service=git_service,
    )


def _pool() -> list[Worker]:
    return [
        _worker("alice"), _worker("victor", provider="openai", backend="codex"),
        _worker("yannick", provider="openai", backend="codex"),
    ]


def _status(stack, work_item_id: str = "wi-1") -> WorkItemStatus:
    return stack["project_store"].get_work_item(work_item_id).status


@pytest.mark.parametrize("scenario", ["normal", "concurrent_reset", "callback_failure", "pause_callback_failure"])
def test_worker_failure_on_same_local_id_in_another_project_triggers_pause(
    tmp_path, caplog, monkeypatch, scenario,
):
    workers = _pool()
    db = tmp_path / "worker_health.sqlite"
    health = WorkerHealth(db, clock=lambda: UTC_NOW)
    try:
        health.record_failure("alice", "other-project/wi-1", StopCause.TECHNICAL_ERROR)
        health.record_failure("alice", "third-project/wi-1", StopCause.TECHNICAL_ERROR)
        if scenario == "concurrent_reset":
            record_failure = health.record_failure

            def fail_and_reset(*args, **kwargs):
                outcome = record_failure(*args, **kwargs)
                other = WorkerHealth(db, clock=lambda: UTC_NOW)
                try:
                    other.reactivate("alice", "operator reset")
                finally:
                    other.close()
                return outcome

            monkeypatch.setattr(health, "record_failure", fail_and_reset)
        selector = _real_worker_selector(workers, worker_health=health)
        stack = _stop_stack(tmp_path, workers=workers, script=["silent"], selector=selector)
        events = []

        def on_event(event):
            events.append(event)
            if scenario == "callback_failure" and event.kind == "dev_a.failed":
                raise RuntimeError("could not deliver phase transition")
            if scenario == "pause_callback_failure" and event.kind == "worker.paused":
                raise RuntimeError("sensitive renderer data")

        run = stack["manager"].run_next_work_item("mvp-1", on_event=on_event)
        if scenario == "callback_failure":
            with pytest.raises(RuntimeError, match="could not deliver phase transition"):
                asyncio.run(run)
        else:
            asyncio.run(run)

        until = (UTC_NOW + timedelta(hours=1)).isoformat()
        [pause] = [e for e in events if e.kind == "worker.paused"]
        assert pause.phase == "dev_a"
        assert pause.work_item_id == "wi-1"
        assert pause.payload == dict(
            worker="alice", work_item="proj-1/wi-1", cause="technical_error", tier=1, until=until,
        )
        state = health.pause_state("alice")
        if scenario == "concurrent_reset":
            assert not state.paused
        else:
            assert state.failed_work_items[-1] == ("proj-1/wi-1", "technical_error")
        assert f"worker alice paused (tier 1, until {until}) after technical_error on proj-1/wi-1" in caplog.text
        if scenario == "pause_callback_failure":
            assert "worker.paused delivery failed" in caplog.text
            assert "sensitive renderer data" not in caplog.text
    finally:
        health.close()


def test_review_and_fix_failures_pause_workers_and_recovery_selects_alternatives(tmp_path):
    workers = _pool()
    health = WorkerHealth(tmp_path / "worker_health.sqlite", clock=lambda: UTC_NOW)
    try:
        for item in ("proj-1/wi-a", "proj-1/wi-b"):
            for worker_id in ("alice", "victor"):
                health.record_failure(worker_id, item, StopCause.TECHNICAL_ERROR)
        selector = _real_worker_selector(workers, worker_health=health)
        stack = _stop_stack(tmp_path, workers=workers, selector=selector, script=[
            ("ok", _commit_action("feature.py", "x = 1\n", "develop")), "silent", "ok", "silent",
            ("ok", _commit_action("feature.py", "x = 2\n", "fix")),
        ])
        stack["qa_engine"]._script.append(
            lambda request: _qa_result(head_sha=request.head_sha, regressions=("tests/test_x.py::test_foo",)),
        )
        events = []

        async def run_next():
            result = await stack["manager"].run_next_work_item("mvp-1", on_event=events.append)
            return result.work_item.status

        assert asyncio.run(run_next()) is WorkItemStatus.RECOVERY_REQUIRED
        assert not health.pause_state("alice").failed_work_items
        assert health.pause_state("victor").paused
        assert asyncio.run(run_next()) is WorkItemStatus.NEEDS_REWORK
        for item in ("proj-1/wi-c", "proj-1/wi-d"):
            health.record_failure("alice", item, StopCause.TECHNICAL_ERROR)
        assert asyncio.run(run_next()) is WorkItemStatus.RECOVERY_REQUIRED
        assert health.pause_state("alice").paused
        assert asyncio.run(run_next()) is WorkItemStatus.COMPLETED

        assert [(event.phase, event.worker_id) for event in events if event.kind == "worker.paused"] == [
            ("dev_b", "victor"), ("dev_fix", "alice"),
        ]
        assert [request.worker.worker_id for request in stack["engine"].requests] == [
            "alice", "victor", "yannick", "alice", "yannick",
        ]
    finally:
        health.close()


class TestRecoverableStopsAreNotTerminal:
    def test_max_iterations_after_useful_commits_resumes_dev_b_only_with_another_worker(
        self, tmp_path: Path,
    ) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[
            ("ok", _commit_action("a.py", "a = 1\n", "DEV A work")),
            ("max_iter", _commit_action("b.py", "b = 1\n", "DEV B partial work")),
            "ok",
        ])
        manager, engine = stack["manager"], stack["engine"]

        first = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert first.work_item.status is WorkItemStatus.RECOVERY_REQUIRED  # not FAILED
        assert first.failure_diagnostic is not None  # the stop stays diagnosable
        handoff = stack["handoff_store"].latest_for_work_item("wi-1")
        assert "max_iterations" in handoff.open_issues and handoff.git_sha_after
        branch_log = _run_git(stack["repo"], "log", "--format=%s", "work/wi-1").stdout
        assert "DEV A work" in branch_log and "DEV B partial work" in branch_log  # nothing lost

        second = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert second.work_item.status is WorkItemStatus.COMPLETED
        assert len(engine.requests) == 3  # DEV A was never replayed
        dev_a, failed_b, resumed_b = (r.worker.worker_id for r in engine.requests)
        assert resumed_b not in (dev_a, failed_b)  # alternative, independent worker
        assert "max_iterations" in engine.requests[2].instructions[:2000] or "stopped" in engine.requests[2].instructions
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED

    def test_timeout_in_dev_a_is_handed_to_another_worker_with_context(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[
            ("timeout", _commit_action("a.py", "a = 1\n", "DEV A partial")), "ok", "ok",
        ])
        manager, engine = stack["manager"], stack["engine"]

        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.RECOVERY_REQUIRED
        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert engine.requests[1].worker.worker_id != engine.requests[0].worker.worker_id
        assert "timeout" in engine.requests[1].instructions
        assert (stack["repo"] / "a.py").is_file()  # the partial commit survived

    def test_quota_exhausted_provider_is_skipped_on_recovery(self, tmp_path: Path) -> None:
        pool = _pool() + [_worker("lydie")]
        stack = _stop_stack(tmp_path, workers=pool, script=[("ok", _commit_action("a.py", "a=1\n", "A")), "max_iter"])
        manager = stack["manager"]
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.RECOVERY_REQUIRED
        failed_b = stack["engine"].requests[1].worker
        # The failing provider's quota is now exhausted: the selector decides.
        stack["engine"].script.append("ok")
        degraded = MVPManager(
            stack["project_store"], stack["handoff_store"],
            _real_worker_selector_with_unavailable(pool, unavailable_provider=failed_b.provider),
            stack["engine"], **stack["kwargs"],
        )
        result = asyncio.run(degraded.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert stack["engine"].requests[2].worker.provider != failed_b.provider

    def test_explicit_work_failed_stays_failed_and_blocks_dependents(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=["explicit_fail"], dependent=True)
        manager = stack["manager"]

        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.FAILED  # exit_code=0 does not soften it
        assert result.failure_diagnostic.business_verdict == "failed"
        asyncio.run(manager.run_next_work_item("mvp-1"))
        assert _status(stack, "wi-2") is WorkItemStatus.BLOCKED

    @pytest.mark.parametrize("kind", ["silent", "stale"])
    def test_exit_zero_without_reliable_success_never_completes(self, tmp_path: Path, kind: str) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[kind] * 3)
        manager = stack["manager"]

        statuses = [asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status for _ in range(3)]

        # Two bounded recoveries, then terminal: no loop, no invented success.
        assert statuses == [
            WorkItemStatus.RECOVERY_REQUIRED, WorkItemStatus.RECOVERY_REQUIRED, WorkItemStatus.FAILED,
        ]
        assert stack["qa_engine"].requests == []
        assert stack["git_store"].get("wi-1").status is not GitWorkItemStatus.MERGED

    def test_time_budget_exhausted_is_terminal(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=["max_iter"], recovery_budget_seconds=-1)

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.FAILED

    def test_without_execution_store_failure_stays_terminal(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=["max_iter"], execution_store=None)

        assert asyncio.run(stack["manager"].run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.FAILED

    def test_no_eligible_worker_keeps_the_recoverable_state(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=["max_iter"])
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        empty = MVPManager(
            stack["project_store"], stack["handoff_store"],
            ScriptedWorkerSelector([NoEligibleWorkerError(WorkerSelectionRequest())] * 2),
            stack["engine"], **stack["kwargs"],
        )

        with pytest.raises(NoEligibleWorkerError):
            asyncio.run(empty.run_next_work_item("mvp-1"))

        assert _status(stack) is WorkItemStatus.RECOVERY_REQUIRED  # nothing lost, nothing launched
        assert len(stack["engine"].requests) == 1

    def test_ctrl_c_during_dev_b_is_recovered_as_dev_b_only(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[
            ("ok", _commit_action("a.py", "a = 1\n", "DEV A work")), "cancel", "ok",
        ])
        manager, engine = stack["manager"], stack["engine"]

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(manager.run_next_work_item("mvp-1"))
        assert _status(stack) is WorkItemStatus.RUNNING  # state preserved, nothing completed

        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert len(engine.requests) == 3  # DEV A, interrupted DEV B, resumed DEV B
        resumed = engine.requests[2].instructions
        assert resumed.index("Code review:") < resumed.index("Product review:")
        assert "result per criterion" in resumed
        assert "DEV A work" in _run_git(stack["repo"], "log", "--format=%s", "work/wi-1").stdout

    def test_qa_fail_dev_fix_stop_resumes_as_rework_with_qa_findings(self, tmp_path: Path) -> None:
        failing = _qa_result(head_sha="x", regressions=("tests/test_x.py::test_a",))
        stack = _stop_stack(tmp_path, workers=_pool(), script=[
            ("ok", _commit_action("a.py", "a = 1\n", "A")), "ok", "max_iter", "ok",
        ])
        stack["qa_engine"]._script = [lambda request: _qa_result(head_sha=request.head_sha, regressions=("t::a",))]
        manager = stack["manager"]

        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.NEEDS_REWORK
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.RECOVERY_REQUIRED
        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        fix_prompt = stack["engine"].requests[3].instructions
        assert "QA findings" in fix_prompt and "QA verdict=" in fix_prompt
        assert len(stack["engine"].requests) == 4  # no DEV A / DEV B replay


class TestAuditedReopenOfFailedWorkItem:
    def _failed_stack(self, tmp_path: Path):
        stack = _stop_stack(tmp_path, workers=_pool(), dependent=True, script=[
            ("ok", _commit_action("a.py", "a = 1\n", "DEV A work")), "explicit_fail",
        ])
        manager = stack["manager"]
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.FAILED
        assert stack["qa_engine"].requests == []
        assert stack["git_store"].get("wi-1").status is not GitWorkItemStatus.MERGED
        asyncio.run(manager.run_next_work_item("mvp-1"))  # refresh: wi-2 becomes BLOCKED
        assert _status(stack, "wi-2") is WorkItemStatus.BLOCKED
        return stack

    def test_reopen_keeps_commits_unblocks_dependents_and_resumes_dev_b(self, tmp_path: Path) -> None:
        stack = self._failed_stack(tmp_path)
        manager, engine = stack["manager"], stack["engine"]

        changed = manager.reopen_failed_work_item("wi-1", reason="verified the review was a false negative")

        assert {w.work_item_id for w in changed} == {"wi-1", "wi-2"}
        assert _status(stack) is WorkItemStatus.RECOVERY_REQUIRED
        assert _status(stack, "wi-2") is WorkItemStatus.PLANNED
        audit = stack["handoff_store"].latest_for_work_item("wi-1")
        assert "false negative" in audit.open_issues and audit.git_sha_after
        assert "DEV A work" in _run_git(stack["repo"], "log", "--format=%s", "work/wi-1").stdout

        engine.script.append("ok")
        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED  # only via real QA + merge
        assert len(engine.requests) == 3  # DEV A not replayed
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED

    def test_reopened_review_starts_on_the_work_branch_whatever_is_checked_out(self, tmp_path: Path) -> None:
        stack = self._failed_stack(tmp_path)
        manager, repo = stack["manager"], stack["repo"]
        manager.reopen_failed_work_item("wi-1", reason="provider outage")
        _run_git(repo, "switch", "main")
        branches: list[str] = []
        stack["engine"].script.append(("ok", lambda repo: branches.append(_checked_out_branch(repo))))

        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert branches == ["work/wi-1"]
        assert result.work_item.status is WorkItemStatus.COMPLETED

    def test_reopen_grants_a_fresh_recovery_budget(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=["silent"] * 6)
        manager = stack["manager"]
        for _ in range(3):
            asyncio.run(manager.run_next_work_item("mvp-1"))
        assert _status(stack) is WorkItemStatus.FAILED

        manager.reopen_failed_work_item("wi-1", reason="environment fixed")

        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.RECOVERY_REQUIRED

    def _refused_review(self, tmp_path: Path, monkeypatch, *, review):
        """The engine refused the review after recording it FAILED (commit
        identity audit): the exception leaves the WorkItem RUNNING."""
        stack = _stop_stack(tmp_path, workers=_pool(), script=[
            ("ok", _commit_action("a.py", "a = 1\n", "DEV A work")), ("silent", review), "ok",
        ])
        execute = stack["engine"].execute

        async def refuse_failed(request):
            result = await execute(request)
            if result.record.status is ExecutionStatus.FAILED:
                raise RuntimeError("wrong commit identity")
            return result

        monkeypatch.setattr(stack["engine"], "execute", refuse_failed)
        with pytest.raises(RuntimeError):
            asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert _status(stack) is WorkItemStatus.RUNNING
        return stack

    def test_a_refused_review_without_new_commit_can_be_reopened(self, tmp_path: Path, monkeypatch) -> None:
        stack = self._refused_review(tmp_path, monkeypatch, review=None)
        manager = stack["manager"]

        changed = manager.reopen_failed_work_item("wi-1", reason="review started on the wrong branch")

        assert [w.status for w in changed] == [WorkItemStatus.RECOVERY_REQUIRED]
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.COMPLETED
        assert len(stack["engine"].requests) == 3  # DEV A not replayed

    def test_a_refused_commit_is_never_let_through_by_a_reopen(self, tmp_path: Path, monkeypatch) -> None:
        from orchestrator.project_state import InvalidWorkItemTransitionError

        stack = self._refused_review(tmp_path, monkeypatch, review=_commit_action("b.py", "b = 1\n", "refused"))

        with pytest.raises(InvalidWorkItemTransitionError):
            stack["manager"].reopen_failed_work_item("wi-1", reason="why")
        assert _status(stack) is WorkItemStatus.RUNNING

    @pytest.mark.parametrize("target", ["completed", "ready"])
    def test_only_failed_work_items_can_be_reopened(self, tmp_path: Path, target: str) -> None:
        from orchestrator.project_state import InvalidWorkItemTransitionError

        stack = _stop_stack(tmp_path, workers=_pool(), script=[])
        if target == "completed":
            store = stack["project_store"]
            store.mark_work_item_ready("wi-1")
            store.mark_work_item_running("wi-1")
            store.mark_work_item_completed("wi-1")

        with pytest.raises(InvalidWorkItemTransitionError):
            stack["manager"].reopen_failed_work_item("wi-1", reason="why")

    def test_reopen_requires_a_reason(self, tmp_path: Path) -> None:
        stack = self._failed_stack(tmp_path)

        with pytest.raises(ValueError):
            stack["manager"].reopen_failed_work_item("wi-1", reason="  ")
        assert _status(stack) is WorkItemStatus.FAILED

    def test_reopen_blocked_grants_fresh_recovery_budget(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_project(project_id="proj-blocked", name="Demo", workspace=repo)
        project_store.create_mvp(mvp_id="mvp-blocked", project_id="proj-blocked", objective="Ship it")
        project_store.create_work_item(work_item_id="wi-blocked", mvp_id="mvp-blocked", title="A")
        manager = MVPManager(
            project_store, handoff_store, None, None,
            clock=lambda: UTC_NOW, id_factory=_counting_id_factory(),
        )
        store = project_store
        store.mark_work_item_blocked("wi-blocked", reason="QA cycles exhausted")
        assert store.get_work_item("wi-blocked").status is WorkItemStatus.BLOCKED

        changed = manager.reopen_blocked_work_item("wi-blocked", reason="commands now configured")

        assert {w.work_item_id for w in changed} == {"wi-blocked"}
        assert store.get_work_item("wi-blocked").status is WorkItemStatus.RECOVERY_REQUIRED
        audit = handoff_store.latest_for_work_item("wi-blocked")
        assert "commands now configured" in audit.open_issues

    def test_only_blocked_work_items_can_be_reopened_as_blocked(self, tmp_path: Path) -> None:
        from orchestrator.project_state import InvalidWorkItemTransitionError

        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_project(project_id="proj-blocked2", name="Demo", workspace=repo)
        project_store.create_mvp(mvp_id="mvp-blocked2", project_id="proj-blocked2", objective="Ship it")
        project_store.create_work_item(work_item_id="wi-blocked2", mvp_id="mvp-blocked2", title="A")
        manager = MVPManager(
            project_store, handoff_store, None, None,
            clock=lambda: UTC_NOW, id_factory=_counting_id_factory(),
        )
        store = project_store
        store.mark_work_item_ready("wi-blocked2")
        store.mark_work_item_running("wi-blocked2")
        store.mark_work_item_completed("wi-blocked2")

        with pytest.raises(InvalidWorkItemTransitionError):
            manager.reopen_blocked_work_item("wi-blocked2", reason="why")

        assert store.get_work_item("wi-blocked2").status is WorkItemStatus.COMPLETED


def _qa_fail_as(*classifications: FailureClassification):
    from dataclasses import replace

    return lambda request: replace(
        _qa_result(head_sha=request.head_sha, regressions=("t::a",)), failure_classifications=classifications,
    )


class TestBoundedDiagnosisAndRelay:
    """Hotfix #57 — generic triage method, classification-driven guidance,
    governed relay to another worker, no invented PASS."""

    def _fix_prompt(self, tmp_path: Path, classification: FailureClassification | None) -> str:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[("ok", _commit_action("a.py", "a=1\n", "A")), "ok", "ok"])
        fail = _qa_fail_as(classification) if classification else _qa_fail_as()
        stack["qa_engine"]._script = [fail]
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))  # DEV A, DEV B, QA FAIL
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))  # DEV FIX, QA PASS
        return stack["engine"].requests[2].instructions

    def test_fix_prompt_carries_the_generic_triage_method(self, tmp_path: Path) -> None:
        prompt = self._fix_prompt(tmp_path, None)

        assert "at most three falsifiable hypotheses" in prompt
        assert "inconclusive" in prompt and "never claim a pass you did not observe" in prompt
        assert "Never weaken or skip acceptance criteria" in prompt
        for name in ("Android", "Flutter", "SwiftShader", "AudioFlinger"):
            assert name not in prompt  # a method, not technology-specific rules

    def test_environment_classification_adds_environment_guidance(self, tmp_path: Path) -> None:
        prompt = self._fix_prompt(tmp_path, FailureClassification.ENVIRONMENT_FAILURE)

        assert "environment/tooling failure" in prompt and "smallest reversible change" in prompt

    def test_application_failure_never_triggers_environment_diagnosis(self, tmp_path: Path) -> None:
        prompt = self._fix_prompt(tmp_path, FailureClassification.REGRESSION)

        assert "product/test failure" in prompt
        assert "environment/tooling failure" not in prompt

    def test_unclassified_failure_gets_no_guess_either_way(self, tmp_path: Path) -> None:
        prompt = self._fix_prompt(tmp_path, FailureClassification.UNKNOWN)

        assert "environment/tooling failure" not in prompt and "product/test failure" not in prompt

    def test_environment_fix_is_followed_by_a_real_qa_pass_and_is_traceable(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[("ok", _commit_action("a.py", "a=1\n", "A")), "ok", "ok"])
        stack["qa_engine"]._script = [_qa_fail_as(FailureClassification.ENVIRONMENT_FAILURE)]
        manager = stack["manager"]

        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.NEEDS_REWORK
        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert len(stack["qa_engine"].requests) == 2  # the same QA ran again, for real
        assert stack["git_store"].get("wi-1").status is GitWorkItemStatus.MERGED
        fix_handoffs = [h for h in stack["handoff_store"].list_for_work_item("wi-1")
                        if (h.next_action or "").startswith("DEV FIX complete")]
        assert len(fix_handoffs) == 1 and fix_handoffs[0].worker_id == stack["engine"].requests[2].worker.worker_id

    def test_diagnosis_timeout_stops_cleanly_and_relays_context_to_another_worker(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[
            ("ok", _commit_action("a.py", "a=1\n", "A")), "ok", "timeout", "ok",
        ])
        stack["qa_engine"]._script = [_qa_fail_as(FailureClassification.ENVIRONMENT_FAILURE)]
        manager, engine = stack["manager"], stack["engine"]
        asyncio.run(manager.run_next_work_item("mvp-1"))

        stopped = asyncio.run(manager.run_next_work_item("mvp-1"))  # diagnosis session times out

        assert stopped.work_item.status is WorkItemStatus.RECOVERY_REQUIRED
        relayed = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert relayed.work_item.status is WorkItemStatus.COMPLETED
        first, second = engine.requests[2], engine.requests[3]
        assert second.worker.worker_id != first.worker.worker_id
        prompt = second.instructions
        assert "QA findings" in prompt  # initial problem and QA evidence
        assert "H1 missing permission" in prompt  # hypotheses already tested, not redone
        assert "Recovery attempts remaining after this one: 1" in prompt
        assert "environment/tooling failure" in prompt
        assert len(engine.requests) == 4  # DEV A/DEV B never replayed

    def test_diagnosis_relay_is_bounded_then_terminal(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[
            ("ok", _commit_action("a.py", "a=1\n", "A")), "ok", "timeout", "timeout", "timeout",
        ])
        stack["qa_engine"]._script = [_qa_fail_as(FailureClassification.ENVIRONMENT_FAILURE)]
        manager = stack["manager"]
        asyncio.run(manager.run_next_work_item("mvp-1"))

        statuses = [asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status for _ in range(3)]

        assert statuses[-1] is WorkItemStatus.FAILED  # stops; no unbounded loop, no invented PASS
        assert len(stack["engine"].requests) == 5
        assert stack["git_store"].get("wi-1").status is not GitWorkItemStatus.MERGED

    def test_explicit_diagnosis_failure_keeps_its_hypotheses_for_a_later_reopen(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=[
            ("ok", _commit_action("a.py", "a=1\n", "A")), "ok", "explicit_fail", "ok",
        ])
        stack["qa_engine"]._script = [_qa_fail_as(FailureClassification.ENVIRONMENT_FAILURE)]
        manager = stack["manager"]
        asyncio.run(manager.run_next_work_item("mvp-1"))
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.FAILED

        manager.reopen_failed_work_item("wi-1", reason="human reviewed the hypotheses")
        result = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        assert "both ruled out" in stack["engine"].requests[3].instructions


class TestRecoveryBudgetAfterReopen:
    def test_attempts_left_is_fresh_after_an_explicit_reopen(self, tmp_path: Path) -> None:
        stack = _stop_stack(tmp_path, workers=_pool(), script=["silent"] * 3 + ["ok", "ok"])
        manager = stack["manager"]
        for _ in range(3):
            asyncio.run(manager.run_next_work_item("mvp-1"))
        assert _status(stack) is WorkItemStatus.FAILED
        assert manager._recovery_attempts_left("wi-1") == 0

        manager.reopen_failed_work_item("wi-1", reason="environment fixed")

        assert manager._recovery_attempts_left("wi-1") == 2  # was 0 before the fix
        asyncio.run(manager.run_next_work_item("mvp-1"))
        assert "Recovery attempts remaining after this one: 2" in stack["engine"].requests[3].instructions


# --- WI-ROLES-04: offline pilot regression (backend / frontend / unscoped) ---


def _commit_guides(repo: Path, scope: str | None) -> None:
    paths = ["AGENTS.md", "resources/roles/dev/AGENTS.md", "resources/roles/review/AGENTS.md", "protected/spec.txt"]
    if scope == "frontend":
        paths += ["resources/roles/ux/AGENTS.md", "resources/roles/ui/AGENTS.md"]
    for path in paths:
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"base {path}\n")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", "guides and protected spec")


class TestPilotAdoptionRegression:
    @pytest.mark.parametrize("scope", ["backend", "frontend", None])
    def test_pilot_flow_distinct_review_sha_bound_qa_and_protected_path(self, tmp_path: Path, scope) -> None:
        options = {"title": "A"} if scope is None else {"title": "A", "instruction_scope": scope}
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            work_item_options=options,
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
        )
        stack["manager"]._qa_protected_paths = ("protected/spec.txt",)
        _commit_guides(stack["repo"], scope)

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is WorkItemStatus.COMPLETED
        first, second = stack["engine"].requests
        assert (first.worker.worker_id, second.worker.worker_id) == ("alice", "victor")
        assert (scope is None) == ("base AGENTS.md" not in first.instructions)
        qa_request = stack["qa_engine"].requests[0]
        assert qa_request.phase is QAPhase.FINAL_VERIFICATION
        record = stack["git_store"].get("wi-1")
        assert record.status is GitWorkItemStatus.MERGED
        assert qa_request.head_sha == record.current_head_sha == record.merged_sha
        run = stack["qa_run_store"].list_for_work_item("wi-1")[0]
        assert run.verdict.status is QAVerdictStatus.PASS
        print(f"PILOT scope={scope} qa_head={qa_request.head_sha} merged={record.merged_sha}")

    @pytest.mark.parametrize("scope", ["backend", "frontend", None])
    def test_declared_protected_path_change_blocks_merge(self, tmp_path: Path, scope) -> None:
        options = {"title": "A"} if scope is None else {"title": "A", "instruction_scope": scope}
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            work_item_options=options,
            dev_actions=[_commit_action("protected/spec.txt", "tampered\n", "touch protected"), None],
        )
        stack["manager"]._qa_protected_paths = ("protected/spec.txt",)
        _commit_guides(stack["repo"], scope)

        result = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))

        assert result.work_item.status is not WorkItemStatus.COMPLETED
        assert stack["git_store"].get("wi-1").status is not GitWorkItemStatus.MERGED


class TestIndependentReviewerUnavailableIsExplicitAndResumable:
    """DEV B must not run DEV A's model. When no other model is eligible the
    WorkItem is BLOCKED with the cause (no review PASS, no QA, nothing merged),
    its DEV A work is kept, and it resumes once an independent reviewer exists."""

    def test_blocked_then_resumed_with_an_independent_model(self, tmp_path: Path) -> None:
        alice = _worker("alice")
        twin = replace(_worker("twin", provider="openai", backend="codex"), profiles=alice.profiles)
        assert twin.profile().model == alice.profile().model and twin.worker_id != alice.worker_id
        stack = _new_stack(
            tmp_path, workers=[alice, twin],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
            execution_store=ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW),
        )
        manager = stack["manager"]

        blocked = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert blocked.work_item.status is WorkItemStatus.BLOCKED
        assert "not independent of the author (same model identity): twin" in blocked.work_item.blocked_reason
        assert [r.worker.worker_id for r in stack["engine"].requests] == ["alice"]  # DEV A only
        assert stack["qa_run_store"].list_for_work_item("wi-1") == []                # no QA, no PASS
        head_after_a = manager._handoff_store.latest_for_work_item("wi-1").git_sha_after
        assert head_after_a
        # The real engine persists DEV A as a SUCCEEDED developer execution; the fake does not.
        execution_store = manager._execution_store
        execution_store.create(
            execution_id="exec-dev-a", task_id="wi-1", worker_id="alice", provider="anthropic",
            backend="claude_code", model=alice.profile().model, role="developer", started_at=UTC_NOW,
        )
        execution_store.mark_succeeded("exec-dev-a", git_sha_after=head_after_a, finished_at=UTC_NOW)

        victor = _worker("victor", provider="openai", backend="codex")  # another model
        manager._worker_selector = _real_worker_selector([alice, twin, victor])
        manager.reopen_blocked_work_item("wi-1", reason="an independent reviewer is now available")
        resumed = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert resumed.work_item.status is WorkItemStatus.COMPLETED
        assert [r.worker.worker_id for r in stack["engine"].requests] == ["alice", "victor"]

    def test_independence_follows_the_model_the_author_actually_ran(self, tmp_path: Path) -> None:
        """The operator may change a worker's model between DEV A and DEV B (a machine-local
        registry edit). Independence is judged on the model recorded for DEV A's execution,
        never on the author's current registry entry."""
        alice = _worker("alice")
        twin = replace(_worker("twin", provider="openai", backend="codex"), profiles=alice.profiles)
        stack = _new_stack(
            tmp_path, workers=[alice, twin],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None],
            execution_store=ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW),
        )
        manager = stack["manager"]
        blocked = asyncio.run(manager.run_next_work_item("mvp-1"))
        assert blocked.work_item.status is WorkItemStatus.BLOCKED
        head_after_a = manager._handoff_store.latest_for_work_item("wi-1").git_sha_after
        ran_model = alice.profile().model
        execution_store = manager._execution_store
        execution_store.create(
            execution_id="exec-dev-a", task_id="wi-1", worker_id="alice", provider="anthropic",
            backend="claude_code", model=ran_model, role="developer", started_at=UTC_NOW,
        )
        execution_store.mark_succeeded("exec-dev-a", git_sha_after=head_after_a, finished_at=UTC_NOW)

        # Alice is re-pointed at another model; twin still runs the model Alice really used.
        moved = replace(alice, profiles=(replace(alice.profiles[0], model="m-alice-moved"),))
        assert twin.profile().model == ran_model != moved.profile().model
        manager._worker_selector = _real_worker_selector([moved, twin])
        manager.reopen_blocked_work_item("wi-1", reason="registry edited")
        resumed = asyncio.run(manager.run_next_work_item("mvp-1"))

        assert resumed.work_item.status is WorkItemStatus.BLOCKED
        assert "not independent of the author (same model identity): twin" in resumed.work_item.blocked_reason
        assert [r.worker.worker_id for r in stack["engine"].requests] == ["alice"]  # twin never reviewed


class TestMvpContextReachesEveryDevelopmentPhase:
    """The project's initial prompt, the milestone objective, its acceptance
    criteria and its declared source paths must reach DEV A, DEV B and DEV FIX
    in the prompt the engine hands to Ralph, including after a resume."""

    @staticmethod
    def _assert_context(prompt: str) -> None:
        assert "PROJECT-RULE: never push and never publish a release." in prompt
        assert "MILESTONE-GOAL: add a status command" in prompt
        assert "resources/spec.md" in prompt
        assert "MILESTONE-CRITERION: the CLI prints a status line" in prompt
        # Each category appears once: no duplicated objective.
        assert prompt.count("MILESTONE-GOAL") == 1
        assert prompt.count("PROJECT-RULE") == 1

    def test_dev_a_and_dev_b_receive_the_context(self, tmp_path: Path) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "feature"), None],
        )
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        first, second = (request.instructions for request in stack["engine"].requests)
        self._assert_context(first)
        self._assert_context(second)

    def test_dev_fix_receives_the_context(self, tmp_path: Path) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "feature"), None, None],
            qa_script=[lambda request: _qa_result(head_sha=request.head_sha, regressions=("boom",))],
        )
        first = asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert first.work_item.status is WorkItemStatus.NEEDS_REWORK
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        fix_prompt = stack["engine"].requests[2].instructions
        assert "QA findings" in fix_prompt
        self._assert_context(fix_prompt)

    def test_resumed_dev_b_receives_the_context(self, tmp_path: Path) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        git_service, _ = _git_service(tmp_path)
        clock_box = {"now": UTC_NOW}
        reset_at = UTC_NOW + timedelta(hours=2)
        quota_error = NoEligibleWorkerError(
            WorkerSelectionRequest(required_capabilities=frozenset({"developer"}), author_worker_id="alice"),
            diagnostics=(ProviderSelectionDiagnostic(
                provider="openai", available=False, reason="quota_exhausted", reset_at=(reset_at,),
            ),),
        )
        engine = WorkItemFlowFakeEngine(dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None])
        manager = MVPManager(
            project_store, handoff_store, ScriptedWorkerSelector([alice, quota_error, victor]), engine,
            git_governance_service=git_service, qa_engine=DynamicQAEngine(),
            qa_policy=QAPolicy(required_invariant_ids=("workitem-qa-check",)),
            qa_run_store=QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW),
            wait_store=WaitStore(tmp_path / "wait.sqlite3", clock=lambda: clock_box["now"]),
            clock=lambda: clock_box["now"], id_factory=_counting_id_factory(),
        )
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.WAITING
        clock_box["now"] = reset_at + timedelta(minutes=1)
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.COMPLETED
        dev_b_prompt = engine.requests[1].instructions
        assert engine.requests[1].worker.worker_id == "victor"
        self._assert_context(dev_b_prompt)

    def test_resumed_dev_a_after_a_quota_wait_receives_the_context(self, tmp_path: Path) -> None:
        alice, victor = _worker("alice"), _worker("victor", provider="openai", backend="codex")
        repo = _git_repo(tmp_path)
        project_store, handoff_store = _stores(tmp_path, repo)
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        git_service, _ = _git_service(tmp_path)
        clock_box = {"now": UTC_NOW}
        reset_at = UTC_NOW + timedelta(hours=2)
        quota_error = NoEligibleWorkerError(
            WorkerSelectionRequest(required_capabilities=frozenset({"developer"})),
            diagnostics=(ProviderSelectionDiagnostic(
                provider="anthropic", available=False, reason="quota_exhausted", reset_at=(reset_at,),
            ),),
        )
        engine = WorkItemFlowFakeEngine(dev_actions=[_commit_action("feature.py", "x = 1\n", "DEV A"), None])
        manager = MVPManager(
            project_store, handoff_store, ScriptedWorkerSelector([quota_error, alice, victor]), engine,
            git_governance_service=git_service, qa_engine=DynamicQAEngine(),
            qa_policy=QAPolicy(required_invariant_ids=("workitem-qa-check",)),
            qa_run_store=QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW),
            wait_store=WaitStore(tmp_path / "wait.sqlite3", clock=lambda: clock_box["now"]),
            clock=lambda: clock_box["now"], id_factory=_counting_id_factory(),
        )
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.WAITING
        assert not engine.requests
        clock_box["now"] = reset_at + timedelta(minutes=1)
        assert asyncio.run(manager.run_next_work_item("mvp-1")).work_item.status is WorkItemStatus.COMPLETED
        assert engine.requests[0].worker.worker_id == "alice"
        self._assert_context(engine.requests[0].instructions)

    def test_declared_sources_are_listed_never_loaded(self, tmp_path: Path) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "feature"), None],
        )
        source = stack["repo"] / "resources" / "spec.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("SOURCE-BODY-MUST-NOT-BE-INJECTED " * 500)
        _run_git(stack["repo"], "add", "resources")
        _run_git(stack["repo"], "commit", "-m", "spec")
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        assert all("SOURCE-BODY-MUST-NOT-BE-INJECTED" not in r.instructions for r in stack["engine"].requests)

    @pytest.mark.parametrize("field", ["objective", "criteria"])
    def test_oversized_context_is_refused_before_any_state_change_never_truncated(
        self, tmp_path: Path, field: str,
    ) -> None:
        repo = _git_repo(tmp_path)
        project_store = ProjectStateStore(tmp_path / "project.sqlite3", clock=lambda: UTC_NOW)
        project_store.create_project(project_id="proj-1", name="Demo", workspace=repo)
        project_store.create_mvp(
            mvp_id="mvp-1", project_id="proj-1",
            objective="OPERATOR-CONSTRAINT\n" + ("x" * 9000 if field == "objective" else ""),
            acceptance_criteria=("y" * 5000,) if field == "criteria" else (),
        )
        project_store.create_work_item(work_item_id="wi-1", mvp_id="mvp-1", title="A")
        handoff_store = HandoffStore(tmp_path / "handoff.sqlite3", clock=lambda: UTC_NOW)
        git_service, _ = _git_service(tmp_path)
        engine = WorkItemFlowFakeEngine(dev_actions=[_commit_action("feature.py", "x = 1\n", "feature"), None])
        manager = _manager(
            project_store, handoff_store,
            _real_worker_selector([_worker("alice"), _worker("victor", provider="openai", backend="codex")]), engine,
            git_governance_service=git_service, qa_engine=DynamicQAEngine(),
            qa_run_store=QARunStore(tmp_path / "qa_runs.sqlite3", clock=lambda: UTC_NOW),
        )
        before = project_store.get_work_item("wi-1").status
        label = "objective" if field == "objective" else "acceptance criteria"
        with pytest.raises(MVPManagerError, match=f"{label}.*nothing is truncated silently"):
            asyncio.run(manager.run_next_work_item("mvp-1"))
        assert not engine.requests
        assert project_store.get_work_item("wi-1").status is before

    def test_authority_order_is_stated_explicitly_in_every_phase(self, tmp_path: Path) -> None:
        stack = _new_stack(
            tmp_path, workers=[_worker("alice"), _worker("victor", provider="openai", backend="codex")],
            dev_actions=[_commit_action("feature.py", "x = 1\n", "feature"), None],
        )
        asyncio.run(stack["manager"].run_next_work_item("mvp-1"))
        for request in stack["engine"].requests:
            prompt = request.instructions
            levels = [
                "1. Engine governance", "2. Project rules", "3. Milestone objective",
                "4. Your assigned task", "5. Technical context and declared sources",
            ]
            positions = [prompt.index(level) for level in levels]
            assert positions == sorted(positions)
            assert "A lower item never lifts a higher one" in prompt
            assert "Position in this prompt does not set priority" in prompt


# --- a provider refusing on quota during an execution -------------------------


class TestQuotaRefusalFallback:
    """Two workers of one provider, one of another: the refused provider is not
    used again, the recovery budget is untouched, nothing becomes FAILED."""

    @staticmethod
    def _stack(tmp_path: Path, script: list, *, priorities: dict[str, int], extra: tuple = (), reset=None,
               other_provider: bool = True):
        from orchestrator.providers.adapter import ProviderAdapter
        from orchestrator.providers.contracts import (
            ProviderAvailability, ProviderState, QuotaWindow, UnavailabilityReason,
        )
        from orchestrator.quota_manager import QuotaManager, QuotaPolicy
        from orchestrator.wait import WaitStore
        from orchestrator.worker_selector import WorkerSelector

        clock = {"now": UTC_NOW}
        refused: set[str] = set()

        class _Adapter(ProviderAdapter):
            def __init__(self, provider: str) -> None:
                self.provider = provider

            async def probe(self) -> ProviderState:
                now = clock["now"]
                if reset is None or self.provider not in refused or now >= reset:
                    return ProviderState(
                        provider=self.provider, observed_at=now,
                        availability=ProviderAvailability(available=True, observed_at=now),
                    )
                return ProviderState(
                    provider=self.provider, observed_at=now,
                    availability=ProviderAvailability(
                        available=False, observed_at=now, reason=UnavailabilityReason.QUOTA_EXHAUSTED,
                    ),
                    quota_windows=(QuotaWindow(
                        window_type="primary", source="fake", observed_at=now, utilization=1.0, reset_at=reset,
                    ),),
                )

        specs = [("victor", "openai", "codex"), ("yannick", "openai", "codex")]
        if other_provider:
            specs.append(("alice", "anthropic", "claude_code"))
        specs += list(extra)
        workers = [
            _worker(worker_id, provider=provider, backend=backend, priority=priorities.get(worker_id, 0))
            for worker_id, provider, backend in specs
        ]
        manager_of_quota = QuotaManager(
            {w.provider: _Adapter(w.provider) for w in workers},
            QuotaPolicy(state_ttl=timedelta(hours=1)), clock=lambda: clock["now"],
        )
        stack = _stop_stack(
            tmp_path, workers=workers, script=script, selector=WorkerSelector(workers, manager_of_quota),
            wait_store=WaitStore(tmp_path / "wait.sqlite3", clock=lambda: clock["now"]),
        )
        original = stack["engine"].execute

        async def execute(request):
            result = await original(request)
            if result.quota_refusal is not None:
                refused.add(request.worker.provider)
            return result

        stack["engine"].execute = execute
        stack.update(clock=clock, workers=workers, wait_path=tmp_path / "wait.sqlite3")
        return stack

    @staticmethod
    def _drive(stack, events: list | None = None) -> None:
        for _ in range(8):
            run = stack["manager"].run_next_work_item(
                "mvp-1", on_event=None if events is None else events.append,
            )
            if asyncio.run(run) is None:
                return

    @staticmethod
    def _ran(stack) -> list[str]:
        return [request.worker.worker_id for request in stack["engine"].requests]

    def test_dev_a_refusal_uses_the_other_provider_and_keeps_the_budget(self, tmp_path: Path) -> None:
        stack = self._stack(tmp_path, ["quota", "ok"], priorities={"victor": 10, "yannick": 9})
        budget = stack["manager"]._recovery_attempts_left("wi-1")
        events: list = []
        self._drive(stack, events)

        assert self._ran(stack) == ["victor", "alice"]  # yannick shares the refused provider
        assert stack["manager"]._recovery_attempts_left("wi-1") == budget
        # No independent reviewer is left: resumable, never failed.
        item = stack["project_store"].get_work_item("wi-1")
        assert item.status is WorkItemStatus.BLOCKED
        assert "no eligible DEV B" in item.blocked_reason and "quota_exhausted" in item.blocked_reason
        (refusal,) = [e for e in events if e.kind == "provider.quota_refused"]
        assert refusal.payload == {"provider": "openai", "code": "usage_limit_exceeded", "resets_at": None}
        assert (refusal.worker_id, refusal.phase) == ("victor", "dev_a")

        reread = ProjectStateStore(tmp_path / "project.sqlite3", read_only=True)
        assert reread.get_work_item("wi-1").status is WorkItemStatus.BLOCKED
        reread.close()

    def test_dev_b_refusal_skips_the_provider_and_takes_another_reviewer(self, tmp_path: Path) -> None:
        stack = self._stack(
            tmp_path, ["ok", "quota", "ok"], priorities={"alice": 20, "victor": 10, "yannick": 9},
            extra=(("nina", "nvidia", "opencode"),),
        )
        budget = stack["manager"]._recovery_attempts_left("wi-1")
        self._drive(stack)

        assert self._ran(stack) == ["alice", "victor", "nina"]
        assert stack["manager"]._recovery_attempts_left("wi-1") == budget
        assert _status(stack) is WorkItemStatus.COMPLETED

    def test_a_known_reset_waits_and_resumes_after_a_restart_with_the_same_author(self, tmp_path: Path) -> None:
        reset = UTC_NOW + timedelta(hours=3)
        stack = self._stack(
            tmp_path, ["ok", "quota", "ok"], priorities={"alice": 20, "victor": 10}, reset=reset,
        )
        events: list = []
        self._drive(stack, events)

        assert self._ran(stack) == ["alice", "victor"]
        assert _status(stack) is WorkItemStatus.WAITING
        (refusal,) = [e for e in events if e.kind == "provider.quota_refused"]
        assert refusal.payload["resets_at"] == reset.isoformat()

        # Restart after the reset: a new manager, the persisted wait, no refusal in memory.
        from orchestrator.quota_manager import QuotaManager
        from orchestrator.wait import WaitStore
        from orchestrator.worker_selector import WorkerSelector

        old = stack["manager"]._worker_selector._quota_manager
        stack["clock"]["now"] = reset + timedelta(minutes=1)
        restarted = QuotaManager(old._adapters, old._policy, clock=lambda: stack["clock"]["now"])
        kwargs = {
            **stack["kwargs"], "clock": lambda: stack["clock"]["now"],
            "wait_store": WaitStore(stack["wait_path"], clock=lambda: stack["clock"]["now"]),
        }
        manager = MVPManager(
            stack["project_store"], stack["handoff_store"],
            WorkerSelector(stack["workers"], restarted), stack["engine"], **kwargs,
        )
        (wait,) = kwargs["wait_store"].list_pending()
        assert wait.eligible_at == reset and wait.providers == ("openai",)

        asyncio.run(manager.run_next_work_item("mvp-1"))

        # DEV B again, independent from DEV A (alice), not from the refused reviewer.
        assert self._ran(stack)[2] in {"victor", "yannick"}
        assert "alice" in stack["engine"].requests[2].instructions
        assert _status(stack) is WorkItemStatus.COMPLETED

    @pytest.mark.parametrize("reset,status", [
        (None, WorkItemStatus.BLOCKED), (UTC_NOW + timedelta(hours=3), WorkItemStatus.WAITING),
    ])
    def test_dev_a_with_no_other_provider_stays_resumable(self, tmp_path: Path, reset, status) -> None:
        stack = self._stack(
            tmp_path, ["quota"], priorities={"victor": 10}, other_provider=False, reset=reset,
        )
        self._drive(stack)
        assert self._ran(stack) == ["victor"]
        assert _status(stack) is status

        reread = ProjectStateStore(tmp_path / "project.sqlite3", read_only=True)
        assert reread.get_work_item("wi-1").status is status
        reread.close()
