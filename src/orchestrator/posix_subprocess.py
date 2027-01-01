"""A single, shared POSIX process-group subprocess primitive (P18-03).

``ralph_execution_engine.py`` and ``validation.py`` each already ran a
subprocess via ``asyncio.create_subprocess_exec`` and killed only the
*direct* child on a timeout — never any descendant it may have spawned
(a real provider CLI launched by ``ralph``; a test runner's own worker
processes launched by ``pytest``/``npm``/...). This module is the one
place that launches a subprocess in its own session/process group and
terminates the *whole group* — never a second, divergent implementation
of the same primitive per caller (REUSE FIRST).

POSIX only, deliberately: this project makes no Windows support claim
anywhere else (no OS classifier, no conditional subprocess handling
elsewhere) — a Windows equivalent is real, separate, future work, never
built ahead of a demonstrated need (YAGNI).

Two real interruption sources are handled identically here, through one
code path, never two:

- a real command timeout (``asyncio.TimeoutError``, existing behavior);
- an external cancellation of the awaiting task
  (``asyncio.CancelledError`` — e.g. ``asyncio.run()``'s own cancellation
  pass on a real Ctrl+C, see ``ROADMAP.md`` P18-03). Neither is ever
  swallowed: both are re-raised, unchanged, after the process group is
  terminated and reaped — a caller decides what a timeout means for its
  own domain (``RalphTimeoutError``/``ValidationTimeoutError``); a
  cancellation always propagates as exactly that, never converted into
  a fabricated success.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
import os
import select
import signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, NamedTuple, Sequence

logger = logging.getLogger(__name__)

#: Progressive observation callback: ``(stream, text)`` where ``stream``
#: is ``"stdout"`` or ``"stderr"``. Purely observational (see
#: ``run_in_new_process_group``).
OutputObserver = Callable[[str, str], None]

#: Heartbeat callback: ``(elapsed_seconds)`` — real wall-clock time since
#: the process was launched. Carries no output, no progress claim.
HeartbeatObserver = Callable[[float], None]

#: Default silence (no stdout/stderr byte) after which one heartbeat is
#: emitted, then one per further silent interval. Bounded: never a busy loop.
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0

#: Upper bound, in characters, of any single chunk handed to an
#: ``OutputObserver`` — a line longer than this is split.
MAX_OBSERVED_CHUNK_CHARS = 4096
_READ_SIZE = 4096

#: How long to wait for a clean SIGTERM exit before escalating to
#: SIGKILL — short and fixed: this is cleanup after an already-decided
#: timeout/cancellation, never a second negotiation window.
GRACE_PERIOD_SECONDS = 5.0

#: How long the pipes are still read after the session was terminated; only a
#: descendant that left the session can hold them open that long.
_PARTIAL_DRAIN_SECONDS = 1.0


def partial_output(exc: BaseException) -> tuple[bytes, bytes]:
    """What ``(stdout, stderr)`` had been written when ``exc`` (a timeout or a
    cancellation raised by ``run_in_new_process_group``) cut the process."""
    return getattr(exc, "partial_output", (b"", b""))


#: How long the session may take to empty by itself once the launched command
#: has finished, before what is left is reported and terminated.
_LEFTOVER_GRACE_SECONDS = 0.5


@dataclass
class SessionReport:
    """What ``run_in_new_process_group`` observed about the session it launched."""

    sid: int | None = None
    #: ``"pid name"`` of processes terminated during marked cleanup.
    leftovers: list[str] = field(default_factory=list)
    survivors: list[str] = field(default_factory=list)
    cleanup_error: str | None = None

    def alive(self) -> list[int]:
        return [] if self.sid is None else _session_members(self.sid)


def _process_label(pid: int) -> str:
    try:
        name = Path(f"/proc/{pid}/comm").read_text(errors="replace").strip()
    except OSError:
        name = ""
    return f"{pid} {name or '?'}"


class SubprocessInactivityError(asyncio.TimeoutError):
    """Neither output bytes nor authentic worker activity arrived within the
    configured silence window."""

    produced_output: bool | None = None


#: Authentic-activity probe: returns a monotonically non-decreasing event
#: counter that only the supervised execution itself can advance, or raises.
ActivityProbe = Callable[[], int]

#: Upper bound for one probe call. A probe that does not answer in time is an
#: interrupted probe: it renews nothing.
_PROBE_CALL_TIMEOUT_SECONDS = 5.0


#: Upper bound for one progress check (it may run ``git`` on the workspace).
_PROGRESS_CALL_TIMEOUT_SECONDS = 30.0


class DeadlineExtension(NamedTuple):
    """Bounded postponements of the absolute limit, each earned by new progress.

    ``progressed`` answers "anything new since the previous call?" and runs off
    the event loop. ``on_decision`` receives ``(reason, used, elapsed)``, where
    ``reason`` is ``None`` for a granted extension, else why the run stops."""

    seconds: float
    max_count: int
    progressed: Callable[[], bool]
    on_decision: Callable[[str | None, int, float], None]


async def _check_progress(extension: DeadlineExtension, silence_left: float) -> bool:
    """Fail-closed: an error, a late or a non-``True`` answer earns nothing.

    Never waits past the end of the silence window: reading evidence must not
    keep a silent process alive."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(extension.progressed),
            timeout=max(min(_PROGRESS_CALL_TIMEOUT_SECONDS, silence_left), 0.01),
        ) is True
    except Exception as exc:  # type only: a message may name workspace files
        logger.warning("progress check failed (%s); no extension", type(exc).__name__)
        return False


def _decide(extension: DeadlineExtension, reason: str | None, used: int, elapsed: float) -> None:
    try:
        extension.on_decision(reason, used, elapsed)
    except Exception as exc:  # observational only
        logger.warning("deadline observer failed (%s); ignored", type(exc).__name__)


class TimedObservation(NamedTuple):
    after_seconds: float
    observe: Callable[[float], None]


_observation_slot = threading.Lock()


def _dispatch_observation(observation: TimedObservation, elapsed: float) -> None:
    # Neither the loop nor asyncio.run() at shutdown may wait for a stuck
    # observer. Bound the outstanding work to one daemon, with no backlog.
    if not _observation_slot.acquire(blocking=False):
        return

    def run() -> None:
        try:
            observation.observe(elapsed)
        except Exception:
            pass  # No retries or exception text in any journal.
        finally:
            _observation_slot.release()

    try:
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        _observation_slot.release()


class _ProbeState:
    def __init__(self, probe: ActivityProbe) -> None:
        self.probe = probe
        self.last: int | None = None  # None until the baseline has been read


async def _poll_probe(state: _ProbeState, interval: float) -> bool:
    """One probe reading. ``True`` only if the counter strictly advanced.

    Everything else renews nothing: the first reading (baseline), a probe that
    raises, answers late, returns a non-integer, or goes backwards. A
    cancellation is never swallowed (``CancelledError`` is not an
    ``Exception``), so an interrupted probe cannot be mistaken for activity."""
    try:
        value = await asyncio.wait_for(
            asyncio.to_thread(state.probe), timeout=min(_PROBE_CALL_TIMEOUT_SECONDS, max(interval, 0.01)),
        )
    except Exception:
        logger.debug("activity probe failed; no renewal", exc_info=True)
        return False
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return False
    if state.last is None:
        state.last = value
        return False
    if value > state.last:
        state.last = value
        return True
    return False


async def run_in_new_process_group(
    argv: Sequence[str], cwd: Path, timeout: float, *, env: Mapping[str, str] | None = None,
    on_output: OutputObserver | None = None,
    on_heartbeat: HeartbeatObserver | None = None,
    heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    inactivity_timeout: float | None = None,
    activity_probe: ActivityProbe | None = None,
    probe_interval: float = 60.0,
    observation: TimedObservation | None = None,
    extension: DeadlineExtension | None = None,
    session: SessionReport | None = None,
    mark: str | None = None,
) -> tuple[int, bytes, bytes]:
    """Runs ``argv`` in its own POSIX session/process group
    (``start_new_session=True``) so the whole group — not just the
    direct child — can be terminated together.

    Raises ``asyncio.TimeoutError`` (after terminating the group) on a
    real timeout, or re-raises ``asyncio.CancelledError`` (after
    terminating the group) if the awaiting task is cancelled — a caller
    translates the former into its own domain-specific timeout error;
    neither is ever swallowed. Both carry the output captured so far,
    see ``partial_output``.

    ``on_output`` (optional, ``None`` = exactly the previous behavior):
    stdout and stderr are drained concurrently and each decoded line
    (or, for the final output without a trailing newline, the remaining
    fragment) is passed to it as ``(stream, text)`` *while the process
    is still running*. Order is preserved per stream (not across
    streams); no chunk exceeds ``MAX_OBSERVED_CHUNK_CHARS``. The
    callback is observational only: an exception it raises is logged
    and ignored, never terminating the worker. The returned
    ``stdout``/``stderr`` are the complete captures, identical to the
    no-callback path.

    In a marked execution, cleanup only signals same-user processes with a
    readable matching mark, including processes that left the session.
    Unmarked callers retain session-based cleanup.

    Four notions are kept apart here, never merged:

    - the display heartbeat (``on_heartbeat``): "still running", proves
      nothing and never renews the silence window;
    - proof of worker output: real stdout/stderr bytes, and — only when
      ``activity_probe`` is given — a strict advance of that probe's counter;
    - the silence window (``inactivity_timeout``): sliding, renewed only by
      proof of worker output;
    - the absolute limit (``timeout``): never extended by activity. Only an
      ``extension`` postpones it, on *new progress*, a bounded number of
      times; it requires ``inactivity_timeout``, which stays in force.

    ``activity_probe`` is read at most once per ``probe_interval`` and only
    while the process runs; it requires ``inactivity_timeout``.
    In this same supervision loop, an optional one-shot observation
    receives elapsed time only and never counts as activity.
    """
    if inactivity_timeout is not None and inactivity_timeout <= 0:
        raise ValueError("inactivity_timeout must be positive")
    if activity_probe is not None and inactivity_timeout is None:
        raise ValueError("activity_probe requires inactivity_timeout")
    if probe_interval <= 0:
        raise ValueError("probe_interval must be positive")
    if extension is not None and inactivity_timeout is None:
        raise ValueError("extension requires inactivity_timeout")
    process = communication = completion = failure = None
    captured = (bytearray(), bytearray())
    child_env = dict(env) if env is not None else None
    if mark is not None:
        child_env = {**(os.environ if child_env is None else child_env), EXECUTION_MARK_ENV: mark}
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), env=child_env,
            stdin=asyncio.subprocess.DEVNULL,  # `codex exec` waits for the end of an inherited one
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        if session is not None:
            session.sid = process.pid
        started = time.monotonic()
        output_activity = [started]
        communication = asyncio.create_task(_communicate_observed(
            process, captured, on_output, on_heartbeat, heartbeat_interval, output_activity,
        ))
        completion = communication if mark is None else asyncio.create_task(_wait_for_leader(process, communication))
        if inactivity_timeout is None:
            done, _ = await asyncio.wait({completion}, timeout=timeout)
            if not done:
                raise asyncio.TimeoutError
            completion.result()
        else:
            deadline = started + timeout
            probe_state = _ProbeState(activity_probe) if activity_probe is not None else None
            next_probe = started
            used_extensions = 0
            # Progress older than this is absorbed, not counted: an extension
            # needs something new within the last ``extension.seconds``.
            checkpoint = max(started, deadline - extension.seconds) if extension is not None else None
            while True:
                now = time.monotonic()
                if mark is not None and completion.done():
                    completion.result()
                    break
                if (
                    probe_state is not None and now >= next_probe
                    and now < min(deadline, output_activity[0] + inactivity_timeout)
                    and process.returncode is None
                ):
                    next_probe = now + probe_interval
                    active = await _poll_probe(probe_state, probe_interval)
                    now = time.monotonic()
                    if active and process.returncode is None and now < min(
                        deadline, output_activity[0] + inactivity_timeout,
                    ):
                        output_activity[0] = now
                if checkpoint is not None and checkpoint <= now < deadline:
                    checkpoint = None
                    await _check_progress(extension, output_activity[0] + inactivity_timeout - now)
                    continue  # re-read the clock: the check takes time
                if now >= deadline:
                    if extension is not None and not completion.done() and process.returncode is None:
                        if now >= output_activity[0] + inactivity_timeout:
                            raise SubprocessInactivityError
                        reason = "max_extensions"
                        if used_extensions < extension.max_count:
                            reason = "no_new_progress"
                            progressed = await _check_progress(
                                extension, output_activity[0] + inactivity_timeout - now,
                            )
                            # The check took time: re-read the process, then the clock.
                            if process.returncode is not None and not completion.done():
                                await asyncio.wait({completion}, timeout=1.0)
                            if completion.done():  # finished meanwhile: keep its result
                                completion.result()
                                break
                            now = time.monotonic()
                            if now >= output_activity[0] + inactivity_timeout:
                                raise SubprocessInactivityError
                            if progressed and process.returncode is None:
                                used_extensions += 1
                                deadline += extension.seconds
                                checkpoint = None  # that check opened the next window
                                _decide(extension, None, used_extensions, now - started)
                                continue
                        _decide(extension, reason, used_extensions, now - started)
                    raise asyncio.TimeoutError
                if now >= output_activity[0] + inactivity_timeout:
                    raise SubprocessInactivityError
                if completion.done():
                    completion.result()
                    break
                wake = min(deadline, output_activity[0] + inactivity_timeout)
                if checkpoint is not None:
                    wake = min(wake, checkpoint)
                if observation is not None and process.returncode is None:
                    due = started + observation.after_seconds
                    if now >= due:
                        _dispatch_observation(observation, now - started)
                        observation = None
                        continue  # re-read the clock before waiting
                    wake = min(wake, due)
                if probe_state is not None:
                    wake = min(wake, next_probe)
                try:
                    await asyncio.wait_for(asyncio.shield(completion), max(wake - now, 0.001))
                except asyncio.TimeoutError:
                    continue
    except BaseException as exc:
        failure = exc
        if isinstance(exc, SubprocessInactivityError) and communication is not None:
            exc.produced_output = output_activity[0] != started
        raise
    finally:
        cleanup = asyncio.create_task(_finish_process(
            process, communication, completion, mark, session, failed=failure is not None,
        ))
        cancelled = None
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                cancelled = exc
        interrupted = cancelled or failure
        if isinstance(interrupted, (asyncio.TimeoutError, asyncio.CancelledError)):
            interrupted.partial_output = (bytes(captured[0]), bytes(captured[1]))
        if cancelled is not None:
            raise cancelled
    stdout, stderr = (
        (bytes(captured[0]), bytes(captured[1])) if communication.cancelled() else communication.result()
    )
    return process.returncode, stdout, stderr


async def _finish_process(
    process: asyncio.subprocess.Process | None, communication: asyncio.Task | None, completion: asyncio.Task | None,
    mark: str | None, session: SessionReport | None, *, failed: bool,
) -> None:
    try:
        if mark is not None:
            terminated, survivors = await _sweep_marked_processes([mark], GRACE_PERIOD_SECONDS)
            if session is not None:
                session.leftovers.extend(terminated)
                session.survivors.extend(survivors)
        elif process is not None:
            if failed:
                await _terminate_process_group(process)
            elif not await _session_ended(process, process.pid, _LEFTOVER_GRACE_SECONDS):
                leftovers = [_process_label(pid) for pid in _session_members(process.pid)]
                logger.warning("terminating %d process(es) left in the session", len(leftovers))
                if session is not None:
                    session.leftovers.extend(leftovers)
                await _terminate_process_group(process)
    except Exception as exc:
        # Cleanup problems are evidence, not the command's outcome.
        problem = f"process cleanup failed ({type(exc).__name__})"
        if session is not None:
            session.cleanup_error = problem
        else:
            logger.warning("%s", problem)
    finally:
        if completion is not None and completion is not communication:
            completion.cancel()
            await asyncio.gather(completion, return_exceptions=True)
        if process is not None and communication is not None:
            # Keep draining during TERM/KILL. Close the read ends if an
            # unsignalable descendant still holds the write ends open.
            done, _ = await asyncio.wait({communication}, timeout=_PARTIAL_DRAIN_SECONDS)
            if not done:
                for stream in (1, 2):
                    process._transport.get_pipe_transport(stream).close()
                await asyncio.wait({communication}, timeout=_TERMINATION_POLL_SECONDS)
                communication.cancel()
            await asyncio.gather(communication, return_exceptions=True)


async def _wait_for_leader(
    process: asyncio.subprocess.Process, communication: asyncio.Task,
) -> None:
    # Process.wait() can wait on inherited pipes even after the leader exits.
    while process.returncode is None and not communication.done():
        await asyncio.wait({communication}, timeout=_TERMINATION_POLL_SECONDS)
    if communication.done():
        communication.result()


def _notify(on_output: OutputObserver | None, stream: str, text: str) -> None:
    if on_output is None:
        return
    for start in range(0, len(text), MAX_OBSERVED_CHUNK_CHARS):
        try:
            on_output(stream, text[start:start + MAX_OBSERVED_CHUNK_CHARS])
        except Exception:  # observational only — never kills the worker
            logger.warning("output observer failed for %s; ignored", stream, exc_info=True)


async def _drain(
    reader: asyncio.StreamReader, stream: str, captured: bytearray, on_output: OutputObserver | None,
    activity: list[float] | None = None,
    output_activity: list[float] | None = None,
) -> bytes:
    """Reads ``reader`` to EOF into ``captured``, notifying
    ``on_output`` line by line (plus the final unterminated fragment)."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    while True:
        data = await reader.read(_READ_SIZE)
        if not data:
            break
        captured += data
        if activity is not None:
            activity[0] = time.monotonic()
            if output_activity is not None:
                output_activity[0] = activity[0]
        pending += decoder.decode(data)
        *lines, pending = pending.split("\n")
        for line in lines:
            _notify(on_output, stream, line + "\n")
        if len(pending) >= MAX_OBSERVED_CHUNK_CHARS:  # bound memory on newline-free output
            _notify(on_output, stream, pending)
            pending = ""
    pending += decoder.decode(b"", final=True)
    if pending:
        _notify(on_output, stream, pending)
    return bytes(captured)


async def _heartbeat(
    process: "asyncio.subprocess.Process", on_heartbeat: HeartbeatObserver,
    interval: float, started: float, activity: list[float],
) -> None:
    """Emits only while the direct process is running and output is silent."""
    while True:
        await asyncio.sleep(max(activity[0] + interval - time.monotonic(), 0.0))
        if process.returncode is not None:
            return
        now = time.monotonic()
        if now - activity[0] < interval:
            continue  # output arrived meanwhile — silence restarted
        activity[0] = now
        try:
            on_heartbeat(now - started)
        except Exception:  # observational only
            logger.warning("heartbeat observer failed; ignored", exc_info=True)


async def _communicate_observed(
    process: "asyncio.subprocess.Process", captured: tuple[bytearray, bytearray],
    on_output: OutputObserver | None,
    on_heartbeat: HeartbeatObserver | None = None,
    heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    output_activity: list[float] | None = None,
) -> tuple[bytes, bytes]:
    assert process.stdout is not None and process.stderr is not None
    started = time.monotonic()
    activity = [started]
    tasks = [
        asyncio.ensure_future(_drain(process.stdout, "stdout", captured[0], on_output, activity, output_activity)),
        asyncio.ensure_future(_drain(process.stderr, "stderr", captured[1], on_output, activity, output_activity)),
    ]
    beat = None
    if on_heartbeat is not None:
        beat = asyncio.ensure_future(_heartbeat(process, on_heartbeat, max(heartbeat_interval, 0.01), started, activity))
        tasks.append(beat)
    try:
        stdout, stderr = await asyncio.gather(*tasks[:2])
        await process.wait()
        if beat is not None:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return stdout, stderr


#: Poll interval while waiting for every member of the launched session
#: to exit during termination.
_TERMINATION_POLL_SECONDS = 0.05

#: Environment variable carrying the unique mark of one governed execution,
#: inherited by every descendant so processes that detached into their own
#: session (setsid) can still be found and terminated at the end of the
#: execution (WI-PROC-01).
EXECUTION_MARK_ENV = "RALPH_EXECUTION_MARK"


def _has_execution_mark(pid: int, needle: bytes) -> bool:
    try:
        with open(f"/proc/{pid}/status", "rb") as handle:
            uid = str(os.geteuid()).encode()
            if not any(line.split()[1:3] == [uid, uid] for line in handle if line.startswith(b"Uid:")):
                return False
        with open(f"/proc/{pid}/environ", "rb") as handle:
            return needle in handle.read().split(b"\x00")
    except OSError:
        return False


async def _sweep_marked_processes(marks: Iterable[str], grace: float) -> tuple[list[str], list[str]]:
    """Use pidfds for both signals and for observing the actual exits.

    Terminates every same-user process whose environment bears any of
    ``marks`` (a past execution's ``RALPH_EXECUTION_MARK``), including
    processes that detached into their own session. A process without a
    readable matching mark, or a recycled PID, is never signaled.
    """
    needles = [os.fsencode(f"{EXECUTION_MARK_ENV}={mark}") for mark in dict.fromkeys(marks)]
    poller = select.poll()
    targets: dict[int, tuple[int, str]] = {}
    kill_after: dict[int, float] = {}
    signaled: set[int] = set()
    terminated: list[str] = []
    deadline = time.monotonic() + 3 * grace  # bound cleanup even if TERM handlers keep forking

    def send(fd: int, sig: int) -> None:
        try:
            signal.pidfd_send_signal(fd, sig)
        except (ProcessLookupError, PermissionError):
            return
        signaled.add(fd)

    def _has_any_mark(pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/status", "rb") as handle:
                uid = str(os.geteuid()).encode()
                if not any(line.split()[1:3] == [uid, uid] for line in handle if line.startswith(b"Uid:")):
                    return False
        except OSError:
            return False
        try:
            with open(f"/proc/{pid}/environ", "rb") as handle:
                env = handle.read().split(b"\x00")
        except OSError:
            return False
        return any(needle in env for needle in needles)

    def discover() -> None:
        known = {pid for pid, _ in targets.values()}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == os.getpid() or pid in known:
                continue
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            try:
                # Pin the identity before inspecting /proc. If the PID is
                # reused during inspection, the fd still refers to the dead process.
                if _has_any_mark(pid):
                    targets[fd] = pid, _process_label(pid)
                    poller.register(fd, select.POLLIN)
                    send(fd, signal.SIGTERM)
                    kill_after[fd] = min(time.monotonic() + grace, deadline - grace)
            finally:
                if fd not in targets:
                    os.close(fd)

    try:
        discover()
        while targets:
            exited = poller.poll(0)
            for fd, _ in exited:
                _, label = targets.pop(fd)
                kill_after.pop(fd, None)
                poller.unregister(fd)
                os.close(fd)
                if fd in signaled:
                    terminated.append(label)
                    signaled.remove(fd)
            if exited:
                discover()  # a process may have forked while handling TERM
            now = time.monotonic()
            for fd, due in list(kill_after.items()):
                if now >= due:
                    del kill_after[fd]
                    if _has_any_mark(targets[fd][0]):
                        send(fd, signal.SIGKILL)
            if not targets or now >= deadline:
                break
            await asyncio.sleep(_TERMINATION_POLL_SECONDS)
        return terminated, [label for _, label in targets.values()]
    finally:
        for fd in targets:
            os.close(fd)


def _session_members(sid: int) -> list[int]:
    """Live (non-zombie) processes whose session id is ``sid``.

    ``ralph`` and the provider CLI it launches each move into their own
    process group, but they stay in the session this module started, so
    the session — not the direct child's group — is what must end."""
    members: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return _session_members_from_ps(sid)
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                stat = handle.read().decode(errors="replace")
        except OSError:
            continue
        fields = stat[stat.rfind(")") + 2:].split()
        if len(fields) > 3 and fields[0] != "Z" and int(fields[3]) == sid:
            members.append(int(entry))
    return members


def _session_members_from_ps(sid: int) -> list[int]:
    import subprocess

    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,sess=,stat="], capture_output=True, text=True).stdout
    except OSError:
        return []
    members = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == str(sid) and not parts[2].startswith("Z"):
            members.append(int(parts[0]))
    return members


def _signal_session(sid: int, sig: int) -> None:
    for pid in _session_members(sid):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


async def _session_ended(process: "asyncio.subprocess.Process", sid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if process.returncode is not None and not _session_members(sid):
            return True
        if time.monotonic() >= deadline:
            return False
        if process.returncode is not None:
            await asyncio.sleep(_TERMINATION_POLL_SECONDS)
            continue
        try:
            await asyncio.wait_for(asyncio.shield(process.wait()), timeout=_TERMINATION_POLL_SECONDS)
        except asyncio.TimeoutError:
            pass


async def _terminate_process_group(process: "asyncio.subprocess.Process") -> None:
    """SIGTERM every process of the launched session — the direct child's
    group and any group a descendant created inside that session — then
    SIGKILL whatever is still alive after ``GRACE_PERIOD_SECONDS``, and
    return only once the direct child is reaped and no session member is
    left. Never raises on a session that already exited on its own."""
    sid = process.pid  # start_new_session=True: the child leads its own session
    _signal_session(sid, signal.SIGTERM)
    if await _session_ended(process, sid, GRACE_PERIOD_SECONDS):
        return
    _signal_session(sid, signal.SIGKILL)
    await _session_ended(process, sid, GRACE_PERIOD_SECONDS)
    await asyncio.shield(process.wait())
