import asyncio
from datetime import datetime, timezone

from orchestrator.providers.opencode_nvidia_adapter import OpenCodeNvidiaAdapter

NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)


def test_probe_requires_cli_and_key_without_inventing_limits(monkeypatch):
    monkeypatch.setattr("orchestrator.providers.opencode_nvidia_adapter.shutil.which", lambda _cli: "/bin/opencode")
    monkeypatch.setenv("NVIDIA_API_KEY", "secret-that-must-not-leak")

    state = asyncio.run(OpenCodeNvidiaAdapter(clock=lambda: NOW).probe())

    assert state.provider == "nvidia"
    assert state.availability.available
    assert state.quota_windows == ()
    assert state.installed_models is None
    assert "secret-that-must-not-leak" not in repr(state)


def test_probe_fails_closed_when_key_or_cli_is_missing(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr("orchestrator.providers.opencode_nvidia_adapter.shutil.which", lambda _cli: "/bin/opencode")
    assert not asyncio.run(OpenCodeNvidiaAdapter(clock=lambda: NOW).probe()).availability.available

    monkeypatch.setenv("NVIDIA_API_KEY", "set")
    monkeypatch.setattr("orchestrator.providers.opencode_nvidia_adapter.shutil.which", lambda _cli: None)
    assert not asyncio.run(OpenCodeNvidiaAdapter(clock=lambda: NOW).probe()).availability.available
