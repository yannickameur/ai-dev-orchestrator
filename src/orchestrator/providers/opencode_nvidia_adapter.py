"""Read-only OpenCode/NVIDIA CLI readiness probe.

OpenCode does not expose quota or pricing through this integration, so both
remain unknown. The API key is checked for presence only and is never read
into provider state or probe output.
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone
from typing import Callable

from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import ProviderAvailability, ProviderState, UnavailabilityReason


class OpenCodeNvidiaAdapter(ProviderAdapter):
    def __init__(self, *, cli: str = "opencode", clock: Callable[[], datetime] | None = None) -> None:
        self.cli = cli
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def probe(self) -> ProviderState:
        now = self._clock()
        available = shutil.which(self.cli) is not None and bool(os.environ.get("NVIDIA_API_KEY"))
        return ProviderState(
            provider="nvidia",
            availability=ProviderAvailability(
                available=available, observed_at=now,
                reason=None if available else UnavailabilityReason.UNKNOWN,
            ),
            observed_at=now,
        )
