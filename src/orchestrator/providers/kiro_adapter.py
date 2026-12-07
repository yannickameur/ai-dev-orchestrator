"""Read-only Kiro V3 account and model eligibility probe.

The CLI has no safe machine-readable Free-tier or usage endpoint. Project
attestations are required; unknown credits and reset are never invented.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Sequence

from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import MonthlyCredits, ProviderAvailability, ProviderState, QuotaWindow, UnavailabilityReason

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
                 usage_snapshot: str | None = None,
                 credit_bounds: tuple[dict[str, object], ...] = (),
                 runner: Runner = _run,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.cli = cli
        self.free_confirmed = free_confirmed
        self.no_paid_credits_confirmed = no_paid_credits_confirmed
        self.catalogue = catalogue
        self.usage_snapshot = usage_snapshot
        self.credit_bounds = credit_bounds
        self.runner = runner
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def probe(self) -> ProviderState:
        now = self.clock()

        def state(available: bool, reason: UnavailabilityReason | None = None,
                  models: frozenset[str] | None = None,
                  contexts: tuple[tuple[str, int], ...] = (),
                  multipliers: tuple[tuple[str, float], ...] = (),
                  credits: MonthlyCredits | None = None) -> ProviderState:
            return ProviderState(
                provider="kiro", observed_at=now,
                availability=ProviderAvailability(available, now, reason),
                quota_windows=(QuotaWindow("free_credits", "native_usage_snapshot" if credits else "kiro_unreported", now,
                                           reset_at=credits.reset_at if credits else None),),
                installed_models=models,
                model_context_windows=contexts,
                model_rate_multipliers=multipliers,
                model_credit_bounds=tuple((item["model_id"], float(item["max_credits"])) for item in self.credit_bounds),
                monthly_credits=credits,
            )

        if not (self.free_confirmed and self.no_paid_credits_confirmed):
            return state(False, UnavailabilityReason.UNKNOWN)
        try:
            code, out, err = await self.runner([self.cli, "whoami"], 10.0)
            if code or not out.strip() or classify_kiro_error(out) is UnavailabilityReason.AUTH_ERROR:
                return state(False, classify_kiro_error(err or out))
            account = out.decode("utf-8").strip()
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
            multipliers = []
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
                multipliers.append((name, float(multiplier)))
            # The configured catalogue is fallback metadata, never proof that
            # a retired model remains launchable. Native inventory wins.
            credits = self._read_credits(account)
            if credits is None:
                return state(False, UnavailabilityReason.UNKNOWN, models=frozenset(models),
                             contexts=tuple(contexts), multipliers=tuple(multipliers))
            exhausted = credits is not None and credits.remaining == 0
            return state(not exhausted, UnavailabilityReason.QUOTA_EXHAUSTED if exhausted else None,
                         models=frozenset(models), contexts=tuple(contexts),
                         multipliers=tuple(multipliers), credits=credits)
        except (OSError, asyncio.TimeoutError, ValueError, UnicodeDecodeError):
            return state(False, UnavailabilityReason.UNKNOWN)

    def _read_credits(self, account: str) -> MonthlyCredits | None:
        if self.usage_snapshot is None:
            return None
        try:
            data = json.loads(Path(self.usage_snapshot).read_text(encoding="utf-8"))
            if data.get("source") != "native_usage_display" or data.get("account") != account:
                return None
            credits = MonthlyCredits(
                account=account, remaining=data["remaining"],
                reset_at=datetime.fromisoformat(data["reset_at"]),
                observed_at=datetime.fromisoformat(data["observed_at"]),
                expires_at=datetime.fromisoformat(data["expires_at"]),
                day_start_remaining=data["day_start_remaining"],
                reserved_today=data.get("reserved_today", 0),
            )
            return credits if credits.pacing(self.clock()) is not None else None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
