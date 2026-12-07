"""Offline Kiro credit pacing and durable admission checks."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator.execution_store import ExecutionStore
from orchestrator.adaptive_execution import resolve_profile
from orchestrator.complexity_estimation import ComplexityAssessment, ComplexityLevel
from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import MonthlyCredits, ProviderAvailability, ProviderState, UnavailabilityReason
from orchestrator.providers.kiro_adapter import KiroAdapter
from orchestrator.quota_manager import QuotaManager, QuotaPolicy
from orchestrator.worker_selector import (
    ExecutionProfile, NoEligibleWorkerError, QualityTier, Worker,
    WorkerSelectionRequest, WorkerSelector,
)


NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
RESET = datetime(2027, 1, 1, tzinfo=timezone.utc)


def credits(**changes):
    values = dict(account="account", remaining=26.0, reset_at=RESET,
                  observed_at=NOW, expires_at=NOW + timedelta(hours=2),
                  day_start_remaining=26.0)
    values.update(changes)
    return MonthlyCredits(**values)


def test_calendar_partial_day_spending_and_stale_observation():
    assert credits().pacing(NOW) == (26, 1.0, 1.0)
    observed = credits(remaining=25.5, reserved_today=0.25)
    assert observed.pacing(NOW) == (26, 1.0, 0.25)
    assert observed.pacing(NOW + timedelta(hours=2)) is None
    assert observed.pacing(NOW + timedelta(days=1)) is None
    last = credits(observed_at=RESET - timedelta(hours=1),
                   expires_at=RESET + timedelta(hours=1), day_start_remaining=3,
                   remaining=2)
    assert last.pacing(RESET - timedelta(minutes=1)) == (1, 3.0, 2.0)
    assert last.pacing(RESET) is None


def test_native_snapshot_account_and_multiplier(tmp_path):
    path = tmp_path / "usage.json"
    path.write_text(json.dumps(dict(source="native_usage_display", account="account",
                                    remaining=26, day_start_remaining=26,
                                    observed_at=NOW.isoformat(),
                                    expires_at=(NOW + timedelta(hours=1)).isoformat(),
                                    reset_at=RESET.isoformat())))

    async def runner(args, _timeout):
        if args[-1] == "whoami":
            return 0, b"account", b""
        return 0, json.dumps({"models": [{"model_id": "qwen3-coder-next",
                                           "rate_multiplier": 1.5}]}).encode(), b""

    adapter = KiroAdapter(free_confirmed=True, no_paid_credits_confirmed=True,
                          usage_snapshot=str(path), runner=runner, clock=lambda: NOW,
                          catalogue=({"model_id": "qwen3-coder-next",
                                      "context_window_tokens": 1000, "rate_multiplier": 1.0},))
    state = asyncio.run(adapter.probe())
    assert state.monthly_credits.pacing(NOW) == (26, 1.0, 1.0)
    assert state.model_rate_multipliers == (("qwen3-coder-next", 1.5),)
    path.write_text(path.read_text().replace('"account": "account"', '"account": "other"'))
    assert asyncio.run(adapter.probe()).monthly_credits is None


class StateAdapter(ProviderAdapter):
    def __init__(self, state):
        self.state = state

    async def probe(self):
        return self.state


def test_complex_sonnet_gating_and_unknown_fallback():
    worker = Worker(worker_id="kiro", display_name="Kiro", provider="kiro", backend="kiro",
                    capabilities=frozenset({"development"}), priority=100,
                    profiles=(ExecutionProfile("standard", QualityTier.STANDARD, "qwen3-coder-next"),
                              ExecutionProfile("complex", QualityTier.COMPLEX, "claude-sonnet-4.5")),
                    default_profile_id="standard")
    state = ProviderState(provider="kiro", observed_at=NOW,
                          availability=ProviderAvailability(True, NOW),
                          installed_models=frozenset({"qwen3-coder-next", "claude-sonnet-4.5"}),
                          monthly_credits=credits(),
                          model_context_windows=(("qwen3-coder-next", 1000), ("claude-sonnet-4.5", 1000)),
                          model_rate_multipliers=(("qwen3-coder-next", 1.0), ("claude-sonnet-4.5", 1.3)),
                          model_credit_bounds=(("qwen3-coder-next", 0.5), ("claude-sonnet-4.5", 0.8)))
    adapter = StateAdapter(state)
    manager = QuotaManager({"kiro": adapter}, QuotaPolicy(timedelta(minutes=1)), clock=lambda: NOW)
    selector = WorkerSelector([worker], manager, clock=lambda: NOW)
    chosen = asyncio.run(selector.select(WorkerSelectionRequest(minimum_quality_tier=QualityTier.STANDARD)))
    assert {p.model for p in chosen.profiles} == {"qwen3-coder-next"}
    chosen = asyncio.run(selector.select(WorkerSelectionRequest(minimum_quality_tier=QualityTier.COMPLEX)))
    assert resolve_profile(chosen, minimum_quality_tier=QualityTier.COMPLEX,
                           recommended_reasoning=None)[0].model == "claude-sonnet-4.5"
    assessment = ComplexityAssessment(ComplexityLevel.COMPLEX, ComplexityLevel.COMPLEX,
                                      ComplexityLevel.COMPLEX, ComplexityLevel.SIMPLE,
                                      0, frozenset(), (), 100, ())
    chosen = asyncio.run(selector.select(WorkerSelectionRequest(complexity_assessment=assessment)))
    assert {p.model for p in chosen.profiles} == {"qwen3-coder-next", "claude-sonnet-4.5"}
    assert chosen.profile().model == "claude-sonnet-4.5"
    adapter.state = ProviderState(provider="kiro", observed_at=NOW,
                                  availability=ProviderAvailability(True, NOW),
                                  installed_models=state.installed_models)
    manager = QuotaManager({"kiro": adapter}, QuotaPolicy(timedelta(minutes=1)), clock=lambda: NOW)
    with pytest.raises(NoEligibleWorkerError) as error:
        asyncio.run(WorkerSelector([worker], manager, clock=lambda: NOW).select(WorkerSelectionRequest()))
    assert error.value.diagnostics[0].reason == "credit_balance_unknown"
    assert error.value.diagnostics[0].daily_credit_remaining is None


def test_reservations_survive_restart_and_new_observation(tmp_path):
    path = tmp_path / "executions.db"
    with_store = ExecutionStore(path, clock=lambda: NOW)
    assert with_store.reserve_kiro_credits("a", "account", RESET, NOW, NOW, 26, 26, 0.6, 1.0)
    with_store.close()
    reopened = ExecutionStore(path, clock=lambda: NOW + timedelta(minutes=1))
    assert not reopened.reserve_kiro_credits("b", "account", RESET, NOW, NOW, 26, 26, 0.5, 1.0)
    assert reopened.reserve_kiro_credits("c", "account", RESET, NOW, NOW, 26, 26, 0.4, 1.0)
    assert not reopened.reserve_kiro_credits("d", "account", RESET, NOW + timedelta(minutes=2), NOW, 26, 26, 0.5, 1.0)
    assert not reopened.reserve_kiro_credits("stale", "account", RESET, NOW + timedelta(minutes=2), NOW - timedelta(minutes=1), 26, 26, 0.1, 1.0)
    assert reopened.kiro_reserved_today("account", RESET, NOW) == 1.0
    assert reopened.reserve_kiro_credits("next", "account", RESET, NOW + timedelta(days=1), NOW + timedelta(days=1), 25, 25, 0.5, 1.0)
    reopened.close()


def test_zero_stale_and_late_refresh(tmp_path):
    path = tmp_path / "usage.json"
    async def runner(args, _timeout):
        if args[-1] == "whoami":
            return 0, b"account", b""
        return 0, json.dumps({"models": [{"model_id": "qwen3-coder-next",
                                           "context_window_tokens": 1000,
                                           "rate_multiplier": 1.0}]}).encode(), b""

    now = [NOW]
    adapter = KiroAdapter(free_confirmed=True, no_paid_credits_confirmed=True,
                          usage_snapshot=str(path), runner=runner, clock=lambda: now[0])
    values = dict(source="native_usage_display", account="account", remaining=0,
                  day_start_remaining=0, observed_at=NOW.isoformat(),
                  expires_at=(NOW + timedelta(hours=1)).isoformat(), reset_at=RESET.isoformat())
    path.write_text(json.dumps(values))
    assert not asyncio.run(adapter.probe()).availability.available
    now[0] = RESET + timedelta(hours=1)
    stale = asyncio.run(adapter.probe())
    assert stale.monthly_credits is None
    assert not stale.availability.available
    values.update(remaining=30, day_start_remaining=30, observed_at=now[0].isoformat(),
                  expires_at=(now[0] + timedelta(hours=1)).isoformat(),
                  reset_at=datetime(2027, 2, 1, tzinfo=timezone.utc).isoformat())
    path.write_text(json.dumps(values))
    assert asyncio.run(adapter.probe()).monthly_credits.pacing(now[0])[0] == 31


def test_selector_reports_local_reservations(tmp_path):
    store = ExecutionStore(tmp_path / "executions.db", clock=lambda: NOW)
    assert store.reserve_kiro_credits("first", "account", RESET, NOW, NOW, 26, 26, 0.8, 1.0)
    worker = Worker.with_single_profile(worker_id="kiro", display_name="Kiro", provider="kiro",
                                        backend="kiro", model="qwen3-coder-next")
    state = ProviderState(provider="kiro", observed_at=NOW,
                          availability=ProviderAvailability(True, NOW),
                          installed_models=frozenset({"qwen3-coder-next"}),
                          monthly_credits=credits(), model_credit_bounds=(("qwen3-coder-next", 0.3),))
    manager = QuotaManager({"kiro": StateAdapter(state)}, QuotaPolicy(timedelta(minutes=1)), clock=lambda: NOW)
    with pytest.raises(NoEligibleWorkerError) as error:
        asyncio.run(WorkerSelector([worker], manager, clock=lambda: NOW,
                                   execution_store=store).select(WorkerSelectionRequest()))
    assert error.value.diagnostics[0].daily_credit_remaining == pytest.approx(0.2)
    assert error.value.diagnostics[0].reason == "credit_budget_unknown_or_exceeded"
    store.close()


def test_selector_defers_when_snapshot_is_superseded(tmp_path):
    store = ExecutionStore(tmp_path / "executions.db", clock=lambda: NOW)
    newer = NOW + timedelta(minutes=1)
    assert store.reserve_kiro_credits("first", "account", RESET, newer, newer,
                                      25.5, 26, 0.1, 0.5)
    worker = Worker.with_single_profile(worker_id="kiro", display_name="Kiro", provider="kiro",
                                        backend="kiro", model="qwen3-coder-next")
    state = ProviderState(provider="kiro", observed_at=NOW,
                          availability=ProviderAvailability(True, NOW),
                          installed_models=frozenset({"qwen3-coder-next"}),
                          monthly_credits=credits(), model_credit_bounds=(("qwen3-coder-next", 0.1),))
    manager = QuotaManager({"kiro": StateAdapter(state)}, QuotaPolicy(timedelta(minutes=1)), clock=lambda: newer)
    with pytest.raises(NoEligibleWorkerError) as error:
        asyncio.run(WorkerSelector([worker], manager, clock=lambda: newer,
                                   execution_store=store).select(WorkerSelectionRequest()))
    assert error.value.diagnostics[0].reason == "credit_balance_unknown"
    assert error.value.diagnostics[0].daily_credit_remaining is None
    store.close()


def test_kiro_auth_failure_keeps_its_diagnostic():
    worker = Worker.with_single_profile(worker_id="kiro", display_name="Kiro", provider="kiro",
                                        backend="kiro", model="qwen3-coder-next")
    state = ProviderState(provider="kiro", observed_at=NOW,
                          availability=ProviderAvailability(False, NOW, UnavailabilityReason.AUTH_ERROR))
    manager = QuotaManager({"kiro": StateAdapter(state)}, QuotaPolicy(timedelta(minutes=1)), clock=lambda: NOW)
    with pytest.raises(NoEligibleWorkerError) as error:
        asyncio.run(WorkerSelector([worker], manager, clock=lambda: NOW).select(WorkerSelectionRequest()))
    assert error.value.diagnostics[0].reason == "auth_error"
