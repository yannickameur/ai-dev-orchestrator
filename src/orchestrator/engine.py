"""OrchestratorEngine: the public façade a frontend (AIDO Code, or any
other future caller) needs to drive a project, without ever constructing
``ProjectRuntime``, ``MVPManager``, ``WorkerSelector``, ``QuotaManager``,
a ``ProviderAdapter``, ``GitGovernanceService``, ``InternalQAEngine``, or
reading a Store/SQLite file directly (P13, ROADMAP.md).

REUSE FIRST: every method below delegates to an existing, already-tested
primitive; nothing here re-implements selection, quota, QA, or Git logic.

- ``.validate()``/``.workers()``: ``ProjectConfig`` + ``WorkerRegistry``,
  read-only, exactly what ``aido validate`` already does.
- ``.status()``: ``ProjectStatusReader``, P1's own strictly read-only
  status path (no state_dir/SQLite creation, no migration, no provider
  call).
- ``.probe_workers()``: ``project_runtime.resolve_provider_adapters`` plus
  a plain, ephemeral ``QuotaManager`` (no SQLite at all).
- ``.run()``: ``ProjectRuntime.open()``/``.bootstrap()`` plus
  ``MVPManager.run_next_work_item()``, the exact loop ``aido run`` already
  runs.

A frontend never picks a worker and never decides whether a WorkItem is
done. It never reads persisted state itself either: every answer comes
back as one of the small, frozen, JSON-serializable snapshot types below
(plain ``str``/``int``/``bool``/tuple fields only, never a live Store/
connection object, never an internal dataclass from another module).

This façade holds no persistent connection between calls: every method
opens and closes whatever it needs for the duration of that one call,
exactly like ``aido status``/``aido validate``/``aido run`` already do.
``.close()`` exists for API symmetry and safe ``with``/``finally`` usage,
not because there is a live resource to release.

Engine/library boundary: the ``WorkerRegistry`` this façade uses is
injected by the caller (``worker_registry=`` on ``__init__``/``.open()``)
rather than owned by ``ProjectConfig``/``aido.yaml``. ``WorkerSelector``
remains the sole owner of *which* worker gets picked — injection only
supplies *what's available*, never a caller-side selection decision. A
``None`` falls back to the legacy, file-based ``ProjectConfig.
load_worker_registry()`` path for a config that still declares a
``workers:`` section (see ``project_config.py``'s own module docstring).
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import logging
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from orchestrator import cancellation, delivery_reconciliation, protected_change_approval
from orchestrator.activity_report import ActivityReportStore
from orchestrator.campaign import (
    CampaignCommandOutcome,
    CampaignReport,
    campaign_commands,
    evaluate_campaign,
    run_campaign,
    workspace_drift,
)
from orchestrator.cancellation import CancellationError, WorkItemCancellation
from orchestrator.delivery_reconciliation import (
    DeliveryReconciliation,
    DeliveryReconciliationError,
    ProjectBusyError,
    project_lock,
)
from orchestrator.worker_selector import NoEligibleWorkerError, WorkerSelectionRequest, WorkerSelector
from orchestrator.engine_events import CheckDiagnostic, EngineEvent, FailureDiagnostic
from orchestrator.git_governance import (
    GitCommandError, GitGovernanceError, GitWorkItemStatus, GitWorkItemStore, LocalGitWorkspace,
    NotAGitRepositoryError,
)
from orchestrator.mvp_manager import DEFAULT_WORK_ITEM_ROLE, REOPEN_NEXT_ACTION
from orchestrator.execution_store import ExecutionStatus, ExecutionStore, ExecutionStoreError
from orchestrator.qa import QAError, QAVerdictStatus
from orchestrator.protected_change_approval import ProtectedChangeApproval, ProtectedChangeApprovalError
from orchestrator.wait import WaitStoreError
from orchestrator.project_config import ProjectConfig, ProjectConfigError
from orchestrator.project_runtime import (
    STORE_FILENAMES,
    ConfigRuntimeConflictError,
    ProjectRuntime,
    ProjectRuntimeError,
    ProjectStatusReader,
    resolve_provider_adapters,
)
from orchestrator.project_state import (
    InvalidMVPTransitionError, MVPStatus, ProjectStateError, UnknownMVPError, UnknownProjectError, WorkItem,
    WorkItemStatus,
)
from orchestrator.quota_manager import ProviderProbeError, QuotaManager, QuotaPolicy
from orchestrator.execution_policy import ExecutionPermissionMode
from orchestrator.ralph_execution_engine import RalphExecutionEngineError, validate_launchable_profiles
from orchestrator.posix_subprocess import GRACE_PERIOD_SECONDS, _sweep_marked_processes
from orchestrator.release import ReleaseGateStatus, ReleaseStore
from orchestrator.release_manager import ReleaseManager
from orchestrator.validation import DeliveryStage, ValidationStore
from orchestrator.updates import (
    ChangeEvidence, FrontendInfo, Subject, UpdateItem, UpdateReport, UpdateStatus,
)
from orchestrator.updates import check_updates as _check_updates
from orchestrator.worker_health import WorkerHealth, WorkerPauseState, WorkerReactivationError
from orchestrator.worker_registry import UnknownWorkerError, WorkerRegistry, WorkerRegistryError

logger = logging.getLogger(__name__)

DEFAULT_MAX_CYCLES = 50
RELEASE_FILENAME = "releases.sqlite3"
ACTIVITY_REPORT_FILENAME = "activity_reports.sqlite3"
# A probe is always an explicit, on-demand real read: state_ttl exists only
# because QuotaPolicy requires a positive value, not because a cached
# result is ever considered "fresh enough" here. Every probe_workers()
# call builds its own QuotaManager from scratch.
_PROBE_STATE_TTL = timedelta(seconds=1)

# Same three terminal WorkItemStatus values `aido run` already uses to
# decide when a project is done: a plain frozenset literal, not logic
# imported from the CLI.
_TERMINAL_STATUSES = frozenset(
    {WorkItemStatus.COMPLETED, WorkItemStatus.FAILED, WorkItemStatus.BLOCKED, WorkItemStatus.CANCELLED}
)


class EngineError(Exception):
    """Base for OrchestratorEngine domain errors. Wraps an existing typed
    error from ProjectConfig/ProjectRuntime with a stable, frontend-facing
    type: never a second, parallel error taxonomy, and never a bare
    traceback of an internal exception type a frontend was never meant to
    import."""


class EngineConfigError(EngineError):
    """The ``aido.yaml`` or its referenced worker registry is invalid, or a
    configured provider could not be resolved/configured (e.g. a missing
    API key for an enabled worker whose provider factory requires one)."""


class EngineNoEligibleWorkerError(EngineError):
    """No enabled worker is eligible right now and no provider reported a reset time to
    wait for (an exhausted quota with a known reset becomes a durable WAITING instead).
    The message names each provider's state; persisted state is untouched, so the next
    ``run()`` simply selects again once a provider is back."""


def validate_worker_registry(
    registry: WorkerRegistry, project_permission_mode: ExecutionPermissionMode | None = None,
) -> None:
    """Public pre-run check, shared with embedding applications: refuses an
    enabled worker profile whose options the launch-time translation would
    reject (e.g. ``reasoning_effort`` on the OpenCode backend). Raises
    ``EngineConfigError``; touches no provider and no state."""
    try:
        validate_launchable_profiles(registry.enabled_workers(), project_permission_mode)
    except RalphExecutionEngineError as exc:
        raise EngineConfigError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class ProjectSnapshot:
    """Static configuration facts. Never a provider call, never a Store
    read; exactly what ``aido validate`` already prints."""

    project_id: str
    name: str
    workspace: str
    state_dir: str
    mvp_id: str
    work_item_count: int
    qa_command_count: int
    enabled_worker_count: int
    providers: tuple[str, ...]
    permission_mode: str
    base_branch: str
    #: Human-readable DEV A/B time budget (initial limit and extensions).
    dev_budget: str = ""
    #: Configured commands of the later campaigns (``qa_command_count`` stays
    #: the pre-merge gate).
    post_merge_command_count: int = 0
    release_command_count: int = 0


@dataclass(frozen=True, slots=True)
class ReleaseCheckSnapshot:
    check_id: str
    passed: bool
    summary: str
    related_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReleaseSnapshot:
    """One recorded release-gate attempt. Nothing is tagged, pushed or published."""

    release_id: str
    passed: bool
    status: str
    head_sha: str | None
    checks: tuple[ReleaseCheckSnapshot, ...]
    campaign: CampaignReport


@dataclass(frozen=True, slots=True)
class WorkerSnapshot:
    """One configured worker's static identity plus its current pause state.

    Never a provider probe; see ``ProviderSnapshot``/``probe_workers()`` for
    real availability. Pause fields come from the shared worker-health state
    and are read-only: querying them never creates or writes a file.

    ``cause`` is the last counted failure cause (``technical_error`` /
    ``inactivity``) behind the pause; ``pause_until`` is ``None`` both when
    there is no pause and when the worker is out of service with no end date
    (distinguished by ``out_of_service``).
    """

    worker_id: str
    display_name: str
    enabled: bool
    provider: str
    backend: str
    capabilities: tuple[str, ...]
    priority: int
    default_profile_id: str | None
    model: str | None
    paused: bool = False
    tier: int = 0
    cause: str | None = None
    pause_until: str | None = None
    out_of_service: bool = False


@dataclass(frozen=True, slots=True)
class QuotaWindowSnapshot:
    """One observed quota window (``probe_workers()`` only) — a thin,
    serializable projection of ``providers.contracts.QuotaWindow``, never
    the contract type itself. ``window_type`` is the provider's own opaque
    label (e.g. Codex's ``primary_5h``/``secondary_7d``, Claude's
    ``five_hour``/``seven_day``); this type never assumes a fixed set.
    ``utilization``/``remaining`` are ``None`` when genuinely unknown —
    never coerced to a fabricated 0%/100%. ``remaining`` is computed
    (``1.0 - utilization``) only when ``utilization`` is known."""

    window_type: str
    utilization: float | None
    remaining: float | None
    reset_at: str | None
    source: str


@dataclass(frozen=True, slots=True)
class ResetCreditSnapshot:
    """One observed, purely descriptive reset credit (``probe_workers()``
    only) — a thin, serializable projection of
    ``providers.contracts.ResetCredit``. Nothing in this façade can
    consume one; ``auto_consume`` stays pinned to ``False`` upstream and
    is intentionally not even exposed here (nothing downstream needs it
    to render a description)."""

    title: str
    status: str
    available_count: int | None


@dataclass(frozen=True, slots=True)
class ProviderSnapshot:
    """One provider's real, freshly-probed availability (``probe_workers()``
    only). ``reason`` is one of ``UnavailabilityReason``'s own values,
    ``"available"``, or ``"probe_error: ..."``, never a fabricated quota
    percentage or reset time; an unknown state stays reported as unknown.

    ``quota_windows``/``reset_credits`` are provider-level facts (never
    per-worker — two workers sharing one provider share the exact same
    quota, see ``ROADMAP.md``): empty tuples by default, so any existing
    caller ignoring them is unaffected. ``reset_at`` is kept for backward
    compatibility (the reset timestamps of every quota window, flattened);
    a new caller should prefer ``quota_windows`` for the full picture.

    For Ollama, ``available`` means the installed inventory was observable.
    ``installed_models`` and ``loaded_models`` report independent inventories.
    ``None`` means no observation. An empty tuple is an observed empty list.
    """

    provider: str
    available: bool
    reason: str
    reset_at: tuple[str, ...] = ()
    quota_windows: tuple[QuotaWindowSnapshot, ...] = ()
    reset_credits: tuple[ResetCreditSnapshot, ...] = ()
    installed_models: tuple[str, ...] | None = None
    loaded_models: tuple[str, ...] | None = None
    workers_with_installed_profiles: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class ExecutionSnapshot:
    """The last recorded execution for one WorkItem: a thin, serializable
    projection of ``ExecutionRecord``, never the record itself."""

    execution_id: str
    worker_id: str
    #: The worker's ``display_name`` resolved from the *current* worker
    #: registry — ``None`` if that ``worker_id`` no longer exists there
    #: (e.g. removed from ``config/workers.yaml`` since this execution
    #: ran). Never fabricated/guessed; a stale/missing registry entry is
    #: reported honestly as unknown, never silently dropped or invented.
    worker_display_name: str | None
    provider: str
    status: str
    permission_mode: str | None
    started_at: str
    finished_at: str | None


@dataclass(frozen=True, slots=True)
class WaitSnapshot:
    """The latest durable wait for one WorkItem, if any."""

    wait_id: str
    phase: str
    eligible_at: str
    providers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WorkItemSnapshot:
    work_item_id: str
    status: str
    blocked_reason: str | None
    last_execution: ExecutionSnapshot | None = None
    wait: WaitSnapshot | None = None


@dataclass(frozen=True, slots=True)
class MVPStatusSnapshot:
    mvp_id: str
    #: ``None`` means the MVP is configured in aido.yaml but has never
    #: actually been created in persisted state yet; never fabricated.
    status: str | None


@dataclass(frozen=True, slots=True)
class ProjectStatusSnapshot:
    """The full read-only status of a project's persisted state.

    ``initialized=False`` mirrors ``aido status``'s own ``NOT_INITIALIZED``:
    nothing has ever been bootstrapped for this ``aido.yaml`` yet, and this
    call created nothing itself while checking that."""

    initialized: bool
    project_id: str
    project_name: str | None
    mvp: MVPStatusSnapshot | None
    work_items: tuple[WorkItemSnapshot, ...] = ()
    #: Each configured worker's pause state (cause, tier, end or no end),
    #: read-only and computed without creating or writing any file.
    workers: tuple[WorkerSnapshot, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderExecutionTime:
    """AI execution time of one provider's work-item executions.

    ``seconds`` is ``None`` when the provider has executions but none with
    a known duration (never ``0.0`` by invention)."""

    provider: str
    seconds: float | None
    executions: int
    #: Executions without ``finished_at`` (running / never finalized).
    unknown_executions: int


@dataclass(frozen=True, slots=True)
class ExecutionTimeSnapshot:
    """Per-provider AI execution time for the configured MVP, derived
    read-only from recorded work-item executions."""

    mvp_id: str
    providers: tuple[ProviderExecutionTime, ...]
    total_seconds: float | None
    unknown_executions: int


@dataclass(frozen=True, slots=True)
class RunResult:
    """What happened over one ``.run()`` call: mirrors ``aido run``'s own
    "=== summary ===" block, plus the coarse events observed along the way."""

    cycles_run: int
    all_terminal: bool
    reached_max_cycles: bool
    work_items: tuple[WorkItemSnapshot, ...]
    events: tuple[EngineEvent, ...] = ()
    #: P21-02 — one typed diagnostic per development execution that
    #: failed during this call, in order; empty when none did.
    diagnostics: tuple[FailureDiagnostic, ...] = ()
    #: Smoke campaign of the last merged commit, when the project configures
    #: ``post_merge`` commands. A failed one is a defect on the base branch:
    #: the merge stays, WorkItem statuses are untouched.
    post_merge: CampaignReport | None = None
    #: Each QA command that did not pass during this call, in order, with the
    #: bounded end of its output. ``recovered`` tells whether it passed later.
    check_diagnostics: tuple[CheckDiagnostic, ...] = ()


def delivery_blocked_message(exc: GitGovernanceError) -> str:
    """Short, actionable text for an expected git-governance refusal; the
    technical cause stays chained on the raised exception."""
    return f"delivery blocked by git governance: {exc}. Fix the cause, then run again to resume the merge."


def _with_delivery_status(wi: WorkItem, git_store: GitWorkItemStore | None) -> WorkItem:
    if git_store is None or wi.status not in (WorkItemStatus.COMPLETED, WorkItemStatus.INTEGRATION_PENDING):
        return wi
    record = git_store.try_get(wi.work_item_id)
    if record is None or (record.status is GitWorkItemStatus.MERGED and record.merged_sha):
        return wi
    # Older engines persisted COMPLETED before attempting the merge.
    return replace(
        wi, status=WorkItemStatus.INTEGRATION_PENDING,
        blocked_reason=record.conflict_reason or "required Git integration has not been confirmed",
    )


def _with_recovery(diagnostic: FailureDiagnostic, execution_store: ExecutionStore) -> FailureDiagnostic:
    """Marks a stop that a later successful execution of the same WorkItem
    overcame."""
    executions = execution_store.list_for_task(diagnostic.work_item_id)
    stopped = next((i for i, e in enumerate(executions) if e.execution_id == diagnostic.execution_id), None)
    if stopped is None or not any(e.status is ExecutionStatus.SUCCEEDED for e in executions[stopped + 1:]):
        return diagnostic
    return replace(diagnostic, recovered=True)


class OrchestratorEngine:
    """The one public entry point a frontend needs. Construct via ``.open()``."""

    def __init__(
        self, config: ProjectConfig, *,
        worker_registry: WorkerRegistry | None = None,
        worker_health: WorkerHealth | None = None,
        provider_adapters: dict[str, Any] | None = None,
        subprocess_runner: object | None = None,
    ) -> None:
        self._config = config
        # The modern injection seam (engine/library boundary): the
        # embedding application (AIDO Code, or any future caller)
        # constructs/owns its WorkerRegistry and hands it here directly —
        # never loaded from a `workers.registry` path in the project's own
        # configuration when set. `None` falls back to the legacy,
        # file-based `config.load_worker_registry()` path (see
        # `_load_worker_registry()`), for a `ProjectConfig` that still
        # carries a `workers:` section.
        self._worker_registry = worker_registry
        # Optional, caller-owned worker-health seam. ``workers()``/``status()``
        # query pause state through it when given; otherwise they read the
        # shared default database read-only and never create it. ``reactivate_worker()``
        # writes through it when given, otherwise through a default-path instance.
        self._worker_health = worker_health
        # Test-only seams, the same shape/purpose as
        # ``ProjectRuntime.open()``'s own ``provider_adapters``/
        # ``subprocess_runner``: production callers never set these. A
        # test passes fakes here instead of a real Claude/Codex/Vibe/
        # Gravity probe or a real ``ralph`` subprocess.
        self._provider_adapters = provider_adapters
        self._subprocess_runner = subprocess_runner

    @classmethod
    def open(
        cls, config_path: str, *,
        worker_registry: WorkerRegistry | None = None,
        worker_health: WorkerHealth | None = None,
        provider_adapters: dict[str, Any] | None = None,
        subprocess_runner: object | None = None,
    ) -> "OrchestratorEngine":
        """Loads and validates ``aido.yaml`` eagerly, read-only: no
        ``state_dir``/SQLite/provider call. Raises ``EngineConfigError`` on
        any structural problem, never a bare ``ProjectConfigError``/
        ``WorkerRegistryError`` a frontend was never meant to import.

        ``worker_registry``, when given, is used for every worker-facing
        call (``.workers()``, ``.validate()``, ``.probe_workers()``,
        ``.run()``, worker display-name resolution in ``.status()``)
        instead of a legacy ``workers.registry`` path read from
        ``aido.yaml`` — the modern engine boundary never requires
        ``config_path`` to reference one at all (see ``ProjectConfig``'s
        own module docstring).

        ``worker_health``, when given, is used for every worker-pause
        call (``.workers()``, ``.status()``, ``.reactivate_worker()``)
        instead of the shared default database; read calls never create a
        file and write nothing. `None` falls back to the read-only default
        database at ``WorkerHealth``'s default path."""
        try:
            config = ProjectConfig.load(config_path)
        except (ProjectConfigError, WorkerRegistryError) as exc:
            raise EngineConfigError(str(exc)) from exc
        return cls(
            config, worker_registry=worker_registry, worker_health=worker_health,
            provider_adapters=provider_adapters, subprocess_runner=subprocess_runner,
        )

    @staticmethod
    def check_updates(frontend: FrontendInfo | None = None) -> UpdateReport:
        """Available updates, with their source (``docs/UPDATES_CYCLE.md``).

        Needs no project. Bounded to a few seconds, cached for 24 hours, never
        raises for a network error, downloads and installs nothing; the
        operator may opt out (``UpdateReport.enabled`` is then ``False``).
        ``frontend`` describes the caller; the engine never imports it."""
        return _check_updates(frontend)

    def validate(self) -> ProjectSnapshot:
        """Loads/validates the configuration and its worker registry; no
        side effect. Exactly what ``aido validate`` already checks."""
        registry = self._load_worker_registry()
        enabled = registry.enabled_workers()
        cfg = self._config
        validate_worker_registry(registry, cfg.execution.permission_mode)
        return ProjectSnapshot(
            project_id=cfg.project.id,
            name=cfg.project.name,
            workspace=str(cfg.project.workspace),
            state_dir=str(cfg.project.state_dir),
            mvp_id=cfg.mvp.id,
            work_item_count=len(cfg.work_items),
            qa_command_count=len(cfg.qa_commands),
            enabled_worker_count=len(enabled),
            providers=tuple(sorted({w.provider for w in enabled})),
            permission_mode=cfg.execution.permission_mode.value if cfg.execution.permission_mode else "per_worker",
            dev_budget=cfg.execution.dev_budget.describe(),
            base_branch=cfg.git.base_branch,
            post_merge_command_count=len(cfg.post_merge_commands),
            release_command_count=len(cfg.release_commands),
        )

    def _pause_state(self, worker_id: str) -> WorkerPauseState:
        """Read-only pause state of one configured worker (no side effects).

        Uses the injected worker-health seam when one is provided, otherwise
        the shared default database read-only: never creates or writes a
        file, and an absent database simply means "not paused".
        """
        if self._worker_health is not None:
            return self._worker_health.pause_state(worker_id)
        return WorkerHealth.pause_state_for(worker_id)

    def _worker_snapshots(self, registry: WorkerRegistry) -> tuple[WorkerSnapshot, ...]:
        """Every configured worker with its current pause state, read-only."""
        snapshots = []
        for w in registry.all_workers():
            pause = self._pause_state(w.worker_id)
            snapshots.append(
                WorkerSnapshot(
                    worker_id=w.worker_id,
                    display_name=w.display_name,
                    enabled=w.enabled,
                    provider=w.provider,
                    backend=w.backend,
                    capabilities=tuple(sorted(w.capabilities)),
                    priority=w.priority,
                    default_profile_id=w.default_profile_id,
                    model=w.profile().model,
                    paused=pause.paused,
                    tier=pause.tier,
                    cause=pause.failed_work_items[-1][1] if pause.failed_work_items else None,
                    pause_until=pause.pause_until.isoformat() if pause.pause_until is not None else None,
                    out_of_service=pause.out_of_service,
                )
            )
        return tuple(snapshots)

    def workers(self) -> tuple[WorkerSnapshot, ...]:
        """Static worker inspection: every configured worker (enabled or
        not), each with its current pause state (cause, tier, end or no
        end). No provider probe; see ``probe_workers()`` for real
        availability. Reading never creates or writes a file."""
        registry = self._load_worker_registry()
        return self._worker_snapshots(registry)

    def probe_workers(self) -> tuple[ProviderSnapshot, ...]:
        """Explicit, real provider probe for every provider an *enabled*
        worker actually uses. Never launches a worker/Ralph execution,
        never touches SQLite. An unavailable/unrecognized state is
        reported honestly (``"unknown"``/``"probe_error: ..."``), never
        guessed as available or fabricated as a quota percentage."""
        registry = self._load_worker_registry()
        enabled_workers = registry.enabled_workers()
        providers = {w.provider for w in enabled_workers}
        if not providers:
            return ()
        if self._provider_adapters is not None:
            adapters = {p: a for p, a in self._provider_adapters.items() if p in providers}
        else:
            try:
                adapters = resolve_provider_adapters(providers)
            except ProjectRuntimeError as exc:
                raise EngineConfigError(str(exc)) from exc

        quota_manager = QuotaManager(adapters, QuotaPolicy(state_ttl=_PROBE_STATE_TTL))
        provider_names = sorted(providers)

        async def probe_all():
            return await asyncio.gather(
                *(quota_manager.refresh(provider) for provider in provider_names),
                return_exceptions=True,
            )

        # Independent probes share one event loop, as in WorkerSelector.
        # Preserve a snapshot per provider even when another probe fails.
        states = asyncio.run(probe_all())
        snapshots = []
        for provider, state in zip(provider_names, states):
            if isinstance(state, ProviderProbeError):
                snapshots.append(
                    ProviderSnapshot(provider=provider, available=False, reason=f"probe_error: {state}")
                )
                continue
            if isinstance(state, BaseException):
                raise state
            reason = (
                "available"
                if state.availability.available
                else (state.availability.reason.value if state.availability.reason else "unknown")
            )
            reset_at = tuple(w.reset_at.isoformat() for w in state.quota_windows if w.reset_at is not None)
            quota_windows = tuple(
                QuotaWindowSnapshot(
                    window_type=w.window_type,
                    utilization=w.utilization,
                    remaining=(1.0 - w.utilization) if w.utilization is not None else None,
                    reset_at=w.reset_at.isoformat() if w.reset_at is not None else None,
                    source=w.source,
                )
                for w in state.quota_windows
            )
            reset_credits = tuple(
                ResetCreditSnapshot(
                    title=c.title, status=c.status.value, available_count=c.available_count,
                )
                for c in state.reset_credits
            )
            snapshots.append(
                ProviderSnapshot(
                    provider=provider, available=state.availability.available, reason=reason,
                    reset_at=reset_at, quota_windows=quota_windows, reset_credits=reset_credits,
                    installed_models=(
                        tuple(sorted(state.installed_models)) if state.installed_models is not None else None
                    ),
                    workers_with_installed_profiles=(
                        tuple(sorted(
                            worker.worker_id for worker in enabled_workers
                            if worker.provider == provider and WorkerSelector.with_installed_profiles(
                                worker, WorkerSelectionRequest(), state.installed_models,
                            ) is not None
                        ))
                        if provider == "ollama" and state.installed_models is not None else None
                    ),
                    loaded_models=(
                        tuple(sorted(state.loaded_models)) if state.loaded_models is not None else None
                    ),
                )
            )
        return tuple(snapshots)

    def status(self) -> ProjectStatusSnapshot:
        """Strictly read-only: never creates ``state_dir``, never runs
        ``CREATE TABLE``/a migration, never writes a row, never calls a
        provider. Worker pauses are shared across projects and visible
        before project initialization."""
        # A stale or missing registry must not break project status.
        try:
            registry = self._load_worker_registry()
        except EngineConfigError:
            registry = None

        reader = ProjectStatusReader.open(self._config)
        if reader is None:
            snapshot = ProjectStatusSnapshot(
                initialized=False, project_id=self._config.project.id, project_name=None, mvp=None,
            )
        else:
            with reader:
                snapshot = self._read_status(reader, registry)
        if registry is not None:
            snapshot = replace(snapshot, workers=self._worker_snapshots(registry))
        return snapshot

    def execution_times(self) -> ExecutionTimeSnapshot:
        """Strictly read-only like ``status()``: sums ``finished_at -
        started_at`` of the recorded work-item executions (DEV A/B/FIX,
        every attempt) of this MVP's WorkItems, per provider. Never
        bootstraps, never calls a provider, never runs Ralph."""
        mvp_id = self._config.mvp.id
        empty = ExecutionTimeSnapshot(mvp_id=mvp_id, providers=(), total_seconds=None, unknown_executions=0)
        reader = ProjectStatusReader.open(self._config)
        if reader is None:
            return empty
        try:
            try:
                work_items = reader.project_store.list_work_items(mvp_id)
            except UnknownMVPError:
                return empty
            known: dict[str, list[float]] = {}
            counts: dict[str, int] = {}
            unknown: dict[str, int] = {}
            for wi in work_items:
                for ex in reader.list_executions_for_work_item(wi.work_item_id):
                    if ex.role != DEFAULT_WORK_ITEM_ROLE:
                        continue
                    counts[ex.provider] = counts.get(ex.provider, 0) + 1
                    if ex.finished_at is None:
                        unknown[ex.provider] = unknown.get(ex.provider, 0) + 1
                    else:
                        known.setdefault(ex.provider, []).append((ex.finished_at - ex.started_at).total_seconds())
            providers = tuple(
                ProviderExecutionTime(
                    provider=p, seconds=sum(known[p]) if p in known else None,
                    executions=counts[p], unknown_executions=unknown.get(p, 0),
                )
                for p in sorted(counts)
            )
            all_known = [s for p in known.values() for s in p]
            return ExecutionTimeSnapshot(
                mvp_id=mvp_id, providers=providers,
                total_seconds=sum(all_known) if all_known else None,
                unknown_executions=sum(unknown.values()),
            )
        finally:
            reader.close()

    def _read_status(
        self, reader: ProjectStatusReader, registry: WorkerRegistry | None,
    ) -> ProjectStatusSnapshot:
        cfg = self._config
        try:
            project = reader.project_store.get_project(cfg.project.id)
        except UnknownProjectError:
            return ProjectStatusSnapshot(
                initialized=False, project_id=cfg.project.id, project_name=None, mvp=None,
            )

        try:
            mvp = reader.project_store.get_mvp(cfg.mvp.id)
        except UnknownMVPError:
            return ProjectStatusSnapshot(
                initialized=True, project_id=project.project_id, project_name=project.name,
                mvp=MVPStatusSnapshot(mvp_id=cfg.mvp.id, status=None),
            )

        work_items = tuple(
            self._work_item_snapshot(reader, wi, registry)
            for wi in sorted(reader.project_store.list_work_items(cfg.mvp.id), key=lambda w: w.work_item_id)
        )
        return ProjectStatusSnapshot(
            initialized=True, project_id=project.project_id, project_name=project.name,
            mvp=MVPStatusSnapshot(mvp_id=mvp.mvp_id, status=mvp.status.value),
            work_items=work_items,
        )

    def _work_item_snapshot(
        self, reader: ProjectStatusReader, wi: WorkItem, registry: WorkerRegistry | None,
    ) -> WorkItemSnapshot:
        wi = _with_delivery_status(wi, reader.git_store)
        executions = reader.list_executions_for_work_item(wi.work_item_id)
        last_execution = None
        if executions:
            last = executions[-1]
            display_name = None
            if registry is not None:
                try:
                    display_name = registry.get(last.worker_id).display_name
                except UnknownWorkerError:
                    display_name = None
            last_execution = ExecutionSnapshot(
                execution_id=last.execution_id, worker_id=last.worker_id,
                worker_display_name=display_name, provider=last.provider,
                status=last.status.value, permission_mode=last.permission_mode,
                started_at=last.started_at.isoformat(),
                finished_at=last.finished_at.isoformat() if last.finished_at else None,
            )

        item_waits = [w for w in reader.list_waits_for_mvp(self._config.mvp.id) if w.work_item_id == wi.work_item_id]
        wait_snapshot = None
        if item_waits:
            latest = max(item_waits, key=lambda w: w.created_at)
            wait_snapshot = WaitSnapshot(
                wait_id=latest.wait_id, phase=latest.phase.value,
                eligible_at=latest.eligible_at.isoformat(), providers=latest.providers,
            )

        return WorkItemSnapshot(
            work_item_id=wi.work_item_id, status=wi.status.value, blocked_reason=wi.blocked_reason,
            last_execution=last_execution, wait=wait_snapshot,
        )

    def run(
        self, *, max_cycles: int = DEFAULT_MAX_CYCLES,
        on_event: Callable[[EngineEvent], None] | None = None,
        interrupt: threading.Event | None = None,
    ) -> RunResult:
        """Starts or resumes the project: bootstrap (idempotent) then drive
        ``MVPManager.run_next_work_item``, the exact ``aido run`` loop,
        never a second selection/QA/merge implementation. A frontend only
        ever asks to "advance the project"; every decision (WAITING,
        RECOVERY_REQUIRED, which worker, PASS/FAIL, merge) is this
        engine's alone.

        ``on_event`` (P18, optional, ``None`` by default) is called
        synchronously, in this same thread, once per real live progress
        fact, in the exact order those facts occur — never batched,
        never reordered, never delivered from a separate thread/queue.
        Omitting it (the default) leaves every behavior below, including
        ``RunResult`` itself, exactly as before P18: this parameter adds
        a live delivery channel, it never changes what ``RunResult``
        contains. An exception raised by ``on_event`` itself propagates
        immediately and unchanged to this method's own caller — never
        swallowed, never converted into an ``EngineError`` — and never
        undoes a fact already durably persisted before that callback
        ran.

        ``interrupt`` (optional) lets a caller running this method off the
        main thread, where Ctrl+C never reaches ``asyncio.run()``, request
        the same graceful interruption: once set, the current cycle's task
        is cancelled exactly as a real Ctrl+C would cancel it (process
        group terminated, ``*.interrupted`` events, nothing completed or
        merged) and ``KeyboardInterrupt`` is raised to the caller. No new
        cycle starts once it is set."""
        try:
            with project_lock(self._config.project.state_dir, exclusive=False):
                return self._run_locked(max_cycles=max_cycles, on_event=on_event, interrupt=interrupt)
        except ProjectBusyError as exc:
            raise EngineError(str(exc)) from exc

    def _sweep_leftover_marked_processes(self, runtime: ProjectRuntime) -> None:
        """WI-PROC-02: at run start, once the project lock is obtained and
        before any worker is launched, terminate and report same-user
        processes still bearing the execution mark of a previous execution
        of this project.

        The execution store is per-project, so another project's marks are
        never seen; at run start no run of this invocation is active yet, so
        no active-run process is touched; only processes whose environment
        bears a recorded mark are ever signaled. `status()`/`validate()` do
        not call this, so they never stop anything.
        """
        marks = runtime.execution_store.list_execution_marks()
        if not marks:
            return
        terminated, survivors = asyncio.run(_sweep_marked_processes(marks, GRACE_PERIOD_SECONDS))
        if terminated:
            logger.warning(
                "WI-PROC-02: terminated %d leftover process(es) from a previous execution of this project: %s",
                len(terminated), ", ".join(terminated[:10]),
            )
        if survivors:
            logger.warning(
                "WI-PROC-02: %d marked process(es) still alive after cleanup: %s",
                len(survivors), ", ".join(survivors[:10]),
            )

    def _run_locked(
        self, *, max_cycles: int, on_event: Callable[[EngineEvent], None] | None,
        interrupt: threading.Event | None,
    ) -> RunResult:
        try:
            runtime = ProjectRuntime.open(
                self._config,
                worker_registry=self._worker_registry,
                provider_adapters=self._provider_adapters,
                subprocess_runner=self._subprocess_runner,
            )
        except ProjectRuntimeError as exc:
            raise EngineError(str(exc)) from exc

        try:
            try:
                runtime.bootstrap()
            except ConfigRuntimeConflictError as exc:
                raise EngineError(str(exc)) from exc
            self._sweep_leftover_marked_processes(runtime)
            try:
                return self._drive(runtime, max_cycles=max_cycles, on_event=on_event, interrupt=interrupt)
            except GitGovernanceError as exc:
                raise EngineError(delivery_blocked_message(exc)) from exc
            except NoEligibleWorkerError as exc:
                raise EngineNoEligibleWorkerError(str(exc)) from exc
            except InvalidMVPTransitionError as exc:
                raise EngineError(f"{exc}. A released milestone takes no new work: declare a new one.") from exc
        finally:
            runtime.close()

    def run_campaign(
        self, stage: str, *, rerun: bool = False,
        on_event: Callable[[EngineEvent], None] | None = None,
    ) -> CampaignReport:
        """Play the ``post_merge`` or ``release`` campaign on the checked-out
        commit. Needs no worker and no prior run, so it also serves a manual or
        scheduled replay. A recorded PASS of this exact commit and command is
        reused unless ``rerun``. It records evidence and nothing else: no tag,
        no push, no status change. Raises ``EngineError`` when it cannot start."""
        allowed = (DeliveryStage.POST_MERGE.value, DeliveryStage.RELEASE.value)
        if stage not in allowed:
            raise EngineError(f"unknown campaign {stage!r}: use {' or '.join(allowed)}")
        delivery_stage = DeliveryStage(stage)
        if not campaign_commands(self._config, delivery_stage):
            raise EngineError(f"no {stage} command is configured")
        state_dir = self._config.project.state_dir
        try:
            with project_lock(state_dir, exclusive=True):
                head_sha = self._candidate_sha(on_base_branch=delivery_stage is DeliveryStage.POST_MERGE)
                store = ValidationStore(state_dir / STORE_FILENAMES["validation"])
                try:
                    return asyncio.run(self._campaign(
                        store, delivery_stage, head_sha, rerun=rerun, on_event=on_event,
                    ))
                finally:
                    store.close()
        except ProjectBusyError as exc:
            raise EngineError(str(exc)) from exc

    def campaign_status(self) -> tuple[CampaignReport, ...]:
        """Strictly read-only: what is recorded for the checked-out commit, one
        report per configured campaign. Empty when none is configured."""
        cfg = self._config
        if not (cfg.post_merge_commands or cfg.release_commands):
            return ()
        head_sha = LocalGitWorkspace(cfg.project.workspace).try_rev_parse("HEAD")
        db_path = cfg.project.state_dir / STORE_FILENAMES["validation"]
        store = ValidationStore(db_path, read_only=True) if db_path.is_file() else None
        stages = [DeliveryStage.POST_MERGE] if cfg.post_merge_commands else []
        stages.append(DeliveryStage.RELEASE)
        try:
            return tuple(
                evaluate_campaign(
                    store, project_id=cfg.project.id, stage=stage, commands=campaign_commands(cfg, stage),
                    head_sha=head_sha, now=datetime.now(timezone.utc),
                )
                for stage in stages
            )
        finally:
            if store is not None:
                store.close()

    def release(
        self, *, rerun: bool = False, on_event: Callable[[EngineEvent], None] | None = None,
    ) -> ReleaseSnapshot:
        """The release gate for the base branch tip: every WorkItem closed,
        gated, merged and QA-passed, and the release campaign passed on that
        exact commit. The campaign is only played once the WorkItems are closed.
        Records the attempt; a passed one marks the milestone released. It never
        tags, pushes or publishes."""
        cfg = self._config
        state_dir = cfg.project.state_dir
        if not (state_dir / STORE_FILENAMES["project"]).is_file():
            raise EngineError("this project has no recorded run state: there is nothing to release")
        try:
            with project_lock(state_dir, exclusive=True):
                head_sha = self._candidate_sha(on_base_branch=True)
                try:
                    runtime = ProjectRuntime.open(
                        cfg, worker_registry=self._worker_registry, provider_adapters={},
                        subprocess_runner=self._subprocess_runner,
                    )
                except ProjectRuntimeError as exc:
                    raise EngineError(str(exc)) from exc
                try:
                    return self._release_locked(runtime, head_sha, rerun=rerun, on_event=on_event)
                except (ConfigRuntimeConflictError, ProjectStateError, GitGovernanceError) as exc:
                    raise EngineError(str(exc)) from exc
                finally:
                    runtime.close()
        except ProjectBusyError as exc:
            raise EngineError(str(exc)) from exc

    def _release_locked(
        self, runtime: ProjectRuntime, head_sha: str, *, rerun: bool,
        on_event: Callable[[EngineEvent], None] | None,
    ) -> ReleaseSnapshot:
        cfg = self._config
        runtime.bootstrap()  # a WorkItem added to the milestone counts as open work
        commands = campaign_commands(cfg, DeliveryStage.RELEASE)
        closed = (WorkItemStatus.COMPLETED, WorkItemStatus.CANCELLED)
        if all(wi.status in closed for wi in runtime.project_store.list_work_items(cfg.mvp.id)):
            campaign = asyncio.run(self._campaign(
                runtime.validation_store, DeliveryStage.RELEASE, head_sha, rerun=rerun, on_event=on_event,
            ))
        else:
            campaign = evaluate_campaign(
                runtime.validation_store, project_id=cfg.project.id, stage=DeliveryStage.RELEASE,
                commands=commands, head_sha=head_sha, now=datetime.now(timezone.utc),
            )
        status_before = runtime.project_store.get_mvp(cfg.mvp.id).status
        release_store = ReleaseStore(cfg.project.state_dir / RELEASE_FILENAME)
        report_store = ActivityReportStore(cfg.project.state_dir / ACTIVITY_REPORT_FILENAME)
        handoff_store = runtime.handoff_store
        try:
            record = ReleaseManager(
                runtime.project_store, runtime.execution_store, runtime.validation_store, handoff_store,
                release_store, report_store, git_work_item_store=runtime.git_store,
                qa_run_store=runtime.qa_run_store, release_commands=commands,
                # An older PASS must not stand in for a campaign cut short.
                campaign_problem=campaign.problem,
            ).attempt_release(cfg.project.id, cfg.mvp.id)
        finally:
            release_store.close()
            report_store.close()
        # A refusal leaves the milestone as it was: development simply goes on,
        # including with an engine that cannot resume a VALIDATING milestone.
        if record.status is not ReleaseGateStatus.PASSED and status_before is MVPStatus.RUNNING:
            runtime.project_store.mark_mvp_running(cfg.mvp.id)
        return ReleaseSnapshot(
            release_id=record.release_id, passed=record.status is ReleaseGateStatus.PASSED,
            status=record.status.value, head_sha=record.git_sha,
            checks=tuple(
                ReleaseCheckSnapshot(c.check_id, c.passed, c.summary, c.related_ids) for c in record.checks
            ),
            campaign=campaign,
        )

    def _candidate_sha(self, *, on_base_branch: bool) -> str:
        """The clean checked-out commit a campaign is about."""
        path = self._config.project.workspace
        workspace = LocalGitWorkspace(path)
        head_sha = workspace.try_rev_parse("HEAD")
        if head_sha is None:
            raise EngineError("the workspace has no commit")
        base = self._config.git.base_branch
        if on_base_branch and workspace.try_rev_parse(base) != head_sha:
            raise EngineError(f"the checked-out commit is not the tip of {base!r}: check it out first")
        drift = workspace_drift(path, head_sha)
        if drift:
            raise EngineError(
                f"commit, ignore or remove these files first, the result would not describe {head_sha}: {list(drift)!r}"
            )
        return head_sha

    async def _campaign(
        self, store: ValidationStore, stage: DeliveryStage, head_sha: str, *, rerun: bool = False,
        only_unrecorded: bool = False, on_event: Callable[[EngineEvent], None] | None = None,
    ) -> CampaignReport:
        def observe(command_id: str, outcome: CampaignCommandOutcome | None) -> None:
            payload: dict[str, Any] = {"campaign": stage.value, "command_id": command_id}
            if outcome is not None:
                payload.update(status=outcome.status, reused=outcome.reused, duration_ms=outcome.duration_ms)
            on_event(EngineEvent(
                kind=f"campaign.command_{'started' if outcome is None else 'finished'}",
                timestamp=datetime.now(timezone.utc).isoformat(), project_id=self._config.project.id,
                mvp_id=self._config.mvp.id, work_item_id=None, payload=payload, commit_sha=head_sha,
            ))

        return await run_campaign(
            store, project_id=self._config.project.id, mvp_id=self._config.mvp.id, stage=stage,
            commands=campaign_commands(self._config, stage), workspace=self._config.project.workspace,
            head_sha=head_sha, rerun=rerun, only_unrecorded=only_unrecorded,
            on_command=None if on_event is None else observe,
            tmp_base=self._config.exec_tmp_base,
        )

    def _post_merge(
        self, runtime: ProjectRuntime, *, on_event: Callable[[EngineEvent], None] | None,
        interrupt: threading.Event | None,
    ) -> CampaignReport | None:
        """The automatic smoke trigger: only when the base branch tip is a
        commit this milestone merged, and once per commit and command. Also
        catches up a campaign an interruption cut short."""
        if not self._config.post_merge_commands:
            return None
        workspace = LocalGitWorkspace(self._config.project.workspace)
        head_sha = workspace.try_rev_parse("HEAD")
        if head_sha is None or workspace.try_rev_parse(self._config.git.base_branch) != head_sha:
            return None
        records = (
            runtime.git_store.try_get(wi.work_item_id)
            for wi in runtime.project_store.list_work_items(self._config.mvp.id)
        )
        if not any(record is not None and record.merged_sha == head_sha for record in records):
            return None
        campaign = self._campaign(
            runtime.validation_store, DeliveryStage.POST_MERGE, head_sha,
            only_unrecorded=True, on_event=on_event,
        )
        return asyncio.run(campaign if interrupt is None else _cancel_when_set(campaign, interrupt))

    def reopen_work_item(self, work_item_id: str, *, reason: str) -> WorkItemSnapshot:
        """Audited, explicit recovery of a terminal ``FAILED`` WorkItem
        (hotfix #58): keeps its commits/history, grants a fresh bounded
        recovery budget and releases dependents blocked only by it. The
        next ``run()`` resumes it with a new execution. Raises
        ``EngineError`` if it is not FAILED, or while a run is active. A
        WorkItem left RUNNING by a refused execution is accepted too, as
        long as its branch holds no refused commit."""
        try:
            with project_lock(self._config.project.state_dir, exclusive=True):
                return self._reopen_failed(work_item_id, reason=reason)
        except ProjectBusyError as exc:
            raise EngineError(str(exc)) from exc

    def _reopen_failed(self, work_item_id: str, *, reason: str) -> WorkItemSnapshot:
        try:
            runtime = ProjectRuntime.open(
                self._config, worker_registry=self._worker_registry,
                provider_adapters=self._provider_adapters, subprocess_runner=self._subprocess_runner,
            )
        except ProjectRuntimeError as exc:
            raise EngineError(str(exc)) from exc
        try:
            try:
                runtime.bootstrap()
                runtime.manager.reopen_failed_work_item(work_item_id, reason=reason)
            except (ConfigRuntimeConflictError, ProjectStateError, ValueError) as exc:
                raise EngineError(str(exc)) from exc
            wi = runtime.project_store.get_work_item(work_item_id)
            return WorkItemSnapshot(work_item_id=wi.work_item_id, status=wi.status.value, blocked_reason=wi.blocked_reason)
        finally:
            runtime.close()

    def approve_test_change(
        self, work_item_id: str, *, path: str, commit_sha: str, reason: str | None = None, dry_run: bool = False,
    ) -> ProtectedChangeApproval:
        """Record the operator's approval of one exact change to one protected
        test, for one WorkItem: final QA then accepts that content and nothing
        else. ``dry_run`` checks everything and writes nothing. Refused while a
        run is active, so no worker can approve its own change. Never launches
        a worker and never changes Git. Raises ``EngineError`` on refusal."""
        try:
            return protected_change_approval.approve(
                self._config, work_item_id, path=path, commit_sha=commit_sha, reason=reason, dry_run=dry_run,
            )
        except (
            ProtectedChangeApprovalError, DeliveryReconciliationError, ProjectStateError, QAError,
            GitGovernanceError, GitCommandError, NotAGitRepositoryError, sqlite3.Error,
        ) as exc:
            raise EngineError(str(exc)) from exc

    def cancel_work_item(
        self, work_item_id: str, *, reason: str | None = None, dry_run: bool = False,
    ) -> WorkItemCancellation:
        """Close a WorkItem that must not run again (delivered or dropped
        outside the engine). ``dry_run`` checks everything and writes nothing.
        Never launches a worker and never changes Git. Raises ``EngineError``
        on refusal."""
        try:
            return cancellation.cancel(self._config, work_item_id, reason=reason, dry_run=dry_run)
        except (
            CancellationError, DeliveryReconciliationError, ProjectStateError, ExecutionStoreError,
            WaitStoreError, QAError, GitGovernanceError, sqlite3.Error,
        ) as exc:
            raise EngineError(str(exc)) from exc

    def reconcile_delivery(
        self, work_item_id: str, *, reason: str | None = None, dry_run: bool = False,
        requalify_with_merged_checks: bool = False,
    ) -> DeliveryReconciliation:
        """Recognize a candidate that passed QA and was merged outside the
        engine after a base-branch divergence. ``dry_run`` checks everything
        and writes nothing. ``requalify_with_merged_checks`` allows a new
        deterministic QA run on the merged commit when it differs from the
        candidate: the QA commands and test files of that commit are then the
        authority, so the caller must have reviewed them. Never launches a
        worker and never changes a branch. Raises ``EngineError`` on refusal."""

        def run_final_qa(head_sha: str) -> str:
            runtime = ProjectRuntime.open(
                self._config, worker_registry=self._worker_registry,
                provider_adapters={}, subprocess_runner=self._subprocess_runner,
            )
            try:
                # No bootstrap: the WorkItem exists, and a refusal must not
                # apply the merged roadmap to the project state.
                run = asyncio.run(runtime.manager.requalify_delivery(
                    project=runtime.project_store.get_project(self._config.project.id),
                    work_item=runtime.project_store.get_work_item(work_item_id),
                    head_sha=head_sha,
                ))
            finally:
                runtime.close()
            verdict = run.verdict
            if verdict is None or verdict.status is not QAVerdictStatus.PASS:
                detail = "no verdict" if verdict is None else f"{verdict.status.value}: {verdict.reason}"
                raise DeliveryReconciliationError(f"requalification of {head_sha} did not pass ({detail})")
            return run.run_id

        try:
            return delivery_reconciliation.reconcile(
                self._config, work_item_id, reason=reason, dry_run=dry_run,
                requalify=run_final_qa if requalify_with_merged_checks else None,
            )
        except (
            DeliveryReconciliationError, ConfigRuntimeConflictError, ProjectRuntimeError,
            ProjectStateError, GitGovernanceError, GitCommandError, QAError, sqlite3.Error,
        ) as exc:
            raise EngineError(str(exc)) from exc

    def recover_failed_dev_b(
        self, work_item_id: str, *, confirmed: bool, reason: str, approved_dev_a_sha: str,
    ) -> WorkItemSnapshot:
        """Audited recovery for a terminal failure of DEV B after successful DEV A."""
        if confirmed is not True:
            raise EngineError("operator confirmation is required")
        if not reason.strip():
            raise EngineError("reason must be a non-empty string")
        if len(approved_dev_a_sha) != 40 or any(c not in "0123456789abcdef" for c in approved_dev_a_sha):
            raise EngineError("approved_dev_a_sha must be an exact lowercase Git SHA")
        identity = hashlib.sha256(work_item_id.encode()).hexdigest()
        lock_path = self._config.project.state_dir / f"recovery-{identity}.lock"
        runtime = None
        try:
            runtime = ProjectRuntime.open(
                self._config, worker_registry=self._worker_registry,
                provider_adapters=self._provider_adapters, subprocess_runner=self._subprocess_runner,
            )
            with lock_path.open("a") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                runtime.bootstrap()
                item = runtime.project_store.get_work_item(work_item_id)
                mvp = runtime.project_store.get_mvp(item.mvp_id)
                records = [e for e in runtime.execution_store.list_for_task(work_item_id) if e.role == DEFAULT_WORK_ITEM_ROLE]
                handoffs = runtime.handoff_store.list_for_work_item(work_item_id)
                dev_b = next((e for e in reversed(records) if e.status.value == "failed"), None)
                approved = next((h for h in reversed(handoffs) if h.execution_id and h.next_action.startswith("DEV A succeeded")), None)
                dev_a = next((e for e in records if approved is not None and e.execution_id == approved.execution_id), None)
                running = any(e.status.value == "running" for e in runtime.execution_store.list_for_task(work_item_id))
                if (
                    item.status not in (WorkItemStatus.RUNNING, WorkItemStatus.FAILED, WorkItemStatus.RECOVERY_REQUIRED)
                    or dev_a is None or dev_b is None or running
                    or dev_a.status.value != "succeeded"
                    or records.index(dev_a) >= records.index(dev_b)
                    or records.index(dev_b) != len(records) - 1
                    or any(e.status.value not in ("interrupted", "recovery_required") for e in records[records.index(dev_a) + 1:records.index(dev_b)])
                ):
                    raise EngineError("recovery requires DEV A success, failed DEV B, no active execution, and only prior DEV B interruptions")
                if (
                    approved is None or approved.worker_id != dev_a.worker_id
                    or approved.git_sha_after != approved_dev_a_sha
                    or dev_a.git_sha_after != approved_dev_a_sha
                    or dev_b.git_sha_before != approved_dev_a_sha
                    or dev_a.worker_id == dev_b.worker_id
                ):
                    raise EngineError("approved SHA does not match the durable successful DEV A handoff")
                governed = runtime.git_store.try_get(work_item_id)
                if governed is None:
                    raise EngineError("work item has no governed Git identity record")
                ws = LocalGitWorkspace(governed.repository_path)
                ref = f"refs/aido/recovery/{identity}/{dev_b.execution_id}"
                preserved_sha = ws.try_rev_parse(ref)
                refused_sha = preserved_sha or dev_b.git_sha_after or governed.current_head_sha
                branch_sha = ws.head_sha(governed.work_branch)
                if refused_sha is None or branch_sha not in (refused_sha, approved_dev_a_sha):
                    raise EngineError("governed branch head is ambiguous; refusing audited recovery")
                if governed.current_head_sha not in (refused_sha, approved_dev_a_sha):
                    raise EngineError("last governed Git SHA is ambiguous; refusing audited recovery")
                if item.status is WorkItemStatus.RECOVERY_REQUIRED:
                    audit = next((h for h in handoffs if h.handoff_id == f"recovery-{dev_b.execution_id}"), None)
                    if (
                        audit is None or audit.git_sha_after != approved_dev_a_sha
                        or audit.execution_id != dev_a.execution_id or branch_sha != approved_dev_a_sha
                        or governed.current_head_sha != approved_dev_a_sha
                    ):
                        raise EngineError("recovery state has no matching durable audit handoff")
                    return WorkItemSnapshot(work_item_id, item.status.value, item.blocked_reason)
                if item.status is WorkItemStatus.RUNNING and (
                    governed.current_head_sha != approved_dev_a_sha or dev_b.git_sha_after is None
                    or dev_b.git_sha_after == approved_dev_a_sha
                    or (branch_sha != dev_b.git_sha_after and preserved_sha != dev_b.git_sha_after)
                ):
                    raise EngineError("RUNNING recovery requires the approved governed SHA and the failed DEV B refused SHA")
                ws.preserve_and_restore(governed.work_branch, refused_sha=refused_sha, approved_sha=approved_dev_a_sha, ref=ref)
                runtime.git_store.update_head(work_item_id, approved_dev_a_sha)
                if not any(h.handoff_id == f"recovery-{dev_b.execution_id}" for h in handoffs):
                    runtime.handoff_store.create(
                        handoff_id=f"recovery-{dev_b.execution_id}", project_id=mvp.project_id,
                        mvp_id=item.mvp_id, work_item_id=work_item_id, objective=item.title,
                        execution_id=dev_a.execution_id, worker_id=dev_a.worker_id,
                        completed_work=approved.completed_work, decisions=approved.decisions,
                        open_issues=f"audited DEV B recovery: {reason.strip()}",
                        next_action=REOPEN_NEXT_ACTION,
                        git_sha_after=approved_dev_a_sha,
                    )
                if item.status is WorkItemStatus.RUNNING:
                    runtime.project_store.mark_work_item_recovery_required(work_item_id)
                else:
                    runtime.project_store.reopen_failed_work_item(work_item_id)
                updated = runtime.project_store.get_work_item(work_item_id)
                return WorkItemSnapshot(work_item_id, updated.status.value, updated.blocked_reason)
        except (ConfigRuntimeConflictError, ProjectStateError, ValueError, GitGovernanceError) as exc:
            raise EngineError(str(exc)) from exc
        except ProjectRuntimeError as exc:
            raise EngineError(str(exc)) from exc
        finally:
            if runtime is not None:
                runtime.close()

    def retry_human_review_qa(
        self, work_item_id: str, *, candidate_sha: str, reason: str, confirm: bool = False,
    ) -> WorkItemSnapshot:
        """Authorize one audited final-QA retry for an environment-only incident.

        Public operator action. ``confirm=True`` is deliberately explicit;
        the reason and full candidate SHA are persisted before QA starts.
        """
        try:
            runtime = ProjectRuntime.open(
                self._config, worker_registry=self._worker_registry,
                provider_adapters=self._provider_adapters, subprocess_runner=self._subprocess_runner,
            )
        except ProjectRuntimeError as exc:
            raise EngineError(str(exc)) from exc
        try:
            runtime.bootstrap()
            result = asyncio.run(runtime.manager.retry_human_review_qa(
                work_item_id, candidate_sha=candidate_sha, reason=reason, confirmed=confirm,
            ))
            item = result.work_item
            return WorkItemSnapshot(item.work_item_id, item.status.value, item.blocked_reason)
        except (ConfigRuntimeConflictError, ValueError, GitGovernanceError, QAError) as exc:
            raise EngineError(str(exc)) from exc
        finally:
            runtime.close()

    def reopen_blocked_work_item(self, work_item_id: str, *, reason: str) -> WorkItemSnapshot:
        """Audited recovery of a terminal BLOCKED WorkItem: keeps its
        commits/history, grants a fresh recovery budget and releases
        dependents blocked only by it. The next ``run()`` resumes it with a
        new execution. Raises ``EngineError`` if it is not BLOCKED."""
        try:
            runtime = ProjectRuntime.open(
                self._config, worker_registry=self._worker_registry,
                provider_adapters=self._provider_adapters, subprocess_runner=self._subprocess_runner,
            )
        except ProjectRuntimeError as exc:
            raise EngineError(str(exc)) from exc
        try:
            try:
                runtime.bootstrap()
                runtime.manager.reopen_blocked_work_item(work_item_id, reason=reason)
            except (ConfigRuntimeConflictError, ProjectStateError, ValueError) as exc:
                raise EngineError(str(exc)) from exc
            wi = runtime.project_store.get_work_item(work_item_id)
            return WorkItemSnapshot(work_item_id=wi.work_item_id, status=wi.status.value, blocked_reason=wi.blocked_reason)
        finally:
            runtime.close()

    def reactivate_worker(self, worker_id: str, *, reason: str) -> WorkerPauseState:
        """Put a paused worker back in service (operator action).

        ``reason`` is mandatory and is logged without its text. Refuses
        clearly: an unknown worker (not in the configured registry) or a
        worker that is not currently paused. Writes through the injected
        worker-health seam, or the shared default database otherwise.
        Returns the worker's post-reactivation pause state (tier zero, not
        paused, no end date)."""
        if not isinstance(reason, str) or not reason.strip():
            raise EngineError("reactivating a worker requires a non-empty reason")
        registry = self._load_worker_registry()
        try:
            registry.get(worker_id)
        except UnknownWorkerError as exc:
            raise EngineError(str(exc)) from exc
        health = self._worker_health if self._worker_health is not None else WorkerHealth()
        try:
            health.reactivate(worker_id, reason, require_paused=True)
        except WorkerReactivationError as exc:
            raise EngineError(str(exc)) from exc
        finally:
            if self._worker_health is None:
                health.close()
        return WorkerPauseState(
            worker_id=worker_id, tier=0, paused=False, pause_until=None,
            out_of_service=False, failed_work_items=(),
        )

    def _drive(
        self, runtime: ProjectRuntime, *, max_cycles: int,
        on_event: Callable[[EngineEvent], None] | None = None,
        interrupt: threading.Event | None = None,
    ) -> RunResult:
        mvp_id = self._config.mvp.id
        events: list[EngineEvent] = []
        diagnostics: list[FailureDiagnostic] = []
        checks: list[CheckDiagnostic] = []
        cycles_run = 0
        reached_max_cycles = False

        def current_items() -> list[WorkItem]:
            return [_with_delivery_status(wi, runtime.git_store) for wi in runtime.project_store.list_work_items(mvp_id)]

        post_merge: CampaignReport | None = None

        def check_post_merge() -> None:
            nonlocal post_merge
            report = self._post_merge(runtime, on_event=on_event, interrupt=interrupt)
            if report is None:
                return
            # Announced once per commit, when something was played or is wrong.
            announce = (post_merge is None or post_merge.head_sha != report.head_sha) and bool(
                report.executed or not report.passed
            )
            post_merge = report
            if not announce:
                return
            event = EngineEvent(
                kind=f"post_merge.{'passed' if report.passed else 'failed'}",
                timestamp=datetime.now(timezone.utc).isoformat(),
                project_id=self._config.project.id, mvp_id=mvp_id, work_item_id=None,
                payload={
                    "failed_commands": [
                        c.command_id for c in report.commands if c.required and c.status != "passed"
                    ],
                    "reason": report.problem,
                },
                commit_sha=report.head_sha,
            )
            events.append(event)
            if on_event is not None:
                on_event(event)

        check_post_merge()

        for cycle in range(1, max_cycles + 1):
            cycles_run = cycle
            if interrupt is not None and interrupt.is_set():
                raise KeyboardInterrupt
            cycle_coro = runtime.manager.run_next_work_item(mvp_id, on_event=on_event)
            result = asyncio.run(
                cycle_coro if interrupt is None else _cancel_when_set(cycle_coro, interrupt)
            )
            if result is None:
                break
            if result.failure_diagnostic is not None:
                diagnostics.append(result.failure_diagnostic)
            checks.extend(result.check_diagnostics)
            event = self._event_from_result(result)
            events.append(event)
            if on_event is not None:
                on_event(event)
            check_post_merge()
            if all(wi.status in _TERMINAL_STATUSES for wi in current_items()):
                break
        else:
            reached_max_cycles = True

        final_items = current_items()
        completed = {wi.work_item_id for wi in final_items if wi.status is WorkItemStatus.COMPLETED}
        work_items = tuple(
            WorkItemSnapshot(work_item_id=wi.work_item_id, status=wi.status.value, blocked_reason=wi.blocked_reason)
            for wi in final_items
        )
        return RunResult(
            cycles_run=cycles_run,
            all_terminal=all(wi.status in _TERMINAL_STATUSES for wi in final_items),
            reached_max_cycles=reached_max_cycles,
            work_items=work_items,
            events=tuple(events),
            diagnostics=tuple(_with_recovery(d, runtime.execution_store) for d in diagnostics),
            post_merge=post_merge,
            check_diagnostics=tuple(replace(c, recovered=c.work_item_id in completed) for c in checks),
        )

    def _event_from_result(self, result: Any) -> EngineEvent:
        wi = result.work_item
        payload: dict[str, Any] = {}
        if result.wait is not None:
            payload["wait_eligible_at"] = result.wait.eligible_at.isoformat()
            payload["wait_providers"] = list(result.wait.providers)
        return EngineEvent(
            kind=f"work_item.{wi.status.value}",
            timestamp=datetime.now(timezone.utc).isoformat(),
            project_id=self._config.project.id, mvp_id=self._config.mvp.id,
            work_item_id=wi.work_item_id, payload=payload,
        )

    def _load_worker_registry(self) -> WorkerRegistry:
        if self._worker_registry is not None:
            return self._worker_registry
        try:
            return self._config.load_worker_registry()
        except (WorkerRegistryError, OSError, UnicodeError) as exc:
            raise EngineConfigError(str(exc)) from exc

    def close(self) -> None:
        """No-op: see module docstring, nothing above holds a resource
        between calls. Safe to call always, including from ``with``."""
        return None

    def __enter__(self) -> "OrchestratorEngine":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


_INTERRUPT_POLL_SECONDS = 0.1


async def _cancel_when_set(coro: Any, interrupt: threading.Event) -> Any:
    """Runs one engine cycle; cancels it, like a real Ctrl+C, once
    ``interrupt`` is set, then raises ``KeyboardInterrupt``."""
    task = asyncio.ensure_future(coro)
    while not task.done():
        if interrupt.is_set():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            raise KeyboardInterrupt
        await asyncio.wait({task}, timeout=_INTERRUPT_POLL_SECONDS)
    return task.result()
