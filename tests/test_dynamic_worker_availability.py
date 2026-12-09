"""Dynamic worker availability: eligibility follows each provider's live state.

A worker is never switched off administratively because a quota ran out: the
provider's probe decides, selection after selection, and a provider that recovers
is selectable again with no registry change. Offline only: scripted adapters and a
manual clock, never a real Claude/Codex/Vibe/Gravity/NVIDIA/Ollama call.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import (
    ProviderAvailability, ProviderState, QuotaWindow, UnavailabilityReason,
)
from orchestrator.quota_manager import ProviderProbeError, QuotaManager, QuotaPolicy
from orchestrator.wait import WaitCoordinator, WaitStore
from orchestrator.worker_selector import (
    NoEligibleWorkerError, Worker, WorkerSelectionPolicy, WorkerSelectionRequest, WorkerSelector,
)

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
TTL = timedelta(minutes=2)
DEV = frozenset({"development"})


@dataclass
class Clock:
    now: datetime = T0

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Scripted(ProviderAdapter):
    """Adapter whose observable state the test changes between selections."""

    provider: str
    clock: Clock
    available: bool = True
    reason: UnavailabilityReason | None = None
    windows: tuple[tuple[str, float | None, timedelta | None], ...] = ()
    fail: bool = False
    probes: int = field(default=0)

    async def probe(self) -> ProviderState:
        self.probes += 1
        if self.fail:
            raise RuntimeError("provider unreachable")
        now = self.clock()
        reason = None if self.available else (self.reason or UnavailabilityReason.UNKNOWN)
        return ProviderState(
            provider=self.provider, observed_at=now,
            availability=ProviderAvailability(available=self.available, observed_at=now, reason=reason),
            quota_windows=tuple(
                QuotaWindow(
                    window_type=name, source="test", observed_at=now, utilization=utilization,
                    reset_at=None if reset_in is None else now + reset_in,
                )
                for name, utilization, reset_in in self.windows
            ),
        )


def _worker(worker_id: str, provider: str, model: str, priority: int, *, enabled: bool = True) -> Worker:
    return Worker.with_single_profile(
        worker_id=worker_id, display_name=worker_id, provider=provider, backend="b", model=model,
        capabilities=DEV, priority=priority, enabled=enabled,
    )


def _pool(*, extra: tuple[Worker, ...] = ()) -> tuple[Worker, ...]:
    return (
        _worker("alice", "anthropic", "sonnet", 100),
        _worker("victor", "openai", "gpt-6-sol", 100),
        _worker("vivi", "nvidia", "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", 60),
        _worker("vidia", "nvidia", "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", 60),
        *extra,
    )


def _selector(workers, clock, adapters, policy=None) -> WorkerSelector:
    manager = QuotaManager({a.provider: a for a in adapters}, QuotaPolicy(state_ttl=TTL), clock=clock)
    return WorkerSelector(workers, manager, policy, clock=clock)


def _select(selector: WorkerSelector, **kw) -> Worker:
    return asyncio.run(selector.select(WorkerSelectionRequest(required_capabilities=DEV, **kw)))


def _adapters(clock: Clock) -> dict[str, Scripted]:
    return {p: Scripted(p, clock) for p in ("anthropic", "openai", "nvidia")}


class TestQuotaExhaustedThenRenewed:
    def test_claude_available_then_exhausted_then_back_without_touching_the_registry(self) -> None:
        clock = Clock()
        ads = _adapters(clock)
        workers = _pool()
        selector = _selector(workers, clock, ads.values())

        assert _select(selector).worker_id == "alice"  # Claude has quota

        ads["anthropic"].available, ads["anthropic"].reason = False, UnavailabilityReason.QUOTA_EXHAUSTED
        ads["anthropic"].windows = (("five_hour", 1.0, timedelta(hours=2)),)
        clock.now += TTL + timedelta(seconds=1)
        assert _select(selector).worker_id == "victor"  # Claude out, Codex in

        ads["openai"].available, ads["openai"].reason = False, UnavailabilityReason.QUOTA_EXHAUSTED
        clock.now += TTL + timedelta(seconds=1)
        assert _select(selector).provider == "nvidia"  # paid providers out, NVIDIA in

        ads["anthropic"].available, ads["anthropic"].reason, ads["anthropic"].windows = True, None, ()
        clock.now += timedelta(hours=2)
        assert _select(selector).worker_id == "alice"  # Claude renewed: selectable again
        assert all(w.enabled for w in workers)  # nothing was ever switched off

    def test_a_fresh_cache_is_served_but_never_a_stale_state(self) -> None:
        clock = Clock()
        ads = _adapters(clock)
        selector = _selector(_pool(), clock, ads.values())
        _select(selector)
        _select(selector)
        assert ads["anthropic"].probes == 1  # TTL cache
        ads["anthropic"].fail = True
        clock.now += TTL + timedelta(seconds=1)
        assert _select(selector).worker_id == "victor"  # failed probe: Claude not reused from the old state

    def test_exhausted_provider_with_known_reset_is_diagnosed_with_that_reset(self) -> None:
        clock = Clock()
        ads = _adapters(clock)
        for name in ("anthropic", "openai", "nvidia"):
            ads[name].available, ads[name].reason = False, UnavailabilityReason.QUOTA_EXHAUSTED
        ads["anthropic"].windows = (("five_hour", 1.0, timedelta(hours=3)),)
        ads["openai"].windows = (("primary_5h", 1.0, timedelta(hours=1)),)
        selector = _selector(_pool(), clock, ads.values())

        with pytest.raises(NoEligibleWorkerError) as raised:
            _select(selector)

        message = str(raised.value)
        assert "anthropic: quota_exhausted" in message and "openai: quota_exhausted" in message
        assert "nvidia: quota_exhausted" in message
        assert (T0 + timedelta(hours=1)).isoformat() in message  # earliest known reset, no invented one
        coordinator = WaitCoordinator(WaitStore(":memory:", clock=clock), clock=clock)
        assert coordinator.next_quota_reset(raised.value.diagnostics) == T0 + timedelta(hours=1)


class TestStatesAreDistinct:
    def test_disabled_worker_is_never_probed_nor_selected(self) -> None:
        clock = Clock()
        ads = _adapters(clock)
        ads["mistral"] = Scripted("mistral", clock)
        pool = _pool(extra=(_worker("milo", "mistral", "vibe-default", 500, enabled=False),))
        selector = _selector([w for w in pool if w.enabled], clock, ads.values())
        _select(selector)
        assert ads["mistral"].probes == 0

    def test_unknown_quota_is_available_but_never_unlimited(self) -> None:
        clock = Clock()
        ads = _adapters(clock)
        ads["anthropic"].windows = (("five_hour", 0.95, timedelta(hours=1)),)  # known, nearly spent
        ads["openai"].windows = ()  # quota unknown
        ads["nvidia"].windows = (("weekly", 0.2, timedelta(days=2)),)
        selector = _selector(_pool(), clock, ads.values())
        diagnostics = asyncio.run(selector._diagnose_candidate_providers(_pool()))
        by = {d.provider: d for d in diagnostics}
        assert by["openai"].available and by["openai"].quota_pressure is None  # not 0.0, not "free"
        assert by["anthropic"].quota_pressure == 0.95
        # Known-heavy Claude drops out of the band; unknown Codex stays as a neutral candidate
        # (never ranked as if it had 0% used) and wins on static priority over NVIDIA.
        assert _select(selector).worker_id == "victor"

    def test_exhausted_without_reset_yields_no_wait_deadline(self) -> None:
        clock = Clock()
        ads = _adapters(clock)
        for name in ads:
            ads[name].available, ads[name].reason = False, UnavailabilityReason.QUOTA_EXHAUSTED
        with pytest.raises(NoEligibleWorkerError) as raised:
            _select(_selector(_pool(), clock, ads.values()))
        coordinator = WaitCoordinator(WaitStore(":memory:", clock=clock), clock=clock)
        assert coordinator.next_quota_reset(raised.value.diagnostics) is None

    def test_probe_failure_is_a_provider_outage_not_a_quota_wait(self) -> None:
        clock = Clock()
        ads = _adapters(clock)
        for name in ads:
            ads[name].fail = True
        with pytest.raises(NoEligibleWorkerError) as raised:
            _select(_selector(_pool(), clock, ads.values()))
        assert {d.reason for d in raised.value.diagnostics} == {"probe_error"}
        coordinator = WaitCoordinator(WaitStore(":memory:", clock=clock), clock=clock)
        assert coordinator.next_quota_reset(raised.value.diagnostics) is None

    def test_ollama_without_the_configured_model_is_named_in_the_error(self) -> None:
        clock = Clock()
        ads = {"ollama": Scripted("ollama", clock)}
        local = _worker("qwen", "ollama", "qwen3.5:9b", 110)
        local = replace(local, backend="codex")
        selector = _selector([local], clock, ads.values())
        with pytest.raises(NoEligibleWorkerError) as raised:
            _select(selector)
        assert "ollama:" in str(raised.value)


class TestResetTimeOfAnExhaustedProvider:
    def _diag(self, windows):
        clock = Clock()
        ad = Scripted("openai", clock, available=False, reason=UnavailabilityReason.QUOTA_EXHAUSTED, windows=windows)
        selector = _selector([_worker("victor", "openai", "m", 1)], clock, [ad])
        return asyncio.run(selector._diagnose_candidate_providers(selector._workers))[0]

    def test_weekly_exhaustion_waits_for_the_weekly_reset_not_the_five_hour_one(self) -> None:
        diag = self._diag((("primary_5h", 0.4, timedelta(hours=2)), ("secondary_7d", 1.0, timedelta(days=3))))
        assert diag.reset_at == (T0 + timedelta(days=3),)

    def test_two_full_windows_wait_for_the_last_reset(self) -> None:
        diag = self._diag((("primary_5h", 1.0, timedelta(hours=2)), ("secondary_7d", 1.0, timedelta(days=3))))
        assert diag.reset_at == (T0 + timedelta(days=3),)

    def test_no_window_at_full_utilization_keeps_every_reported_reset(self) -> None:
        diag = self._diag((("primary_5h", 0.9, timedelta(hours=2)), ("secondary_7d", None, timedelta(days=3))))
        assert diag.reset_at == (T0 + timedelta(hours=2), T0 + timedelta(days=3))

    def test_no_reset_reported_means_no_reset_invented(self) -> None:
        assert self._diag((("primary_5h", 1.0, None),)).reset_at == ()
        assert self._diag(()).reset_at == ()


class TestIndependenceStaysOfflineAndStrict:
    def test_same_nemotron_never_pairs_and_names_the_refusal(self) -> None:
        clock = Clock()
        ads = {"nvidia": Scripted("nvidia", clock)}
        selector = _selector(_pool()[2:], clock, ads.values(), WorkerSelectionPolicy(preferred_provider="nvidia"))
        with pytest.raises(NoEligibleWorkerError) as raised:
            _select(selector, author_worker_id="vivi")
        assert "same model identity): vidia" in str(raised.value)

    def test_independent_reviewer_comes_from_another_family_when_it_is_available(self) -> None:
        clock = Clock()
        ads = _adapters(clock)
        selector = _selector(_pool(), clock, ads.values(), WorkerSelectionPolicy(preferred_provider="nvidia"))
        reviewer = _select(selector, author_worker_id="vivi")
        assert reviewer.worker_id not in {"vivi", "vidia"}
