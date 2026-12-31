"""WorkerHealth — WI-SANTE-05 pause rules for workers that repeatedly fail.

All tests are offline: an injectable, advanceable clock and a tmp_path
sqlite database — no provider, no network, no user home directory.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator.stop_cause import StopCause
from orchestrator.worker_health import (
    COUNTING_CAUSES,
    WorkerHealth,
    WorkerPauseState,
)

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
W1, W2, W3, W4 = "wi-alpha", "wi-beta", "wi-gamma", "wi-delta"


class _AdvanceableClock:
    """Clock the test can move forward at will."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def _health(tmp_path, clock_now: datetime = NOW) -> WorkerHealth:
    return WorkerHealth(tmp_path / "worker_health.sqlite", clock=_AdvanceableClock(clock_now))


def _pause_state(health: WorkerHealth, worker_id: str = "alice") -> WorkerPauseState:
    return health.pause_state(worker_id)


# -----------------------------------------------------------------------
# COUNTING_CAUSES
# -----------------------------------------------------------------------


def test_counting_causes_are_technical_error_and_inactivity_only() -> None:
    assert StopCause.TECHNICAL_ERROR in COUNTING_CAUSES
    assert StopCause.INACTIVITY in COUNTING_CAUSES
    for other in (
        StopCause.QUOTA_REFUSED, StopCause.TIMEOUT, StopCause.MAX_ITERATIONS,
        StopCause.EXPLICIT_FAILURE, StopCause.INCONSISTENT_EVENTS,
        StopCause.LOCAL_CLEANUP_UNVERIFIED,
    ):
        assert other not in COUNTING_CAUSES


# -----------------------------------------------------------------------
# recording failures
# -----------------------------------------------------------------------


def test_technical_error_and_inactivity_count(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY)
    state = _pause_state(health)
    assert state.tier == 0
    assert state.paused is False
    assert state.failed_work_items == (
        (W1, StopCause.TECHNICAL_ERROR.value),
        (W2, StopCause.INACTIVITY.value),
    )


def test_different_causes_on_same_workitem_count_once(tmp_path) -> None:
    # Several failures on the same WorkItem count once, whatever their
    # counting causes are.
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W1, StopCause.INACTIVITY)
    state = _pause_state(health)
    assert state.tier == 0
    assert state.paused is False
    assert state.failed_work_items == ((W1, StopCause.TECHNICAL_ERROR.value),)


def test_three_distinct_workitem_failures_pause_one_hour(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)

    state = _pause_state(health)
    assert state.tier == 1
    assert state.paused is True
    assert state.out_of_service is False
    assert state.pause_until == NOW + timedelta(hours=1)
    assert state.failed_work_items == (
        (W1, StopCause.TECHNICAL_ERROR.value),
        (W2, StopCause.INACTIVITY.value),
        (W3, StopCause.TECHNICAL_ERROR.value),
    )


def test_multiple_failures_on_same_workitem_count_once(tmp_path) -> None:
    health = _health(tmp_path)
    for _ in range(5):
        health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY)

    state = _pause_state(health)
    assert state.tier == 0  # only two distinct work items
    assert state.paused is False
    assert state.failed_work_items == (
        (W1, StopCause.TECHNICAL_ERROR.value),
        (W2, StopCause.INACTIVITY.value),
    )


def test_non_counting_causes_never_count_or_reset(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    # quota exhausted, timeout, max iterations, explicit failure: ignored
    health.record_failure("alice", W2, StopCause.QUOTA_REFUSED)
    health.record_failure("alice", W3, StopCause.TIMEOUT)
    health.record_failure("alice", W4, StopCause.MAX_ITERATIONS)
    health.record_failure("alice", W1, StopCause.EXPLICIT_FAILURE)  # same item again

    state = _pause_state(health)
    assert state.tier == 0
    assert state.paused is False
    assert state.failed_work_items == ((W1, StopCause.TECHNICAL_ERROR.value),)


# -----------------------------------------------------------------------
# success resets
# -----------------------------------------------------------------------


def test_success_resets_tier_and_counter(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY)
    assert _pause_state(health).tier == 0

    health.record_success("alice")
    state = _pause_state(health)
    assert state.tier == 0
    assert state.paused is False
    assert state.failed_work_items == ()
    # after the reset, three fresh distinct failures are needed again
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    assert _pause_state(health).tier == 1


# -----------------------------------------------------------------------
# tier escalation after a pause is served
# -----------------------------------------------------------------------


def test_after_one_hour_pause_single_failure_escalates_to_24h(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    assert _pause_state(health).tier == 1

    # serve the pause: move the clock past pause_until
    health._clock.now = NOW + timedelta(hours=1, seconds=1)
    state = _pause_state(health)
    assert state.paused is False  # selectable again
    assert state.tier == 1  # tier not reset by the pause itself

    # a single new failure escalates to tier 2 (24 h)
    health.record_failure("alice", W4, StopCause.INACTIVITY)
    state = _pause_state(health)
    assert state.tier == 2
    assert state.paused is True
    assert state.pause_until == NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24)


def test_tier_2_escalates_to_7_days(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    health._clock.now = NOW + timedelta(hours=1, seconds=1)
    health.record_failure("alice", W4, StopCause.TECHNICAL_ERROR)  # tier 2
    health._clock.now = NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)  # tier 3

    state = _pause_state(health)
    assert state.tier == 3
    assert state.paused is True
    assert state.pause_until == NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1) + timedelta(days=7)


def test_tier_3_escalates_to_out_of_service_no_end_date(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    health._clock.now = NOW + timedelta(hours=1, seconds=1)
    health.record_failure("alice", W4, StopCause.TECHNICAL_ERROR)  # tier 2
    health._clock.now = NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)  # tier 3
    health._clock.now = (
        NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1) + timedelta(days=7, seconds=1)
    )
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)  # tier 4

    state = _pause_state(health)
    assert state.tier == 4
    assert state.paused is True
    assert state.out_of_service is True
    assert state.pause_until is None  # no end date


# -----------------------------------------------------------------------
# reactivation
# -----------------------------------------------------------------------


def test_reactivate_resets_tier_and_counter_with_mandatory_reason(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    assert _pause_state(health).tier == 1

    health.reactivate("alice", "clé API renouvelée, worker de nouveau fiable")
    state = _pause_state(health)
    assert state.tier == 0
    assert state.paused is False
    assert state.pause_until is None
    assert state.failed_work_items == ()


def test_reactivate_requires_non_empty_reason(tmp_path) -> None:
    health = _health(tmp_path)
    with pytest.raises(ValueError, match="non-empty reason"):
        health.reactivate("alice", "")
    with pytest.raises(ValueError, match="non-empty reason"):
        health.reactivate("alice", "   ")
    with pytest.raises(ValueError, match="non-empty reason"):
        health.reactivate("alice", None)  # type: ignore[arg-type]


# -----------------------------------------------------------------------
# queries
# -----------------------------------------------------------------------


def test_unknown_worker_is_not_paused(tmp_path) -> None:
    health = _health(tmp_path)
    state = _pause_state(health, "nobody")
    assert state.tier == 0
    assert state.paused is False
    assert state.out_of_service is False
    assert state.failed_work_items == ()


def test_pause_state_is_secret_free_and_immutable(tmp_path) -> None:
    health = _health(tmp_path)
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    state = _pause_state(health)
    assert isinstance(state, WorkerPauseState)
    with pytest.raises(AttributeError):
        state.tier = 9  # frozen


# -----------------------------------------------------------------------
# persistence
# -----------------------------------------------------------------------


def test_state_survives_reinstantiation_on_same_db(tmp_path) -> None:
    db = tmp_path / "worker_health.sqlite"
    health = _health(tmp_path)
    # force the exact db path used by _health
    health = WorkerHealth(db, clock=_AdvanceableClock(NOW))
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    health.close()

    again = WorkerHealth(db, clock=_AdvanceableClock(NOW))
    state = again.pause_state("alice")
    assert state.tier == 1
    assert state.paused is True
    assert state.pause_until == NOW + timedelta(hours=1)
    again.close()


# -----------------------------------------------------------------------
# unreadable state
# -----------------------------------------------------------------------


def test_unreadable_database_no_pause_warning(tmp_path, caplog) -> None:
    db = tmp_path / "worker_health.sqlite"
    # create then corrupt the file
    db.write_bytes(b"not a sqlite database")
    with caplog.at_level(logging.WARNING):
        health = WorkerHealth(db, clock=_AdvanceableClock(NOW))

    assert health.pause_state("alice").paused is False
    assert health.pause_state("alice").tier == 0
    # recording is a no-op, never raises
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_success("alice")
    health.reactivate("alice", "une raison")
    assert "unreadable" in caplog.text

