"""Read-only OpenCode/NVIDIA CLI readiness probe.

OpenCode does not expose quota or pricing through this integration, so both
remain unknown. The API key is checked for presence only and is never read
into provider state or probe output. The probe therefore says nothing of the
service itself: ``ping`` asks the model for one word, through the same command
as a real execution, in an empty directory.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from orchestrator.posix_subprocess import run_in_new_process_group
from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import ProviderAvailability, ProviderState, UnavailabilityReason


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
        argv = [self.cli, "run", "--format", "json", "--model", model, "Reply with OK only."]
        with tempfile.TemporaryDirectory(prefix="aido-ping-") as empty:
            try:
                _, stdout, _ = await run_in_new_process_group(argv, Path(empty), self._ping_timeout_seconds)
            except (OSError, asyncio.TimeoutError):
                return False
        # The exit code proves nothing: OpenCode can exit 0 without any answer.
        return any(_is_answer(line) for line in stdout.splitlines())


def _is_answer(line: bytes) -> bool:
    try:
        event = json.loads(line)
        return event["type"] == "text" and bool(event["part"]["text"].strip())
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
