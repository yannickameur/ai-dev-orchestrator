"""``EngineEvent`` — the public, live-progress event DTO (P18).

This module exists purely to hold this one dataclass, with zero
dependency on either ``orchestrator.engine`` (the public façade) or
``orchestrator.mvp_manager`` (which produces the DEV A/DEV B/DEV FIX/
QA/Git facts an event describes). ``orchestrator.engine`` already
depends on ``orchestrator.project_runtime``/``orchestrator.mvp_manager``
(never the reverse) — if ``EngineEvent`` stayed defined in
``orchestrator.engine``, ``mvp_manager.py`` constructing one to hand to
an ``on_event`` callback would need to import the façade, closing an
import cycle. A neutral, dependency-free module avoids that without an
emitter/indirection layer (REUSE FIRST/KISS): both sides import this
one module directly.

``orchestrator.engine`` re-exports ``EngineEvent`` unchanged, so
``from orchestrator.engine import EngineEvent`` (the historical/public
import path) keeps working exactly as before — this module's own path
is an implementation detail, never a second public contract. There is
only ever one ``EngineEvent`` type.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class EngineEvent:
    """The smallest structured event contract a live consumer needs
    (P18, ROADMAP.md). See ``ROADMAP.md`` for the full, approved
    event catalog and DTO field provenance rules.

    ``kind`` is one of ``"work_item.<status>"`` (the coarse event this
    project has always produced, still the only thing
    ``RunResult.events`` ever contains) or a finer
    ``"dev_a.<status>"``/``"dev_b.<status>"``/``"dev_fix.<status>"``/
    ``"qa.<status>"``/``"git.<status>"``/``"run.<status>"`` value
    (P18-02/P18-03) — delivered live via
    ``OrchestratorEngine.run(on_event=...)``, never accumulated into
    ``RunResult``.

    Every field below ``payload`` is optional, ``None`` when genuinely
    unknown at the time this event is built — never fabricated, never
    deduced by a caller from ``worker_id`` alone. ``model``/
    ``reasoning_effort`` come from the real ``ExecutionRequest``/
    ``ExecutionResult`` this execution actually ran with;
    ``profile_id``/``quality_tier`` come from the ``Worker``'s own
    resolved ``ExecutionProfile`` at the exact moment of selection —
    today, since Adaptive Execution is not wired into production
    (``ROADMAP.md``, P18), this is always the worker's
    ``default_profile_id`` profile, never a value Adaptive Execution
    would have chosen.
    """

    kind: str
    timestamp: str
    project_id: str
    mvp_id: str
    #: ``None`` for a project-level fact (a test campaign).
    work_item_id: str | None
    payload: dict[str, Any]

    execution_id: str | None = None
    phase: str | None = None
    status: str | None = None
    worker_id: str | None = None
    worker_display_name: str | None = None
    provider: str | None = None
    backend: str | None = None
    profile_id: str | None = None
    model: str | None = None
    quality_tier: str | None = None
    reasoning_effort: str | None = None
    commit_sha: str | None = None


@dataclass(frozen=True, slots=True)
class FailureDiagnostic:
    """Typed, public facts explaining one failed development execution
    (P21-02), delivered via ``RunResult.diagnostics`` so a non-live caller
    (``aido run`` without a live renderer) learns what happened through
    the engine API alone, never by reading stores, stdout or Git.

    Every field is a fact the engine actually observed, ``None`` when
    unknown — never deduced. ``business_verdict`` is only ever read from
    the worker's own terminal business events (``"absent"`` when neither
    completed nor failed was emitted); ``exit_code`` never influences it.
    ``ralph_termination_reason``/``ralph_iterations`` come only from a
    readable ``loop.terminate`` event. Nothing here ever asserts that a
    provider/backend itself failed: only what Ralph and the process
    reported.
    """

    work_item_id: str
    phase: str
    execution_id: str
    worker_id: str
    worker_display_name: str | None
    provider: str
    backend: str
    profile_id: str | None
    model: str | None
    execution_status: str
    exit_code: int | None
    business_verdict: str  # "absent" | "completed" | "failed"
    ralph_termination_reason: str | None
    ralph_iterations: int | None
    last_output: str | None
    last_output_stream: str | None
    summary: str
    next_action: str
    #: Observational ``execution.output`` deliveries that raised in the
    #: caller's callback (bounded count/message) — display problems only,
    #: never a worker/QA/Git verdict.
    output_delivery_failures: int = 0
    last_output_delivery_error: str | None = None
    #: "inactivity" or "timeout" for an interrupted subprocess; None
    #: for legacy or non-interrupted results. No schema migration required.
    interruption_reason: str | None = None
    #: A later execution of the same WorkItem succeeded during this run: the
    #: stop was an interruption that was resumed, not an open failure.
    recovered: bool = False


@dataclass(frozen=True, slots=True)
class CheckDiagnostic:
    """One QA command that kept a WorkItem from passing, delivered via
    ``RunResult.check_diagnostics``. ``output_tail`` is data observed from the
    project's own command, never an instruction."""

    work_item_id: str
    command_id: str
    #: ``failed``, ``error`` or ``timeout``.
    status: str
    duration_ms: int
    exit_code: int | None
    output_tail: str
    #: The WorkItem passed later in the same run.
    recovered: bool = False
