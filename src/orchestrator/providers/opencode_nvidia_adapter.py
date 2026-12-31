"""Read-only OpenCode/NVIDIA CLI readiness probe.

``probe`` checks CLI and key presence. ``ping`` checks model availability
with a one-token request to the NVIDIA API. Quota and pricing remain unknown.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import urllib.request
from datetime import datetime, timezone
from typing import Callable

from orchestrator.providers._blocking_probe import run_blocking_probe
from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import ProviderAvailability, ProviderState, UnavailabilityReason

_NVIDIA_CHAT_COMPLETIONS = "https://integrate.api.nvidia.com/v1/chat/completions"


class _DirectResponse(urllib.request.HTTPErrorProcessor):
    def https_response(self, request, response):
        # A redirect must never forward the Authorization header.
        return response


class OpenCodeNvidiaAdapter(ProviderAdapter):
    def __init__(
        self, *, cli: str = "opencode", clock: Callable[[], datetime] | None = None,
        ping_timeout_seconds: float = 60.0,
    ) -> None:
        self.cli = cli
        self._ping_timeout_seconds = ping_timeout_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def probe(self) -> ProviderState:
        now = self._clock()
        if shutil.which(self.cli) is None:
            reason = UnavailabilityReason.PROVIDER_ERROR
        elif not os.environ.get("NVIDIA_API_KEY"):
            reason = UnavailabilityReason.AUTH_ERROR
        else:
            reason = None
        return ProviderState(
            provider="nvidia",
            availability=ProviderAvailability(available=reason is None, observed_at=now, reason=reason),
            observed_at=now,
        )

    async def ping(self, model: str) -> bool:
        """One direct single-token sign of life for ``model`` via the NVIDIA API.

        Never launches OpenCode. Returns True only on HTTP 200 containing a
        ``choice``; False on 401, 404, any other error, an unreadable
        response, or a timeout, always without raising. The API key is sent
        in the ``Authorization`` header and never echoed in output, logs, or
        exceptions.
        """
        try:
            async with asyncio.timeout(self._ping_timeout_seconds):
                return await run_blocking_probe(lambda: self._ping_once(model))
        except Exception:
            # Transport errors may contain credentials.
            return False

    def _ping_once(self, model: str) -> bool:
        api_key = os.environ.get("NVIDIA_API_KEY")
        if not api_key:
            return False
        payload = {
            "model": model.strip().removeprefix("nvidia/"),
            "messages": [{"role": "user", "content": "Reply with OK only."}],
            "max_tokens": 1,
        }
        request = urllib.request.Request(
            _NVIDIA_CHAT_COMPLETIONS,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(_DirectResponse())
        with opener.open(request, timeout=self._ping_timeout_seconds) as response:
            if response.status != 200:
                return False
            body = json.loads(response.read())
        return (
            isinstance(body, dict)
            and isinstance(body.get("choices"), list)
            and any(isinstance(choice, dict) for choice in body["choices"])
        )
