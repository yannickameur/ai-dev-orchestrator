"""Characterization and regression tests for the worker launch contract.

One selection path, one launch-compatibility rule shared by validation and
runtime admission, one permission resolution, and DEV B independence judged on
the effective model identity. Offline: no provider, no paid call.
"""
import asyncio
from datetime import datetime, timezone

import pytest

from orchestrator.execution_policy import (
    ExecutionPermissionMode as Mode, PermissionPolicyConflictError, resolve_permission_mode,
)
from orchestrator.project_state import WorkItem
from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import ProviderAvailability, ProviderState
from orchestrator.quota_manager import QuotaManager, QuotaPolicy
from orchestrator.ralph_execution_engine import launch_incompatibility, validate_launchable_profiles
from orchestrator.worker_registry import InvalidWorkerConfigError, WorkerRegistry
from orchestrator.worker_selector import (
    ExecutionProfile, NoEligibleWorkerError, QualityTier, Worker, WorkerSelectionRequest, WorkerSelector,
    model_identity,
)
from datetime import timedelta

NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)
NEMOTRON = "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b"
CAPS = frozenset({"development"})


class _Up(ProviderAdapter):
    def __init__(self, provider):
        self._provider = provider

    async def probe(self):
        return ProviderState(self._provider, ProviderAvailability(True, NOW), NOW)


def _worker(worker_id, provider, backend, model, *, priority=0, mode=None, reasoning=None, tier=QualityTier.STANDARD):
    return Worker(
        worker_id=worker_id, display_name=worker_id, provider=provider, backend=backend, capabilities=CAPS,
        priority=priority, permission_mode=mode,
        profiles=(ExecutionProfile(profile_id="main", model=model, quality_tier=tier, reasoning_effort=reasoning),),
    )


def _selector(workers):
    adapters = {p: _Up(p) for p in {w.provider for w in workers}}
    return WorkerSelector(workers, QuotaManager(adapters, QuotaPolicy(timedelta(minutes=2)), clock=lambda: NOW), clock=lambda: NOW)


def _select(selector, **kwargs):
    return asyncio.run(selector.select(WorkerSelectionRequest(required_capabilities=CAPS, **kwargs)))


def _vivi(model=NEMOTRON):
    return _worker("vivi", "nvidia", "opencode", model, mode=Mode.UNRESTRICTED)


def _vidia(model=NEMOTRON):
    return _worker("vidia", "nvidia", "opencode", model, mode=Mode.UNRESTRICTED)


# 1. one worker ---------------------------------------------------------------
def test_single_worker_is_selected_for_development():
    assert _select(_selector([_vivi()])).worker_id == "vivi"


# 2/3. DEV A / DEV B independence, both directions -----------------------------
@pytest.mark.parametrize("author,other", [("vivi", "vidia"), ("vidia", "vivi")])
def test_two_workers_on_the_same_model_are_not_independent(author, other):
    with pytest.raises(NoEligibleWorkerError) as raised:
        _select(_selector([_vivi(), _vidia()]), author_worker_id=author)
    assert other in str(raised.value) and "same model identity" in str(raised.value)
    assert raised.value.same_model_worker_ids == (other,)


def test_vivi_and_vidia_are_two_distinct_workers_sharing_one_model():
    vivi, vidia = _vivi(), _vidia()
    assert (vivi.worker_id, vivi.provider, vivi.backend) != (vidia.worker_id, vidia.provider, vidia.backend) or vivi.worker_id != vidia.worker_id
    assert vivi.provider == vidia.provider == "nvidia" and vivi.backend == vidia.backend == "opencode"
    assert model_identity(vivi.profile().model) == model_identity(vidia.profile().model)


# 4. another qualified model can review ---------------------------------------
def test_another_model_is_selected_as_dev_b():
    claude = _worker("sonnet", "anthropic", "claude_code", "claude-sonnet-5-5", priority=-5)
    reviewer = _select(_selector([_vivi(), _vidia(), claude]), author_worker_id="vivi")
    assert reviewer.worker_id == "sonnet"


# 5. the model the author really ran counts, not only its current registry entry ------
def test_the_model_the_author_actually_ran_is_never_a_independent_reviewer():
    """Vidia was re-pointed at Mistral after it wrote the code on Nemotron: Vivi (Nemotron)
    must not review it, and Vidia still cannot review itself."""
    vivi, vidia = _vivi(), _vidia("mistralai/mistral-large-4-1t-a52b")
    selector = _selector([vivi, vidia])
    # Judged on the current registry only, Vivi looks independent of Vidia (the old defect).
    assert _select(selector, author_worker_id="vidia").worker_id == "vivi"
    with pytest.raises(NoEligibleWorkerError) as raised:
        _select(selector, author_worker_id="vidia", author_models=frozenset({NEMOTRON}))
    assert raised.value.same_model_worker_ids == ("vivi",)


# 6. aliases of one model do not bypass the rule --------------------------------
@pytest.mark.parametrize("alias", [
    "nvidia/nemotron-3.5-super-vl-120b-a12b", "NVIDIA/NVIDIA/Nemotron-3.5-Super-VL-120B-A12B",
    "nemotron-3.5-super-vl-120b-a12b", f"{NEMOTRON}#high", "nemotron-3.5-super-vl-120b-a12b:latest",
])
def test_model_aliases_share_one_identity(alias):
    assert model_identity(alias) == model_identity(NEMOTRON)
    with pytest.raises(NoEligibleWorkerError):
        _select(_selector([_vivi(), _vidia(alias)]), author_worker_id="vivi")


def test_a_reviewer_keeps_only_the_profiles_on_another_model():
    multi = Worker(
        worker_id="multi", display_name="multi", provider="openai", backend="codex", capabilities=CAPS,
        profiles=(
            ExecutionProfile(profile_id="same", model=NEMOTRON, quality_tier=QualityTier.STANDARD),
            ExecutionProfile(profile_id="other", model="gpt-x", quality_tier=QualityTier.STANDARD),
        ), default_profile_id="same",
    )
    reviewer = _select(_selector([_vivi(), multi]), author_worker_id="vivi")
    assert [p.profile_id for p in reviewer.profiles] == ["other"] and reviewer.profile().model == "gpt-x"


# 5. no independent reviewer: explicit state, nothing silently substituted ----
def test_no_independent_reviewer_is_an_explicit_error_not_a_fallback():
    with pytest.raises(NoEligibleWorkerError, match="not independent of the author"):
        _select(_selector([_vivi(), _vidia()]), author_worker_id="vivi")


# complexity: any level, UNKNOWN included, never blocks a non-local worker ------
@pytest.mark.parametrize("criteria", [0, 1, 6, 12, 40])  # 40 > 32: assessed UNKNOWN
def test_selection_does_not_depend_on_complexity(criteria):
    from orchestrator.adaptive_execution import prepare_work_item_selection
    from orchestrator.complexity_estimation import ComplexityLevel, assess_work_item
    item = WorkItem(
        work_item_id="wi", mvp_id="m", title="t", required_capabilities=CAPS,
        acceptance_criteria=tuple(f"criterion {i}" for i in range(criteria)),
    )
    if criteria == 40:
        assert assess_work_item(item).level is ComplexityLevel.UNKNOWN
    chosen = asyncio.run(_selector([_vivi()]).select(prepare_work_item_selection(item)))
    assert chosen.worker_id == "vivi"


# permissions ------------------------------------------------------------------
def test_resolution_rules():
    S, U = Mode.STANDARD, Mode.UNRESTRICTED
    assert resolve_permission_mode(None, None, S) is S
    assert resolve_permission_mode(None, U, S) is U          # operator opt-in per worker
    assert resolve_permission_mode(U, None, S) is U
    assert resolve_permission_mode(U, S, S) is S             # a worker never loses its restriction
    with pytest.raises(PermissionPolicyConflictError):
        resolve_permission_mode(S, U, S)                      # explicit restriction never bypassed


def test_opencode_worker_is_launchable_only_when_declared_unrestricted():
    assert launch_incompatibility(_vivi()) is None
    undeclared = _worker("v", "nvidia", "opencode", NEMOTRON)
    assert "standard" in launch_incompatibility(undeclared).lower()
    with pytest.raises(Exception, match="worker 'v'"):
        validate_launchable_profiles([undeclared])


def test_explicit_project_restriction_makes_only_that_worker_ineligible():
    assert "standard" in launch_incompatibility(_vivi(), Mode.STANDARD)
    claude = _worker("sonnet", "anthropic", "claude_code", "claude-sonnet-5-5")
    assert launch_incompatibility(claude, Mode.STANDARD) is None


def test_reasoning_effort_is_still_refused_per_worker_on_opencode():
    assert "reasoning" in launch_incompatibility(
        _worker("v", "nvidia", "opencode", NEMOTRON, mode=Mode.UNRESTRICTED, reasoning="high")).lower()


def test_registry_parses_and_validates_permission_mode(tmp_path):
    import yaml

    def load(value):
        entry = dict(worker_id="w", display_name="w", provider="nvidia", backend="opencode",
                     capabilities=["development"], profiles={"main": dict(model="m", quality_tier="STANDARD")})
        if value is not None:
            entry["permission_mode"] = value
        path = tmp_path / "w.yaml"
        path.write_text(yaml.safe_dump({"workers": [entry]}))
        return WorkerRegistry.load(path)

    assert load("unrestricted").enabled_workers()[0].permission_mode is Mode.UNRESTRICTED
    assert load(None).enabled_workers()[0].permission_mode is None
    with pytest.raises(InvalidWorkerConfigError):
        load("yolo")


# A worker is handed work only if its model answers ------------------------------
class _Answering(_Up):
    def __init__(self, provider, silent=()):
        super().__init__(provider)
        self.silent, self.pinged = set(silent), []

    async def ping(self, model):
        self.pinged.append(model)
        return model not in self.silent


def _pinged_selector(workers, adapter):
    adapters = {p: _Up(p) for p in {w.provider for w in workers}} | {"nvidia": adapter}
    quota = QuotaManager(adapters, QuotaPolicy(timedelta(minutes=2)), clock=lambda: NOW)
    return WorkerSelector(workers, quota, clock=lambda: NOW)


def test_only_the_chosen_worker_is_pinged():
    adapter = _Answering("nvidia")
    assert _select(_pinged_selector([_vivi(), _worker("vans", "nvidia", "opencode", "ultra", priority=-1)], adapter)
                   ).worker_id == "vivi"
    assert adapter.pinged == [NEMOTRON]


def test_a_silent_model_is_skipped_once_for_all_its_workers():
    adapter = _Answering("nvidia", silent={NEMOTRON})
    vans = _worker("vans", "nvidia", "opencode", "ultra", priority=-1)
    assert _select(_pinged_selector([_vivi(), _vidia(), vans], adapter)).worker_id == "vans"
    assert adapter.pinged == [NEMOTRON, "ultra"]


def test_no_answering_worker_is_an_explicit_refusal():
    with pytest.raises(NoEligibleWorkerError, match="nvidia: no_answer"):
        _select(_pinged_selector([_vivi(), _vidia()], _Answering("nvidia", silent={NEMOTRON})))


def test_positive_ping_is_shared_between_developer_and_reviewer_workers():
    adapter = _Answering("nvidia")
    author = _worker("author", "openai", "codex", "gpt-x", priority=-1)
    selector = _pinged_selector([_vivi(), _vidia(), author], adapter)

    assert _select(selector, excluded_worker_ids=frozenset({"vidia"})).worker_id == "vivi"
    assert _select(selector, author_worker_id="author", excluded_worker_ids=frozenset({"vivi"})).worker_id == "vidia"
    assert adapter.pinged == [NEMOTRON]


@pytest.mark.parametrize("author_worker_id", [None, "author"])
def test_silent_worker_returns_on_the_next_selection(author_worker_id):
    adapter = _Answering("nvidia", silent={NEMOTRON})
    author = _worker("author", "openai", "codex", "gpt-x")
    selector = _pinged_selector([_vivi(), author], adapter)
    request = dict(author_worker_id=author_worker_id, excluded_worker_ids=frozenset({"author"}))

    with pytest.raises(NoEligibleWorkerError, match="nvidia: no_answer"):
        _select(selector, **request)
    adapter.silent.clear()
    assert _select(selector, **request).worker_id == "vivi"
    assert adapter.pinged == [NEMOTRON, NEMOTRON]


def test_execution_success_is_reused_by_the_selector():
    adapter = _Answering("nvidia", silent={NEMOTRON})
    selector = _pinged_selector([_vivi()], adapter)

    selector.record_success("vivi", "nvidia", NEMOTRON)

    assert _select(selector).worker_id == "vivi"
    assert adapter.pinged == []


def test_a_provider_without_ping_relies_on_its_own_probe():
    assert _select(_selector([_worker("sonnet", "anthropic", "claude_code", "claude-sonnet-5-5")])).worker_id == "sonnet"
