import asyncio
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest

import orchestrator.providers.opencode_nvidia_adapter as _adapter_mod
from orchestrator.providers.contracts import UnavailabilityReason
from orchestrator.providers.opencode_nvidia_adapter import OpenCodeNvidiaAdapter

NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)
NEMOTRON = "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b"
EXPECTED_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"


class _Resp:
    """Fake urllib response: status + read() -> bytes, context-manager friendly."""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# ---------------------------------------------------------------------------
# probe (unchanged: CLI + key gate, no real call)
# ---------------------------------------------------------------------------


def test_probe_requires_cli_and_key_without_inventing_limits(monkeypatch):
    monkeypatch.setattr("orchestrator.providers.opencode_nvidia_adapter.shutil.which", lambda _cli: "/bin/opencode")
    monkeypatch.setenv("NVIDIA_API_KEY", "secret-that-must-not-leak")

    state = asyncio.run(OpenCodeNvidiaAdapter(clock=lambda: NOW).probe())

    assert state.provider == "nvidia"
    assert state.availability.available
    assert state.quota_windows == ()
    assert state.installed_models is None
    assert "secret-that-must-not-leak" not in repr(state)


def test_probe_fails_closed_and_names_the_missing_key_or_cli(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr("orchestrator.providers.opencode_nvidia_adapter.shutil.which", lambda _cli: "/bin/opencode")
    availability = asyncio.run(OpenCodeNvidiaAdapter(clock=lambda: NOW).probe()).availability
    assert not availability.available
    assert availability.reason is UnavailabilityReason.AUTH_ERROR

    monkeypatch.setenv("NVIDIA_API_KEY", "set")
    monkeypatch.setattr("orchestrator.providers.opencode_nvidia_adapter.shutil.which", lambda _cli: None)
    availability = asyncio.run(OpenCodeNvidiaAdapter(clock=lambda: NOW).probe()).availability
    assert not availability.available
    assert availability.reason is UnavailabilityReason.PROVIDER_ERROR


# ---------------------------------------------------------------------------
# ping: direct single-token NVIDIA call, no OpenCode, no new dependency
# ---------------------------------------------------------------------------


def _install_urlopen(monkeypatch, response=None, exc=None):
    """Replace urllib.request.urlopen with a fake returning ``response`` or raising ``exc``.

    The adapter passes a ``urllib.request.Request``, so the fake captures it and
    exposes ``last_url``, ``last_data`` (bytes), ``last_headers`` and
    ``last_timeout``.
    """

    def fake(url, data=None, headers=None, method=None, timeout=None):
        request = url if isinstance(url, urllib.request.Request) else None
        fake.last_request = request
        fake.last_url = request.full_url if request is not None else url
        fake.last_data = request.data if request is not None else data
        fake.last_headers = dict(request.headers) if request is not None else dict(headers or {})
        fake.last_method = request.get_method() if request is not None else method
        fake.last_timeout = timeout
        if exc is not None:
            raise exc
        return response

    fake.last_url = fake.last_data = fake.last_headers = fake.last_timeout = None
    fake.last_request = None
    monkeypatch.setattr(_adapter_mod.urllib.request, "urlopen", fake)
    return fake


def test_ping_true_on_200_with_a_choice(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-test-123")
    fake = _install_urlopen(
        monkeypatch,
        response=_Resp(200, b'{"choices":[{"index":0,"message":{"content":"OK"}}]}'),
    )

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is True

    assert fake.last_url == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert fake.last_timeout == 60.0
    assert fake.last_headers.get("Authorization") == "Bearer sk-test-123"
    body = json.loads(fake.last_data)
    assert body["model"] == EXPECTED_MODEL          # first nvidia/ prefix stripped
    assert body["max_tokens"] == 1
    assert "sk-test-123" not in fake.last_url
    assert "sk-test-123" not in fake.last_data.decode()


def test_ping_false_on_401_key_refused(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-bad")
    _install_urlopen(
        monkeypatch, exc=urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)
    )
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_404_model_absent(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_urlopen(
        monkeypatch, exc=urllib.error.HTTPError("http://x", 404, "Not found", {}, None)
    )
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_other_http_error(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_urlopen(
        monkeypatch, exc=urllib.error.HTTPError("http://x", 502, "Bad gateway", {}, None)
    )
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_unreadable_response(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_urlopen(monkeypatch, response=_Resp(200, b"this is not json"))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_200_without_choices(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_urlopen(monkeypatch, response=_Resp(200, b'{"id":"abc"}'))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_timeout(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_urlopen(monkeypatch, exc=TimeoutError("timed out"))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_network_error(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_urlopen(monkeypatch, exc=urllib.error.URLError("connection refused"))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_without_api_key_never_calls_urlopen(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    fake = _install_urlopen(monkeypatch, response=_Resp(200, b'{"choices":[{}]}'))

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False
    assert fake.last_url is None


def test_ping_strips_only_the_first_nvidia_prefix(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    fake = _install_urlopen(monkeypatch, response=_Resp(200, b'{"choices":[{}]}'))

    assert asyncio.run(OpenCodeNvidiaAdapter().ping("nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b")) is True
    body = json.loads(fake.last_data)
    assert body["model"] == EXPECTED_MODEL   # "nvidia/nemotron-...", not "nemotron-..."


def test_ping_never_escapes_an_exception(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-secret-must-not-leak")
    _install_urlopen(monkeypatch, exc=RuntimeError("something the adapter cannot predict"))

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False
