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
- UNREADABLE STATE: an unreadable database never stops AIDO: no worker is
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
        raise ValueError(f"{field_name} must be a non-empty string")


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


class WorkerReactivationError(RuntimeError):
    """An operator-requested reactivation was refused or failed to persist."""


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
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self._db_path))
            self._conn.row_factory = sqlite3.Row
            with self._conn:
                self._conn.execute(_CREATE_TABLE_SQL)
        except (OSError, sqlite3.Error):
            self._disable_state()

    # ------------------------------------------------------------------
    # recording
    # ------------------------------------------------------------------

    def record_failure(
        self,
        worker_id: str,
        work_item_id: str,
        cause: StopCause,
        *,
        produced_output: bool | None = None,
    ) -> WorkerPauseState | None:
        """Record one failure of ``worker`` on ``work_item``.

        Only causes in :data:`COUNTING_CAUSES`` (``technical_error``,
        ``inactivity``) count. Any other cause is ignored: it never
        increments the counter and never resets it. Inactivity requires
        ``produced_output=False`` to confirm silence since launch. Failures
        arriving while paused are ignored. Use a project-qualified WorkItem
        ID so identical local IDs in different projects count separately.

        Returns the committed pause when this failure triggered one, so the
        public event describes that transition even if the state changes again.
        """
        if self._conn is None:
            return None
        if cause not in COUNTING_CAUSES:
            return None  # non-counting cause: never counts, never resets
        if cause == StopCause.INACTIVITY and produced_output is not False:
            return None
        _require_non_empty_str(worker_id, field_name="worker_id")
        _require_non_empty_str(work_item_id, field_name="work_item_id")

        try:
            with self._conn:
                # Other projects may record a result for this worker at the same time.
                self._conn.execute("BEGIN IMMEDIATE")
                state = self._load(worker_id)
                now = self._now()
                if state.tier == _OUT_OF_SERVICE_TIER:
                    return None
                if state.pause_until is not None and now < state.pause_until:
                    return None
                if any(wi == work_item_id for wi, _ in state.failed_work_items):
                    return None

                state.failed_work_items.append((work_item_id, cause.value))
                triggered_pause = state.tier > 0 or len(state.failed_work_items) >= _FAILURE_THRESHOLD
                if triggered_pause:
                    state.tier += 1
                    duration = _PAUSE_DURATION.get(state.tier)
                    state.pause_until = now + duration if duration is not None else None
                self._save(state)
        except sqlite3.Error:
            self._disable_state()
            return None

        if triggered_pause:
            logger.warning(
                "worker %s paused (tier %s, until %s) after %s on %s",
                worker_id, state.tier,
                state.pause_until.isoformat() if state.pause_until is not None else "no end date",
                cause.value, work_item_id,
            )
            return WorkerPauseState(
                worker_id=worker_id, tier=state.tier, paused=True, pause_until=state.pause_until,
                out_of_service=state.tier == _OUT_OF_SERVICE_TIER, failed_work_items=tuple(state.failed_work_items),
            )
        return None

    def record_success(self, worker_id: str) -> None:
        """Record a success for ``worker``: counter and tier reset to zero."""
        if self._reset(worker_id):
            logger.info("worker %s success: pause counter and tier reset to zero", worker_id)

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------

    def pause_state(self, worker_id: str) -> WorkerPauseState:
        """Current pause state of ``worker`` (never raises on unreadable state)."""
        state = None
        if self._conn is not None:
            try:
                state = self._load(worker_id)
            except sqlite3.Error:
                self._disable_state()
        if state is None:
            return WorkerPauseState(
                worker_id=worker_id, tier=0, paused=False, pause_until=None,
                out_of_service=False, failed_work_items=(),
            )
        out_of_service = state.tier == _OUT_OF_SERVICE_TIER
        paused = self._is_paused(state)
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

    def reactivate(self, worker_id: str, reason: str, *, require_paused: bool = False) -> None:
        """Manually put ``worker`` back in service.

        ``reason`` is mandatory. The reset is logged without the reason text.
        With ``require_paused``, check the pause in the reset transaction
        and raise if the worker is active or the reset cannot be persisted.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reactivating a worker requires a non-empty reason")
        reset = self._reset(worker_id, require_paused=require_paused)
        if reset:
            logger.info("worker %s reactivated (tier and pause counter reset to zero)", worker_id)
        elif require_paused:
            if reset is None:
                raise WorkerReactivationError(f"could not reactivate worker {worker_id!r}")
            raise WorkerReactivationError(f"worker {worker_id!r} is not paused: nothing to reactivate")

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

    def _is_paused(self, state: _WorkerHealthState) -> bool:
        now = self._now()
        return state.tier == _OUT_OF_SERVICE_TIER or (
            state.pause_until is not None and now < state.pause_until
        )

    def _disable_state(self) -> None:
        self.close()
        logger.warning("worker health state is unreadable: no worker will be paused")

    def _reset(self, worker_id: str, *, require_paused: bool = False) -> bool | None:
        _require_non_empty_str(worker_id, field_name="worker_id")
        if self._conn is None:
            return None
        try:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                state = self._load(worker_id)
                if require_paused and not self._is_paused(state):
                    return False
                return self._conn.execute(
                    "DELETE FROM worker_health WHERE worker_id = ?", (worker_id,),
                ).rowcount > 0
        except sqlite3.Error:
            self._disable_state()
            return None

    def _load(self, worker_id: str) -> _WorkerHealthState:
        assert self._conn is not None
        state = _WorkerHealthState(worker_id)
        # A corrupt row disables pauses for the whole registry.
        for row in self._conn.execute(
            "SELECT worker_id, tier, pause_until, failed_work_items FROM worker_health"
        ):
            loaded = self._decode_row(row)
            if loaded.worker_id == worker_id:
                state = loaded
        return state

    @staticmethod
    def _decode_row(row: sqlite3.Row) -> _WorkerHealthState:
        try:
            tier = row["tier"]
            if not isinstance(tier, int) or not 0 <= tier <= _OUT_OF_SERVICE_TIER:
                raise ValueError("invalid pause tier")
            until = row["pause_until"]
            pause_until = datetime.fromisoformat(until) if until is not None else None
            if tier in _PAUSE_DURATION:
                if pause_until is None or pause_until.tzinfo is None:
                    raise ValueError("missing aware pause deadline")
            elif pause_until is not None:
                raise ValueError("unexpected pause deadline")

            items = json.loads(row["failed_work_items"])
            if not isinstance(items, list) or (tier > 0 and not items):
                raise ValueError("invalid failure history")
            failures = []
            for item in items:
                if not isinstance(item, list) or len(item) != 2 or item[1] not in COUNTING_CAUSES:
                    raise ValueError("invalid WorkItem failure")
                _require_non_empty_str(item[0], field_name="work_item_id")
                failures.append((item[0], item[1]))
            return _WorkerHealthState(row["worker_id"], tier, pause_until, failures)
        except (ValueError, TypeError, RecursionError):
            raise sqlite3.DatabaseError("invalid worker health row") from None

    # ------------------------------------------------------------------
    # read-only queries (never create or write the database file)
    # ------------------------------------------------------------------

    @classmethod
    def _open_read_only(cls, db_path: str | Path, clock: Clock | None = None) -> "WorkerHealth":
        """Open an existing worker-health database read-only.

        Never creates files and never writes: the connection is read-only
        and no schema statement is ever executed. Intended for read-only
        snapshot callers (``OrchestratorEngine.workers()/status()``).
        """
        path = Path(db_path)
        health = cls.__new__(cls)
        health._clock = clock or (lambda: datetime.now(timezone.utc))
        health._db_path = path
        health._conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        health._conn.row_factory = sqlite3.Row
        return health

    @classmethod
    def pause_state_for(
        cls,
        worker_id: str,
        *,
        db_path: str | Path | None = None,
        clock: Clock | None = None,
    ) -> WorkerPauseState:
        """Read-only pause state for ``worker_id`` (no side effects).

        Never creates the database file and never writes to it: when no
        database exists yet, the worker is simply reported as not paused.
        A corrupt or unreadable database yields "not paused" (no worker is
        ever paused by an unreadable state), matching :meth:`pause_state`.
        """
        _require_non_empty_str(worker_id, field_name="worker_id")
        path = Path(db_path) if db_path is not None else _default_db_path()
        if not path.is_file():
            return WorkerPauseState(
                worker_id=worker_id, tier=0, paused=False, pause_until=None,
                out_of_service=False, failed_work_items=(),
            )
        try:
            health = cls._open_read_only(path, clock=clock)
        except (OSError, sqlite3.Error):
            logger.warning("worker health state is unreadable: no worker will be paused")
            return WorkerPauseState(
                worker_id=worker_id, tier=0, paused=False, pause_until=None,
                out_of_service=False, failed_work_items=(),
            )
        try:
            return health.pause_state(worker_id)
        finally:
            health.close()

    def _save(self, state: _WorkerHealthState) -> None:
        assert self._conn is not None
        payload = json.dumps([[wi, cause] for wi, cause in state.failed_work_items])
        pause_until = None if state.pause_until is None else state.pause_until.isoformat()
        self._conn.execute(
            "INSERT INTO worker_health "
            "(worker_id, tier, pause_until, failed_work_items, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(worker_id) DO UPDATE SET "
            "tier = excluded.tier, pause_until = excluded.pause_until, "
            "failed_work_items = excluded.failed_work_items, updated_at = excluded.updated_at",
            (
                state.worker_id, state.tier, pause_until, payload,
                self._now().isoformat(),
            ),
        )
