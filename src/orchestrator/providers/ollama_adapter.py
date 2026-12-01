"""Read-only availability probe for a local Ollama service."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import math
import re
import threading
import urllib.request
from datetime import datetime, timezone
from typing import Awaitable, Callable

from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import (
    InferenceCapacity,
    ProviderAvailability,
    ProviderState,
    UnavailabilityReason,
)

HttpGet = Callable[[str, float], Awaitable[tuple[int, bytes]]]
Clock = Callable[[], datetime]


def _sync_get(url: str, timeout: float) -> tuple[int, bytes]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.status, response.read(1_048_577)


async def _default_http_get(url: str, timeout: float) -> tuple[int, bytes]:
    # asyncio.to_thread leaves a non-daemon executor thread behind on cancellation;
    # asyncio.run then waits for that thread, defeating the probe deadline.
    result: concurrent.futures.Future[tuple[int, bytes]] = concurrent.futures.Future()

    def read() -> None:
        try:
            value = _sync_get(url, timeout)
        except Exception as exc:
            try:
                result.set_exception(exc)
            except concurrent.futures.InvalidStateError:
                pass  # The timed-out probe cancelled its future.
        else:
            try:
                result.set_result(value)
            except concurrent.futures.InvalidStateError:
                pass  # The timed-out probe cancelled its future.

    threading.Thread(target=read, daemon=True).start()
    return await asyncio.wrap_future(result)


OLLAMA_BACKEND = "codex"


def normalize_model_name(name: str) -> str:
    # A registry port is not a tag.
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def _model_inventory(body: bytes) -> dict[str, str | None] | None:
    payload = json.loads(body)
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return None
    models = {}
    for model in payload["models"]:
        if not isinstance(model, dict):
            return None
        name = model.get("name") or model.get("model")
        if not isinstance(name, str) or not name.strip():
            return None
        name = normalize_model_name(name)
        digest = model.get("digest")
        digest = digest.removeprefix("sha256:").lower() if isinstance(digest, str) else ""
        models[name] = digest if name not in models and re.fullmatch(r"[a-f0-9]{64}", digest) else None
    return models


def _inference_capacity(body: bytes, *, endpoint: str, now: datetime) -> InferenceCapacity | None:
    data = json.loads(body)
    if not isinstance(data, dict):
        return None
    if data["ollama_url"].rstrip("/") != endpoint or data["admission_enforced"] is not True:
        return None
    if data["isolated"] is not True or data["cleanup_enforced"] is not True:
        return None
    observed = datetime.fromisoformat(data["observed_at"])
    if observed.tzinfo is None or not 0 <= (now - observed).total_seconds() <= 5:
        return None
    if not isinstance(data["runtime_id"], str) or not data["runtime_id"].strip():
        return None
    for name in ("context_window", "cgroup_max_bytes", "timeout_seconds"):
        if type(data[name]) is not int or data[name] <= 0:
            return None
    for name in ("available_bytes", "cgroup_current_bytes", "ancestor_headroom_bytes"):
        if name == "ancestor_headroom_bytes" and data[name] is None:
            continue
        if type(data[name]) is not int or data[name] < 0:
            return None
    return InferenceCapacity(observed_at=observed, **{
        key: data[key] for key in (
            "runtime_id", "context_window", "available_bytes", "cgroup_max_bytes",
            "cgroup_current_bytes", "ancestor_headroom_bytes", "timeout_seconds",
        )
    })


class OllamaAdapter(ProviderAdapter):
    """Read installed and loaded model inventories without running inference."""

    def __init__(
        self,
        *,
        base_url: str = "http://localhost:11434",
        timeout_seconds: float = 10.0,
        required_models: frozenset[str] = frozenset(),
        http_get: HttpGet | None = None,
        telemetry_url: str | None = None,
        clock: Clock | None = None,
    ) -> None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._required_models = frozenset(map(normalize_model_name, required_models))
        self._http_get = http_get or _default_http_get
        self._telemetry_url = telemetry_url
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def _probe_models(self, path: str) -> dict[str, str | None] | None:
        try:
            status, body = await asyncio.wait_for(
                self._http_get(f"{self._base_url}{path}", self._timeout), timeout=self._timeout
            )
            return _model_inventory(body) if status == 200 else None
        except (asyncio.TimeoutError, OSError, ValueError, TypeError, UnicodeError):
            return None

    async def _probe_capacity(self) -> InferenceCapacity | None:
        if not self._telemetry_url:
            return None
        try:
            status, body = await asyncio.wait_for(
                self._http_get(self._telemetry_url, self._timeout), timeout=self._timeout,
            )
            if status == 200:
                return _inference_capacity(body, endpoint=self._base_url, now=self._clock())
        except (TimeoutError, OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        return None

    async def probe(self) -> ProviderState:
        installed, loaded, capacity = await asyncio.gather(
            self._probe_models("/api/tags"), self._probe_models("/api/ps"), self._probe_capacity(),
        )
        available = installed is not None and self._required_models <= installed.keys()
        observed_at = self._clock()
        if capacity is not None and (observed_at - capacity.observed_at).total_seconds() > 5:
            capacity = None
        return ProviderState(
            provider="ollama",
            availability=ProviderAvailability(
                available=available,
                observed_at=observed_at,
                reason=None if available else UnavailabilityReason.PROVIDER_ERROR,
            ),
            observed_at=observed_at,
            installed_models=None if installed is None else frozenset(installed),
            loaded_models=None if loaded is None else frozenset(loaded),
            installed_digests=tuple((name, digest) for name, digest in (installed or {}).items() if digest),
            inference_capacity=capacity,
        )
