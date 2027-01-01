"""WorkerHealth — WI-SANTE-05 pause rules for workers that repeatedly fail.

All tests are offline: an injectable, advanceable clock and a tmp_path
sqlite database — no provider, no network, no user home directory.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest

from orchestrator.stop_cause import StopCause
from orchestrator.worker_health import (
    COUNTING_CAUSES,
    WorkerHealth,
    WorkerPauseState,
    _default_db_path,
)

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
W1, W2, W3, W4 = "wi-alpha", "wi-beta", "wi-gamma", "wi-delta"
W5, W6 = "wi-epsilon", "wi-zeta"


class _AdvanceableClock:
    """Clock the test can move forward at will."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def _health(tmp_path) -> WorkerHealth:
    return WorkerHealth(tmp_path / "worker_health.sqlite", clock=_AdvanceableClock(NOW))


@pytest.fixture
def health(tmp_path):
    store = _health(tmp_path)
    try:
        yield store
    finally:
        store.close()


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


def test_inactivity_only_counts_with_evidence_of_no_output(health) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY, produced_output=True)
    health.record_failure("alice", W3, StopCause.INACTIVITY)
    assert _pause_state(health).failed_work_items == ((W1, "technical_error"),)

    health.record_failure("alice", W3, StopCause.INACTIVITY, produced_output=False)
    assert _pause_state(health).failed_work_items == (
        (W1, "technical_error"), (W3, "inactivity"),
    )


def test_technical_error_and_inactivity_count(health) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY, produced_output=False)
    state = _pause_state(health)
    assert state.tier == 0
    assert state.paused is False
    assert state.failed_work_items == (
        (W1, StopCause.TECHNICAL_ERROR.value),
        (W2, StopCause.INACTIVITY.value),
    )


def test_different_causes_on_same_workitem_count_once(health) -> None:
    # Several failures on the same WorkItem count once, whatever their
    # counting causes are.
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W1, StopCause.INACTIVITY, produced_output=False)
    state = _pause_state(health)
    assert state.tier == 0
    assert state.paused is False
    assert state.failed_work_items == ((W1, StopCause.TECHNICAL_ERROR.value),)


def test_three_distinct_workitem_failures_pause_one_hour(health, caplog) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY, produced_output=False)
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
    assert "alice paused" in caplog.text
    assert state.pause_until.isoformat() in caplog.text
    assert f"technical_error on {W3}" in caplog.text

    health.record_failure("alice", W4, StopCause.TECHNICAL_ERROR)
    assert _pause_state(health) == state


def test_multiple_failures_on_same_workitem_count_once(health) -> None:
    for _ in range(5):
        health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY, produced_output=False)

    state = _pause_state(health)
    assert state.tier == 0  # only two distinct work items
    assert state.paused is False
    assert state.failed_work_items == (
        (W1, StopCause.TECHNICAL_ERROR.value),
        (W2, StopCause.INACTIVITY.value),
    )


def test_non_counting_causes_never_count_or_reset(health) -> None:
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


def test_success_resets_tier_and_counter(health) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.INACTIVITY, produced_output=False)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    health._clock.now = NOW + timedelta(hours=1)
    assert _pause_state(health).tier == 1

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


def test_after_one_hour_pause_single_failure_escalates_to_24h(health) -> None:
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
    health.record_failure("alice", W4, StopCause.INACTIVITY, produced_output=False)
    state = _pause_state(health)
    assert state.tier == 2
    assert state.paused is True
    assert state.pause_until == NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24)


def test_previously_counted_workitem_does_not_escalate_after_pause(health) -> None:
    for item in (W1, W2, W3):
        health.record_failure("alice", item, StopCause.TECHNICAL_ERROR)
    health._clock.now = NOW + timedelta(hours=1)
    expired = _pause_state(health)
    assert not expired.paused

    health.record_failure("alice", W1, StopCause.INACTIVITY, produced_output=False)
    assert _pause_state(health) == expired


def test_tier_2_escalates_to_7_days(health) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    health._clock.now = NOW + timedelta(hours=1, seconds=1)
    health.record_failure("alice", W4, StopCause.TECHNICAL_ERROR)  # tier 2
    health._clock.now = NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1)
    health.record_failure("alice", W5, StopCause.TECHNICAL_ERROR)  # tier 3

    state = _pause_state(health)
    assert state.tier == 3
    assert state.paused is True
    assert state.pause_until == NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1) + timedelta(days=7)


def test_tier_3_escalates_to_out_of_service_no_end_date(health) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    health._clock.now = NOW + timedelta(hours=1, seconds=1)
    health.record_failure("alice", W4, StopCause.TECHNICAL_ERROR)  # tier 2
    health._clock.now = NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1)
    health.record_failure("alice", W5, StopCause.TECHNICAL_ERROR)  # tier 3
    health._clock.now = (
        NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1) + timedelta(days=7, seconds=1)
    )
    health.record_failure("alice", W6, StopCause.TECHNICAL_ERROR)  # tier 4

    state = _pause_state(health)
    assert state.tier == 4
    assert state.paused is True
    assert state.out_of_service is True
    assert state.pause_until is None  # no end date
    health._clock.now += timedelta(days=30)
    assert _pause_state(health) == state


# -----------------------------------------------------------------------
# reactivation
# -----------------------------------------------------------------------


def test_reactivate_resets_tier_and_counter_with_mandatory_reason(health) -> None:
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


def test_reactivate_requires_non_empty_reason(health) -> None:
    with pytest.raises(ValueError, match="non-empty reason"):
        health.reactivate("alice", "")
    with pytest.raises(ValueError, match="non-empty reason"):
        health.reactivate("alice", "   ")
    with pytest.raises(ValueError, match="non-empty reason"):
        health.reactivate("alice", None)  # type: ignore[arg-type]


def test_reactivation_does_not_log_free_form_reason(health, caplog) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    with caplog.at_level(logging.INFO):
        health.reactivate("alice", "example sensitive operator note")
    assert "alice reactivated" in caplog.text
    assert "example sensitive operator note" not in caplog.text
    assert not _pause_state(health).failed_work_items


# -----------------------------------------------------------------------
# queries
# -----------------------------------------------------------------------


def test_unknown_worker_is_not_paused(health) -> None:
    state = _pause_state(health, "nobody")
    assert state.tier == 0
    assert state.paused is False
    assert state.out_of_service is False
    assert state.failed_work_items == ()


def test_pause_state_is_secret_free_and_immutable(health) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    state = _pause_state(health)
    assert isinstance(state, WorkerPauseState)
    with pytest.raises(AttributeError):
        state.tier = 9  # frozen


# -----------------------------------------------------------------------
# persistence
# -----------------------------------------------------------------------


def test_default_database_is_shared_between_projects(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("orchestrator.worker_health._default_db_path", _default_db_path)
    for project in ("alpha", "beta", "gamma"):
        workspace = tmp_path / project
        workspace.mkdir()
        monkeypatch.chdir(workspace)
        health = WorkerHealth(clock=_AdvanceableClock(NOW))
        try:
            health.record_failure("alice", f"{project}/{W1}", StopCause.TECHNICAL_ERROR)
            if project == "gamma":
                assert health.pause_state("alice").paused
        finally:
            health.close()


def test_shared_database_serializes_read_and_update(tmp_path) -> None:
    db = tmp_path / "worker_health.sqlite"
    health = _health(tmp_path)
    try:
        health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
        writing = Event()

        def record_other_project_failure() -> None:
            other = WorkerHealth(db, clock=_AdvanceableClock(NOW))
            try:
                def observe_write(sql: str) -> None:
                    if not sql.startswith("SELECT"):
                        writing.set()

                other._conn.set_trace_callback(observe_write)
                other.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
            finally:
                other.close()

        writer = sqlite3.connect(db)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                with writer:
                    writer.execute("BEGIN IMMEDIATE")
                    other_result = pool.submit(record_other_project_failure)
                    assert writing.wait(timeout=3)
                    writer.execute(
                        "UPDATE worker_health SET failed_work_items = ? WHERE worker_id = 'alice'",
                        (json.dumps([(W1, "technical_error"), (W2, "inactivity")]),),
                    )
                other_result.result(timeout=3)
        finally:
            writer.close()

        assert health.pause_state("alice").failed_work_items == (
            (W1, "technical_error"), (W2, "inactivity"), (W3, "technical_error"),
        )
        assert health.pause_state("alice").paused
    finally:
        health.close()


def test_state_survives_reinstantiation_on_same_db(tmp_path, health) -> None:
    health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
    health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
    health.close()

    again = _health(tmp_path)
    try:
        state = again.pause_state("alice")
        assert state.tier == 1
        assert state.paused is True
        assert state.pause_until == NOW + timedelta(hours=1)
        assert state.failed_work_items == tuple(
            (item, "technical_error") for item in (W1, W2, W3)
        )
    finally:
        again.close()


@pytest.mark.parametrize("outcome", ["failure", "success", "reactivation"])
def test_internal_write_error_leaves_saved_state_intact(tmp_path, caplog, outcome) -> None:
    health = _health(tmp_path)
    try:
        health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
        health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
        saved = health.pause_state("alice")

        def block_writes(action, *_args):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        health._conn.set_authorizer(block_writes)
        if outcome == "failure":
            health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
        elif outcome == "success":
            health.record_success("alice")
        else:
            health.reactivate("alice", "operator check")
        assert health.pause_state("alice").failed_work_items == ()
        assert "no worker will be paused" in caplog.text
        assert "alice paused" not in caplog.text

        other = _health(tmp_path)
        try:
            assert other.pause_state("alice") == saved
        finally:
            other.close()
    finally:
        health.close()


# -----------------------------------------------------------------------
# read-only snapshot (pause_state_for): never creates or writes a file
# ----------------------------------------------------------------------


def test_pause_state_for_missing_database_creates_nothing(tmp_path) -> None:
    """An absent database means "not paused" and must not be created by a read."""
    missing = tmp_path / "worker_health.sqlite"
    assert not missing.exists()
    state = WorkerHealth.pause_state_for("alice", db_path=missing)
    assert state.tier == 0
    assert state.paused is False
    assert state.out_of_service is False
    assert state.pause_until is None
    assert state.failed_work_items == ()
    assert not missing.exists()


@pytest.mark.parametrize("filename", ["worker_health.sqlite", "health #1?mode=rw.sqlite"])
def test_pause_state_for_reads_without_writing(tmp_path, filename) -> None:
    """A read-only snapshot reflects a real pause and leaves the file untouched."""
    db = tmp_path / filename
    assert not db.exists()
    state = WorkerHealth.pause_state_for("alice", db_path=db)
    assert state.paused is False
    assert not db.exists()

    health = WorkerHealth(db, clock=_AdvanceableClock(NOW))
    try:
        for item in (W1, W2, W3):
            health.record_failure("alice", item, StopCause.TECHNICAL_ERROR)
    finally:
        health.close()
    assert db.exists()
    before = db.read_bytes()

    read_clock = _AdvanceableClock(NOW)
    state = WorkerHealth.pause_state_for("alice", db_path=db, clock=read_clock)
    assert state.tier == 1
    assert state.paused is True
    assert state.out_of_service is False
    assert state.pause_until == NOW + timedelta(hours=1)
    assert state.failed_work_items == (
        (W1, "technical_error"), (W2, "technical_error"), (W3, "technical_error"),
    )
    assert db.read_bytes() == before  # the read wrote nothing


def test_pause_state_for_out_of_service_has_no_end_date(tmp_path) -> None:
    db = tmp_path / "worker_health.sqlite"
    clock = _AdvanceableClock(NOW)
    health = WorkerHealth(db, clock=clock)
    try:
        health.record_failure("alice", W1, StopCause.TECHNICAL_ERROR)
        health.record_failure("alice", W2, StopCause.TECHNICAL_ERROR)
        health.record_failure("alice", W3, StopCause.TECHNICAL_ERROR)
        clock.now = NOW + timedelta(hours=1, seconds=1)
        health.record_failure("alice", W4, StopCause.TECHNICAL_ERROR)  # tier 2
        clock.now = NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1)
        health.record_failure("alice", W5, StopCause.TECHNICAL_ERROR)  # tier 3
        clock.now = (
            NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1) + timedelta(days=7, seconds=1)
        )
        health.record_failure("alice", W6, StopCause.TECHNICAL_ERROR)  # tier 4
    finally:
        health.close()

    state = WorkerHealth.pause_state_for("alice", db_path=db)
    assert state.tier == 4
    assert state.paused is True
    assert state.out_of_service is True
    assert state.pause_until is None  # no end date


def test_pause_state_for_corrupt_database_is_not_paused(tmp_path, caplog) -> None:
    db = tmp_path / "worker_health.sqlite"
    db.write_bytes(b"not a sqlite database")
    with caplog.at_level(logging.WARNING):
        state = WorkerHealth.pause_state_for("alice", db_path=db)
    assert state.tier == 0
    assert state.paused is False
    assert state.out_of_service is False
    assert "unreadable" in caplog.text


def test_pause_state_for_does_not_recreate_database_removed_while_opening(tmp_path, monkeypatch) -> None:
    db = tmp_path / "worker_health.sqlite"
    db.touch()
    connect = sqlite3.connect

    def connect_after_removal(*args, **kwargs):
        db.unlink()
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_after_removal)

    assert not WorkerHealth.pause_state_for("alice", db_path=db).paused
    assert not db.exists()


def test_pause_state_for_refuses_a_blank_worker_id(tmp_path) -> None:
    with pytest.raises(ValueError, match="worker_id must be a non-empty string"):
        WorkerHealth.pause_state_for(" ", db_path=tmp_path / "worker_health.sqlite")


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
    with pytest.raises(ValueError, match="non-empty reason"):
        health.reactivate("alice", "")


@pytest.mark.parametrize("corruption", [
    "pause_until = 'invalid'",
    "pause_until = NULL",
    "pause_until = '2026-12-31T13:00:00'",
    "tier = 'invalid'",
    "tier = 5",
    "tier = 4",
    "failed_work_items = '{'",
    "failed_work_items = '{}'",
    "failed_work_items = '[]'",
    "tier = 0, pause_until = NULL, failed_work_items = NULL",
    "failed_work_items = '[1]'",
    "failed_work_items = '[[\"wi-alpha\", \"unexpected\"]]'",
])
def test_unreadable_row_disables_pauses_for_all_workers(tmp_path, caplog, corruption) -> None:
    health = _health(tmp_path)
    try:
        for worker in ("alice", "bob"):
            for item in (W1, W2, W3):
                health.record_failure(worker, item, StopCause.TECHNICAL_ERROR)
        conn = sqlite3.connect(tmp_path / "worker_health.sqlite")
        try:
            with conn:
                conn.execute(f"UPDATE worker_health SET {corruption} WHERE worker_id = 'alice'")
        finally:
            conn.close()

        assert not health.pause_state("bob").paused
        assert not health.pause_state("alice").paused
        health.record_failure("alice", W4, StopCause.TECHNICAL_ERROR)
        health.record_success("bob")
        health.reactivate("bob", "operator check")
        assert "unreadable" in caplog.text
        assert "no worker will be paused" in caplog.text
    finally:
        health.close()

