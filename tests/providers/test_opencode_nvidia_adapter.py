import asyncio
import json
import subprocess
import urllib.error
import urllib.request
import urllib.response
from datetime import datetime, timezone
from io import BytesIO
from threading import Event

import pytest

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


def _install_http_open(monkeypatch, response=None, exc=None):
    def fake(self, request, *, timeout):
        fake.last_url = request.full_url
        fake.last_data = request.data
        fake.last_headers = request.headers
        fake.last_method = request.get_method()
        fake.last_timeout = timeout
        if exc is not None:
            raise exc
        return response

    fake.last_url = None
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake)
    return fake


def test_ping_true_on_200_with_a_choice(monkeypatch):
    launches = []

    def reject_launch(*args, **kwargs):
        launches.append(True)
        raise AssertionError("ping launched a subprocess")

    monkeypatch.setattr(subprocess, "Popen", reject_launch)
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-test-123")
    fake = _install_http_open(
        monkeypatch,
        response=_Resp(200, b'{"choices":[{"index":0,"message":{"content":"OK"}}]}'),
    )

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is True

    assert not launches
    assert fake.last_url == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert fake.last_timeout == 60.0
    assert fake.last_method == "POST"
    assert fake.last_headers.get("Authorization") == "Bearer sk-test-123"
    body = json.loads(fake.last_data)
    assert body["model"] == EXPECTED_MODEL          # first nvidia/ prefix stripped
    assert body["max_tokens"] == 1
    assert "sk-test-123" not in fake.last_url
    assert "sk-test-123" not in fake.last_data.decode()


@pytest.mark.parametrize("status", [201, 401, 404, 502])
def test_ping_false_on_non_200_status(monkeypatch, status):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_http_open(monkeypatch, response=_Resp(status, b'{"choices":[{}]}'))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_does_not_follow_a_redirect(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-do-not-forward")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(urllib.request, "_opener", None)
    destinations = []

    def https_open(self, request):
        destinations.append(request.host)
        if request.host == "integrate.api.nvidia.com":
            response = urllib.response.addinfourl(
                BytesIO(), {"location": "https://redirect.invalid/"}, request.full_url, 302
            )
            response.msg = "Found"
        else:
            response = urllib.response.addinfourl(
                BytesIO(b'{"choices":[{}]}'), {}, request.full_url, 200
            )
            response.msg = "OK"
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False
    assert destinations == ["integrate.api.nvidia.com"]


def test_ping_false_on_unreadable_response(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_http_open(monkeypatch, response=_Resp(200, b"this is not json"))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_deeply_nested_json(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_http_open(monkeypatch, response=_Resp(200, b"[" * 100_000 + b"]" * 100_000))

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_200_without_choices(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_http_open(monkeypatch, response=_Resp(200, b'{"id":"abc"}'))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_200_without_a_choice_object(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_http_open(monkeypatch, response=_Resp(200, b'{"choices":[null,"invalid"]}'))

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_on_timeout(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_http_open(monkeypatch, exc=TimeoutError("timed out"))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_rejects_success_after_the_overall_deadline(monkeypatch):
    release = Event()
    finished = Event()

    class SlowResponse(_Resp):
        def read(self):
            release.wait(1)
            finished.set()
            return super().read()

    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_http_open(monkeypatch, response=SlowResponse(200, b'{"choices":[{}]}'))

    try:
        adapter = OpenCodeNvidiaAdapter(ping_timeout_seconds=0.02)
        assert asyncio.run(adapter.ping(NEMOTRON)) is False
        assert not finished.is_set()
    finally:
        release.set()


def test_ping_false_on_network_error(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    _install_http_open(monkeypatch, exc=urllib.error.URLError("connection refused"))
    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False


def test_ping_false_without_api_key_never_opens_connection(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    fake = _install_http_open(monkeypatch, response=_Resp(200, b'{"choices":[{}]}'))

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False
    assert fake.last_url is None


def test_ping_strips_only_the_first_nvidia_prefix(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-ok")
    fake = _install_http_open(monkeypatch, response=_Resp(200, b'{"choices":[{}]}'))

    assert asyncio.run(OpenCodeNvidiaAdapter().ping("nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b")) is True
    body = json.loads(fake.last_data)
    assert body["model"] == EXPECTED_MODEL   # "nvidia/nemotron-...", not "nemotron-..."


def test_ping_suppresses_transport_errors_that_include_the_key(monkeypatch, caplog, capsys):
    key = "sk-secret-must-not-leak"
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    _install_http_open(monkeypatch, exc=RuntimeError(f"transport rejected Bearer {key}"))

    assert asyncio.run(OpenCodeNvidiaAdapter().ping(NEMOTRON)) is False
    output = capsys.readouterr()
    assert key not in caplog.text + output.out + output.err
