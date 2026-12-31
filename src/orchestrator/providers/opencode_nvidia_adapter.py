"""Read-only OpenCode/NVIDIA CLI readiness probe.

OpenCode does not expose quota or pricing through this integration, so both
remain unknown. The API key is checked for presence only and is never read
into provider state or probe output. The probe therefore says nothing of the
service itself: ``ping`` asks the model for one token, directly through the
NVIDIA API (never by launching OpenCode), in an empty directory.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Callable

from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import ProviderAvailability, ProviderState, UnavailabilityReason

# NVIDIA integration endpoint (see ROADMAP.md, worker-health facts).
_NVIDIA_CHAT_COMPLETIONS = "https://integrate.api.nvidia.com/v1/chat/completions"


def _nvidia_model_id(model: str) -> str:
    """Registry model id sent to NVIDIA: without its first ``nvidia/`` prefix.

    ``nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`` becomes
    ``nvidia/nemotron-3.5-super-vl-120b-a12b``. Only the leading prefix is
    stripped; the rest of the id is sent unchanged.
    """
    name = model.strip()
    prefix = "nvidia/"
    if name.startswith(prefix):
        name = name[len(prefix):]
    return name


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
        return await asyncio.to_thread(self._ping_once, model)

    def _ping_once(self, model: str) -> bool:
        api_key = os.environ.get("NVIDIA_API_KEY")
        if not api_key:
            return False
        payload = {
            "model": _nvidia_model_id(model),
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
        try:
            with urllib.request.urlopen(request, timeout=self._ping_timeout_seconds) as response:
                if response.status != 200:
                    return False
                raw = response.read()
        except Exception:
            # Any network/timeout/HTTP error means "no sign of life": fail
            # closed for selection, never propagate (no key in any exception).
            return False
        try:
            body = json.loads(raw)
        except (ValueError, TypeError):
            return False
        return (
            isinstance(body, dict)
            and isinstance(body.get("choices"), list)
            and bool(body["choices"])
        )
