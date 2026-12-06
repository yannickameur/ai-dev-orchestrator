"""Read-only Kiro V3 account and model eligibility probe.

The CLI has no safe machine-readable Free-tier or usage endpoint. Project
attestations are required; unknown credits and reset are never invented.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timezone
from typing import Awaitable, Callable, Sequence

from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import ProviderAvailability, ProviderState, QuotaWindow, UnavailabilityReason

Runner = Callable[[Sequence[str], float], Awaitable[tuple[int, bytes, bytes]]]


async def _run(args: Sequence[str], timeout: float) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise
    return process.returncode, stdout, stderr


def classify_kiro_error(output: bytes | str) -> UnavailabilityReason:
    text = output.decode("utf-8", "replace") if isinstance(output, bytes) else output
    text = text.lower()
    if any(word in text for word in ("credits exhausted", "credits_exhausted", "insufficient credits", "quota exceeded", "quota_exceeded")):
        return UnavailabilityReason.QUOTA_EXHAUSTED
    if any(word in text for word in ("not authenticated", "unauthorized", "login required", "401")):
        return UnavailabilityReason.AUTH_ERROR
    if any(word in text for word in ("rate limit", "too many requests", "429")):
        return UnavailabilityReason.RATE_LIMITED
    if any(word in text for word in ("network", "connection", "timeout", "dns")):
        return UnavailabilityReason.NETWORK_ERROR
    if any(word in text for word in ("model unavailable", "model not found", "unknown model")):
        return UnavailabilityReason.MODEL_ERROR
    return UnavailabilityReason.UNKNOWN


class KiroAdapter(ProviderAdapter):
    def __init__(self, *, cli: str = "kiro-cli", free_confirmed: bool = False,
                 no_paid_credits_confirmed: bool = False,
                 catalogue: tuple[dict[str, object], ...] = (),
                 runner: Runner = _run,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.cli = cli
        self.free_confirmed = free_confirmed
        self.no_paid_credits_confirmed = no_paid_credits_confirmed
        self.catalogue = catalogue
        self.runner = runner
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def probe(self) -> ProviderState:
        now = self.clock()

        def state(available: bool, reason: UnavailabilityReason | None = None,
                  models: frozenset[str] | None = None,
                  contexts: tuple[tuple[str, int], ...] = ()) -> ProviderState:
            return ProviderState(
                provider="kiro", observed_at=now,
                availability=ProviderAvailability(available, now, reason),
                quota_windows=(QuotaWindow("free_credits", "kiro_unreported", now),),
                installed_models=models,
                model_context_windows=contexts,
            )

        if not (self.free_confirmed and self.no_paid_credits_confirmed):
            return state(False, UnavailabilityReason.UNKNOWN)
        try:
            code, out, err = await self.runner([self.cli, "whoami"], 10.0)
            if code or not out.strip() or classify_kiro_error(out) is UnavailabilityReason.AUTH_ERROR:
                return state(False, classify_kiro_error(err or out))
            code, out, err = await self.runner(
                [self.cli, "chat", "--v3", "--list-models", "--format", "json"], 10.0,
            )
            if code:
                return state(False, classify_kiro_error(err or out))
            data = json.loads(out)
            if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                return state(False, UnavailabilityReason.UNKNOWN)
            models = set()
            contexts = []
            fallback = {item["model_id"]: item for item in self.catalogue}
            for item in data["models"]:
                if not isinstance(item, dict):
                    return state(False, UnavailabilityReason.UNKNOWN)
                name = item.get("model_id")
                reference = fallback.get(name, {}) if isinstance(name, str) else {}
                context = item.get("context_window_tokens", reference.get("context_window_tokens"))
                multiplier = item.get("rate_multiplier", reference.get("rate_multiplier"))
                if (not isinstance(name, str) or not name or not isinstance(context, int)
                        or isinstance(context, bool) or context <= 0
                        or not isinstance(multiplier, (int, float)) or isinstance(multiplier, bool)
                        or not math.isfinite(multiplier) or multiplier < 0):
                    return state(False, UnavailabilityReason.UNKNOWN)
                models.add(name)
                contexts.append((name, context))
            # The configured catalogue is fallback metadata, never proof that
            # a retired model remains launchable. Native inventory wins.
            return state(True, models=frozenset(models), contexts=tuple(contexts))
        except (OSError, asyncio.TimeoutError, ValueError, UnicodeDecodeError):
            return state(False, UnavailabilityReason.UNKNOWN)
