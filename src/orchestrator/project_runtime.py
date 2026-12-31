"""project_runtime — composes a loaded ``ProjectConfig`` into the real
stores/services/``MVPManager`` WorkItem Flow needs (P1).

Centralizes exactly the wiring previously done by hand in
the former external-project pilot harness (Git history) (evidence this shape works, not
a second architecture) — so the public ``aido`` CLI, and any future
caller, never repeats it.

This is a COMPOSITION layer only, never a second orchestrator:

- ``MVPManager`` remains the WorkItem orchestration owner.
- ``WorkerSelector`` remains the worker-selection owner.
- ``RalphExecutionEngine`` remains the fine-grained execution owner.
- ``GitGovernanceService`` remains the Git owner.
- ``InternalQAEngine`` remains the deterministic QA owner.

``ProjectRuntime`` only builds real instances of each from a
``ProjectConfig`` and hands them to a real ``MVPManager`` — it contains no
WorkItem-scheduling logic of its own (``MVPManager.run_next_work_item``
stays authoritative).

Provider composition (§7): the provider adapter for each provider actually
required by the configured, *enabled* workers is resolved from a small,
explicit table (``anthropic`` -> ``ClaudeCodeAdapter``, ``openai`` ->
``CodexAdapter``, ``mistral`` -> ``MistralVibeAdapter``, ``gravity`` ->
``GravityAdapter``, P19), never generic reflection/plugin discovery. An
enabled worker on a provider with no known adapter fails composition
clearly, before any execution, rather than being silently dropped.
``ProviderConfigurationError`` remains available for any future provider
whose adapter factory needs configuration it does not have (e.g. an API
key) rather than being already-authenticated externally like the 4
providers above — none of them needs one today (P20, ROADMAP.md:
DeepSeek/Kimi, the only two providers that ever exercised this path,
were removed from the active product — never validated by a real
execution). Per the same "only providers of enabled workers are
resolved" rule this table has always followed, a missing/misconfigured
provider never affects a project that does not enable a worker on it.

Execution permission policy (P12, §8): ``RalphExecutionEngine`` is always
constructed with ``permission_mode=config.execution.permission_mode`` —
never omitted for this path, so every execution launched through this
runtime is explicitly ``standard`` or ``unrestricted``, never inherited
from host-global CLI configuration.

Bootstrap (§11): ``ProjectRuntime.bootstrap()`` is the idempotent
``aido.yaml`` -> ``ProjectStateStore`` initialization — creates the
Project/MVP/WorkItems on first use, and on every subsequent use verifies
the persisted identity is still compatible with the current config,
failing closed (``ConfigRuntimeConflictError``) rather than silently
mutating history if it is not.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from orchestrator.execution_store import ExecutionStore
from orchestrator.git_governance import GitGovernancePolicy, GitGovernanceService, GitWorkItemStore
from orchestrator.handoff import HandoffStore
from orchestrator.internal_qa_engine import InternalQAEngine
from orchestrator.local_inference import LocalInferenceSupervisor
from orchestrator.mvp_manager import MVPManager
from orchestrator.project_config import ProjectConfig
from orchestrator.project_state import (
    ProjectStateStore,
    UnknownMVPError,
    UnknownProjectError,
)
from orchestrator.providers.adapter import ProviderAdapter, ProviderConfigError
from orchestrator.providers.claude_code_adapter import ClaudeCodeAdapter
from orchestrator.providers.codex_adapter import CodexAdapter
from orchestrator.providers.gravity_adapter import GravityAdapter
from orchestrator.providers.mistral_vibe_adapter import MistralVibeAdapter
from orchestrator.providers.opencode_nvidia_adapter import OpenCodeNvidiaAdapter
from orchestrator.providers.ollama_adapter import OllamaAdapter
from orchestrator.qa import QAPolicy, QARunStore
from orchestrator.quota_manager import QuotaManager, QuotaPolicy
from orchestrator.execution_policy import ExecutionPermissionMode
from orchestrator.ralph_execution_engine import RalphExecutionEngine, launch_incompatibility
from orchestrator.validation import QualityGateRunner, ValidationStore
from orchestrator.wait import WaitStore
from orchestrator.worker_health import WorkerHealth
from orchestrator.worker_registry import WorkerRegistry
from orchestrator.worker_selector import Worker, WorkerSelector

Clock = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Current known provider mapping (§7) — deliberately small and explicit,
# never generic reflection/plugin discovery. Adding a provider here is
# always a deliberate, explicit step (see ROADMAP.md, "Providers et
# workers"), never automatic.
_PROVIDER_ADAPTER_FACTORIES: dict[str, Callable[[], ProviderAdapter]] = {
    "anthropic": ClaudeCodeAdapter,
    "openai": CodexAdapter,
    "mistral": MistralVibeAdapter,
    "gravity": GravityAdapter,
    "nvidia": OpenCodeNvidiaAdapter,
    "ollama": OllamaAdapter,
}

# Deterministic, stable filenames under ProjectConfig.project.state_dir —
# same naming already used by real pilot scripts, where reasonable.
STORE_FILENAMES = {
    "project": "project.sqlite3",
    "handoffs": "handoffs.sqlite3",
    "executions": "executions.sqlite3",
    "waits": "waits.sqlite3",
    "validation": "validation_qa.sqlite3",
    "qa_runs": "qa_runs.sqlite3",
    "git_governance": "git_governance.sqlite3",
}


class ProjectRuntimeError(Exception):
    """Base for ProjectRuntime domain errors."""


class UnsupportedProviderError(ProjectRuntimeError):
    """Raised when an enabled worker's provider has no known adapter."""

    def __init__(self, provider: str) -> None:
        super().__init__(
            f"no provider adapter is known for {provider!r} (required by an "
            f"enabled worker) — currently supported providers: "
            f"{sorted(_PROVIDER_ADAPTER_FACTORIES)!r}. Adding a new provider "
            "adapter is a deliberate, explicit step (see ROADMAP.md), never "
            "generic plugin discovery."
        )
        self.provider = provider


class ProviderConfigurationError(ProjectRuntimeError):
    """Raised when a required provider adapter is known but could not be
    constructed. No active provider needs configuration today (P20: the
    API-key-based DeepSeek/Kimi were removed); kept for any future one. Wraps the adapter factory's own
    ``ProviderConfigError`` with which provider was affected; only ever
    raised for a provider an *enabled* worker actually requires, so a
    missing configuration never affects any other provider."""

    def __init__(self, provider: str, cause: ProviderConfigError) -> None:
        super().__init__(f"provider {provider!r} could not be configured: {cause}")
        self.provider = provider


class ConfigRuntimeConflictError(ProjectRuntimeError):
    """Raised when persisted runtime state conflicts with the current
    aido.yaml — P1 fails closed rather than silently mutating a
    historical Project/MVP/WorkItem definition."""


def resolve_provider_adapters(
    providers: set[str], *, workers: Iterable[Worker] = (),
) -> dict[str, ProviderAdapter]:
    """Builds one real provider adapter per name in ``providers`` from the
    explicit factory table above. Public (P13, ROADMAP.md): also the
    primitive ``orchestrator.engine.OrchestratorEngine.probe_workers()``
    reuses for an explicit, on-demand provider probe, never a second,
    parallel way to resolve a provider adapter. Explicit callers can still
    opt into the original aggregate probe with ``workers``."""
    adapters: dict[str, ProviderAdapter] = {}
    for provider in sorted(providers):
        factory = _PROVIDER_ADAPTER_FACTORIES.get(provider)
        if factory is None:
            raise UnsupportedProviderError(provider)
        try:
            if provider == "ollama":
                # Codex speaks to /v1; the probe uses Ollama's native API
                # on the same host. The endpoint remains machine-local.
                base_url = os.environ.get("CODEX_OSS_BASE_URL", "http://localhost:11434").rstrip("/")
                if base_url.endswith("/v1"):
                    base_url = base_url[:-3]
                required_models = frozenset(
                    profile.model for worker in workers if worker.provider == "ollama"
                    for profile in worker.profiles
                )
                adapters[provider] = factory(
                    base_url=base_url, required_models=required_models,
                    telemetry_url=os.environ.get("AIDO_OLLAMA_TELEMETRY_URL"),
                )
            else:
                adapters[provider] = factory()
        except ProviderConfigError as exc:
            raise ProviderConfigurationError(provider, exc) from exc
    return adapters


@dataclass
class ProjectRuntime:
    """A composed, ready-to-use runtime for one ``ProjectConfig``."""

    config: ProjectConfig
    project_store: ProjectStateStore
    handoff_store: HandoffStore
    execution_store: ExecutionStore
    wait_store: WaitStore
    validation_store: ValidationStore
    qa_run_store: QARunStore
    git_store: GitWorkItemStore
    manager: MVPManager
    worker_health: WorkerHealth

    @classmethod
    def open(
        cls, config: ProjectConfig, *, clock: Clock | None = None,
        worker_registry: WorkerRegistry | None = None,
        provider_adapters: dict[str, ProviderAdapter] | None = None,
        subprocess_runner: object | None = None,
    ) -> "ProjectRuntime":
        """Builds every store/service/``MVPManager`` for ``config``. Does
        NOT bootstrap Project/MVP/WorkItems — call ``.bootstrap()``
        explicitly (kept separate so a read-only caller, e.g. ``aido
        status``, can open a runtime without ever creating rows).

        ``worker_registry``, when given, is used as-is instead of the
        legacy ``config.load_worker_registry()`` path — the modern engine
        boundary: the caller constructs/owns its ``WorkerRegistry`` and
        this runtime never needs ``config`` to reference a
        ``workers.registry`` file at all. ``WorkerSelector`` remains built
        from exactly this registry's ``enabled_workers()`` either way —
        never a second, parallel selection path.

        ``provider_adapters``/``subprocess_runner`` are the smallest test
        injection seams this layer offers (§22) — production callers (the
        CLI) never pass them, so real provider adapters and the real
        ``ralph`` subprocess boundary are used. Tests pass fakes here to
        exercise the full public composition path offline, never a real
        Claude/Codex/Vibe/Ralph invocation."""
        clock = clock or _utcnow
        state_dir = config.project.state_dir
        state_dir.mkdir(parents=True, exist_ok=True)

        project_store = ProjectStateStore(state_dir / STORE_FILENAMES["project"], clock=clock)
        handoff_store = HandoffStore(state_dir / STORE_FILENAMES["handoffs"], clock=clock)
        execution_store = ExecutionStore(state_dir / STORE_FILENAMES["executions"], clock=clock)
        wait_store = WaitStore(state_dir / STORE_FILENAMES["waits"], clock=clock)
        validation_store = ValidationStore(state_dir / STORE_FILENAMES["validation"], clock=clock)
        qa_run_store = QARunStore(state_dir / STORE_FILENAMES["qa_runs"], clock=clock)
        git_store = GitWorkItemStore(state_dir / STORE_FILENAMES["git_governance"], clock=clock)
        worker_health = WorkerHealth(clock=clock)

        try:
            registry = worker_registry if worker_registry is not None else config.load_worker_registry()
            # Runtime admission uses the same launch rule as validation: a worker the
            # project's explicit policy makes unlaunchable is left out; the others stay.
            enabled_workers = [
                w for w in registry.enabled_workers()
                if launch_incompatibility(w, config.execution.permission_mode) is None
            ]
            adapters = (
                provider_adapters if provider_adapters is not None
                else resolve_provider_adapters({w.provider for w in enabled_workers})
            )

            quota_manager = QuotaManager(adapters, QuotaPolicy(state_ttl=timedelta(minutes=2)), clock=clock)
            supervisor = (
                LocalInferenceSupervisor.from_environment()
                if config.execution.permission_mode is not ExecutionPermissionMode.UNRESTRICTED else None
            )
            worker_selector = WorkerSelector(
                enabled_workers, quota_manager, registry.selection_policy, clock=clock,
                local_supervisor=supervisor, worker_health=worker_health,
            )
            # P12: the project's execution permission policy always reaches
            # RalphExecutionEngine explicitly — never omitted for this path,
            # never inherited from host-global CLI configuration.
            execution_engine = RalphExecutionEngine(
                execution_store, clock=clock, permission_mode=config.execution.permission_mode,
                default_permission_mode=ExecutionPermissionMode.STANDARD,
                subprocess_runner=subprocess_runner, local_supervisor=supervisor,
                tmp_base=config.exec_tmp_base,
            )
            gate_runner = QualityGateRunner(validation_store, clock=clock, tmp_base=config.exec_tmp_base)
            qa_engine = InternalQAEngine(validation_store=validation_store, gate_runner=gate_runner, clock=clock)
            validation_store.set_project_commands(config.project.id, list(config.qa_commands))

            # Same proven WorkItem Flow-compatible policy already used by
            # the former external-project pilot harness: require_review/
            # require_required_gates default True in GitGovernancePolicy,
            # but WorkItem Flow wires neither a quality_gate_runner nor a
            # review_store into MVPManager (the QA phase's own commands ARE
            # the gate; DEV B's corrective review replaces independent
            # review) — left at their default, merge eligibility could
            # never be satisfied.
            git_service = GitGovernanceService(
                git_store,
                policy=GitGovernancePolicy(
                    auto_merge=True, base_branch=config.git.base_branch,
                    require_review=False, require_required_gates=False,
                ),
                clock=clock,
            )

            manager = MVPManager(
                project_store, handoff_store, worker_selector, execution_engine,
                wait_store=wait_store, execution_store=execution_store, git_governance_service=git_service,
                qa_engine=qa_engine, qa_policy=QAPolicy(), qa_run_store=qa_run_store,
                qa_protected_paths=config.qa_protected_paths,
                qa_evidence_store=validation_store,
                clock=clock,
                timeout_seconds=config.execution.dev_budget.timeout_seconds,
                timeout_extension_seconds=config.execution.dev_budget.extension_seconds,
                max_timeout_extensions=config.execution.dev_budget.max_extensions,
            )
        except Exception:
            for store in (project_store, handoff_store, execution_store, wait_store, validation_store, qa_run_store,
                          git_store, worker_health):
                store.close()
            raise

        return cls(
            config=config, project_store=project_store, handoff_store=handoff_store,
            execution_store=execution_store, wait_store=wait_store, validation_store=validation_store,
            qa_run_store=qa_run_store, git_store=git_store, manager=manager, worker_health=worker_health,
        )

    def bootstrap(self) -> None:
        """Idempotent ``aido.yaml`` -> ``ProjectStateStore`` initialization
        (§11). First call creates the Project/current MVP/WorkItems.
        Every call (including the first) verifies persisted identity
        stays compatible with the current config and fails closed
        (``ConfigRuntimeConflictError``) on a material conflict — never a
        silent mutation of historical/runtime definitions."""
        cfg = self.config

        try:
            project = self.project_store.get_project(cfg.project.id)
        except UnknownProjectError:
            project = self.project_store.create_project(
                project_id=cfg.project.id, name=cfg.project.name, workspace=cfg.project.workspace,
            )
        else:
            if project.workspace.resolve() != cfg.project.workspace.resolve():
                raise ConfigRuntimeConflictError(
                    f"persisted project {cfg.project.id!r} has workspace "
                    f"{str(project.workspace)!r}, but aido.yaml now says "
                    f"{str(cfg.project.workspace)!r} — refusing to silently "
                    "change a persisted project's workspace."
                )

        try:
            mvp = self.project_store.get_mvp(cfg.mvp.id)
        except UnknownMVPError:
            mvp = self.project_store.create_mvp(
                mvp_id=cfg.mvp.id, project_id=cfg.project.id, objective=cfg.mvp.objective,
                acceptance_criteria=cfg.mvp.acceptance_criteria,
            )
        else:
            if mvp.project_id != cfg.project.id:
                raise ConfigRuntimeConflictError(
                    f"persisted MVP {cfg.mvp.id!r} belongs to project "
                    f"{mvp.project_id!r}, but aido.yaml now says "
                    f"{cfg.project.id!r} — refusing to silently reassign it."
                )

        if project.current_mvp_id != cfg.mvp.id:
            self.project_store.set_current_mvp(cfg.project.id, cfg.mvp.id)

        existing_ids = {wi.work_item_id for wi in self.project_store.list_work_items(cfg.mvp.id)}
        for wi_config in cfg.work_items:
            if wi_config.id in existing_ids:
                existing = self.project_store.get_work_item(wi_config.id)
                if (
                    existing.title != wi_config.title
                    or existing.required_capabilities != frozenset(wi_config.required_capabilities)
                    or existing.dependencies != frozenset(wi_config.dependencies)
                    or existing.instruction_scope != wi_config.instruction_scope
                ):
                    raise ConfigRuntimeConflictError(
                        f"persisted WorkItem {wi_config.id!r} no longer matches "
                        "aido.yaml's definition of it (title/required_capabilities/"
                        "dependencies/instruction_scope changed) — refusing to silently redefine a "
                        "persisted WorkItem. A future roadmap/application mechanism "
                        "may govern config evolution; for now, edit this WorkItem's "
                        "id instead, or resolve the conflict manually."
                    )
                continue
            self.project_store.create_work_item(
                work_item_id=wi_config.id, mvp_id=cfg.mvp.id, title=wi_config.title,
                required_capabilities=wi_config.required_capabilities,
                dependencies=wi_config.dependencies, acceptance_criteria=wi_config.acceptance_criteria,
                instruction_scope=wi_config.instruction_scope,
            )

        self.project_store.refresh_readiness(cfg.mvp.id)

    def close(self) -> None:
        """Closes every SQLite connection this runtime owns."""
        self.project_store.close()
        self.handoff_store.close()
        self.execution_store.close()
        self.wait_store.close()
        self.validation_store.close()
        self.qa_run_store.close()
        self.git_store.close()
        self.worker_health.close()

    def __enter__(self) -> "ProjectRuntime":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


@dataclass
class ProjectStatusReader:
    """``aido status``'s own, STRICTLY READ-ONLY view of a project's
    persisted runtime state.

    Deliberately not ``ProjectRuntime``: status needs none of
    ``ProjectRuntime``'s write-capable composition (no state_dir
    creation, no store CREATE TABLE/migration, no
    ``validation_store.set_project_commands(...)`` synchronization, no
    ``QuotaManager``/``ProviderAdapter``/``WorkerSelector``/
    ``RalphExecutionEngine``/``InternalQAEngine``/``GitGovernanceService``
    — none of those are needed to read already-persisted state). Opens
    only the stores needed for WorkItems, execution history, waits, and
    Git delivery evidence.

    Every store is opened via a real SQLite read-only URI connection
    (``read_only=True``) — never creates a missing database file (SQLite
    itself raises), never runs a migration, and a write attempted through
    one of these connections fails at the SQLite driver level, not merely
    "by convention".
    """

    project_store: ProjectStateStore
    execution_store: ExecutionStore
    wait_store: WaitStore
    git_store: GitWorkItemStore | None = None

    @classmethod
    def open(cls, config: ProjectConfig) -> "ProjectStatusReader | None":
        """Returns ``None`` — never raises, never creates anything — when
        this project's runtime state has never been initialized (no
        ``state_dir``, or no ``project.sqlite3`` in it yet): the caller
        reports ``NOT_INITIALIZED``. Missing ``executions.sqlite3``/
        ``waits.sqlite3`` (should not normally happen once
        ``project.sqlite3`` exists, since ``ProjectRuntime.open`` always
        creates all three together) are tolerated as "nothing recorded
        yet" rather than failing status."""
        state_dir = config.project.state_dir
        project_db = state_dir / STORE_FILENAMES["project"]
        if not project_db.is_file():
            return None

        project_store = ProjectStateStore(project_db, read_only=True)

        execution_db = state_dir / STORE_FILENAMES["executions"]
        execution_store = (
            ExecutionStore(execution_db, read_only=True) if execution_db.is_file() else None
        )

        wait_db = state_dir / STORE_FILENAMES["waits"]
        wait_store = WaitStore(wait_db, read_only=True) if wait_db.is_file() else None

        git_db = state_dir / STORE_FILENAMES["git_governance"]
        git_store = GitWorkItemStore(git_db, read_only=True) if git_db.is_file() else None
        return cls(
            project_store=project_store, execution_store=execution_store, wait_store=wait_store, git_store=git_store,
        )

    def close(self) -> None:
        self.project_store.close()
        if self.execution_store is not None:
            self.execution_store.close()
        if self.wait_store is not None:
            self.wait_store.close()
        if self.git_store is not None:
            self.git_store.close()

    def list_executions_for_work_item(self, work_item_id: str) -> list:
        return self.execution_store.list_for_task(work_item_id) if self.execution_store is not None else []

    def list_waits_for_mvp(self, mvp_id: str) -> list:
        return self.wait_store.list_for_mvp(mvp_id) if self.wait_store is not None else []

    def __enter__(self) -> "ProjectStatusReader":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
