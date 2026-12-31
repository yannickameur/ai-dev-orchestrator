"""WorkerSelector — chooses a Worker for a task, before any execution.

This module answers exactly one question: "given the workers configured,
the capability/role needed, and the provider state QuotaManager already
knows about, which worker (if any) may be used for this task?" It never
runs a worker, never retries, never falls back after a failed execution —
those belong to the later RalphExecutionEngine (see ROADMAP.md, Phase 1,
step 9).

Design invariants:

- No provider is intrinsically "author-only" or "reviewer-only". A role is
  just a capability string a task asks for (e.g. ``"developer"``,
  ``"reviewer"``); any worker declaring it is a candidate. Claude and Codex
  (or any future provider) are never named in this module's logic — only
  in test fixtures/configuration.
- Provider availability is read exclusively through
  :class:`~orchestrator.quota_manager.QuotaManager`. This module never
  launches a provider CLI, never parses stream-json or app-server output,
  and never duplicates QuotaManager's own caching/single-flight — it just
  calls ``QuotaManager.get(provider)`` once per distinct provider actually
  needed for a given selection.
- Fail-closed: a worker is only selectable when its provider's
  ``ProviderState.availability.available`` is exactly ``True``. Anything
  else — ``False`` for a known reason (quota exhausted, auth error,
  provider error) or ``False`` with an ``UNKNOWN`` reason — is treated
  identically as "not selectable".
- EXPECTED PROVIDER FAILURE != PROGRAMMING FAILURE: a ``ProviderProbeError``
  from ``QuotaManager.get(provider)`` is an expected, provider-level
  failure — that provider is treated as not-available for this selection,
  and other providers/candidates are still evaluated normally. Any other,
  unexpected exception is a programming failure and is never swallowed or
  turned into "not available" — it propagates to the caller unchanged.
- Quota utilization is used only as a provider-agnostic routing preference
  among otherwise eligible workers. Availability remains a hard gate;
  unknown utilization is never fabricated as zero. Reset credits are
  diagnostic only. This module never waits, retries, or schedules.
- Reset credits are visible on ``ProviderState`` but this module never
  consumes one, never calls a consume/usage endpoint, and never treats
  their mere presence as making an otherwise-unavailable provider
  selectable.

Selection order:

    1. worker registered with this selector
    2. required capabilities satisfied
    3. governance exclusions (explicit exclusions + author != reviewer)
    4. provider AVAILABLE (via QuotaManager)
    5. hard review provider-independence policy
    6. optional global preferred provider, then soft review provider diversity
    7. quota pressure (known utilization, with a 10-point tolerance band)
    8. priority
    9. worker_id lexical tie-break
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import IntEnum, StrEnum
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from orchestrator.execution_policy import ExecutionPermissionMode
from orchestrator.local_inference import LocalAdmission, LocalInferenceSupervisor
from orchestrator.quota_manager import ProviderProbeError, QuotaManager
from orchestrator.providers.contracts import InferenceCapacity, QuotaWindow
from orchestrator.providers.ollama_adapter import OLLAMA_BACKEND, normalize_model_name


if TYPE_CHECKING:
    from orchestrator.complexity_estimation import ComplexityAssessment
    from orchestrator.stop_cause import StopCause
    from orchestrator.worker_health import WorkerHealth


logger = logging.getLogger(__name__)


def _require_non_empty_str(value: object, *, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")


def _as_frozenset_of_str(values: Iterable[str], *, field_name: str) -> frozenset[str]:
    result = frozenset(values)
    for item in result:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} must only contain non-empty strings, got {item!r}")
    return result


class QualityTier(IntEnum):
    """A provider-agnostic minimum capability level (Slice 15).

    Expresses "how demanding is this task", never a provider or a model —
    see ``docs/ADAPTIVE_EXECUTION.md``. Ordered (``IntEnum``) so
    "tier >= minimum" comparisons used by later slices (16/17) are trivial
    and require no separate ranking table.
    """

    SIMPLE = 1
    STANDARD = 2
    COMPLEX = 3
    CRITICAL = 4


class WorkerResponsibility(StrEnum):
    DEV = "DEV"
    REVIEW = "REVIEW"
    QA = "QA"
    ANALYST = "ANALYST"
    ARCHITECT = "ARCHITECT"
    UX_UI = "UX/UI"



_RESPONSIBILITY_BY_CAPABILITY = {
    **{role.value.casefold(): role for role in WorkerResponsibility},
    "qa_testing": WorkerResponsibility.QA,
    "release_planning": WorkerResponsibility.ANALYST,
    "roadmap_synthesis": WorkerResponsibility.ANALYST,
    "architecture": WorkerResponsibility.ARCHITECT,
    "ux_ui": WorkerResponsibility.UX_UI,
}


@dataclass(frozen=True, slots=True)
class LocalQualification:
    """Operator-approved evidence for one model digest and runtime configuration."""

    evidence: str
    digest: str
    runtime_id: str
    responsibilities: frozenset[WorkerResponsibility]
    tools: frozenset[str]
    capabilities: frozenset[str]
    context_window: int
    memory_bytes: int
    timeout_seconds: int

    def __post_init__(self) -> None:
        _require_non_empty_str(self.evidence, field_name="qualification.evidence")
        _require_non_empty_str(self.runtime_id, field_name="qualification.runtime_id")
        if not isinstance(self.digest, str) or not re.fullmatch(r"[a-f0-9]{64}", self.digest):
            raise ValueError("qualification.digest must be a lowercase SHA256 digest")
        if not self.responsibilities or not all(isinstance(role, WorkerResponsibility) for role in self.responsibilities):
            raise ValueError("qualification.responsibilities must contain supported roles")
        for name in ("tools", "capabilities"):
            object.__setattr__(self, name, _as_frozenset_of_str(getattr(self, name), field_name=f"qualification.{name}"))
        for name in ("context_window", "memory_bytes", "timeout_seconds"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"qualification.{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class ExecutionProfile:
    """One concrete configuration a ``Worker`` may be run with.

    ``Worker`` is the agent identity (governance); ``ExecutionProfile`` is
    a configuration this Worker can execute under (``model``,
    ``reasoning_effort``, and the ``quality_tier`` it satisfies).

    ``cost_rank`` (Slice 17) is a configured, relative economic preference
    — never a real provider price, never inferred from ``model``/
    ``reasoning_effort`` — lower means "prefer this profile economically".
    It defaults to ``0`` (no preference configured): with every profile at
    the same rank, the adaptive selector (``orchestrator.
    adaptive_execution``) simply falls back to picking the tier closest to
    what was actually required, which is already a sensible zero-config
    default.
    """

    profile_id: str
    quality_tier: QualityTier
    model: str
    reasoning_effort: str | None = None
    cost_rank: int = 0
    local_qualification: LocalQualification | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.profile_id, field_name="ExecutionProfile.profile_id")
        if not isinstance(self.quality_tier, QualityTier):
            raise TypeError(
                f"ExecutionProfile.quality_tier must be a QualityTier, got {type(self.quality_tier)!r}"
            )
        _require_non_empty_str(self.model, field_name="ExecutionProfile.model")
        if not isinstance(self.cost_rank, int) or isinstance(self.cost_rank, bool) or self.cost_rank < 0:
            raise ValueError(f"ExecutionProfile.cost_rank must be a non-negative int, got {self.cost_rank!r}")
        if self.reasoning_effort is not None:
            _require_non_empty_str(self.reasoning_effort, field_name="ExecutionProfile.reasoning_effort")


class UnknownExecutionProfileError(ValueError):
    """Raised by ``Worker.profile()`` for a profile_id this Worker does not declare."""

    def __init__(self, worker_id: str, profile_id: str | None) -> None:
        super().__init__(f"worker {worker_id!r} has no execution profile {profile_id!r}")
        self.worker_id = worker_id
        self.profile_id = profile_id


@dataclass(frozen=True, slots=True)
class Worker:
    """A typed, technical identity for one worker configuration.

    ``worker_id`` is the stable technical identity used for every
    governance decision (author != reviewer, exclusions, priority
    tie-break). ``display_name`` is a human label only — it must never be
    used for a governance or selection decision.

    As of Slice 15, ``Worker`` is the **logical agent** — it no longer
    carries a fixed ``model``/``reasoning_effort``. Those live on
    ``ExecutionProfile``, one or more of which a Worker declares in
    ``profiles``. Two workers may still share the same ``provider`` with
    different profiles/models and remain independent identities for
    selection purposes (e.g. a fast/cheap and a careful/expensive variant
    of the same backend) — that invariant is unchanged, it has simply
    moved from "two Workers" to, optionally, "two profiles of one Worker".

    ``default_profile_id`` is resolved automatically when a Worker
    declares exactly one profile (unambiguous); with more than one profile
    it must be set explicitly — never guessed. It exists purely as a
    transitional convenience so callers that don't yet do adaptive
    profile selection (Slice 17) can keep working via ``Worker.profile()``
    with no ``profile_id`` argument. ``estimator_profile_id``, when set,
    names the profile a future complexity estimator (Slice 16) should use
    for this Worker — reserved, unused before Slice 16.
    """

    worker_id: str
    display_name: str
    provider: str
    backend: str
    capabilities: frozenset[str] = field(default_factory=frozenset)
    priority: int = 0
    enabled: bool = True
    profiles: tuple[ExecutionProfile, ...] = ()
    default_profile_id: str | None = None
    estimator_profile_id: str | None = None
    local_admission: LocalAdmission | None = field(default=None, compare=False, repr=False)
    #: Operator-declared launch permission mode (``None``: nothing declared). Resolved
    #: against the project policy by ``execution_policy.resolve_permission_mode``.
    permission_mode: ExecutionPermissionMode | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.worker_id, field_name="Worker.worker_id")
        _require_non_empty_str(self.display_name, field_name="Worker.display_name")
        _require_non_empty_str(self.provider, field_name="Worker.provider")
        _require_non_empty_str(self.backend, field_name="Worker.backend")
        object.__setattr__(
            self,
            "capabilities",
            _as_frozenset_of_str(self.capabilities, field_name="Worker.capabilities"),
        )
        if not isinstance(self.priority, int) or isinstance(self.priority, bool):
            raise TypeError(f"Worker.priority must be an int, got {type(self.priority)!r}")
        if not isinstance(self.enabled, bool):
            raise TypeError(f"Worker.enabled must be a bool, got {type(self.enabled)!r}")
        if self.permission_mode is not None and not isinstance(self.permission_mode, ExecutionPermissionMode):
            raise TypeError(f"Worker.permission_mode must be an ExecutionPermissionMode or None, got {type(self.permission_mode)!r}")

        object.__setattr__(self, "profiles", tuple(self.profiles))
        if not self.profiles:
            raise ValueError(f"Worker {self.worker_id!r} must declare at least one execution profile")
        profile_ids: set[str] = set()
        for profile in self.profiles:
            if not isinstance(profile, ExecutionProfile):
                raise TypeError(f"Worker.profiles entries must be ExecutionProfile, got {type(profile)!r}")
            if profile.profile_id in profile_ids:
                raise ValueError(
                    f"Worker {self.worker_id!r} declares duplicate profile_id {profile.profile_id!r}"
                )
            profile_ids.add(profile.profile_id)

        default_profile_id = self.default_profile_id
        if default_profile_id is None and len(self.profiles) == 1:
            default_profile_id = self.profiles[0].profile_id
            object.__setattr__(self, "default_profile_id", default_profile_id)
        if default_profile_id is None:
            raise ValueError(
                f"Worker {self.worker_id!r}: default_profile_id is required (never guessed) "
                f"among {len(self.profiles)} profiles {sorted(profile_ids)!r}"
            )
        _require_non_empty_str(default_profile_id, field_name="Worker.default_profile_id")
        if default_profile_id not in profile_ids:
            raise ValueError(
                f"Worker {self.worker_id!r}: default_profile_id {default_profile_id!r} "
                f"is not among its profiles {sorted(profile_ids)!r}"
            )
        if self.estimator_profile_id is not None:
            _require_non_empty_str(self.estimator_profile_id, field_name="Worker.estimator_profile_id")
            if self.estimator_profile_id not in profile_ids:
                raise ValueError(
                    f"Worker {self.worker_id!r}: estimator_profile_id {self.estimator_profile_id!r} "
                    f"is not among its profiles {sorted(profile_ids)!r}"
                )

    def profile(self, profile_id: str | None = None) -> ExecutionProfile:
        """Resolves one of this Worker's profiles.

        ``profile_id=None`` resolves ``default_profile_id`` (set
        explicitly, or auto-resolved when exactly one profile exists) —
        never a silent guess among several candidates. Raises
        ``UnknownExecutionProfileError`` if the requested id (or the
        default) does not exist.
        """
        target = profile_id if profile_id is not None else self.default_profile_id
        if target is not None:
            for candidate in self.profiles:
                if candidate.profile_id == target:
                    return candidate
        raise UnknownExecutionProfileError(self.worker_id, target)

    @classmethod
    def with_single_profile(
        cls,
        *,
        worker_id: str,
        display_name: str,
        provider: str,
        backend: str,
        model: str,
        reasoning_effort: str | None = None,
        quality_tier: QualityTier = QualityTier.STANDARD,
        profile_id: str = "default",
        capabilities: Iterable[str] = (),
        priority: int = 0,
        enabled: bool = True,
        estimator_profile_id: str | None = None,
    ) -> "Worker":
        """Convenience constructor for the common single-profile case.

        Equivalent to declaring one ``ExecutionProfile`` and this Worker's
        ``default_profile_id`` pointing at it — a mechanical drop-in for
        the pre-Slice-15 flat ``Worker(model=..., reasoning_effort=...)``
        shape, useful whenever a Worker genuinely has only one concrete
        configuration (most tests, and simple single-tier setups).
        """
        profile = ExecutionProfile(
            profile_id=profile_id, quality_tier=quality_tier, model=model, reasoning_effort=reasoning_effort
        )
        return cls(
            worker_id=worker_id, display_name=display_name, provider=provider, backend=backend,
            capabilities=frozenset(capabilities), priority=priority, enabled=enabled,
            profiles=(profile,), default_profile_id=profile_id, estimator_profile_id=estimator_profile_id,
        )


@dataclass(frozen=True, slots=True)
class WorkerSelectionPolicy:
    """Small, explicit, deterministic selection policy.

    ``require_distinct_worker_for_review`` is the absolute minimum
    guarantee this module makes when an ``author_worker_id`` is supplied: a
    worker can never review its own work. It is pinned to ``True`` — it
    exists as an explicit field for readability/documentation, not as a
    knob that can be turned off.

    ``prefer_distinct_provider_for_review`` (soft) and
    ``require_distinct_provider_for_review`` (hard) control cross-provider
    independence: prefer tries a different-provider reviewer first and
    only falls back to a same-provider one when none exists; require never
    falls back and raises ``ReviewIndependenceError`` instead.

    ``preferred_provider`` is a global, opt-in routing preference for all
    selections. It applies only after capability, governance, availability,
    and any hard review provider rule. When no eligible worker remains on
    that provider, normal selection continues across the full pool.
    """

    require_distinct_worker_for_review: bool = True
    prefer_distinct_provider_for_review: bool = True
    require_distinct_provider_for_review: bool = False
    preferred_provider: str | None = None

    def __post_init__(self) -> None:
        if self.preferred_provider is not None:
            _require_non_empty_str(self.preferred_provider, field_name="WorkerSelectionPolicy.preferred_provider")
        if self.require_distinct_worker_for_review is not True:
            raise ValueError(
                "WorkerSelectionPolicy.require_distinct_worker_for_review must be True: "
                "a worker must never be allowed to review its own work"
            )


@dataclass(frozen=True, slots=True)
class WorkerSelectionRequest:
    """What the caller needs selected.

    ``author_worker_id``, when supplied, marks this as a review selection:
    the resulting worker can never be that same worker, and the
    provider-independence policy applies. ``author_models`` are the models
    the author actually ran (from its execution records): independence is
    judged on them as well as on the author's current profiles, so a later
    registry edit cannot make the author's real model look independent.

    ``minimum_quality_tier`` (Slice 17), when supplied, is the smallest
    additional filter this module accepts: a worker is only a candidate if
    at least one of its declared ``ExecutionProfile``s satisfies
    ``profile.quality_tier >= minimum_quality_tier``. Adaptive execution
    ranks the eligible profiles itself.
    """

    required_capabilities: frozenset[str] = field(default_factory=frozenset)
    author_worker_id: str | None = None
    author_models: frozenset[str] = field(default_factory=frozenset)
    excluded_worker_ids: frozenset[str] = field(default_factory=frozenset)
    minimum_quality_tier: QualityTier | None = None
    require_installed_estimator_profile: bool = False
    complexity_assessment: ComplexityAssessment | None = None
    responsibility: WorkerResponsibility | None = None
    work_item_id: str | None = None
    cloud_only: bool = False

    @property
    def local_responsibility(self) -> WorkerResponsibility | None:
        if self.author_worker_id is not None:
            return WorkerResponsibility.REVIEW
        roles = {
            role for capability in self.required_capabilities
            if (role := _RESPONSIBILITY_BY_CAPABILITY.get(capability.casefold())) is not None
        }
        if self.responsibility is not None:
            return self.responsibility if roles <= {self.responsibility} else None
        return next(iter(roles), WorkerResponsibility.DEV) if len(roles) <= 1 else None


    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "required_capabilities",
            _as_frozenset_of_str(
                self.required_capabilities, field_name="WorkerSelectionRequest.required_capabilities"
            ),
        )
        if self.minimum_quality_tier is not None and not isinstance(self.minimum_quality_tier, QualityTier):
            raise TypeError(
                f"WorkerSelectionRequest.minimum_quality_tier must be a QualityTier or None, "
                f"got {type(self.minimum_quality_tier)!r}"
            )
        object.__setattr__(
            self,
            "excluded_worker_ids",
            _as_frozenset_of_str(
                self.excluded_worker_ids, field_name="WorkerSelectionRequest.excluded_worker_ids"
            ),
        )


@dataclass(frozen=True, slots=True)
class ProviderSelectionDiagnostic:
    """Read-only facts about one candidate provider's state at selection time.

    The availability, reset, and failure fields remain available to callers
    on selection errors. ``quota_pressure`` is populated for available
    providers and reused internally by the selector for quota-aware ranking;
    unavailable providers are still excluded before that ranking.
    """

    provider: str
    available: bool
    reason: str
    reset_at: tuple[datetime, ...] = ()
    quota_pressure: float | None = None
    installed_models: frozenset[str] | None = None
    installed_digests: tuple[tuple[str, str], ...] = ()
    inference_capacity: InferenceCapacity | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reset_at", tuple(sorted(self.reset_at)))


def model_identity(model: str) -> str:
    """Canonical identity of a model across aliases, for review independence.

    Case, provider/organisation prefixes (``nvidia/nvidia/x`` == ``nvidia/x`` == ``x``),
    a ``#variant`` suffix and an implicit ``:latest`` tag do not make a different model."""
    name = model.strip().casefold().split("#", 1)[0].rsplit("/", 1)[-1]
    return name[: -len(":latest")] if name.endswith(":latest") else name


def _independent_of(worker: Worker, author: Worker, ran: frozenset[str] = frozenset()) -> Worker | None:
    """``worker`` restricted to profiles whose model is not one the author can run
    (its profiles) or actually ran (``ran``), or ``None``."""
    taken = {model_identity(p.model) for p in author.profiles} | {model_identity(m) for m in ran}
    profiles = tuple(p for p in worker.profiles if model_identity(p.model) not in taken)
    if not profiles:
        return None
    if profiles == worker.profiles:
        return worker
    ids = {p.profile_id for p in profiles}
    default = worker.default_profile_id if worker.default_profile_id in ids else min(
        profiles, key=lambda p: (p.cost_rank, p.profile_id)).profile_id
    return replace(
        worker, profiles=profiles, default_profile_id=default,
        estimator_profile_id=worker.estimator_profile_id if worker.estimator_profile_id in ids else None,
    )


class WorkerSelectorError(Exception):
    """Base for WorkerSelector domain errors."""


class UnknownWorkerError(WorkerSelectorError):
    """Raised when a referenced worker_id (e.g. author_worker_id) is not registered."""

    def __init__(self, worker_id: str) -> None:
        super().__init__(f"unknown worker: {worker_id!r}")
        self.worker_id = worker_id


def describe_provider_diagnostics(diagnostics: Sequence[ProviderSelectionDiagnostic]) -> str:
    """One short, honest line per candidate provider (``name: reason``), with the
    provider's own reset time when it reported one; never an invented deadline."""
    parts = []
    for diagnostic in sorted(diagnostics, key=lambda d: d.provider):
        reset = f" (reset {min(diagnostic.reset_at).isoformat()})" if diagnostic.reset_at and not diagnostic.available else ""
        parts.append(f"{diagnostic.provider}: {diagnostic.reason}{reset}")
    return ", ".join(parts)


class NoEligibleWorkerError(WorkerSelectorError):
    """Raised when no registered worker survives capability/governance/availability filters.

    ``diagnostics`` covers every candidate provider considered for this
    selection (not just the ones that ended up eligible) — see
    ``ProviderSelectionDiagnostic``. Defaults to ``()`` for callers that
    construct this error directly (e.g. tests) without diagnostics.

    ``paused``, when supplied, describes workers that exist and are capable
    but are currently paused or out of service: each entry is a
    ``(worker_id, tier, pause_until_or_none, out_of_service, failed_work_items)``
    tuple. The refusal message names each one so AIDO never uses a paused
    worker in silence (WI-SANTE-06).
    """

    def __init__(
        self,
        request: WorkerSelectionRequest,
        *,
        diagnostics: tuple[ProviderSelectionDiagnostic, ...] = (),
        same_model_worker_ids: tuple[str, ...] = (),
        paused: tuple[tuple[str, int, object | None, bool, tuple[tuple[str, str], ...]], ...] = (),
    ) -> None:
        parts = [
            "no eligible worker for required_capabilities="
            f"{set(request.required_capabilities)!r}",
        ]
        if same_model_worker_ids:
            parts.append(
                f"; not independent of the author (same model identity): {', '.join(same_model_worker_ids)}"
            )
        if diagnostics:
            parts.append(f"; providers: {describe_provider_diagnostics(diagnostics)}")
        if paused:
            pause_descriptions = []
            for worker_id, tier, pause_until, out_of_service, failed_items in paused:
                if out_of_service:
                    pause_descriptions.append(f"{worker_id} (hors service, palier {tier})")
                elif pause_until is not None:
                    pause_descriptions.append(
                        f"{worker_id} (en pause jusqu'au {pause_until.isoformat()}, palier {tier})"
                    )
                else:
                    pause_descriptions.append(f"{worker_id} (en pause, palier {tier})")
            parts.append(f"; workers en pause: {', '.join(pause_descriptions)}")
        super().__init__("".join(parts))
        self.same_model_worker_ids = same_model_worker_ids
        self.request = request
        self.diagnostics = diagnostics
        self.paused = tuple(paused)


class ReviewIndependenceError(WorkerSelectorError):
    """Raised when review independence is required but cannot be satisfied.

    Distinct from ``NoEligibleWorkerError``: eligible reviewer candidates
    did exist, but none of them satisfied
    ``require_distinct_provider_for_review`` against the author's provider.
    ``diagnostics`` covers every candidate provider considered (including
    providers that exist among registered reviewer-capable workers but
    were themselves unavailable) — see ``ProviderSelectionDiagnostic``.
    """

    def __init__(
        self,
        author: Worker,
        *,
        diagnostics: tuple[ProviderSelectionDiagnostic, ...] = (),
    ) -> None:
        super().__init__(
            f"no reviewer on a provider distinct from author {author.worker_id!r} "
            f"(provider={author.provider!r}) is available, and "
            "require_distinct_provider_for_review=True forbids falling back"
        )
        self.author = author
        self.diagnostics = diagnostics


class WorkerSelector:
    """Chooses a Worker for a task, using QuotaManager for availability."""

    def __init__(
        self,
        workers: Sequence[Worker],
        quota_manager: QuotaManager,
        policy: WorkerSelectionPolicy | None = None,
        *, clock: Callable[[], datetime] | None = None,
        local_supervisor: LocalInferenceSupervisor | None = None,
        worker_health: WorkerHealth | None = None,
    ) -> None:
        self._workers = list(workers)
        self._by_id: dict[str, Worker] = {}
        for worker in self._workers:
            if worker.worker_id in self._by_id:
                raise ValueError(f"duplicate worker_id: {worker.worker_id!r}")
            self._by_id[worker.worker_id] = worker
        self._quota_manager = quota_manager
        self._policy = policy or WorkerSelectionPolicy()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._local_supervisor = local_supervisor
        self._worker_health = worker_health

    async def record_quota_refusal(self, provider: str) -> datetime | None:
        """Excludes a provider that refused an execution on quota; see
        ``QuotaManager.record_refusal``."""
        return await self._quota_manager.record_refusal(provider)

    def record_success(self, worker_id: str, provider: str, model: str) -> None:
        """Record that ``model`` on ``provider`` successfully answered for ``worker``.

        A successful execution counts as a positive ping for the
        ``(provider, model)`` actually used, refreshing the 10-minute
        sign-of-life window so it is not re-pinged on the next selection.
        It also resets this worker's pause counter and tier to zero via
        :class:`~orchestrator.worker_health.WorkerHealth` when one is wired.
        """
        self._quota_manager.record_success(provider, model)
        if self._worker_health is not None:
            self._worker_health.record_success(worker_id)

    def record_failure(
        self,
        worker_id: str,
        work_item_id: str,
        cause: StopCause,
        *,
        produced_output: bool | None = None,
    ) -> bool:
        """Record one failure of ``worker`` on ``work_item`` for WI-SANTE-05.

        Delegates to :class:`~orchestrator.worker_health.WorkerHealth` when
        wired. Returns ``True`` when this failure triggered a new pause, so
        callers can emit the public ``worker.paused`` event.
        """
        if self._worker_health is not None:
            return self._worker_health.record_failure(
                worker_id, work_item_id, cause, produced_output=produced_output,
            )
        return False

    def pause_state(self, worker_id: str):
        """Current pause state of ``worker`` (``None`` when no health store wired)."""
        if self._worker_health is not None:
            return self._worker_health.pause_state(worker_id)
        return None

    async def select(
        self, request: WorkerSelectionRequest, *,
        profile_for: Callable[[Worker], ExecutionProfile] = Worker.profile,
    ) -> Worker:
        """The best eligible worker whose model answers. A silent model is
        skipped, for every worker running it, during this selection only.
        ``profile_for`` resolves the profile the caller will run."""
        silent: set[tuple[str, str]] = set()
        while True:
            worker = await self._select_candidate(request, silent, profile_for)
            model = profile_for(worker).model
            if await self._quota_manager.answers(worker.provider, model):
                return worker
            logger.warning("worker %s skipped: %s does not answer", worker.display_name, model)
            silent.add((worker.provider, model))

    async def _select_candidate(
        self, request: WorkerSelectionRequest, silent: set[tuple[str, str]],
        profile_for: Callable[[Worker], ExecutionProfile],
    ) -> Worker:
        author = self._resolve_author(request.author_worker_id)

        candidates, same_model = self._filter_by_capabilities_and_governance(request, author)

        # WI-SANTE-06: a paused or out-of-service worker is never selected.
        # Probe only workers that are currently able to accept work.
        paused: list[tuple[str, int, object | None, bool, tuple[tuple[str, str], ...]]] = []
        if self._worker_health is not None:
            active = []
            now = self._clock()
            for worker in candidates:
                state = self._worker_health.pause_state(worker.worker_id)
                if state.paused:
                    paused.append((
                        worker.worker_id, state.tier, state.pause_until,
                        state.out_of_service, state.failed_work_items,
                    ))
                else:
                    active.append(worker)
            candidates = active

        assessed = request.complexity_assessment is not None or request.responsibility is not None
        diagnostics = await self._diagnose_candidate_providers(candidates, refresh_local=assessed)
        now = self._clock()
        diagnostics = tuple(
            replace(d, inference_capacity=None)
            if d.inference_capacity is not None and not d.inference_capacity.is_fresh(now) else d
            for d in diagnostics
        )
        by_provider = {d.provider: d for d in diagnostics}
        eligible = []
        for worker in candidates:
            diagnostic = by_provider[worker.provider]
            if not diagnostic.available:
                continue
            if worker.provider == "ollama":
                worker = self.with_installed_profiles(worker, request, diagnostic.installed_models)
                if worker is not None and assessed:
                    worker = self._with_qualified_profile(worker, request, diagnostic)
                if worker is None:
                    continue
            if silent and (worker.provider, profile_for(worker).model) in silent:
                continue
            eligible.append(worker)

        eligible_providers = {worker.provider for worker in eligible}
        silent_providers = {provider for provider, _ in silent}
        diagnostics = tuple(
            replace(diagnostic, available=False, reason=(
                "no_answer" if diagnostic.provider in silent_providers
                else "model_inventory_unknown" if diagnostic.installed_models is None
                else "local_supervisor_unavailable" if assessed and self._local_supervisor is None
                else "no_qualified_ollama_profile" if assessed else "no_eligible_ollama_profile"
            ))
            if diagnostic.available and diagnostic.provider not in eligible_providers
            else diagnostic
            for diagnostic in diagnostics
        )

        if not eligible:
            raise NoEligibleWorkerError(
                request, diagnostics=diagnostics, same_model_worker_ids=same_model, paused=tuple(paused),
            )

        quota_pressure_by_provider = {d.provider: d.quota_pressure for d in diagnostics}

        if author is None:
            return self._pick_with_provider_preference(eligible, quota_pressure_by_provider, prefer_local=assessed)

        cross_provider = [w for w in eligible if w.provider != author.provider]

        if self._policy.require_distinct_provider_for_review:
            if not cross_provider:
                raise ReviewIndependenceError(author, diagnostics=diagnostics)
            return self._pick_with_provider_preference(cross_provider, quota_pressure_by_provider, prefer_local=assessed)

        preferred = self._preferred_candidates(eligible)
        if preferred:
            return self._pick_best(preferred, quota_pressure_by_provider, rank_local=assessed)

        if self._policy.prefer_distinct_provider_for_review and cross_provider:
            return self._pick_with_provider_preference(cross_provider, quota_pressure_by_provider, prefer_local=assessed)

        return self._pick_with_provider_preference(eligible, quota_pressure_by_provider, prefer_local=assessed)

    @staticmethod
    def with_installed_profiles(
        worker: Worker, request: WorkerSelectionRequest, installed: frozenset[str] | None,
    ) -> Worker | None:
        if worker.backend != OLLAMA_BACKEND or not installed:
            return None
        profiles = tuple(profile for profile in worker.profiles if normalize_model_name(profile.model) in installed)
        capable = [
            profile for profile in profiles
            if request.minimum_quality_tier is None or profile.quality_tier >= request.minimum_quality_tier
        ]
        if not capable:
            return None
        profile_ids = {profile.profile_id for profile in profiles}
        if (
            request.require_installed_estimator_profile
            and worker.estimator_profile_id not in profile_ids
        ):
            return None
        if profiles == worker.profiles:
            return worker
        default_id = worker.default_profile_id
        if default_id not in profile_ids:
            default_id = min(capable, key=lambda profile: (profile.cost_rank, profile.profile_id)).profile_id
        return replace(
            worker, profiles=profiles, default_profile_id=default_id,
            estimator_profile_id=worker.estimator_profile_id if worker.estimator_profile_id in profile_ids else None,
        )

    def _with_qualified_profile(
        self, worker: Worker, request: WorkerSelectionRequest, diagnostic: ProviderSelectionDiagnostic,
    ) -> Worker | None:
        assessment = request.complexity_assessment
        supervisor = self._local_supervisor
        if supervisor is None or not request.work_item_id or assessment is None or assessment.context_budget_tokens is None:
            return None
        digests = dict(diagnostic.installed_digests)
        responsibility = request.local_responsibility
        if responsibility is None:
            return None
        minimum = max(assessment.minimum_quality_tier, request.minimum_quality_tier or QualityTier.SIMPLE)

        eligible = []
        for profile in worker.profiles:
            qualification = profile.local_qualification
            if qualification is None or profile.quality_tier < minimum:
                continue
            if (
                digests.get(normalize_model_name(profile.model)) == qualification.digest
                and responsibility in qualification.responsibilities
                and request.required_capabilities <= qualification.capabilities
                and set(assessment.tools) <= qualification.tools
                and assessment.context_budget_tokens <= qualification.context_window
                and supervisor.permits(profile)
            ):
                eligible.append(profile)
        if not eligible:
            return None
        profile = min(eligible, key=lambda p: (p.cost_rank, p.quality_tier, p.profile_id))
        admission = LocalAdmission(supervisor, profile, request.work_item_id, responsibility.value)
        return replace(worker, profiles=(profile,), default_profile_id=profile.profile_id, estimator_profile_id=None,
                       local_admission=admission)

    def _preferred_candidates(
        self, candidates: Sequence[Worker], *, prefer_local: bool = False,
    ) -> list[Worker]:
        provider = self._policy.preferred_provider or ("ollama" if prefer_local else None)
        return [worker for worker in candidates if worker.provider == provider] if provider else []

    def _pick_with_provider_preference(
        self, candidates: Sequence[Worker], quota_pressure_by_provider: dict[str, float | None],
        *, prefer_local: bool = False,
    ) -> Worker:
        pool = self._preferred_candidates(candidates, prefer_local=prefer_local) or candidates
        return self._pick_best(pool, quota_pressure_by_provider, rank_local=prefer_local)

    def _resolve_author(self, author_worker_id: str | None) -> Worker | None:
        if author_worker_id is None:
            return None
        author = self._by_id.get(author_worker_id)
        if author is None:
            raise UnknownWorkerError(author_worker_id)
        return author

    def _filter_by_capabilities_and_governance(
        self, request: WorkerSelectionRequest, author: Worker | None
    ) -> tuple[list[Worker], tuple[str, ...]]:
        excluded = set(request.excluded_worker_ids)
        if author is not None:
            # Absolute minimum guarantee: a worker never reviews itself.
            excluded.add(author.worker_id)
        candidates = [
            worker
            for worker in self._workers
            if worker.worker_id not in excluded
            and (not request.cloud_only or worker.provider != "ollama")
            and worker.enabled
            and request.required_capabilities <= worker.capabilities
            and (
                request.minimum_quality_tier is None
                or any(p.quality_tier >= request.minimum_quality_tier for p in worker.profiles)
            )
        ]
        if author is None:
            return candidates, ()
        # Absolute guarantee, like "never reviews itself": a reviewer running the
        # author's model is not an independent review, whatever its worker_id.
        independent = [(w, _independent_of(w, author, request.author_models)) for w in candidates]
        return (
            [kept for _, kept in independent if kept is not None],
            tuple(w.worker_id for w, kept in independent if kept is None),
        )

    async def _diagnose_candidate_providers(
        self, candidates: Sequence[Worker], *, refresh_local: bool = False,
    ) -> tuple[ProviderSelectionDiagnostic, ...]:
        providers = sorted({worker.provider for worker in candidates})
        if not providers:
            return ()
        results = await asyncio.gather(
            *(self._quota_manager.refresh(provider) if refresh_local and provider == "ollama"
              else self._quota_manager.get(provider) for provider in providers),
            return_exceptions=True,
        )
        diagnostics: list[ProviderSelectionDiagnostic] = []
        for provider, result in zip(providers, results):
            if isinstance(result, ProviderProbeError):
                # Expected provider-level failure: not available for this
                # selection, but other providers are still evaluated.
                diagnostics.append(
                    ProviderSelectionDiagnostic(provider=provider, available=False, reason="probe_error")
                )
            elif isinstance(result, BaseException):
                # Programming failure, not a provider failure: never
                # swallowed or turned into "not available".
                raise result
            else:
                available = result.availability.available is True
                reason = "available" if available else (
                    result.availability.reason.value if result.availability.reason else "unknown"
                )
                reset_at = _provider_reset_times(result.quota_windows, available=available)
                diagnostics.append(
                    ProviderSelectionDiagnostic(
                        provider=provider,
                        available=available,
                        reason=reason,
                        reset_at=reset_at,
                        quota_pressure=(
                            _known_quota_pressure(result.quota_windows) if available else None
                        ),
                        installed_models=result.installed_models,
                        installed_digests=result.installed_digests,
                        inference_capacity=result.inference_capacity,
                    )
                )
        return tuple(diagnostics)

    def _pick_best(
        self,
        candidates: Sequence[Worker],
        quota_pressure_by_provider: dict[str, float | None],
        *, rank_local: bool = False,
    ) -> Worker:
        if rank_local and all(worker.provider == "ollama" for worker in candidates):
            return min(candidates, key=lambda w: (w.profile().cost_rank, w.profile().quality_tier, -w.priority, w.worker_id))
        # Values within 10 percentage points of the least-used known
        # provider form one tolerance band. Unknown providers join that
        # band as neutral (never as an invented 0.0); priority/id resolve
        # the band. Known providers outside it rank behind the band.
        known = [quota_pressure_by_provider.get(w.provider) for w in candidates]
        known = [pressure for pressure in known if pressure is not None]
        if known:
            best_pressure = min(known)
            candidates = [
                worker
                for worker in candidates
                if (pressure := quota_pressure_by_provider.get(worker.provider)) is None
                or pressure - best_pressure <= 0.10
            ]
        # Deterministic legacy preference inside the quota tolerance band.
        return sorted(candidates, key=lambda w: (-w.priority, w.worker_id))[0]


def _provider_reset_times(windows: Sequence[QuotaWindow], *, available: bool) -> tuple[datetime, ...]:
    """Reset times a caller may wait for. An unavailable provider with windows observed at
    full utilization is usable again only once the *last* of them resets (an earlier reset of
    another window frees nothing); with no such window, every reported reset is kept, and
    the earliest stays the conservative moment to look again. Never invents a time."""
    resets = [w for w in windows if w.reset_at is not None]
    if not available:
        full = [w.reset_at for w in resets if w.utilization is not None and w.utilization >= 1.0]
        if full:
            return (max(full),)
    return tuple(w.reset_at for w in resets)


def _known_quota_pressure(windows: Sequence[QuotaWindow]) -> float | None:
    """Return max known utilization, preserving unknown as ``None``."""
    known = [window.utilization for window in windows if window.utilization is not None]
    return max(known) if known else None
