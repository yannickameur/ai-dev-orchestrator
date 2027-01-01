"""RalphExecutionEngine — runs one already-selected Worker via Ralph.

This module is the only place in the codebase that actually launches a
worker. It sits strictly downstream of :mod:`~orchestrator.worker_selector`
(which decides *which* worker, before this module ever runs) and upstream
of nothing else in this slice — no MVP/task orchestration, no GitHub PR
flow. See ROADMAP.md, Phase 1, step 9, and the Ralph spike (Git history) for the
validated Ralph behaviors this module relies on.

Pipeline (see task description): ``ExecutionRequest`` -> create an
``ExecutionRecord`` as ``RUNNING`` -> write a temporary, request-scoped
Ralph config/hats/prompt -> run ``ralph`` as a subprocess -> read back its
events -> compute a business verdict -> finalize the ``ExecutionRecord``.

Design invariants:

- This engine never chooses a worker, never falls back to a different
  provider/worker, never retries automatically, and never queries a
  provider's quota directly (that is QuotaManager's/WorkerSelector's job,
  already done before an ``ExecutionRequest`` reaches this module).
- It never calls ``claude`` or ``codex`` directly — only ``ralph``. Ralph
  itself launches the concrete backend.
- EXIT CODE != BUSINESS VERDICT (validated in the Ralph spike (Git history): a real
  run produced the ``LOOP_COMPLETE`` event, yet Ralph still reported
  ``reason=max_iterations`` and exit code 2). The verdict is derived
  exclusively from the business events named in
  ``ExecutionRequest.success_topics``/``failure_topics``; ``exit_code`` is
  preserved as audit data only, alongside the record.
- Fail-closed: if Ralph exits without producing a recognized terminal
  business event, the execution is finalized as ``FAILED`` — it is never
  finalized as ``SUCCEEDED`` just because the process exited zero or
  because ``LOOP_COMPLETE`` appeared (that promise alone is not proof of
  business success, per the spike).
- The time limit is ``timeout_seconds``. A request may also grant bounded
  extensions of it (``max_extensions``), each earned by new progress evidence
  (``progress_evidence``), never by activity alone.
- No blind retry: a timeout finalizes the execution as ``INTERRUPTED``
  (via ``ExecutionStore.mark_interrupted``) and returns normally — this
  engine does not re-launch anything itself, and does not scan for other
  ``RUNNING`` executions of the same task. Recognizing an older ``RUNNING``
  execution left over from a previous process and deciding to mark it
  ``RECOVERY_REQUIRED`` is a future reconciliation pass built on top of
  ``ExecutionStore.list_running()`` (already available since the previous
  slice) — this engine does not perform that scan itself.
- Git access is read-only: ``git rev-parse HEAD`` before and after the
  run, nothing else. No checkout, branch, worktree, add, commit, reset,
  merge, or clean. A non-git workspace yields ``None`` for both SHAs.
- The generated Ralph config/hats/prompt files live in a dedicated
  temporary directory per execution, never in the user's permanent Ralph
  configuration; that directory is removed after the run regardless of
  outcome.
- Backend/model/reasoning_effort translation is driven by
  ``Worker.backend`` (never ``Worker.provider``) through a small,
  explicit, extensible table — this is a CLI-syntax translation concern
  (how *this* backend expects ``--model``/effort flags), not a governance
  decision, and stays independent of WorkerSelector's provider-agnostic
  selection logic.
- Execution permission policy (``ExecutionPermissionMode``, P12) is owned
  by this engine instance, not per-request: one ``RalphExecutionEngine``
  is constructed with one explicit, optional ``permission_mode`` that
  applies to every execution it runs. Provider-specific flag knowledge
  for translating that generic mode into real CLI arguments belongs
  exclusively here (``_claude_code_permission_args``/
  ``_codex_permission_args``, and for Vibe a bridge-argv passthrough
  consumed by ``vibe_ralph_bridge.py``) — verified against the actually
  installed CLIs (`claude`/`codex`/`vibe --help`), never invented. If
  ``permission_mode`` is omitted (``None``), no permission-related args
  are added at all — behavior is identical to before this feature
  (whatever the backend's own ambient CLI configuration already does);
  this preserves compatibility for every existing caller that has not
  yet adopted an explicit project permission policy. An explicitly
  requested mode this engine cannot honestly represent for a given
  backend raises ``UnsupportedPermissionModeError`` before any
  subprocess is launched — never a silent downgrade/upgrade/ignore.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable, Coroutine, Iterable, Iterator, Mapping, Sequence

from orchestrator.dev_budget import INACTIVITY_TIMEOUT_SECONDS
from orchestrator.execution_policy import ExecutionPermissionMode, PermissionPolicyConflictError, resolve_permission_mode
from orchestrator.execution_store import ExecutionRecord, ExecutionStore
from orchestrator.public_output import ClaudePublicOutputFilter, public_text_from_capture
from orchestrator.local_inference import LocalAdmissionError, LocalCleanupError, LocalInferenceSupervisor
from orchestrator.exec_tmp import ExecutionTmp
from orchestrator.posix_subprocess import (
    DeadlineExtension, HeartbeatObserver, OutputObserver, SessionReport, SubprocessInactivityError,
    TimedObservation, run_in_new_process_group,
)
from orchestrator.progress_evidence import ProgressEvidence
from orchestrator.qa_protection import hash_file
from orchestrator.providers.ollama_adapter import OLLAMA_BACKEND
from orchestrator.worker_selector import Worker

Clock = Callable[[], datetime]
logger = logging.getLogger(__name__)

DEFAULT_RALPH_BINARY = "ralph"
DEFAULT_MAX_ITERATIONS = 5
_MAX_CAPTURED_OUTPUT_CHARS = 4000
_MAX_LAST_OUTPUT_CHARS = 600

_RESERVED_EVENT_TOPICS = frozenset({"task.start", "task.resume"})

# Worker.backend -> Ralph's own `backend.type` identifier. Only remapped
# where they differ; anything not listed here is passed through unchanged
# (e.g. "codex" already matches Ralph's own naming).
#
# "vibe"/"gravity" map to Ralph's own "custom" backend type deliberately:
# Ralph's hats mechanism (used by every other backend below) rejects any
# backend type it does not natively know — VERIFIED in the Vibe spike (Git history)
# §5 (`ralph doctor` reports "Unknown hat backend" for anything other than
# Ralph's fixed native list). Only Ralph's top-level, solo-mode
# `cli.backend: "custom"` accepts an arbitrary command — see
# `_SOLO_MODE_BACKENDS`/`_BACKEND_COMMANDS` below, which drive
# `_write_runtime_config`/`_build_ralph_args` to skip hats.yml entirely
# for these backends, exactly as the spike's real experiment required.
# "gravity" (P19, ROADMAP.md) reuses this exact same custom-backend
# mechanism for the `agy` CLI — never a second execution engine.
_RALPH_BACKEND_TYPE: dict[str, str] = {
    "claude_code": "claude",
    "vibe": "custom",
    "gravity": "custom",
    "opencode": "custom",
}

# Backends that must run via Ralph's solo/no-hats "custom" mechanism
# instead of the hats.yml path every native backend uses (see comment
# above). Each entry identifies the thin bridge script that translates
# Ralph's file-path-argument convention into that backend's own CLI
# invocation — never a second execution engine, never business-event
# logic of its own (Ralph's existing `.ralph/events-*.jsonl` reading is
# unchanged and unaware of this distinction).
_SOLO_MODE_BACKENDS: frozenset[str] = frozenset({"vibe", "gravity", "opencode"})
_BACKEND_COMMANDS: dict[str, Path] = {
    "vibe": Path(__file__).resolve().parent / "vibe_ralph_bridge.py",
    "gravity": Path(__file__).resolve().parent / "gravity_ralph_bridge.py",
    "opencode": Path(__file__).resolve().parent / "opencode_nvidia_ralph_bridge.py",
}


def _require_non_empty_str(value: object, *, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")


class RalphExecutionEngineError(Exception):
    """Base for RalphExecutionEngine domain errors."""


class ReservedEventTopicError(RalphExecutionEngineError):
    """Raised when a request uses a topic reserved for Ralph's own coordinator."""

    def __init__(self, topics: Sequence[str]) -> None:
        super().__init__(
            f"reserved Ralph event topic(s) cannot be used as custom events: {sorted(topics)!r}"
        )
        self.topics = tuple(topics)


class UnsupportedBackendError(RalphExecutionEngineError):
    """Raised when a Worker's backend has no known Ralph CLI-arg translation."""

    def __init__(self, backend: str) -> None:
        super().__init__(f"unsupported backend for Ralph translation: {backend!r}")


class UnsupportedProfileOptionError(RalphExecutionEngineError):
    """Raised when an ExecutionProfile option has no honest translation for a
    backend (e.g. ``reasoning_effort`` for a backend with no such CLI
    concept) — distinct from ``UnsupportedBackendError``: the backend
    itself is known, only this specific option is not representable."""

    def __init__(self, backend: str, option: str, value: str) -> None:
        super().__init__(f"{backend!r} backend does not support {option}={value!r}")
        self.backend = backend
        self.option = option
        self.backend = backend


class UnsupportedPermissionModeError(RalphExecutionEngineError):
    """Raised when a backend has no honest, verified translation for a
    requested ``ExecutionPermissionMode`` — raised before any subprocess
    is launched. Never silently ignored/downgraded/upgraded."""

    def __init__(self, backend: str, mode: ExecutionPermissionMode) -> None:
        mode_repr = mode.value if isinstance(mode, ExecutionPermissionMode) else mode
        super().__init__(
            f"{backend!r} backend has no verified translation for execution "
            f"permission mode {mode_repr!r}"
        )
        self.backend = backend
        self.mode = mode


class RalphLaunchError(RalphExecutionEngineError):
    """Raised when the ralph subprocess could not be started at all."""


class RalphTimeoutError(RalphExecutionEngineError):
    """Internal: raised when the ralph subprocess exceeds its timeout."""


class RalphInactivityError(RalphTimeoutError):
    """The worker stopped producing subprocess output."""

    def __init__(self, message: str, *, produced_output: bool | None = None) -> None:
        super().__init__(message)
        self.produced_output = produced_output


class RalphEventParseError(RalphExecutionEngineError):
    """Raised when a Ralph events JSONL line is invalid or missing required fields."""


class WorkerCommitIdentityMismatchError(RalphExecutionEngineError):
    """Raised when a commit introduced during a worker's execution (in the
    range ``git_sha_before..git_sha_after``) is not attributed — on BOTH
    author and committer — to that worker's own Git identity (see
    ``_worker_git_identity_env``). Fail-closed: detected before this
    execution can ever reach QA/merge (P13.2, see ROADMAP.md); the
    execution is finalized ``FAILED`` and this error is raised, exactly
    like ``RalphEventParseError``. Never auto-corrected or used to rewrite
    the offending commit — the engine only ever reports this."""

    def __init__(
        self,
        *,
        execution_id: str,
        worker_id: str,
        commit_sha: str,
        expected_author: str,
        observed_author: str,
        expected_committer: str,
        observed_committer: str,
    ) -> None:
        super().__init__(
            f"commit {commit_sha!r} introduced by execution {execution_id!r} "
            f"(worker {worker_id!r}) has the wrong Git identity: "
            f"expected author {expected_author!r}, observed {observed_author!r}; "
            f"expected committer {expected_committer!r}, observed {observed_committer!r}"
        )
        self.execution_id = execution_id
        self.worker_id = worker_id
        self.commit_sha = commit_sha
        self.expected_author = expected_author
        self.observed_author = observed_author
        self.expected_committer = expected_committer
        self.observed_committer = observed_committer


def _claude_code_permission_args(mode: ExecutionPermissionMode) -> list[str]:
    # VERIFIED via `claude --help` (Claude Code 2.1.277):
    # - STANDARD: `--permission-mode manual` (explicit approval-required
    #   mode, never bypass) combined with `--permission-prompts none`
    #   ("nobody: anything that would prompt is denied automatically; the
    #   permission mode still decides everything else") so an unattended
    #   run fails a would-be-prompted action deterministically instead of
    #   hanging forever waiting for an approval nothing can give.
    # - UNRESTRICTED: `--dangerously-skip-permissions` ("Bypass all
    #   permission checks") — the single dedicated bypass flag.
    if mode is ExecutionPermissionMode.STANDARD:
        return ["--permission-mode", "manual", "--permission-prompts", "none"]
    if mode is ExecutionPermissionMode.UNRESTRICTED:
        return ["--dangerously-skip-permissions"]
    raise UnsupportedPermissionModeError("claude_code", mode)


def _codex_permission_args(mode: ExecutionPermissionMode) -> list[str]:
    # RE-VERIFIED via `codex exec --help` (codex-cli 0.157.0) after a
    # real governed run's real DEV B execution (worker "victor",
    # provider openai/codex) failed closed with exit code 2 in ~10ms —
    # `codex exec --ask-for-approval <...>` itself rejects that flag as
    # an unrecognized argument ("error: unexpected argument
    # '--ask-for-approval' found"), reproduced directly and via a
    # standalone `ralph run` with this exact backend config, entirely
    # outside this project. `--ask-for-approval` still exists on the
    # top-level, interactive `codex` command (where the original
    # 0.155.0-era verification below was actually run against) but was
    # removed from the non-interactive `exec` subcommand this backend
    # always uses — a real upstream CLI change, not merely a local
    # config issue.
    #
    # `codex exec` never has an interactive user to prompt in the first
    # place, so the flag was already redundant for it, never load-
    # bearing for STANDARD's own restriction: `--sandbox workspace-write`
    # alone (verified directly: a command genuinely executes, no hang,
    # no prompt) is what actually keeps STANDARD non-`danger-full-access`
    # — dropping the rejected flag changes no real permission semantics.
    #
    # UNRESTRICTED: `--dangerously-bypass-approvals-and-sandbox` — the
    # single dedicated bypass flag ("Skip all confirmation prompts and
    # execute commands without sandboxing") — still accepted by `codex
    # exec` in 0.157.0, unaffected by this fix.
    if mode is ExecutionPermissionMode.STANDARD:
        return ["--sandbox", "workspace-write"]
    if mode is ExecutionPermissionMode.UNRESTRICTED:
        return ["--dangerously-bypass-approvals-and-sandbox"]
    raise UnsupportedPermissionModeError("codex", mode)


def launch_incompatibility(
    worker: Worker,
    project_mode: ExecutionPermissionMode | None = None,
    default_mode: ExecutionPermissionMode | None = ExecutionPermissionMode.STANDARD,
) -> str | None:
    """Why ``worker`` could not be launched under this project policy, or ``None``.

    The single launch-compatibility rule, shared by pre-run validation and by
    runtime admission: the effective permission mode comes from
    ``resolve_permission_mode`` and every profile goes through
    ``_build_backend_args``, exactly as at launch."""
    try:
        mode = resolve_permission_mode(project_mode, worker.permission_mode, default_mode)
    except PermissionPolicyConflictError as exc:
        return str(exc)
    for profile in worker.profiles:
        try:
            _build_backend_args(
                worker.backend, profile.model, profile.reasoning_effort, mode, provider=worker.provider,
            )
        except UnsupportedPermissionModeError as exc:
            return (
                f"profile {profile.profile_id!r}: {exc}; if this worker really runs without per-action "
                "approval, declare `permission_mode: unrestricted` on it in the worker registry "
                "(an explicit project `standard` still refuses it)"
            )
        except RalphExecutionEngineError as exc:
            return f"profile {profile.profile_id!r}: {exc}"
    return None


def validate_launchable_profiles(
    workers: Iterable[Worker],
    project_mode: ExecutionPermissionMode | None = None,
    default_mode: ExecutionPermissionMode | None = ExecutionPermissionMode.STANDARD,
) -> None:
    """Refuse, before any run, an enabled worker the launch would reject."""
    for worker in workers:
        if worker.enabled and (reason := launch_incompatibility(worker, project_mode, default_mode)) is not None:
            raise RalphExecutionEngineError(f"worker {worker.worker_id!r}: {reason}")


def _build_backend_args(
    backend: str, model: str, reasoning_effort: str | None,
    permission_mode: ExecutionPermissionMode | None = None,
    *, provider: str = "openai",
) -> list[str]:
    if backend == "codex":
        args = ["--model", model]
        if provider == "ollama":
            # The installed Codex 0.166.0 needs all three selections for
            # noninteractive local execution. The endpoint is supplied by
            # CODEX_OSS_BASE_URL in the worker environment, never embedded
            # in generated Ralph configuration.
            args += [
                "--oss", "--local-provider", "ollama", "-c", 'model_provider="ollama"',
                "--disable", "goals", "--disable", "apps", "-c", 'web_search="disabled"',
            ]
        if reasoning_effort:
            args += ["-c", f'model_reasoning_effort="{reasoning_effort}"']
        if permission_mode is not None:
            args += _codex_permission_args(permission_mode)
        return args
    if backend == "claude_code":
        # `claude --effort <low|medium|high|xhigh|max>` is a real, native
        # Claude Code CLI flag (confirmed via `claude --help` — not a
        # codex-style `-c key=value` override, Claude Code takes it
        # directly), passed through verbatim as an extra hat backend arg,
        # the same mechanism already validated for codex's
        # `model_reasoning_effort` (see the Ralph spike (Git history)). Omitted
        # entirely when unset, matching the codex branch above, so a
        # profile that never set reasoning_effort (e.g. today's Claude
        # profiles in config/workers.yaml) transmits nothing extra.
        args = ["--model", model]
        if reasoning_effort:
            args += ["--effort", reasoning_effort]
        if permission_mode is not None:
            args += _claude_code_permission_args(permission_mode)
        return args
    if backend == "vibe":
        # Vibe has no `--model`/reasoning-effort CLI flag at all (VERIFIED
        # via `vibe --help`, the Vibe spike (Git history)) — model selection
        # is env/config-driven (`VIBE_ACTIVE_MODEL`). `--model <name>` here
        # is consumed by `vibe_ralph_bridge.py`, never forwarded to `vibe`
        # itself as a literal flag. reasoning_effort has no honest
        # translation for this backend — failing closed rather than
        # silently dropping a configured value.
        if reasoning_effort:
            raise UnsupportedProfileOptionError(backend, "reasoning_effort", reasoning_effort)
        args = ["--model", model]
        if permission_mode is not None:
            # The real Vibe flags (`--agent ask` vs `--auto-approve`) are
            # verified and chosen inside vibe_ralph_bridge.py, not here —
            # this backend runs through Ralph's solo "custom" mechanism as
            # a bridge script, never `vibe` directly (see
            # `_SOLO_MODE_BACKENDS`). Only the generic mode crosses this
            # boundary as plain bridge argv, exactly like `--model` above.
            args += ["--permission-mode", permission_mode.value]
        return args
    if backend == "gravity":
        # Unlike Vibe, `agy --model <id>` is a real, verified CLI flag
        # (ROADMAP.md, P19 Phase A: `agy models`/`agy --help`) — forwarded
        # to the bridge exactly like every other flag here, then passed
        # straight through to `agy` itself (see gravity_ralph_bridge.py).
        # `agy --effort` exists but was verified rejected for the one
        # model this project actually configures (`claude-sonnet-4-6`) —
        # reasoning_effort has no honest translation today, so this fails
        # closed rather than silently dropping a configured value, exactly
        # like the vibe branch above.
        if reasoning_effort:
            raise UnsupportedProfileOptionError(backend, "reasoning_effort", reasoning_effort)
        args = ["--model", model]
        if permission_mode is not None:
            # The real Gravity/agy flags (`--mode=accept-edits` with or
            # without `--dangerously-skip-permissions`) are verified and
            # chosen inside gravity_ralph_bridge.py, not here — this
            # backend runs through Ralph's solo "custom" mechanism as a
            # bridge script, never `agy` directly (see
            # `_SOLO_MODE_BACKENDS`).
            args += ["--permission-mode", permission_mode.value]
        return args
    if backend == "opencode":
        if reasoning_effort:
            raise UnsupportedProfileOptionError(backend, "reasoning_effort", reasoning_effort)
        if permission_mode is ExecutionPermissionMode.STANDARD or (
            permission_mode is not None and permission_mode is not ExecutionPermissionMode.UNRESTRICTED
        ):
            raise UnsupportedPermissionModeError(backend, permission_mode)
        args = ["--model", model]
        if permission_mode is ExecutionPermissionMode.UNRESTRICTED:
            # Bridge maps this to OpenCode's native `run --auto`.
            args += ["--permission-mode", permission_mode.value]
        return args
    raise UnsupportedBackendError(backend)


def _ralph_backend_type(backend: str) -> str:
    return _RALPH_BACKEND_TYPE.get(backend, backend)


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """What to run, and how to judge it — nothing about which worker to pick."""

    execution_id: str
    task_id: str
    worker: Worker
    role: str
    workspace: Path
    instructions: str
    initial_event_topic: str
    success_topics: frozenset[str]
    failure_topics: frozenset[str]
    timeout_seconds: float
    model: str
    reasoning_effort: str | None = None
    initial_event_payload: str | None = None
    local_responsibility: str | None = None
    #: Optional per-execution progressive output observer ``(stream, text)``
    #: (P21-02); combined with the engine-wide one, always failure-isolated.
    output_observer: OutputObserver | None = field(default=None, compare=False, repr=False)
    #: Optional temporal heartbeat ``(elapsed_seconds)`` (P21-03): only
    #: "still running"; failure-isolated like the output observer.
    heartbeat_observer: HeartbeatObserver | None = field(default=None, compare=False, repr=False)
    observation: TimedObservation | None = field(default=None, compare=False, repr=False)
    #: Bounded postponements of ``timeout_seconds``, earned by new progress.
    #: ``max_extensions=0`` keeps ``timeout_seconds`` a hard limit.
    extension_seconds: float = 0.0
    max_extensions: int = 0
    #: ``(kind, payload)`` with kind ``deadline_extended``/``deadline_reached``.
    deadline_observer: Callable[[str, dict], None] | None = field(default=None, compare=False, repr=False)

    @property
    def ceiling_seconds(self) -> float:
        return self.timeout_seconds + self.extension_seconds * self.max_extensions

    def __post_init__(self) -> None:
        if self.heartbeat_observer is not None and not callable(self.heartbeat_observer):
            raise TypeError("ExecutionRequest.heartbeat_observer must be callable")
        if self.output_observer is not None and not callable(self.output_observer):
            raise TypeError("ExecutionRequest.output_observer must be callable")
        for name in ("execution_id", "task_id", "role", "instructions", "initial_event_topic", "model"):
            _require_non_empty_str(getattr(self, name), field_name=f"ExecutionRequest.{name}")
        if not isinstance(self.worker, Worker):
            raise TypeError(f"ExecutionRequest.worker must be a Worker, got {type(self.worker)!r}")
        if self.reasoning_effort is not None:
            _require_non_empty_str(self.reasoning_effort, field_name="ExecutionRequest.reasoning_effort")
        object.__setattr__(self, "workspace", Path(self.workspace))
        object.__setattr__(self, "success_topics", frozenset(self.success_topics))
        object.__setattr__(self, "failure_topics", frozenset(self.failure_topics))

        reserved_used = (
            {self.initial_event_topic} | self.success_topics | self.failure_topics
        ) & _RESERVED_EVENT_TOPICS
        if reserved_used:
            raise ReservedEventTopicError(sorted(reserved_used))

        overlap = self.success_topics & self.failure_topics
        if overlap:
            raise ValueError(f"success_topics and failure_topics overlap: {sorted(overlap)!r}")
        if not self.success_topics and not self.failure_topics:
            raise ValueError("at least one success or failure topic must be provided")

        if (
            not isinstance(self.timeout_seconds, (int, float))
            or isinstance(self.timeout_seconds, bool)
            or self.timeout_seconds <= 0
        ):
            raise ValueError(
                f"ExecutionRequest.timeout_seconds must be a positive number, got {self.timeout_seconds!r}"
            )
        if type(self.max_extensions) is not int or self.max_extensions < 0:
            raise ValueError(f"ExecutionRequest.max_extensions must be a non-negative int, got {self.max_extensions!r}")
        if self.max_extensions:
            if self.worker.provider == "ollama":
                raise ValueError("a local Ollama execution keeps its qualified limit: no extension")
            if not self.extension_seconds > 0:
                raise ValueError("ExecutionRequest.extension_seconds must be positive with max_extensions")
            if self.timeout_seconds <= _RALPH_INACTIVITY_TIMEOUT_SECONDS:
                raise ValueError("extensions require a budget above the inactivity window")
        if self.initial_event_payload is not None:
            _require_non_empty_str(
                self.initial_event_payload, field_name="ExecutionRequest.initial_event_payload"
            )


@dataclass(frozen=True, slots=True)
class RalphEvent:
    """One line of a Ralph events-*.jsonl file, as actually observed in practice.

    ``iteration``/``hat`` are present on Ralph's own loop-generated events
    (e.g. ``task.start``, ``iteration.summary``, ``loop.terminate``) but
    absent on plain ``ralph emit``-published custom events — both shapes
    are real and must be tolerated.
    """

    topic: str
    timestamp: datetime
    payload: str | None = None
    iteration: int | None = None
    hat: str | None = None


class UntrackedFileChangeKind(str, Enum):
    """AUD-2: what happened to a pre-existing untracked file during one
    execution. Detection/observability only — never auto-restored, and
    never itself a reason to fail or block the execution."""

    DELETED = "PREEXISTING_UNTRACKED_DELETED"
    MODIFIED = "PREEXISTING_UNTRACKED_MODIFIED"


@dataclass(frozen=True, slots=True)
class UntrackedFileChange:
    """One pre-existing untracked file found deleted or modified between
    the start and end of one execution. A file the worker itself created
    (and possibly later removed again) is never reported here — it was
    never part of the baseline, by construction (see
    ``_diff_untracked_files``)."""

    path: str
    kind: UntrackedFileChangeKind


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """The outcome of one ``RalphExecutionEngine.execute()`` call."""

    record: ExecutionRecord
    events: tuple[RalphEvent, ...] = ()
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    #: AUD-2 — pre-existing untracked files found deleted/modified by this
    #: execution. Purely observational: never persisted (``ExecutionResult``
    #: itself is never written to a store), never restored automatically,
    #: never a reason to fail this execution by itself.
    untracked_changes: tuple[UntrackedFileChange, ...] = ()
    #: P21-02 — bounded tail of the real final output (stderr when it has
    #: any text, else stdout), ``""`` when the process printed nothing.
    last_output: str = ""
    last_output_stream: str | None = None
    #: Hotfix #58 — ``stale_events`` (``current-events`` untouched by this
    #: run) or ``conflicting_terminal_events``; ``None`` when attributable.
    event_anomaly: str | None = None
    interruption_reason: str | None = None
    #: P21-03 — cleanup of unverified local processes could not be confirmed
    #: (e.g. orphaned inference units). Observational only, never a failure
    #: reason by itself.
    cleanup_unverified: bool = False
    #: Extensions of the time budget granted to this execution, and why a
    #: budget that allowed some stopped it (``no_new_progress``/``max_extensions``).
    deadline_extensions: int = 0
    deadline_stop_reason: str | None = None
    #: Structured code of a provider quota refusal that stopped this execution.
    quota_refusal: str | None = None
    #: What ending this execution took: leftover processes terminated, private
    #: ``TMPDIR`` kept. Observational only.
    cleanup_notes: tuple[str, ...] = ()
    #: Whether an inactivity stop was preceded by output or a verified activity signal.
    produced_output: bool | None = None


def parse_ralph_events(lines: Sequence[str]) -> list[RalphEvent]:
    """Parse Ralph's events-*.jsonl lines into RalphEvent, offline-testable.

    Tolerates the optional ``iteration``/``hat`` fields; rejects (raises
    ``RalphEventParseError``) any line that is not valid JSON or is missing
    the fields a verdict actually depends on (``topic``, ``ts``).
    """
    events: list[RalphEvent] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise RalphEventParseError(f"invalid JSON line in Ralph events file: {exc}") from exc
        if not isinstance(data, dict) or "topic" not in data or "ts" not in data:
            raise RalphEventParseError(
                f"Ralph event line missing required 'topic'/'ts' fields: {data!r}"
            )
        try:
            timestamp = datetime.fromisoformat(data["ts"])
        except (ValueError, TypeError) as exc:
            raise RalphEventParseError(f"invalid Ralph event timestamp {data['ts']!r}: {exc}") from exc
        events.append(
            RalphEvent(
                topic=data["topic"],
                timestamp=timestamp,
                payload=data.get("payload"),
                iteration=data.get("iteration"),
                hat=data.get("hat"),
            )
        )
    return events


def _determine_verdict(
    events: Sequence[RalphEvent], *, success_topics: frozenset[str], failure_topics: frozenset[str]
) -> bool | None:
    """Returns True (success), False (failure), or None (no verdict found).

    Contradictory terminal events (both a success and a failure topic in
    the same attributed event stream) are not a verdict at all: neither
    outcome is invented, the caller sees ``None`` (see
    ``_event_anomaly``) and the execution stays fail-closed.
    """
    has_failure = any(e.topic in failure_topics for e in events)
    has_success = any(e.topic in success_topics for e in events)
    if has_failure and has_success:
        return None
    if has_failure:
        return False
    return True if has_success else None


def _event_anomaly(
    events: Sequence[RalphEvent], *, success_topics: frozenset[str], failure_topics: frozenset[str],
    stale: bool,
) -> str | None:
    if stale:
        return "stale_events"
    if any(e.topic in failure_topics for e in events) and any(e.topic in success_topics for e in events):
        return "conflicting_terminal_events"
    return None


def _git_head_sha(workspace: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def _list_untracked_files_with_hashes(workspace: Path) -> dict[str, str]:
    """AUD-2: every currently untracked file (``git ls-files --others
    --exclude-standard`` — respects ``.gitignore`` exactly as Git itself
    does, never a second, parallel ignore-rule implementation), mapped to
    its SHA-256 content digest via ``qa_protection.hash_file`` — the same
    hashing convention already used for protected-test detection, never a
    second one. ``-z`` (NUL-separated output, no quoting) so a path
    containing a space or other unusual character is never misparsed.
    Returns ``{}`` on any Git failure — the same fail-soft shape as
    ``_git_head_sha`` above; this is observability, never a reason to
    abort an execution."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            cwd=str(workspace),
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    paths = (raw.decode() for raw in result.stdout.split(b"\0") if raw)
    hashes: dict[str, str] = {}
    for path in paths:
        digest = hash_file(workspace / path)
        if digest is not None:
            hashes[path] = digest
    return hashes


def _diff_untracked_files(
    before: Mapping[str, str], after: Mapping[str, str]
) -> tuple[UntrackedFileChange, ...]:
    """Only paths present in ``before`` are ever considered: a file the
    worker itself created — and possibly removed again — never appears in
    ``before`` and is therefore never reported here, by construction, not
    by a special case."""
    changes = [
        UntrackedFileChange(
            path=path,
            kind=(
                UntrackedFileChangeKind.DELETED
                if path not in after
                else UntrackedFileChangeKind.MODIFIED
            ),
        )
        for path, digest_before in sorted(before.items())
        if path not in after or after[path] != digest_before
    ]
    return tuple(changes)


def _read_optional_text(path: Path) -> str | None:
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    return text or None


def _read_ralph_loop_id(workspace: Path) -> str | None:
    return _read_optional_text(workspace / ".ralph" / "current-loop-id")


def _events_snapshot(workspace: Path) -> tuple[str, bytes] | None:
    """``current-events`` pointer and file content, as they stand right now."""
    relative = _read_optional_text(workspace / ".ralph" / "current-events")
    if relative is None:
        return None
    try:
        return relative, (workspace / relative).read_bytes()
    except OSError:
        return None


def _read_ralph_events(
    workspace: Path, before: tuple[str, bytes] | None = None
) -> tuple[list[RalphEvent], bool]:
    """Events produced by *this* run, and whether stale ones were dropped.

    ``before`` is the pointer/content snapshot taken before launching
    Ralph. A pointer that still targets the same file with unchanged
    content is a leftover from an earlier run (stale, unattributable);
    an appended file only contributes its new tail.
    """
    after = _events_snapshot(workspace)
    if after is None:
        return [], False
    relative, content = after
    if before is not None and before[0] == relative:
        if content == before[1]:
            return [], True
        if content.startswith(before[1]):
            content = content[len(before[1]):]
    return parse_ralph_events(content.decode("utf-8", errors="replace").splitlines()), False


def _tail(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace").strip()
    if len(text) <= _MAX_LAST_OUTPUT_CHARS:
        return text
    return "..." + text[-_MAX_LAST_OUTPUT_CHARS:]


def _accepts_kwarg(runner: object, name: str) -> bool:
    try:
        parameters = inspect.signature(runner).parameters.values()  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD
        or (p.name == name and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY))
        for p in parameters
    )


def _accepts_on_output(runner: object) -> bool:
    return _accepts_kwarg(runner, "on_output")


def _bounded(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    if len(text) <= _MAX_CAPTURED_OUTPUT_CHARS:
        return text
    return text[:_MAX_CAPTURED_OUTPUT_CHARS] + "...<truncated>"


def _yaml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _yaml_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(_yaml_str(v) for v in values) + "]"


def _render_ralph_config(
    *,
    backend_type: str,
    backend_args: list[str],
    prompt_path: Path,
    max_runtime_seconds: int,
    backend_command: str | None = None,
    disable_skills: bool = False,
    disable_tasks: bool = False,
    disable_memories: bool = False,
    lift_codex_silence_limit: bool = False,
    completion_topic: str = "LOOP_COMPLETE",
    cancellation_topic: str | None = None,
) -> str:
    # `backend_command` is only set for solo-mode backends (see
    # `_SOLO_MODE_BACKENDS`) — Ralph's "custom" backend requires an
    # explicit `cli.command` (VERIFIED: `ralph doctor` fails closed
    # without it, the Vibe spike (Git history)); native backends never set this,
    # Ralph resolves their binary itself.
    command_line = f"  command: {_yaml_str(backend_command)}\n" if backend_command else ""
    # Ralph 2.10.1 auto-injects built-in skills into every model turn. On the
    # observed 4096-token Ollama route, loading ralph-tools alone exhausted
    # the worker before it could edit or commit. This is request-scoped: cloud
    # workers keep Ralph's default skill behavior.
    skills_section = "skills:\n  enabled: false\n\n" if disable_skills else ""
    # Ralph's task-management orientation also consumes the constrained
    # Ollama context before the worker reaches the requested Git change.
    tasks_section = "tasks:\n  enabled: false\n\n" if disable_tasks else ""
    # Ralph 2.10.1 keys the task orientation prompt off memories.enabled.
    memories_section = "memories:\n  enabled: false\n\n" if disable_memories else ""
    cancellation_line = (
        f"  cancellation_promise: {_yaml_str(cancellation_topic)}\n"
        if cancellation_topic else ""
    )
    # Codex prints only its final message, so Ralph's own silence limit (300 s
    # by default) restarted sessions that were still working. AIDO watches the
    # real Codex activity instead, within the same absolute limit.
    adapters_section = (
        f"adapters:\n  codex:\n    timeout: {max_runtime_seconds}\n\n" if lift_codex_silence_limit else ""
    )
    return (
        f"{adapters_section}"
        f"{skills_section}"
        f"{tasks_section}"
        f"{memories_section}"
        "cli:\n"
        f"  backend: {_yaml_str(backend_type)}\n"
        f"{command_line}"
        f"  args: {_yaml_list(backend_args)}\n"
        "\n"
        "event_loop:\n"
        f"  prompt_file: {_yaml_str(str(prompt_path))}\n"
        f"  completion_promise: {_yaml_str(completion_topic)}\n"
        f"{cancellation_line}"
        f"  max_iterations: {DEFAULT_MAX_ITERATIONS}\n"
        f"  max_runtime_seconds: {max_runtime_seconds}\n"
    )


def _render_hats_config(
    *,
    initial_topic: str,
    hat_name: str,
    hat_description: str,
    publishes: Sequence[str],
    backend_type: str,
    backend_args: list[str],
) -> str:
    publishes_yaml = "\n".join(f"      - {_yaml_str(topic)}" for topic in publishes)
    # Ralph v2.10.1 HatlessRalph::build_prompt injects PROMPT.md as
    # OBJECTIVE on every iteration. Keep the
    # hat nonempty (avoids Ralph's generic workflow), without copying the
    # whole task into the same model context a second time.
    return (
        "event_loop:\n"
        f"  starting_event: {_yaml_str(initial_topic)}\n"
        "\n"
        "hats:\n"
        "  worker:\n"
        f"    name: {_yaml_str(hat_name)}\n"
        f"    description: {_yaml_str(hat_description)}\n"
        "    triggers:\n"
        f"      - {_yaml_str(initial_topic)}\n"
        "    publishes:\n"
        f"{publishes_yaml}\n"
        "    backend:\n"
        f"      type: {_yaml_str(backend_type)}\n"
        f"      args: {_yaml_list(backend_args)}\n"
        "    instructions: |\n"
        "      Follow the OBJECTIVE above, including its acceptance criteria and completion/failure protocol.\n"
    )


def _write_runtime_config(
    runtime_dir: Path, request: ExecutionRequest, permission_mode: ExecutionPermissionMode | None,
) -> tuple[Path, Path | None, Path]:
    backend = request.worker.backend
    if request.worker.provider == "ollama" and backend != OLLAMA_BACKEND:
        raise RalphLaunchError("Ollama workers require the Codex backend")
    if (request.worker.provider == "nvidia") != (backend == "opencode"):
        raise RalphLaunchError("NVIDIA workers require the OpenCode backend, and OpenCode requires NVIDIA")
    backend_type = _ralph_backend_type(backend)
    backend_args = _build_backend_args(
        backend, request.model, request.reasoning_effort, permission_mode,
        provider=request.worker.provider if backend == "codex" else "openai",
    )
    solo_mode = backend in _SOLO_MODE_BACKENDS
    if solo_mode:
        # Installed wheels need not preserve script execute bits. Use the
        # embedding application's Python, preserving its virtual environment.
        backend_args = [str(_BACKEND_COMMANDS[backend]), *backend_args]

    prompt_path = runtime_dir / "PROMPT.md"
    prompt_path.write_text(request.instructions)

    local_codex = backend == "codex" and request.worker.provider == "ollama"
    # Ralph stops on emitted event topics, not on final response text.
    # Use the request's business topics when each verdict has one topic; the
    # engine still validates the actual emitted events independently.
    single_terminal_topics = len(request.success_topics) == len(request.failure_topics) == 1
    completion_topic = (
        next(iter(request.success_topics)) if single_terminal_topics else "LOOP_COMPLETE"
    )
    cancellation_topic = (
        next(iter(request.failure_topics)) if single_terminal_topics else None
    )
    config_path = runtime_dir / "ralph.yml"
    config_path.write_text(
        _render_ralph_config(
            backend_type=backend_type,
            backend_args=backend_args,
            prompt_path=prompt_path,
            # The ceiling: Ralph must not stop a run AIDO has legitimately
            # extended. The initial budget is enforced by AIDO's supervision.
            max_runtime_seconds=max(1, int(request.ceiling_seconds)),
            backend_command=sys.executable if solo_mode else None,
            disable_skills=local_codex,
            disable_tasks=local_codex,
            disable_memories=local_codex,
            lift_codex_silence_limit=backend == "codex" and not local_codex,
            completion_topic=completion_topic,
            cancellation_topic=cancellation_topic,
        )
    )

    if solo_mode:
        # Ralph's hats mechanism rejects solo-mode backends entirely
        # (VERIFIED, the Vibe spike (Git history)) — no hats.yml is written or
        # referenced for these; business events are still read from
        # `.ralph/events-*.jsonl` exactly as for every other backend (see
        # `_read_ralph_events`, which is hat-agnostic already).
        return config_path, None, prompt_path

    hats_path = runtime_dir / "hats.yml"
    hats_path.write_text(
        _render_hats_config(
            initial_topic=request.initial_event_topic,
            hat_name=request.worker.display_name,
            hat_description=(
                f"Runs worker {request.worker.worker_id!r} in role {request.role!r} "
                f"for execution {request.execution_id!r}."
            ),
            publishes=sorted(request.success_topics | request.failure_topics),
            backend_type=backend_type,
            backend_args=backend_args,
        )
    )
    return config_path, hats_path, prompt_path


SubprocessRunner = Callable[[Sequence[str], Path, float], Awaitable[tuple[int, bytes, bytes]]]

#: A stable, technical, non-human-account identity domain for worker Git
#: commits — never a real GitHub account, never a provider/vendor name
#: (Claude/Anthropic/Codex/OpenAI/Mistral). See ``_worker_git_identity_env``.
_WORKER_GIT_EMAIL_DOMAIN = "workers.ai-dev-orchestrator.local"


def _worker_git_identity_env(worker: Worker) -> dict[str, str]:
    """Provider-agnostic Git author/committer identity for a worker's own
    subprocess only — never ``git config --global`` (see module/
    ``RalphExecutionEngine.execute`` docs). ``worker.display_name`` (a
    human label — see ``Worker``'s own docstring) becomes the Git author
    *name*; ``worker.worker_id`` (the stable technical identity) anchors a
    deterministic, clearly-non-human email so a real commit never looks
    like it came from a human GitHub account. Contains no branch on
    ``worker.provider``/``backend`` — the exact same translation applies
    to every worker regardless of which provider it runs on."""
    return {
        "GIT_AUTHOR_NAME": worker.display_name,
        "GIT_AUTHOR_EMAIL": f"{worker.worker_id}@{_WORKER_GIT_EMAIL_DOMAIN}",
        "GIT_COMMITTER_NAME": worker.display_name,
        "GIT_COMMITTER_EMAIL": f"{worker.worker_id}@{_WORKER_GIT_EMAIL_DOMAIN}",
    }


def _worker_subprocess_env(worker: Worker) -> dict[str, str]:
    env = _worker_git_identity_env(worker)
    local_home = os.environ.get("AIDO_OLLAMA_CODEX_HOME")
    if local_home and worker.provider == "ollama" and worker.backend == "codex":
        if not Path(local_home).is_absolute():
            raise RalphLaunchError("AIDO_OLLAMA_CODEX_HOME must be an absolute path")
        env["CODEX_HOME"] = local_home
    if worker.provider == "nvidia" and worker.backend == "opencode":
        # OpenCode needs its executable lookup and normal per-user config;
        # only the credential explicitly required by this route is copied.
        for name in ("PATH", "HOME", "NVIDIA_API_KEY"):
            if name in os.environ:
                env[name] = os.environ[name]
    return env


def _worker_git_identity_name_email(worker: Worker) -> tuple[str, str]:
    return worker.display_name, f"{worker.worker_id}@{_WORKER_GIT_EMAIL_DOMAIN}"


def _is_git_workspace(workspace: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(workspace), capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _local_git_config_get(workspace: Path, key: str) -> str | None:
    """The value ``key`` currently holds at the LOCAL (repo) config level
    only — never falling through to global/system — or ``None`` if unset
    at that level, so a caller can later restore "absent" as "absent"."""
    try:
        result = subprocess.run(
            ["git", "config", "--local", "--get", key],
            cwd=str(workspace), capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _local_git_config_set(workspace: Path, key: str, value: str) -> None:
    try:
        subprocess.run(
            ["git", "config", "--local", key, value],
            cwd=str(workspace), capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _local_git_config_unset(workspace: Path, key: str) -> None:
    try:
        subprocess.run(
            ["git", "config", "--local", "--unset-all", key],
            cwd=str(workspace), capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


@contextlib.contextmanager
def scoped_worker_git_identity(workspace: Path, worker: Worker) -> Iterator[None]:
    """Second, independent defense alongside ``_worker_git_identity_env``'s
    env-var injection (P13.2, see ROADMAP.md): temporarily sets this
    workspace's own LOCAL git ``user.name``/``user.email`` (``git config
    --local``, never ``--global``/``--system``) to ``worker``'s identity for
    the duration of the block, then restores exactly whatever was there
    before — the previous local value if one existed, or its absence if it
    did not. A real, historical AIDO Code run (M1.1, WI-M1.1-01) proved
    that a `git commit` made by a coding-agent backend's own nested shell
    tool does not reliably inherit env vars injected only into Ralph's own
    subprocess environment; this workspace-local config is read by `git`
    regardless of how deeply that nested process is spawned, or whether it
    inherited any environment at all, as long as it does not itself
    override the identity via env vars or `-c` — see
    ``_audit_worker_commit_identity`` for the deterministic check this is
    paired with.

    Safe only because exactly one worker execution ever runs against a
    given governed workspace at a time (MVPManager's WorkItem Flow is
    strictly sequential — see ``mvp_manager.py``'s "No parallelism" —, DEV
    A and DEV B never run concurrently, and this project has no
    worktree-per-task/parallel-execution feature); this context manager
    must never be reused for a workspace that could see concurrent
    executions without first switching to a per-worktree/per-process
    identity mechanism instead, to avoid a shared-state race. Contains no
    branch on ``worker.provider``/``backend`` — provider-agnostic, exactly
    like ``_worker_git_identity_env``.

    A non-Git ``workspace`` (or one where reading/writing local config
    genuinely fails) is a silent no-op in both directions, matching every
    other best-effort Git helper in this module (e.g. ``_git_head_sha``)."""
    if not _is_git_workspace(workspace):
        yield
        return

    previous_name = _local_git_config_get(workspace, "user.name")
    previous_email = _local_git_config_get(workspace, "user.email")
    name, email = _worker_git_identity_name_email(worker)
    _local_git_config_set(workspace, "user.name", name)
    _local_git_config_set(workspace, "user.email", email)
    try:
        yield
    finally:
        if previous_name is None:
            _local_git_config_unset(workspace, "user.name")
        else:
            _local_git_config_set(workspace, "user.name", previous_name)
        if previous_email is None:
            _local_git_config_unset(workspace, "user.email")
        else:
            _local_git_config_set(workspace, "user.email", previous_email)


_COMMIT_LOG_FORMAT = "%H%x00%an%x00%ae%x00%cn%x00%ce"


def _commits_introduced(
    workspace: Path, sha_before: str | None, sha_after: str | None
) -> list[tuple[str, str, str, str, str]]:
    """Every commit introduced strictly between ``sha_before`` (exclusive)
    and ``sha_after`` (inclusive), each as ``(sha, author_name,
    author_email, committer_name, committer_email)`` — oldest semantics
    irrelevant here, order is not depended on by any caller. ``sha_before``
    absent (a workspace with no prior commits at all) lists every commit
    reachable from ``sha_after`` instead, correctly treating all of them as
    introduced by this execution. Best-effort/fail-open on any Git-level
    read failure — this is an audit of commits that verifiably exist, not
    a Git-repository-health check; a truly missing/corrupt range is caught
    by ``_git_head_sha`` and other existing invariants elsewhere, not here."""
    if sha_after is None or sha_before == sha_after:
        return []
    range_arg = f"{sha_before}..{sha_after}" if sha_before else sha_after
    try:
        result = subprocess.run(
            ["git", "log", f"--format={_COMMIT_LOG_FORMAT}", range_arg],
            cwd=str(workspace), capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    commits: list[tuple[str, str, str, str, str]] = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\x00")
        if len(parts) != 5:
            continue
        commits.append((parts[0], parts[1], parts[2], parts[3], parts[4]))
    return commits


def _audit_worker_commit_identity(
    *,
    workspace: Path,
    worker: Worker,
    execution_id: str,
    sha_before: str | None,
    sha_after: str | None,
) -> None:
    """Deterministic post-execution check (P13.2, see ROADMAP.md): every
    commit this execution introduced must be attributed to ``worker`` on
    BOTH author and committer — raises ``WorkerCommitIdentityMismatchError``
    fail-closed on the first commit that is not, before this execution's
    result can ever reach QA/merge. An execution that introduced zero
    commits (e.g. a review-only pass) trivially passes. Provider-agnostic:
    only ``worker.display_name``/``worker.worker_id`` ever drive the
    expected identity, never ``worker.provider``/``backend``."""
    expected_name, expected_email = _worker_git_identity_name_email(worker)
    expected = f"{expected_name} <{expected_email}>"
    for sha, author_name, author_email, committer_name, committer_email in _commits_introduced(
        workspace, sha_before, sha_after
    ):
        author_ok = author_name == expected_name and author_email == expected_email
        committer_ok = committer_name == expected_name and committer_email == expected_email
        if author_ok and committer_ok:
            continue
        raise WorkerCommitIdentityMismatchError(
            execution_id=execution_id,
            worker_id=worker.worker_id,
            commit_sha=sha,
            expected_author=expected,
            observed_author=f"{author_name} <{author_email}>",
            expected_committer=expected,
            observed_committer=f"{committer_name} <{committer_email}>",
        )


def _guard_observer(observer: OutputObserver | None) -> OutputObserver | None:
    if observer is None:
        return None

    def observe_safely(stream: str, chunk: str) -> None:
        try:
            observer(stream, chunk)
        except Exception:
            logger.warning("output observer failed for %s; ignored", stream, exc_info=True)

    return observe_safely


def _guard_heartbeat(observer: HeartbeatObserver | None) -> HeartbeatObserver | None:
    if observer is None:
        return None

    def beat_safely(elapsed: float) -> None:
        try:
            observer(elapsed)
        except Exception:
            logger.warning("heartbeat observer failed; ignored", exc_info=True)

    return beat_safely


_RALPH_INACTIVITY_TIMEOUT_SECONDS = float(INACTIVITY_TIMEOUT_SECONDS)  # BMAX quiet DEV A took 276.9s; margin 83.1s.

# An OpenAI/Codex execution can prove activity even when Ralph is quiet.
PROGRESS_PROBE_INTERVAL_SECONDS = 60.0

_CODEX_BRIDGE = Path(__file__).resolve().parent / "codex_ralph_bridge.py"


@dataclass(frozen=True, slots=True)
class _CodexActivityBridge:
    """Per-execution launcher + private event counter for the real ``codex``."""

    shim_dir: Path
    marker: Path

    def path_value(self) -> str:
        return os.pathsep.join((str(self.shim_dir), os.environ.get("PATH", os.defpath)))

    def activity(self) -> int:
        """Number of valid Codex events the bridge has seen (the marker's size)."""
        return self.marker.stat().st_size

    def refusal(self) -> str | None:
        """The structured quota refusal code the bridge reported, if any."""
        try:
            return Path(f"{self.marker}-refusal").read_text(encoding="ascii") or None
        except (OSError, UnicodeDecodeError):
            return None


#: How often a running execution is checked for a quota refusal.
_REFUSAL_POLL_SECONDS = 0.2


class _QuotaRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _run_until_refused(
    run: Coroutine[object, object, tuple[int, bytes, bytes]], refusal: Callable[[], str | None],
) -> tuple[int, bytes, bytes]:
    """Awaits ``run``, ending its whole session as soon as ``refusal`` reports a
    code: the loop stops at the first refusal instead of using its iterations."""
    task = asyncio.ensure_future(run)
    try:
        while not task.done() and refusal() is None:
            await asyncio.wait({task}, timeout=_REFUSAL_POLL_SECONDS)
    finally:
        if not task.done():
            task.cancel()  # terminates the process session before returning
            await asyncio.gather(task, return_exceptions=True)
    code = refusal()
    if code is not None:
        if not task.cancelled():
            task.exception()  # retrieved: the refusal is the outcome, whatever Ralph did
        raise _QuotaRefused(code)
    return task.result()


def _prepare_codex_bridge(runtime_dir: Path, request: ExecutionRequest) -> _CodexActivityBridge | None:
    """Arms the bridge for provider ``openai`` + backend ``codex`` only.

    Never for Ollama (same backend, different provider, own supervisor and own
    shorter limit), nor any other provider, nor a run shorter than the silence
    window (explicitly short profiles keep their behavior), nor when no real
    ``codex`` is found: Ralph then fails exactly as before."""
    worker = request.worker
    if worker.backend != "codex" or worker.provider != "openai":
        return None
    if request.timeout_seconds <= _RALPH_INACTIVITY_TIMEOUT_SECONDS:
        return None
    real = shutil.which("codex")  # resolved BEFORE the PATH is changed
    if real is None:
        return None
    shim_dir = runtime_dir / "codex-bridge"
    marker = runtime_dir / "codex-activity"
    try:
        shim_dir.mkdir(mode=0o700)
        os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.close(os.open(f"{marker}-actions", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        launcher = shim_dir / "codex"
        launcher.write_text(
            "#!/bin/sh\nexec "
            + shlex.join([sys.executable, "-I", "-B", str(_CODEX_BRIDGE), real, str(marker), str(shim_dir)])
            + ' "$@"\n'
        )
        launcher.chmod(0o700)
    except OSError as exc:
        raise RalphLaunchError(f"could not prepare the Codex activity bridge: {exc}") from exc
    return _CodexActivityBridge(shim_dir=shim_dir, marker=marker)


async def _default_subprocess_runner(
    args: Sequence[str], cwd: Path, timeout: float, *, env: Mapping[str, str] | None = None,
    on_output: OutputObserver | None = None, on_heartbeat: HeartbeatObserver | None = None,
    activity_probe: Callable[[], int] | None = None,
    observation: TimedObservation | None = None,
    extension: DeadlineExtension | None = None,
    session: SessionReport | None = None,
    mark: str | None = None,
) -> tuple[int, bytes, bytes]:
    """``env`` is keyword-only with a ``None`` default so this remains a
    drop-in ``SubprocessRunner`` (3 positional args) for any caller
    unaware of it — merged over a copy of this process's own
    ``os.environ`` (never mutating ``os.environ`` itself), scoped to this
    one subprocess only. See ``RalphExecutionEngine.execute`` for how
    ``env`` is supplied only when this exact default implementation is in
    use (a custom/fake ``subprocess_runner``, as every test in this
    codebase injects, never spawns a real process, so it never needs or
    receives this extra ``env`` — it stays a plain 3-arg callable).

    Delegates the actual launch/wait/cleanup to
    ``orchestrator.posix_subprocess.run_in_new_process_group`` (P18-03):
    ``ralph`` — and any provider CLI it launches as a real child, staying
    in the same POSIX process group — is terminated as a whole on a real
    timeout or an external cancellation (Ctrl+C), never just the direct
    ``ralph`` PID. A real timeout is translated into this module's own
    ``RalphTimeoutError``; an external cancellation
    (``asyncio.CancelledError``) is never caught here — it propagates
    unchanged to ``RalphExecutionEngine.execute``, which finalizes the
    ``ExecutionRecord`` as ``INTERRUPTED`` before re-raising it.

    ``PYTHONDONTWRITEBYTECODE=1`` (same as the governed QA runner): a
    worker running Python must not leave ``__pycache__/`` behind for
    Ralph's auto-commit to version.

    ``activity_probe`` (only supplied for a bridge-armed OpenAI/Codex
    execution) lets a strict advance of the private counter renew the existing
    silence window. The absolute ``timeout`` is unchanged."""
    window = _RALPH_INACTIVITY_TIMEOUT_SECONDS
    armed = timeout > window
    extra = (
        {"activity_probe": activity_probe, "probe_interval": PROGRESS_PROBE_INTERVAL_SECONDS}
        if armed and activity_probe is not None else {}
    )
    if observation is not None:
        extra["observation"] = observation
    if extension is not None:
        extra["extension"] = extension  # refused below if no silence window is armed
    if session is not None:
        extra["session"] = session
    if mark is not None:
        extra["mark"] = mark  # every descendant inherits the execution mark (WI-PROC-01)
    child_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
    child_env.pop("AIDO_DEV_DEADLINE_DIR", None)
    try:
        return await run_in_new_process_group(
            args, cwd, timeout, env=child_env,
            on_output=on_output, on_heartbeat=on_heartbeat,
            inactivity_timeout=window if armed else None, **extra,
        )
    except SubprocessInactivityError as exc:
        raise RalphInactivityError(
            f"ralph produced no output for {window:g}s", produced_output=exc.produced_output,
        ) from exc
    except asyncio.TimeoutError:
        note = f" (initial budget, up to {extension.max_count} extensions)" if extension is not None else ""
        raise RalphTimeoutError(f"ralph run timed out after {timeout}s{note}")


#: Above this many changed/untracked paths the repository proof is skipped.
_MAX_CHANGED_PATHS = 5000


def _git_bytes(cwd: Path, *args: str | bytes, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), input=data, capture_output=True, timeout=10, check=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},  # never contend with the worker
    ).stdout


def _repo_content_state(workspace: Path) -> str | None:
    """Digest of the workspace's effective content: each tracked or untracked,
    non-ignored path with the mode and blob id Git gives it, ``.ralph/``
    excluded. Staging or committing content already there changes nothing.
    Read-only (neither the index nor the object database is written); ``None``
    when it cannot be established."""
    try:
        entries: dict[bytes, tuple[bytes, bytes]] = {}
        for record in _git_bytes(workspace, "ls-tree", "-r", "-z", "HEAD").split(b"\0"):
            if record:
                meta, path = record.split(b"\t", 1)
                mode, _, oid = meta.split()
                entries[path] = (mode, oid)
        # Paths whose worktree content must be read, with the mode Git sees.
        changed: dict[bytes, bytes | None] = {}
        raw = _git_bytes(
            workspace, "diff", "--raw", "--no-renames", "--relative", "--no-ext-diff", "-z", "HEAD", "--",
        ).split(b"\0")
        for meta, path in zip(raw[0::2], raw[1::2]):
            entries.pop(path, None)
            mode = meta.split()[1]
            if mode != b"000000":
                changed[path] = mode
        for path in _git_bytes(workspace, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
            if path and not path.endswith(b"/"):
                entries.pop(path, None)
                changed[path] = None
        if len(changed) > _MAX_CHANGED_PATHS:
            return None
        files: list[tuple[bytes, bytes]] = []
        for path, mode in changed.items():
            full = os.path.join(os.fsencode(workspace), path)
            try:
                info = os.lstat(full)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                files.append((path, mode or (b"100755" if info.st_mode & stat.S_IXUSR else b"100644")))
            elif stat.S_ISLNK(info.st_mode):
                target = _git_bytes(workspace, "hash-object", "--stdin", data=os.readlink(full))
                entries[path] = (b"120000", target.strip())
            elif stat.S_ISDIR(info.st_mode):  # submodule
                head = _git_bytes(Path(os.fsdecode(full)), "rev-parse", "HEAD")
                entries[path] = (b"160000", head.strip())
        for first in range(0, len(files), 200):
            batch = files[first:first + 200]
            oids = _git_bytes(workspace, "hash-object", "--", *(path for path, _ in batch)).split()
            for (path, mode), oid in zip(batch, oids, strict=True):
                entries[path] = (mode, oid)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    digest = hashlib.sha256()
    for path in sorted(entries):
        if not path.startswith(b".ralph/"):
            mode, oid = entries[path]
            digest.update(path + b"\0" + mode + b"\0" + oid + b"\0")
    return digest.hexdigest()


@dataclass(slots=True)
class _Deadline:
    """What happened to one execution's time budget."""

    extensions: int = 0
    stop_reason: str | None = None


def _deadline_extension(request: ExecutionRequest, evidence: ProgressEvidence, state: _Deadline) -> DeadlineExtension:
    def decide(reason: str | None, used: int, elapsed: float) -> None:
        state.extensions, state.stop_reason = used, reason
        payload = {
            "extensions": used, "max_extensions": request.max_extensions,
            "elapsed_seconds": round(elapsed, 3), "ceiling_seconds": request.ceiling_seconds,
        }
        if reason is None:
            payload["added_seconds"] = request.extension_seconds
            kind = "deadline_extended"
        else:
            payload["reason"] = reason
            kind = "deadline_reached"
        logger.info("%s %s: %s", kind, request.execution_id, payload)
        if request.deadline_observer is not None:
            request.deadline_observer(kind, payload)

    return DeadlineExtension(request.extension_seconds, request.max_extensions, evidence.advanced, decide)


class RalphExecutionEngine:
    """Runs one already-selected Worker via Ralph and finalizes its audit record."""

    def __init__(
        self,
        execution_store: ExecutionStore,
        *,
        ralph_binary: str = DEFAULT_RALPH_BINARY,
        clock: Clock | None = None,
        subprocess_runner: SubprocessRunner | None = None,
        permission_mode: ExecutionPermissionMode | None = None,
        output_observer: OutputObserver | None = None,
        local_supervisor: LocalInferenceSupervisor | None = None,
        default_permission_mode: ExecutionPermissionMode | None = None,
        tmp_base: Path | None = None,
    ) -> None:
        # Each real worker gets a private TMPDIR under ``tmp_base``; an
        # injected runner launches nothing the engine could clean up.
        self._tmp_base = tmp_base if subprocess_runner is None else None
        # Optional progressive observation (P21-01): `(stream, text)`
        # per output line while the worker runs. Absent = old behavior.
        self._output_observer = _guard_observer(output_observer)
        self._execution_store = execution_store
        self._ralph_binary = ralph_binary
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._run_subprocess = subprocess_runner or _default_subprocess_runner
        self._permission_mode = permission_mode
        self._default_permission_mode = default_permission_mode
        self._local_supervisor = local_supervisor

    def _effective_permission_mode(self, worker: Worker) -> ExecutionPermissionMode | None:
        """Project policy, worker declaration and default, via the one shared rule."""
        return resolve_permission_mode(self._permission_mode, worker.permission_mode, self._default_permission_mode)

    async def execute(self, request: ExecutionRequest) -> ExecutionResult:
        """``_execute`` within this execution's own private ``TMPDIR``."""
        if self._tmp_base is None:
            return await self._execute(request, None)
        try:
            tmp = ExecutionTmp(
                self._tmp_base,
                context=f"{request.task_id}, {request.worker.display_name}, execution {request.execution_id}",
            )
        except OSError as exc:
            raise RalphLaunchError(f"could not create a private TMPDIR under {self._tmp_base}: {exc}") from exc
        notes: tuple[str, ...] = ()
        try:
            result = await self._execute(request, tmp)
        finally:
            notes = tmp.close()
        return replace(result, cleanup_notes=notes) if notes else result

    async def _execute(self, request: ExecutionRequest, tmp: ExecutionTmp | None) -> ExecutionResult:
        """Runs one Worker via Ralph. ``request.worker``'s Git identity
        (see ``_worker_git_identity_env``) is passed to ``_run_subprocess``
        as an ``env`` mapping scoped to this one subprocess only — never
        ``git config --global``/``--system``, and this method never
        touches this process's own ``os.environ`` either, so a concurrent
        execution for a different worker is never affected.

        For a real subprocess run (P13.2, see ROADMAP.md), this env
        injection is paired with a second, independent defense —
        ``scoped_worker_git_identity``, a workspace-local (never
        ``--global``/``--system``) ``git config`` override for the same
        span — and a deterministic post-run audit
        (``_audit_worker_commit_identity``) that fail-closes
        (``WorkerCommitIdentityMismatchError``) if any commit this
        execution introduced is not attributed to ``request.worker`` on
        both author and committer, before this result can ever reach QA/
        merge. Both are scoped to real subprocess runs only — a custom/
        fake ``subprocess_runner`` (every test in this codebase) never
        represents a real worker-produced commit, so neither applies to
        it; see ``TestWorkerGitIdentityRealCommit``/
        ``TestWorkerCommitIdentityEnforcement`` for the dedicated, fully
        offline tests of both mechanisms via the real ``git`` binary."""
        is_real_runner = self._run_subprocess is _default_subprocess_runner
        observers = [o for o in (self._output_observer, _guard_observer(request.output_observer)) if o]
        observer: OutputObserver | None = None
        if observers:
            def observer(stream: str, chunk: str) -> None:
                for each in observers:
                    each(stream, chunk)
        public_filter: ClaudePublicOutputFilter | None = None
        is_claude = request.worker.backend == "claude_code"
        if observer is not None and is_claude:
            # P21.1: raw Claude stream-json may carry private reasoning;
            # observers only ever receive its allowlisted projection.
            public_filter = ClaudePublicOutputFilter(observer)
            observer = public_filter.feed
        heartbeat = _guard_heartbeat(request.heartbeat_observer)
        try:
            effective_mode = self._effective_permission_mode(request.worker)
        except PermissionPolicyConflictError as exc:
            raise RalphLaunchError(f"worker {request.worker.worker_id!r}: {exc}") from exc
        git_sha_before = _git_head_sha(request.workspace)
        untracked_before = _list_untracked_files_with_hashes(request.workspace)
        events_before = _events_snapshot(request.workspace)

        record = self._execution_store.create(
            execution_id=request.execution_id,
            task_id=request.task_id,
            worker_id=request.worker.worker_id,
            provider=request.worker.provider,
            backend=request.worker.backend,
            model=request.model,
            reasoning_effort=request.reasoning_effort,
            role=request.role,
            git_sha_before=git_sha_before,
            started_at=self._clock(),
            permission_mode=effective_mode.value if effective_mode is not None else None,
        )

        runtime_dir = Path(tempfile.mkdtemp(prefix=f"ralph-exec-{request.execution_id}-"))
        deadline = _Deadline()
        identity_ctx = (
            scoped_worker_git_identity(request.workspace, request.worker)
            if is_real_runner
            else contextlib.nullcontext()
        )
        try:
            with identity_ctx:
                try:
                    bridge = _prepare_codex_bridge(runtime_dir, request) if is_real_runner else None
                    args = self._build_ralph_args(runtime_dir, request)
                    if is_real_runner:
                        # Only the real implementation actually spawns a
                        # process and can honor `env=` — a custom/fake
                        # `subprocess_runner` stays a plain 3-arg runner
                        # unless an output observer is explicitly set.
                        env = _worker_git_identity_env(request.worker)
                        if tmp is not None:
                            env.update(tmp.env())
                        timed = {"observation": request.observation} if request.observation is not None else {}
                        if bridge is not None:
                            env["PATH"] = bridge.path_value()
                        on_output = observer
                        if request.max_extensions:
                            actions_file = None
                            if bridge is not None:
                                actions_file = Path(f"{bridge.marker}-actions")
                            elif request.worker.backend == "opencode":
                                actions_file = runtime_dir / "actions"
                                env["AIDO_ACTION_EVIDENCE"] = str(actions_file)
                            evidence = ProgressEvidence(
                                repo_state=lambda: _repo_content_state(request.workspace),
                                actions_file=actions_file, claude_stream=is_claude,
                            )
                            timed["extension"] = _deadline_extension(request, evidence, deadline)
                            if is_claude:
                                # The raw stream, before the public projection.
                                def on_output(stream: str, chunk: str) -> None:
                                    evidence.feed(stream, chunk)
                                    if observer is not None:
                                        observer(stream, chunk)
                        if request.worker.provider == "ollama":
                            admission = request.worker.local_admission
                            supervisor = self._local_supervisor
                            if (
                                supervisor is None or admission is None or admission.supervisor is not supervisor
                                or admission.profile != request.worker.profile()
                                or admission.work_item_id != request.task_id
                                or admission.responsibility != request.local_responsibility
                                or request.role != "developer"
                                or request.model != admission.profile.model
                                or request.reasoning_effort != admission.profile.reasoning_effort
                                or effective_mode is not ExecutionPermissionMode.STANDARD
                            ):
                                raise LocalAdmissionError("local execution requires a matching supervised selection")
                            try:
                                exit_code, stdout, stderr = await supervisor.run(
                                    admission, args, request.workspace, request.timeout_seconds, env,
                                    _default_subprocess_runner, runtime_dir,
                                    on_output=observer, on_heartbeat=heartbeat, **timed,
                                )
                            except OSError as exc:
                                raise LocalAdmissionError("inference supervisor could not start") from exc
                        else:
                            if tmp is not None:
                                timed["session"] = tmp.session
                                timed["mark"] = tmp.mark  # every descendant inherits the execution mark (WI-PROC-01)
                            launch = _default_subprocess_runner(
                                args, request.workspace, request.timeout_seconds, env=env,
                                on_output=on_output, on_heartbeat=heartbeat, **timed,
                                **({"activity_probe": bridge.activity} if bridge is not None else {}),
                            )
                            exit_code, stdout, stderr = await (
                                launch if bridge is None else _run_until_refused(launch, bridge.refusal)
                            )
                    elif (observer is not None and _accepts_on_output(self._run_subprocess)) or (
                        heartbeat is not None and _accepts_kwarg(self._run_subprocess, "on_heartbeat")
                    ):
                        extra: dict[str, object] = {}
                        if observer is not None and _accepts_on_output(self._run_subprocess):
                            extra["on_output"] = observer
                        if heartbeat is not None and _accepts_kwarg(self._run_subprocess, "on_heartbeat"):
                            extra["on_heartbeat"] = heartbeat
                        exit_code, stdout, stderr = await self._run_subprocess(
                            args, request.workspace, request.timeout_seconds, **extra,  # type: ignore[arg-type]
                        )
                    else:
                        exit_code, stdout, stderr = await self._run_subprocess(
                            args, request.workspace, request.timeout_seconds
                        )
                except LocalAdmissionError as exc:
                    updated = self._execution_store.mark_interrupted(
                        request.execution_id, ralph_loop_id=None, finished_at=self._clock()
                    )
                    return ExecutionResult(
                        record=updated, interruption_reason="local_admission",
                        stderr=str(exc), last_output=str(exc), last_output_stream="stderr",
                    )
                except LocalCleanupError as exc:
                    if tmp is not None:
                        tmp.keep_reason = "local inference cleanup is unverified"
                    updated = self._execution_store.mark_failed(request.execution_id, finished_at=self._clock())
                    return ExecutionResult(
                        record=updated, cleanup_unverified=True, stderr=str(exc),
                        last_output=str(exc), last_output_stream="stderr",
                    )
                except _QuotaRefused as exc:
                    updated = self._execution_store.mark_interrupted(
                        request.execution_id, ralph_loop_id=_read_ralph_loop_id(request.workspace),
                        finished_at=self._clock(),
                    )
                    untracked_changes = _diff_untracked_files(
                        untracked_before, _list_untracked_files_with_hashes(request.workspace)
                    )
                    return ExecutionResult(
                        record=updated, untracked_changes=untracked_changes,
                        interruption_reason="quota_refused", quota_refusal=exc.code,
                    )
                except RalphTimeoutError as exc:
                    if public_filter is not None:
                        public_filter.finish()
                    loop_id = _read_ralph_loop_id(request.workspace)
                    updated = self._execution_store.mark_interrupted(
                        request.execution_id, ralph_loop_id=loop_id, finished_at=self._clock()
                    )
                    untracked_changes = _diff_untracked_files(
                        untracked_before, _list_untracked_files_with_hashes(request.workspace)
                    )
                    return ExecutionResult(
                        record=updated, untracked_changes=untracked_changes,
                        interruption_reason="inactivity" if isinstance(exc, RalphInactivityError) else "timeout",
                        produced_output=exc.produced_output if isinstance(exc, RalphInactivityError) else None,
                        deadline_extensions=deadline.extensions, deadline_stop_reason=deadline.stop_reason,
                    )
                except asyncio.CancelledError:
                    # P18-03: an external cancellation (real Ctrl+C, via
                    # asyncio.run()'s own cancellation pass) — the
                    # subprocess's whole process group is already
                    # terminated by `_default_subprocess_runner`/
                    # `run_in_new_process_group` before this exception
                    # ever reaches here. Finalize exactly like a timeout
                    # (never RUNNING, never a fabricated SUCCEEDED) but
                    # re-raise — never return an ExecutionResult: the
                    # caller (MVPManager) must see the real cancellation
                    # to emit its own live events and let it propagate,
                    # never silently treat this as a completed attempt.
                    loop_id = _read_ralph_loop_id(request.workspace)
                    self._execution_store.mark_interrupted(
                        request.execution_id, ralph_loop_id=loop_id, finished_at=self._clock()
                    )
                    raise
                except FileNotFoundError as exc:
                    self._execution_store.mark_failed(request.execution_id, finished_at=self._clock())
                    raise RalphLaunchError(f"could not launch {self._ralph_binary!r}: {exc}") from exc
                except RalphExecutionEngineError:
                    # e.g. UnsupportedBackendError raised while building the
                    # temporary config, before any subprocess was even
                    # launched: a known engine-level failure. Finalize the
                    # record before propagating — it must never stay RUNNING.
                    self._execution_store.mark_failed(request.execution_id, finished_at=self._clock())
                    raise
        finally:
            shutil.rmtree(runtime_dir, ignore_errors=True)

        if public_filter is not None:
            public_filter.finish()
        git_sha_after = _git_head_sha(request.workspace)
        ralph_loop_id = _read_ralph_loop_id(request.workspace)
        untracked_changes = _diff_untracked_files(
            untracked_before, _list_untracked_files_with_hashes(request.workspace)
        )

        if is_real_runner:
            try:
                _audit_worker_commit_identity(
                    workspace=request.workspace, worker=request.worker, execution_id=request.execution_id,
                    sha_before=git_sha_before, sha_after=git_sha_after,
                )
            except WorkerCommitIdentityMismatchError:
                self._execution_store.mark_failed(
                    request.execution_id, exit_code=exit_code, git_sha_after=git_sha_after,
                    ralph_loop_id=ralph_loop_id, finished_at=self._clock(),
                )
                raise

        try:
            events, stale_events = _read_ralph_events(request.workspace, events_before)
        except RalphEventParseError:
            self._execution_store.mark_failed(
                request.execution_id, exit_code=exit_code, git_sha_after=git_sha_after,
                ralph_loop_id=ralph_loop_id, finished_at=self._clock(),
            )
            raise

        verdict = _determine_verdict(
            events, success_topics=request.success_topics, failure_topics=request.failure_topics
        )
        event_anomaly = _event_anomaly(
            events, success_topics=request.success_topics, failure_topics=request.failure_topics,
            stale=stale_events,
        )

        if verdict is True:
            updated = self._execution_store.mark_succeeded(
                request.execution_id, exit_code=exit_code, git_sha_after=git_sha_after,
                ralph_loop_id=ralph_loop_id, finished_at=self._clock(),
            )
        else:
            # verdict is False (explicit failure event) or None (no
            # reliable terminal business event at all) — both finalize as
            # FAILED. exit_code is preserved as audit data either way, it
            # never overrides this business-event-driven decision.
            updated = self._execution_store.mark_failed(
                request.execution_id, exit_code=exit_code, git_sha_after=git_sha_after,
                ralph_loop_id=ralph_loop_id, finished_at=self._clock(),
            )

        if is_claude:
            # P21.1: raw Claude stdout/stderr may hold private data; the
            # public diagnostic excerpt is the allowlisted projection only.
            public_stdout = public_text_from_capture(stdout).encode()
            last_output, last_output_stream = _tail(public_stdout), "stdout" if public_stdout.strip() else None
        else:
            last_output = _tail(stderr) or _tail(stdout)
            last_output_stream = "stderr" if stderr.strip() else ("stdout" if stdout.strip() else None)
        return ExecutionResult(
            record=updated,
            events=tuple(events),
            exit_code=exit_code,
            stdout=_bounded(stdout),
            stderr=_bounded(stderr),
            untracked_changes=untracked_changes,
            last_output=last_output,
            last_output_stream=last_output_stream,
            event_anomaly=event_anomaly,
            deadline_extensions=deadline.extensions,
        )

    def _build_ralph_args(self, runtime_dir: Path, request: ExecutionRequest) -> list[str]:
        config_path, hats_path, prompt_path = _write_runtime_config(
            runtime_dir, request, self._effective_permission_mode(request.worker),
        )
        args = [self._ralph_binary, "run", "-a", "-q", "-c", str(config_path)]
        if hats_path is not None:
            args += ["-H", str(hats_path)]
        args += ["-P", str(prompt_path)]
        return args
