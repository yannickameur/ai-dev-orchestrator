"""NVIDIA provider adapter backed by OpenCode (backend ``opencode``).

OpenCode is AIDO's execution backend; NVIDIA is the provider reached through
it, authenticated via ``NVIDIA_API_KEY`` in the process environment. This
adapter is read-only: it only probes reachability/authentication, never runs
a worker or completes a prompt (that belongs to ``RalphExecutionEngine``).

Added deliberately and explicitly to support the ``vivi`` / ``vidia`` workers
(see ROADMAP.md, "Providers et workers"), never through generic plugin
discovery.
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone

from orchestrator.providers.adapter import ProviderAdapter, ProviderConfigError
from orchestrator.providers.contracts import (
    ProviderAvailability,
    ProviderState,
    UnavailabilityReason,
)

_NVIDIA_API_KEY_ENV = "NVIDIA_API_KEY"
_OPENCODE_BINARY = "opencode"


class NvidiaOpenCodeAdapter(ProviderAdapter):
    """Probes NVIDIA reachability through OpenCode.

    Available iff ``NVIDIA_API_KEY`` is set in the environment and the
    ``opencode`` binary is on ``PATH``. Never fabricates quota or balance
    figures: unknowns stay ``None``.
    """

    def __init__(self) -> None:
        if not os.environ.get(_NVIDIA_API_KEY_ENV):
            raise ProviderConfigError(
                f"{_NVIDIA_API_KEY_ENV} is not set in the environment"
            )
        if shutil.which(_OPENCODE_BINARY) is None:
            raise ProviderConfigError(
                f"{_OPENCODE_BINARY} binary is not on PATH"
            )

    async def probe(self) -> ProviderState:
        available = bool(
            os.environ.get(_NVIDIA_API_KEY_ENV)
            and shutil.which(_OPENCODE_BINARY) is not None
        )
        return ProviderState(
            provider="nvidia",
            availability=ProviderAvailability(
                available=available,
                observed_at=datetime.now(timezone.utc),
                reason=None if available else UnavailabilityReason.PROVIDER_ERROR,
            ),
            observed_at=datetime.now(timezone.utc),
            quota_windows=(),
            reset_credits=(),
        )
