"""Offline Kiro account and native model inventory checks."""

import asyncio
import json

import pytest

from orchestrator.providers.contracts import UnavailabilityReason
from orchestrator.providers.kiro_adapter import KiroAdapter, classify_kiro_error


def test_unconfirmed_free_account_does_not_call_cli():
    async def runner(*_):
        raise AssertionError("CLI must not run")

    state = asyncio.run(KiroAdapter(runner=runner).probe())
    assert state.availability.available is False
    assert state.quota_windows[0].utilization is None
    assert state.quota_windows[0].reset_at is None


@pytest.mark.parametrize("missing", ["whoami", "models"])
def test_missing_or_unusable_cli_fails_closed(missing):
    async def runner(args, _timeout):
        if missing == "whoami" or "--list-models" in args:
            raise FileNotFoundError("kiro-cli")
        return 0, b"account", b""

    state = asyncio.run(KiroAdapter(free_confirmed=True,
                                    no_paid_credits_confirmed=True, runner=runner).probe())
    assert state.availability.reason is UnavailabilityReason.UNKNOWN


def test_whoami_auth_error_with_zero_exit_fails_closed():
    async def runner(args, _timeout):
        assert args[-1] == "whoami"
        return 0, b"not authenticated", b""

    state = asyncio.run(KiroAdapter(free_confirmed=True,
                                    no_paid_credits_confirmed=True, runner=runner).probe())
    assert state.availability.reason is UnavailabilityReason.AUTH_ERROR


def test_native_inventory_overrides_fallback_and_retires_models():
    calls = []

    async def runner(args, _timeout):
        calls.append(args)
        if args[-1] == "whoami":
            return 0, b"signed in", b""
        return 0, json.dumps({"models": [{"model_id": "qwen3-coder-next"}]}).encode(), b""

    catalogue = (
        {"model_id": "qwen3-coder-next", "context_window_tokens": 262144, "rate_multiplier": 1.0},
        {"model_id": "retired", "context_window_tokens": 100000, "rate_multiplier": 2.0},
    )
    state = asyncio.run(KiroAdapter(free_confirmed=True,
                                    no_paid_credits_confirmed=True, catalogue=catalogue,
                                    runner=runner).probe())
    assert not state.availability.available  # No verified credit snapshot.
    assert state.installed_models == frozenset({"qwen3-coder-next"})
    assert state.model_context_windows == (("qwen3-coder-next", 262144),)
    assert state.model_rate_multipliers == (("qwen3-coder-next", 1.0),)
    assert calls == [["kiro-cli", "whoami"],
                     ["kiro-cli", "chat", "--v3", "--list-models", "--format", "json"]]


@pytest.mark.parametrize("output,reason", [
    ("credits exhausted", UnavailabilityReason.QUOTA_EXHAUSTED),
    ("login required", UnavailabilityReason.AUTH_ERROR),
    ("rate limit", UnavailabilityReason.RATE_LIMITED),
    ("connection timeout", UnavailabilityReason.NETWORK_ERROR),
    ("model unavailable", UnavailabilityReason.MODEL_ERROR),
])
def test_error_classification(output, reason):
    assert classify_kiro_error(output) is reason
