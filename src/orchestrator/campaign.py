"""Post-merge and release test campaigns.

A campaign replays the project's own configured commands on one exact commit,
outside any WorkItem. Nothing here chooses a test, launches a worker or changes
Git: commands come from the project configuration, evidence goes to the same
``ValidationStore`` as QA, under a per-stage synthetic project id.

A recorded PASS is reused only for the same stage, command definition and
commit; a release campaign also refuses one older than
``RELEASE_RESULT_MAX_AGE``. A required command with no usable PASS keeps the
campaign from passing.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Sequence

from orchestrator.internal_qa_engine import working_tree_changed_files
from orchestrator.project_config import ProjectConfig
from orchestrator.validation import (
    DeliveryStage,
    QualityGateRunner,
    ValidationCommand,
    ValidationResult,
    ValidationStatus,
    ValidationStore,
    output_tail,
)

Clock = Callable[[], datetime]

#: An emulator, a device or an external service drifts without a commit: a
#: release never relies on a PASS older than this.
RELEASE_RESULT_MAX_AGE = timedelta(hours=24)

#: Not a ``ValidationStatus``: no usable evidence for this commit.
MISSING = "missing"
EXPIRED = "expired"

_OUTPUT_TAIL_CHARS = 1200


@dataclass(frozen=True, slots=True)
class CampaignCommandOutcome:
    """``status`` is a ``ValidationStatus`` value, ``missing`` or ``expired``.
    ``skipped`` means the command was interrupted before it could finish."""

    command_id: str
    required: bool
    status: str
    reused: bool = False
    finished_at: str | None = None
    duration_ms: int | None = None
    exit_code: int | None = None
    output: str = ""


@dataclass(frozen=True, slots=True)
class CampaignReport:
    """``problem`` says why a campaign could not be run or completed; a report
    carrying one never passes."""

    stage: str
    head_sha: str | None
    passed: bool
    commands: tuple[CampaignCommandOutcome, ...] = ()
    problem: str | None = None

    @property
    def executed(self) -> tuple[CampaignCommandOutcome, ...]:
        return tuple(c for c in self.commands if not c.reused and c.status not in (MISSING, EXPIRED))


def campaign_commands(config: ProjectConfig, stage: DeliveryStage) -> tuple[ValidationCommand, ...]:
    """``post_merge`` replays its own commands. ``release`` is the complete
    campaign: every configured command, so that nothing mandatory is assumed
    from another commit."""
    if stage is DeliveryStage.POST_MERGE:
        return config.post_merge_commands
    if stage is DeliveryStage.RELEASE:
        return (*config.qa_commands, *config.post_merge_commands, *config.release_commands)
    raise ValueError("the workitem stage is run by the engine's QA phase, not as a campaign")


def workspace_drift(workspace: str | Path, head_sha: str) -> tuple[str, ...]:
    """Files making the live workspace differ from ``head_sha``: the QA phase's
    own comparison, ignoring the same Ralph bookkeeping."""
    return tuple(
        f for f in working_tree_changed_files(Path(workspace), head_sha) if not f.startswith(".ralph/")
    )


def _campaign_id(project_id: str, stage: DeliveryStage) -> str:
    return f"{project_id}:campaign:{stage.value}"


def _outcome(command: ValidationCommand, result: ValidationResult, *, reused: bool) -> CampaignCommandOutcome:
    output = (
        "" if result.status is ValidationStatus.PASSED
        else output_tail(result.stdout, result.stderr, _OUTPUT_TAIL_CHARS)
    )
    return CampaignCommandOutcome(
        command_id=command.validation_id, required=command.required, status=result.status.value,
        reused=reused, finished_at=result.finished_at.isoformat(), duration_ms=result.duration_ms,
        exit_code=result.exit_code, output=output,
    )


def _recorded(
    store: ValidationStore | None, campaign_id: str, command: ValidationCommand,
    stage: DeliveryStage, head_sha: str | None, now: datetime,
) -> CampaignCommandOutcome:
    result = (
        store.latest_result(campaign_id, command, head_sha)
        if store is not None and head_sha is not None else None
    )
    if result is None:
        return CampaignCommandOutcome(command.validation_id, command.required, MISSING)
    outcome = _outcome(command, result, reused=True)
    if stage is DeliveryStage.RELEASE and now - result.finished_at > RELEASE_RESULT_MAX_AGE:
        return replace(outcome, status=EXPIRED)
    return outcome


def _report(
    stage: DeliveryStage, head_sha: str | None, outcomes: Sequence[CampaignCommandOutcome],
    problem: str | None = None,
) -> CampaignReport:
    required = [o for o in outcomes if o.required]
    passed = (
        problem is None
        and head_sha is not None
        and all(o.status == ValidationStatus.PASSED.value for o in required)
        # "Nothing mandatory was played" is never a release.
        and (bool(required) or stage is not DeliveryStage.RELEASE)
    )
    return CampaignReport(stage.value, head_sha, passed, tuple(outcomes), problem)


def evaluate_campaign(
    store: ValidationStore | None, *, project_id: str, stage: DeliveryStage,
    commands: Sequence[ValidationCommand], head_sha: str | None, now: datetime,
) -> CampaignReport:
    """Read-only: what the persisted evidence says about this commit."""
    campaign_id = _campaign_id(project_id, stage)
    return _report(
        stage, head_sha, [_recorded(store, campaign_id, c, stage, head_sha, now) for c in commands],
    )


async def run_campaign(
    store: ValidationStore, *, project_id: str, mvp_id: str, stage: DeliveryStage,
    commands: Sequence[ValidationCommand], workspace: str | Path, head_sha: str,
    rerun: bool = False, only_unrecorded: bool = False,
    on_command: Callable[[str, CampaignCommandOutcome | None], None] | None = None,
    clock: Clock | None = None,
    tmp_base: Path | None = None,
) -> CampaignReport:
    """Plays what has no usable PASS for ``head_sha``, in configured order.

    ``rerun`` replays everything. ``only_unrecorded`` (the automatic post-merge
    trigger) plays a command once per commit: a recorded failure is reported,
    never replayed on its own; an interrupted command is. ``on_command(id, None)`` announces a start,
    ``on_command(id, outcome)`` an end or a reuse.

    Each result is persisted as soon as it is known, so an interrupted campaign
    resumes with what is left. An interrupted command is recorded as
    ``skipped``: it never leaves an older PASS standing in for it."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    runner = QualityGateRunner(store, clock=clock, tmp_base=tmp_base)
    campaign_id = _campaign_id(project_id, stage)
    outcomes: list[CampaignCommandOutcome] = []
    problem: str | None = None

    def persist(run_id: str, command: ValidationCommand, result: ValidationResult) -> None:
        store.record_manifest(run_id, campaign_id, (command,))
        store.record_result(run_id, campaign_id, result, mvp_id=mvp_id, git_sha=head_sha)

    for command in commands:
        known = _recorded(store, campaign_id, command, stage, head_sha, clock())
        if problem is not None:
            outcomes.append(known)
            continue
        reusable = (
            known.status not in (MISSING, ValidationStatus.SKIPPED.value) if only_unrecorded
            else known.status == ValidationStatus.PASSED.value
        )
        if reusable and not rerun:
            outcomes.append(known)
            if on_command is not None:
                on_command(command.validation_id, known)
            continue
        drift = workspace_drift(workspace, head_sha)
        if drift:
            problem = f"the workspace differs from {head_sha}: {list(drift)!r}"
            outcomes.append(known)
            continue

        run_id = uuid.uuid4().hex
        started_at = clock()

        def unusable(reason: str) -> ValidationResult:
            return ValidationResult(
                validation_run_id=run_id, validation_id=command.validation_id, kind=command.kind,
                required=command.required, argv=command.argv, status=ValidationStatus.ERROR,
                started_at=started_at, finished_at=clock(), stderr=reason, git_sha=head_sha,
            )

        if on_command is not None:
            on_command(command.validation_id, None)
        try:
            result = await runner.run_command(run_id, command, Path(workspace), project_id=project_id)
        except asyncio.CancelledError as exc:
            interrupted = runner.interrupted_result(run_id, command, exc, started_at=started_at)
            persist(run_id, command, replace(interrupted, git_sha=head_sha))
            raise
        except OSError as exc:
            result = unusable(f"could not run the command: {exc}")
        drift = workspace_drift(workspace, head_sha)
        if drift:
            result = unusable(f"the workspace changed while the command ran: {list(drift)!r}")
            problem = result.stderr
        persist(run_id, command, result)
        outcome = _outcome(command, result, reused=False)
        outcomes.append(outcome)
        if on_command is not None:
            on_command(command.validation_id, outcome)

    return _report(stage, head_sha, outcomes, problem)
