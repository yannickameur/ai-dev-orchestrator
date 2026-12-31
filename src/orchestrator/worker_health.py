"""WorkerHealth — pause rules for workers that repeatedly fail.

This module answers exactly one question: "given a worker's recorded
execution outcomes, is it currently paused (or out of service), and at
which tier?" It never selects a worker (that is ``WorkerSelector``'s job,
WI-SANTE-06), never runs a worker, and never decides what counts as a
failure beyond the two counting causes below — callers (WI-SANTE-06,
feeding execution results) supply the cause.

Design invariants:

- COUNTING FAILURES ONLY: ``technical_error`` and ``inactivity`` (a worker
  that produced nothing since launch) count as failures. Every other stop
  cause — quota exhausted, manual stop, timeout, motivated work refusal,
  inconsistent events, unverified cleanup — never counts and never resets
  the counter (ROADMAP.md, WI-SANTE-05).
- THREE DISTINCT WORKITEMS: three failures on three different WorkItems,
  without a success between them, put the worker in a 1-hour pause. Several
  failures on the same WorkItem count once.
- TIER ESCALATION: once a pause has been served, a single new failure moves
  to the next tier: 24 hours, then 7 days, then out of service (no end
  date). A success resets counter and tier to zero at any tier.
- MANUAL REACTIVATION: an operator may put a worker back in service with a
  mandatory reason, resetting counter and tier to zero.
- PERSISTENCE: state lives in a sqlite database (stdlib) shared by all of
  the user's projects and surviving restarts. It holds the worker, the
  tier, the pause end, the counted WorkItems and causes — never a worker's
  output.
- UNREADABLE STATE: an illreadable database never stops AIDO: no worker is
  considered paused and a warning is logged.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from orchestrator.stop_cause import StopCause

Clock = Callable[[], datetime]
logger = logging.getLogger(__name__)

#: Stop causes that count as a worker failure. Anything else (quota
#: refusal, timeout, explicit business failure, ...) never counts and
#: never resets the counter.
COUNTING_CAUSES = frozenset({StopCause.TECHNICAL_ERROR, StopCause.INACTIVITY})

#: Pause duration per tier once that tier's threshold is reached.
_PAUSE_DURATION: dict[int, timedelta] = {
    1: timedelta(hours=1),
    2: timedelta(hours=24),
    3: timedelta(days=7),
}
#: A worker that reaches tier 4 is out of service with no end date.
_OUT_OF_SERVICE_TIER = 4
#: Three distinct failed WorkItems trigger the first pause.
_FAILURE_THRESHOLD = 3

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS worker_health (
    worker_id TEXT PRIMARY KEY,
    tier INTEGER NOT NULL DEFAULT 0,
    pause_until TEXT,
    failed_work_items TEXT,
    updated_at TEXT NOT NULL
)
"""


def _default_db_path() -> Path:
    """Shared, per-user state location surviving restarts."""
    return Path.home() / ".local" / "state" / "ai-dev-orchestrator" / "worker_health.sqlite"


def _require_non_empty_str(value: object, *, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")


@dataclass(frozen=True, slots=True)
class WorkerPauseState:
    """Snapshot of one worker's pause state, read-only and secret-free."""

    worker_id: str
    tier: int
    paused: bool
    pause_until: datetime | None
    out_of_service: bool
    failed_work_items: tuple[tuple[str, str], ...]


@dataclass(slots=True)
class _WorkerHealthState:
    """Mutable in-memory state for one worker (loaded/saved through sqlite)."""

    worker_id: str
    tier: int = 0
    pause_until: datetime | None = None
    #: ``(work_item_id, cause)`` pairs counted since the last reset.
    failed_work_items: list[tuple[str, str]] = field(default_factory=list)


class WorkerHealth:
    """Tracks per-worker pause state and applies the WI-SANTE-05 rules."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._db_path = Path(db_path) if db_path is not None else _default_db_path()
        self._conn: sqlite3.Connection | None = None
        self._unreadable = False
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self._db_path))
            self._conn.row_factory = sqlite3.Row
            with self._conn:
                self._conn.execute(_CREATE_TABLE_SQL)
        except (OSError, sqlite3.Error) as exc:  # pragma: no cover - defensive
            # An illreadable state must never stop AIDO: no worker is
            # paused, and a warning says so.
            self._unreadable = True
            self._conn = None
            logger.warning(
                "worker health state is unreadable at %s (%s): no worker will be paused",
                self._db_path, exc,
            )

    # ------------------------------------------------------------------
    # recording
    # ------------------------------------------------------------------

    def record_failure(
        self,
        worker_id: str,
        work_item_id: str,
        cause: StopCause,
    ) -> None:
        """Record one failure of ``worker`` on ``work_item``.

        Only causes in :data:`COUNTING_CAUSES`` (``technical_error``,
        ``inactivity``) count. Any other cause is ignored: it never
        increments the counter and never resets it. A worker currently
        paused cannot be executing, so a failure arriving while paused is
        a no-op.
        """
        if self._unreadable:
            logger.warning(
                "worker health state unreadable: failure for %s on %s not recorded", worker_id, work_item_id
            )
            return
        if cause not in COUNTING_CAUSES:
            return  # non-counting cause: never counts, never resets
        _require_non_empty_str(worker_id, field_name="worker_id")
        _require_non_empty_str(work_item_id, field_name="work_item_id")

        now = self._now()
        state = self._load(worker_id)
        if state.tier == _OUT_OF_SERVICE_TIER:
            return  # out of service: nothing changes
        if state.pause_until is not None and now < state.pause_until:
            return  # paused: the worker cannot be executing

        if state.tier == 0:
            if not any(wi == work_item_id for wi, _ in state.failed_work_items):
                state.failed_work_items.append((work_item_id, cause.value))
            distinct = {wi for wi, _ in state.failed_work_items}
            if len(distinct) >= _FAILURE_THRESHOLD:
                state.tier = 1
                state.pause_until = now + _PAUSE_DURATION[1]
                logger.warning(
                    "worker %s paused (tier 1, 1 h) after failures on %s",
                    worker_id, sorted(distinct),
                )
        elif state.tier in (1, 2, 3):
            # A pause was served: a single new failure escalates the tier.
            state.failed_work_items.append((work_item_id, cause.value))
            state.tier += 1
            if state.tier == _OUT_OF_SERVICE_TIER:
                state.pause_until = None
                logger.warning(
                    "worker %s out of service (tier 4, no end date) after failure on %s",
                    worker_id, work_item_id,
                )
            else:
                state.pause_until = now + _PAUSE_DURATION[state.tier]
                logger.warning(
                    "worker %s paused (tier %s, %s) after failure on %s",
                    worker_id, state.tier, _PAUSE_DURATION[state.tier], work_item_id,
                )
        self._save(state)

    def record_success(self, worker_id: str) -> None:
        """Record a success for ``worker``: counter and tier reset to zero."""
        if self._unreadable:
            logger.warning("worker health state unreadable: success for %s not recorded", worker_id)
            return
        _require_non_empty_str(worker_id, field_name="worker_id")
        self._save(_WorkerHealthState(worker_id=worker_id))
        logger.info("worker %s success: pause counter and tier reset to zero", worker_id)

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------

    def pause_state(self, worker_id: str) -> WorkerPauseState:
        """Current pause state of ``worker`` (never raises on unreadable state)."""
        if self._unreadable:
            logger.warning("worker health state unreadable: %s treated as not paused", worker_id)
            return WorkerPauseState(
                worker_id=worker_id, tier=0, paused=False, pause_until=None,
                out_of_service=False, failed_work_items=(),
            )
        state = self._load(worker_id)
        now = self._now()
        out_of_service = state.tier == _OUT_OF_SERVICE_TIER
        paused = out_of_service or (
            state.pause_until is not None and now < state.pause_until
        )
        return WorkerPauseState(
            worker_id=worker_id,
            tier=state.tier,
            paused=paused,
            pause_until=state.pause_until if paused else None,
            out_of_service=out_of_service,
            failed_work_items=tuple(state.failed_work_items),
        )

    # ------------------------------------------------------------------
    # operator action
    # ------------------------------------------------------------------

    def reactivate(self, worker_id: str, reason: str) -> None:
        """Manually put ``worker`` back in service.

        ``reason`` is mandatory (never a secret) and is logged. Resets the
        counter and the tier to zero.
        """
        if self._unreadable:
            logger.warning("worker health state unreadable: reactivation of %s not recorded", worker_id)
            return
        _require_non_empty_str(worker_id, field_name="worker_id")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reactivating a worker requires a non-empty reason")
        state = self._load(worker_id)
        if state.tier == 0 and state.pause_until is None and not state.failed_work_items:
            return  # already healthy: nothing to reset
        self._save(_WorkerHealthState(worker_id=worker_id))
        logger.info("worker %s reactivated (tier and pause counter reset to zero): %s", worker_id, reason)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError("WorkerHealth clock() must return a timezone-aware datetime")
        return value

    def _load(self, worker_id: str) -> _WorkerHealthState:
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT tier, pause_until, failed_work_items FROM worker_health WHERE worker_id = ?",
            (worker_id,),
        ).fetchone()
        if row is None:
            return _WorkerHealthState(worker_id=worker_id)
        try:
            raw = row["failed_work_items"]
            items = json.loads(raw) if raw else []
        except (json.JSONDecodeError, TypeError):
            items = []
        pause_until = None
        if row["pause_until"] is not None:
            pause_until = datetime.fromisoformat(row["pause_until"])
        return _WorkerHealthState(
            worker_id=worker_id,
            tier=int(row["tier"]),
            pause_until=pause_until,
            failed_work_items=[(str(it[0]), str(it[1])) for it in items],
        )

    def _save(self, state: _WorkerHealthState) -> None:
        assert self._conn is not None
        payload = json.dumps([[wi, cause] for wi, cause in state.failed_work_items])
        pause_until = None if state.pause_until is None else state.pause_until.isoformat()
        with self._conn:
            self._conn.execute(
                "DELETE FROM worker_health WHERE worker_id = ?",
                (state.worker_id,),
            )
            self._conn.execute(
                "INSERT INTO worker_health "
                "(worker_id, tier, pause_until, failed_work_items, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    state.worker_id, state.tier, pause_until, payload,
                    self._now().isoformat(),
                ),
            )
