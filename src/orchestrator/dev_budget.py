"""Time budget of one development execution (DEV A, DEV FIX, DEV B).

``timeout_seconds`` is the initial budget. When it is about to expire,
``extension_seconds`` may be granted, at most ``max_extensions`` times, only
if new evidence of progress appeared during the last ``extension_seconds``
(see :mod:`orchestrator.progress_evidence`). ``max_extensions: 0`` disables
extensions: the initial budget is then a hard limit.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Mapping

#: Silence window of a Ralph execution; only armed above this budget.
INACTIVITY_TIMEOUT_SECONDS = 360
MIN_EXTENSION_SECONDS = 60
MAX_CEILING_SECONDS = 6 * 3600


@dataclass(frozen=True, slots=True)
class DevBudget:
    timeout_seconds: int = 900
    extension_seconds: int = 300
    max_extensions: int = 2

    def __post_init__(self) -> None:
        for name, minimum in (
            ("timeout_seconds", 1), ("extension_seconds", MIN_EXTENSION_SECONDS), ("max_extensions", 0),
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
                raise ValueError(f"{name} must be an integer of at least {minimum}, got {value!r}")
        if self.ceiling_seconds > MAX_CEILING_SECONDS:
            raise ValueError(
                f"the absolute ceiling ({self.ceiling_seconds}s) must not exceed {MAX_CEILING_SECONDS}s"
            )
        if self.max_extensions and self.timeout_seconds <= INACTIVITY_TIMEOUT_SECONDS:
            raise ValueError(
                f"timeout_seconds must be above {INACTIVITY_TIMEOUT_SECONDS} (the inactivity window) "
                "when extensions are enabled; set max_extensions: 0 for a shorter budget"
            )

    @property
    def ceiling_seconds(self) -> int:
        """Absolute limit of one execution, extensions included."""
        return self.timeout_seconds + self.extension_seconds * self.max_extensions

    def describe(self) -> str:
        if not self.max_extensions:
            return f"{self.timeout_seconds}s, extensions disabled"
        return (
            f"{self.timeout_seconds}s, up to {self.max_extensions} x {self.extension_seconds}s "
            f"on new progress evidence (ceiling {self.ceiling_seconds}s)"
        )


def parse_dev_budget(data: Any) -> DevBudget:
    """Builds a :class:`DevBudget` from a configuration mapping. Omitted keys
    take their default; anything unknown or invalid raises ``ValueError``."""
    if not isinstance(data, Mapping):
        raise ValueError("dev_budget must be a mapping")
    allowed = {field.name for field in fields(DevBudget)}
    unknown = sorted(str(key) for key in data if key not in allowed)
    if unknown:
        raise ValueError(f"unknown field(s) {unknown!r} — allowed: {sorted(allowed)!r}")
    return DevBudget(**data)
