"""Tests for ``orchestrator.posix_subprocess`` (P18-03): the shared
POSIX process-group primitive ``ralph_execution_engine.py`` and
``validation.py`` both delegate to.

Real subprocesses (``sh``/``sleep``) are used here on purpose — this is
exactly what proves the whole process group is actually terminated, not
just the direct child — but never a real provider/Ralph/pytest-under-test
process. Linux only (matches this project's own CI, ``ubuntu-latest``);
no Windows support is claimed anywhere in this project.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from orchestrator import posix_subprocess as posix
from orchestrator.posix_subprocess import SubprocessInactivityError, run_in_new_process_group, partial_output

# A shell that backgrounds a real child (`sleep`), records its PID, then
# waits on it — so the *direct* child (`sh`) has its own real descendant,
# exactly like `ralph` launching a real provider CLI.
_SPAWN_CHILD_SCRIPT = "sleep 30 & echo $! > child.pid; wait"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _read_child_pid(cwd: Path) -> int:
    return int((cwd / "child.pid").read_text().strip())


class TestTimeout:
    def test_timeout_terminates_the_whole_process_group_not_just_the_direct_child(
        self, tmp_path: Path,
    ) -> None:
        with pytest.raises(asyncio.TimeoutError):
            asyncio.run(run_in_new_process_group(["sh", "-c", _SPAWN_CHILD_SCRIPT], tmp_path, timeout=0.3))

        child_pid = _read_child_pid(tmp_path)
        time.sleep(0.3)  # let signal delivery/process teardown settle
        assert not _pid_alive(child_pid)


class TestInactivity:
    def test_silent_process_and_child_are_terminated_despite_heartbeats(self, tmp_path: Path) -> None:
        beats: list[float] = []
        with pytest.raises(SubprocessInactivityError):
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", _SPAWN_CHILD_SCRIPT], tmp_path, 2,
                inactivity_timeout=0.35, on_heartbeat=beats.append, heartbeat_interval=0.1,
            ))
        time.sleep(0.2)
        assert beats and not _pid_alive(_read_child_pid(tmp_path))

    def test_output_resets_inactivity_from_actual_bytes(self, tmp_path: Path) -> None:
        code, out, _ = asyncio.run(run_in_new_process_group(
            ["sh", "-c", "sleep 0.2; echo first; sleep 0.2; echo second"], tmp_path, 2,
            inactivity_timeout=0.3,
        ))
        assert code == 0 and out == b"first\nsecond\n"

    def test_output_then_silence_still_times_out(self, tmp_path: Path) -> None:
        with pytest.raises(SubprocessInactivityError):
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", "echo active; sleep 3"], tmp_path, 2,
                inactivity_timeout=0.3,
            ))

    def test_absolute_deadline_wins_despite_continuous_output(self, tmp_path: Path) -> None:
        with pytest.raises(asyncio.TimeoutError) as exc:
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", "while true; do echo active; sleep 0.1; done"], tmp_path, 0.5,
                inactivity_timeout=0.3,
            ))
        assert not isinstance(exc.value, SubprocessInactivityError)

    def test_absolute_deadline_still_applies_when_output_observer_blocks(self, tmp_path: Path) -> None:
        with pytest.raises(asyncio.TimeoutError) as exc:
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", "echo active"], tmp_path, 0.3,
                inactivity_timeout=0.9, on_output=lambda stream, text: time.sleep(0.5),
            ))
        assert not isinstance(exc.value, SubprocessInactivityError)

    def test_cancellation_with_inactivity_supervision_reaps_child(self, tmp_path: Path) -> None:
        async def _drive() -> None:
            task = asyncio.create_task(run_in_new_process_group(
                ["sh", "-c", _SPAWN_CHILD_SCRIPT], tmp_path, 30, inactivity_timeout=5,
            ))
            for _ in range(50):
                if (tmp_path / "child.pid").exists():
                    break
                await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_drive())
        assert not _pid_alive(_read_child_pid(tmp_path))


class TestCancellation:
    def test_cancellation_terminates_the_whole_process_group_and_reraises_cancelled_error(
        self, tmp_path: Path,
    ) -> None:
        async def _drive() -> None:
            task = asyncio.ensure_future(
                run_in_new_process_group(["sh", "-c", _SPAWN_CHILD_SCRIPT], tmp_path, timeout=30)
            )
            # Give the shell a real moment to actually start, background
            # `sleep`, and write its PID file before cancelling.
            for _ in range(50):
                if (tmp_path / "child.pid").exists():
                    break
                await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_drive())

        child_pid = _read_child_pid(tmp_path)
        time.sleep(0.3)
        assert not _pid_alive(child_pid)

    def test_cancellation_never_swallowed_as_a_success(self, tmp_path: Path) -> None:
        """A cancellation must never be observed as a normal return —
        this is the exact bug class P18-03 exists to close (see
        ROADMAP.md: a plain asyncio.to_thread(...) call could silently
        keep running after the awaiting task moved on)."""
        async def _drive() -> str:
            task = asyncio.ensure_future(
                run_in_new_process_group(["sh", "-c", "sleep 30"], tmp_path, timeout=30)
            )
            await asyncio.sleep(0.1)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                return "cancelled"
            return "NOT cancelled — bug"

        assert asyncio.run(_drive()) == "cancelled"


# Like `ralph` and the provider CLI it launches: a descendant that moves
# into its own process group inside the launched session and ignores
# SIGTERM, while the direct child exits at once on SIGTERM.
_OWN_GROUP_DESCENDANT = (
    "import os, signal, time; os.setpgid(0, 0); "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open('child.pid.tmp', 'w').write(str(os.getpid())); os.rename('child.pid.tmp', 'child.pid'); "
    "time.sleep(30)"
)
_OWN_GROUP_DESCENDANT_SCRIPT = (
    f"trap 'exit 0' TERM; {sys.executable} -c \"{_OWN_GROUP_DESCENDANT}\" & wait"
)


class TestDescendantInItsOwnProcessGroup:
    def _cancel_after_start(self, tmp_path: Path) -> None:
        async def _drive() -> None:
            task = asyncio.ensure_future(
                run_in_new_process_group(["sh", "-c", _OWN_GROUP_DESCENDANT_SCRIPT], tmp_path, timeout=30)
            )
            for _ in range(100):
                if (tmp_path / "child.pid").exists():
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_drive())

    def test_descendant_is_in_another_group_of_the_same_session(self, tmp_path: Path) -> None:
        async def _drive() -> None:
            task = asyncio.ensure_future(
                run_in_new_process_group(["sh", "-c", _OWN_GROUP_DESCENDANT_SCRIPT], tmp_path, timeout=30)
            )
            for _ in range(100):
                if (tmp_path / "child.pid").exists():
                    break
                await asyncio.sleep(0.02)
            child = _read_child_pid(tmp_path)
            assert os.getpgid(child) == child  # its own group, like ralph/codex
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_drive())

    def test_cancellation_returns_only_after_the_whole_session_is_gone(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        import orchestrator.posix_subprocess as module

        monkeypatch.setattr(module, "GRACE_PERIOD_SECONDS", 0.5)
        self._cancel_after_start(tmp_path)
        # No settling sleep: termination must be complete when the call returns.
        assert not _pid_alive(_read_child_pid(tmp_path))

    def test_timeout_also_terminates_a_descendant_in_its_own_group(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        import orchestrator.posix_subprocess as module

        monkeypatch.setattr(module, "GRACE_PERIOD_SECONDS", 0.5)
        with pytest.raises(asyncio.TimeoutError):
            asyncio.run(run_in_new_process_group(["sh", "-c", _OWN_GROUP_DESCENDANT_SCRIPT], tmp_path, timeout=0.5))
        assert not _pid_alive(_read_child_pid(tmp_path))


class TestNormalCompletion:
    def test_normal_completion_returns_real_exit_code_and_output(self, tmp_path: Path) -> None:
        returncode, stdout, _stderr = asyncio.run(
            run_in_new_process_group(["sh", "-c", "echo hello"], tmp_path, timeout=5)
        )
        assert returncode == 0
        assert stdout.strip() == b"hello"


class TestProgressiveOutput:
    @staticmethod
    def _run(script: str, tmp_path: Path, timeout: float = 10, observer=None):
        seen: list[tuple[str, str, float]] = []

        def _obs(stream: str, text: str) -> None:
            seen.append((stream, text, time.monotonic()))
            if observer:
                observer(stream, text)

        result = asyncio.run(
            run_in_new_process_group(["sh", "-c", script], tmp_path, timeout, on_output=_obs)
        )
        return result, seen

    def test_streams_separate_ordered_with_final_fragment_and_full_captures(self, tmp_path: Path) -> None:
        script = "echo o1; echo e1 >&2; echo o2; echo e2 >&2; printf tail"
        (code, out, err), seen = self._run(script, tmp_path)
        assert code == 0
        assert out == b"o1\no2\ntail" and err == b"e1\ne2\n"
        assert [t for s, t, _ in seen if s == "stdout"] == ["o1\n", "o2\n", "tail"]
        assert [t for s, t, _ in seen if s == "stderr"] == ["e1\n", "e2\n"]

    def test_progress_is_delivered_before_process_exit(self, tmp_path: Path) -> None:
        start = time.monotonic()
        _, seen = self._run("echo first; sleep 1; echo last", tmp_path)
        first = next(t for s, text, t in seen if text == "first\n")
        assert first - start < 0.8

    def test_chunks_are_bounded(self, tmp_path: Path) -> None:
        from orchestrator.posix_subprocess import MAX_OBSERVED_CHUNK_CHARS

        (_, out, _), seen = self._run("head -c 20000 /dev/zero | tr '\\0' x", tmp_path)
        assert len(out) == 20000
        assert all(len(t) <= MAX_OBSERVED_CHUNK_CHARS for _, t, _ in seen)
        assert sum(len(t) for _, t, _ in seen) == 20000

    def test_both_busy_streams_are_drained_concurrently(self, tmp_path: Path) -> None:
        script = (
            "head -c 131072 /dev/zero | tr '\\0' o & "
            "head -c 131072 /dev/zero | tr '\\0' e >&2 & wait"
        )
        (code, out, err), seen = self._run(script, tmp_path)
        assert code == 0
        assert out == b"o" * 131072 and err == b"e" * 131072
        assert "".join(text for stream, text, _ in seen if stream == "stdout") == out.decode()
        assert "".join(text for stream, text, _ in seen if stream == "stderr") == err.decode()

    def test_absent_callback_preserves_behavior(self, tmp_path: Path) -> None:
        code, out, err = asyncio.run(
            run_in_new_process_group(["sh", "-c", "echo a; echo b >&2"], tmp_path, 10)
        )
        assert (code, out, err) == (0, b"a\n", b"b\n")

    def test_failing_callback_does_not_terminate_worker(self, tmp_path: Path) -> None:
        def _boom(stream: str, text: str) -> None:
            raise RuntimeError("observer bug")

        (code, out, _), seen = self._run("echo a; echo b", tmp_path, observer=_boom)
        assert code == 0 and out == b"a\nb\n" and len(seen) == 2

    def test_timeout_terminates_group_with_observer(self, tmp_path: Path) -> None:
        script = "sleep 30 & echo $! > child.pid; echo started; wait"
        seen: list[str] = []
        with pytest.raises(asyncio.TimeoutError):
            asyncio.run(
                run_in_new_process_group(
                    ["sh", "-c", script], tmp_path, 0.5, on_output=lambda s, t: seen.append(t)
                )
            )
        time.sleep(0.3)
        assert seen == ["started\n"]
        assert not _pid_alive(_read_child_pid(tmp_path))

    def test_cancellation_terminates_group_with_observer(self, tmp_path: Path) -> None:
        async def _drive() -> None:
            task = asyncio.ensure_future(
                run_in_new_process_group(
                    ["sh", "-c", _SPAWN_CHILD_SCRIPT], tmp_path, 30, on_output=lambda s, t: None
                )
            )
            await asyncio.sleep(0.5)
            task.cancel()
            await task

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(_drive())
        time.sleep(0.3)
        assert not _pid_alive(_read_child_pid(tmp_path))


class TestHeartbeat:
    @staticmethod
    def _run(script: str, tmp_path: Path, interval: float = 0.2, heartbeat=None):
        events: list[tuple[str, object]] = []

        def _beat(elapsed: float) -> None:
            events.append(("beat", elapsed))
            if heartbeat:
                heartbeat(elapsed)

        result = asyncio.run(run_in_new_process_group(
            ["sh", "-c", script], tmp_path, 10,
            on_output=lambda s, t: events.append(("out", t)),
            on_heartbeat=_beat, heartbeat_interval=interval,
        ))
        return result, events

    def test_silence_emits_bounded_heartbeats_with_real_elapsed(self, tmp_path: Path) -> None:
        (code, out, _), events = self._run("sleep 1", tmp_path)
        beats = [e for k, e in events if k == "beat"]
        assert code == 0 and out == b""
        assert 2 <= len(beats) <= 5  # ~1s / 0.2s, never a busy loop
        assert beats == sorted(beats) and 0.15 <= beats[0] < 0.6 and beats[-1] <= 1.5

    def test_output_resumes_after_heartbeat_and_resets_silence(self, tmp_path: Path) -> None:
        _, events = self._run("sleep 0.5; echo back; sleep 0.1; echo again", tmp_path)
        kinds = [k for k, _ in events]
        assert "beat" in kinds
        assert kinds.index("beat") < kinds.index("out")
        assert [t for k, t in events if k == "out"] == ["back\n", "again\n"]
        assert kinds.count("beat") <= 3  # chatty phase emits none

    def test_no_heartbeat_while_output_keeps_flowing(self, tmp_path: Path) -> None:
        _, events = self._run("for i in 1 2 3 4 5; do echo $i; sleep 0.1; done", tmp_path, interval=0.4)
        assert all(k != "beat" for k, _ in events)

    def test_no_heartbeat_after_process_exits_with_pipe_held_open(self, tmp_path: Path) -> None:
        # The background child inherits stdout/stderr; draining waits for it,
        # but the direct process whose execution we report has exited.
        (code, out, err), events = self._run("sleep 0.7 & exit 0", tmp_path, interval=0.1)
        assert (code, out, err) == (0, b"", b"")
        assert all(kind != "beat" for kind, _ in events)

    def test_failing_heartbeat_callback_is_isolated(self, tmp_path: Path) -> None:
        def boom(_: float) -> None:
            raise RuntimeError("renderer bug")

        (code, out, _), events = self._run("sleep 0.5; echo ok", tmp_path, heartbeat=boom)
        assert code == 0 and out == b"ok\n"
        assert any(k == "beat" for k, _ in events)

    def test_heartbeat_without_output_observer_keeps_captures(self, tmp_path: Path) -> None:
        beats: list[float] = []
        code, out, err = asyncio.run(run_in_new_process_group(
            ["sh", "-c", "sleep 0.5; echo ok; echo e >&2"], tmp_path, 10,
            on_heartbeat=beats.append, heartbeat_interval=0.2,
        ))
        assert (code, out, err) == (0, b"ok\n", b"e\n") and beats

    def test_timeout_stops_heartbeats_and_still_raises(self, tmp_path: Path) -> None:
        beats: list[float] = []
        with pytest.raises(asyncio.TimeoutError):
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", "sleep 30"], tmp_path, 0.6,
                on_heartbeat=beats.append, heartbeat_interval=0.2,
            ))
        assert beats


# A worker that "does something" at a steady pace without printing anything:
# one byte appended to a counter file per tick (a stand-in for the bridge marker).
_TICKER = (
    "import sys, time\n"
    "path, period, total = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])\n"
    "end = time.time() + total\n"
    "while time.time() < end:\n"
    "    open(path, 'ab').write(b'.')\n"
    "    time.sleep(period)\n"
)


def _counter(tmp_path: Path):
    path = tmp_path / "counter"
    path.touch()
    return path, (lambda: os.stat(path).st_size)


def _ticker(path: Path, period: float, total: float) -> list[str]:
    return [sys.executable, "-c", _TICKER, str(path), str(period), str(total)]


class TestActivityProbe:
    """Accelerated clock: the production 60 s / 900 s / 1800 s trio is scaled
    to 0.1 s / 0.5 s / 1 s, with real subprocesses and real signals."""

    def test_authentic_activity_slides_the_window_far_beyond_one_window(self, tmp_path: Path) -> None:
        path, probe = _counter(tmp_path)
        started = time.monotonic()
        code, out, err = asyncio.run(run_in_new_process_group(
            _ticker(path, 0.1, 1.6), tmp_path, 10,
            inactivity_timeout=0.5, activity_probe=probe, probe_interval=0.1,
        ))
        assert (code, out, err) == (0, b"", b"")
        assert time.monotonic() - started > 1.5  # three windows long, never killed

    def test_silence_without_authentic_activity_is_still_killed(self, tmp_path: Path) -> None:
        _, probe = _counter(tmp_path)
        started = time.monotonic()
        with pytest.raises(SubprocessInactivityError):
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", _SPAWN_CHILD_SCRIPT], tmp_path, 10,
                inactivity_timeout=0.5, activity_probe=probe, probe_interval=0.1,
            ))
        assert time.monotonic() - started < 3
        time.sleep(0.2)
        assert not _pid_alive(_read_child_pid(tmp_path))

    def test_absolute_limit_is_distinct_and_never_extended_by_activity(self, tmp_path: Path) -> None:
        path, probe = _counter(tmp_path)
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError) as exc:
            asyncio.run(run_in_new_process_group(
                _ticker(path, 0.1, 30), tmp_path, 1.0,
                inactivity_timeout=0.5, activity_probe=probe, probe_interval=0.1,
            ))
        assert not isinstance(exc.value, SubprocessInactivityError)
        assert 0.9 < time.monotonic() - started < 4

    def test_display_heartbeat_never_renews_the_window(self, tmp_path: Path) -> None:
        _, probe = _counter(tmp_path)
        beats: list[float] = []
        with pytest.raises(SubprocessInactivityError):
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", "sleep 5"], tmp_path, 10, on_heartbeat=beats.append, heartbeat_interval=0.1,
                inactivity_timeout=0.5, activity_probe=probe, probe_interval=0.1,
            ))
        assert beats

    def test_output_bytes_still_renew_the_window_alongside_the_probe(self, tmp_path: Path) -> None:
        _, probe = _counter(tmp_path)
        code, out, _ = asyncio.run(run_in_new_process_group(
            ["sh", "-c", "for i in 1 2 3 4 5 6; do sleep 0.2; echo $i; done"], tmp_path, 10,
            inactivity_timeout=0.5, activity_probe=probe, probe_interval=0.1,
        ))
        assert code == 0 and out.split() == [b"1", b"2", b"3", b"4", b"5", b"6"]

    def test_a_failing_probe_renews_nothing(self, tmp_path: Path) -> None:
        path, _ = _counter(tmp_path)

        def broken() -> int:
            raise OSError("marker unreadable")

        with pytest.raises(SubprocessInactivityError):
            asyncio.run(run_in_new_process_group(
                _ticker(path, 0.1, 30), tmp_path, 10,
                inactivity_timeout=0.5, activity_probe=broken, probe_interval=0.1,
            ))

    def test_a_probe_that_answers_too_late_renews_nothing(self, tmp_path: Path) -> None:
        calls = []

        def slow() -> int:
            calls.append(1)
            time.sleep(0.6)  # longer than the bounded probe call
            return len(calls)

        with pytest.raises(SubprocessInactivityError):
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", "sleep 5"], tmp_path, 10,
                inactivity_timeout=0.5, activity_probe=slow, probe_interval=0.1,
            ))

    @pytest.mark.parametrize("values", [[5, 5, 5], [5, 4, 3, 2], [5, "6", 7.5, None, True]])
    def test_only_a_strict_advance_counts(self, tmp_path: Path, values: list) -> None:
        iterator = iter(values)

        def probe():
            return next(iterator, values[-1])

        with pytest.raises(SubprocessInactivityError):
            asyncio.run(run_in_new_process_group(
                ["sh", "-c", "sleep 5"], tmp_path, 10,
                inactivity_timeout=0.6, activity_probe=probe, probe_interval=0.1,
            ))

    def test_probe_is_read_at_most_once_per_interval(self, tmp_path: Path) -> None:
        reads = []

        def probe() -> int:
            reads.append(time.monotonic())
            return 0

        asyncio.run(run_in_new_process_group(
            ["sh", "-c", "sleep 1"], tmp_path, 10,
            inactivity_timeout=5, activity_probe=probe, probe_interval=0.25,
        ))
        assert 3 <= len(reads) <= 6
        assert all(later - earlier >= 0.2 for earlier, later in zip(reads, reads[1:]))

    def test_cancellation_is_never_swallowed_by_the_probe_loop(self, tmp_path: Path) -> None:
        async def _drive() -> None:
            task = asyncio.create_task(run_in_new_process_group(
                ["sh", "-c", _SPAWN_CHILD_SCRIPT], tmp_path, 30,
                inactivity_timeout=5, activity_probe=lambda: 0, probe_interval=0.1,
            ))
            for _ in range(100):
                if (tmp_path / "child.pid").exists():
                    break
                await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_drive())
        assert not _pid_alive(_read_child_pid(tmp_path))

    def test_probe_requires_a_silence_window(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            asyncio.run(run_in_new_process_group(["true"], tmp_path, 5, activity_probe=lambda: 0))


class TestPartialOutput:
    @pytest.mark.parametrize("marked", [False, True])
    def test_a_timeout_carries_what_was_written_including_on_sigterm(self, tmp_path: Path, marked) -> None:
        script = (
            "import signal, sys, time\n"
            "def stop(*_):\n"
            "    print('stopping', flush=True)\n"
            "    sys.exit(1)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "print('started', flush=True)\n"
            "print('warning', file=sys.stderr, flush=True)\n"
            "sys.stdout.write('no newline'); sys.stdout.flush()\n"
            "time.sleep(60)\n"
        )
        with pytest.raises(asyncio.TimeoutError) as caught:
            mark = uuid.uuid4().hex if marked else None
            asyncio.run(run_in_new_process_group([sys.executable, "-c", script], tmp_path, 1.0, mark=mark))
        stdout, stderr = partial_output(caught.value)
        assert stdout == b"started\nno newlinestopping\n"
        assert stderr == b"warning\n"


def test_the_command_never_waits_on_the_stdin_of_the_launcher(tmp_path):
    """``codex exec`` reads stdin to its end before starting: inheriting an
    open pipe from the launching shell hung every worker until the silence limit."""
    read_end, write_end = os.pipe()
    saved = os.dup(0)
    os.dup2(read_end, 0)
    try:
        returncode, stdout, _ = asyncio.run(run_in_new_process_group(
            [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], tmp_path, timeout=5,
        ))
    finally:
        os.dup2(saved, 0)
        for fd in (saved, read_end, write_end):
            os.close(fd)
    assert (returncode, stdout.strip()) == (0, b"''")


#: A script that spawns a grandchild in its own session, inherits the
#: execution mark through the environment, writes the grandchild's pid to a
#: file, then exits — the grandchild outlives the direct child and lives
#: outside the launched session (like OpenCode's shell in another session).
_DETACHED_GRANDCHILD = (
    "import os, subprocess, sys\n"
    "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
    " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)\n"
    "open(sys.argv[1], 'w').write(str(grandchild.pid))\n"
    "sys.exit(0)\n"
)


def _marked_env(mark: str) -> dict[str, str]:
    """Environment a governed execution hands to its child: its own environ
    plus the unique execution mark."""
    return {**os.environ, "RALPH_EXECUTION_MARK": mark}


def _read_detached_pid(pidfile: Path) -> int:
    return int(pidfile.read_text().strip())


def _pid_running(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat[stat.rfind(")") + 2] != "Z"


@pytest.fixture
def detached_pidfile(tmp_path):
    pidfile = tmp_path / "detached.pid"
    try:
        yield pidfile
    finally:
        if pidfile.exists():
            lines = pidfile.read_text().splitlines()
            for line in lines:
                try:
                    fd = os.pidfd_open(int(line))
                except ProcessLookupError:
                    continue
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                finally:
                    os.close(fd)


def test_monitoring_exception_does_not_leave_marked_processes(tmp_path, monkeypatch, detached_pidfile):
    mark = uuid.uuid4().hex
    script = _DETACHED_GRANDCHILD.replace(
        "str(grandchild.pid)", "f'{os.getpid()}\\n{grandchild.pid}'",
    ).replace("sys.exit(0)", "import time; time.sleep(10)")

    async def broken_monitor(*args):
        async with asyncio.timeout(3):
            while not detached_pidfile.exists() or not detached_pidfile.read_text():
                await asyncio.sleep(0.01)
        raise RuntimeError("pipe monitor failed")

    monkeypatch.setattr(posix, "_communicate_observed", broken_monitor)
    with pytest.raises(RuntimeError, match="pipe monitor failed"):
        asyncio.run(run_in_new_process_group(
            [sys.executable, "-c", script, str(detached_pidfile)], tmp_path, 5,
            env=_marked_env(mark), mark=mark,
        ))
    parent, child = map(int, detached_pidfile.read_text().splitlines())
    assert not _pid_running(parent)
    assert not _pid_running(child)


@pytest.mark.parametrize("ineligible", ["unmarked", "unreadable", "other_user"])
def test_same_session_cleanup_requires_a_readable_matching_mark(tmp_path, monkeypatch, detached_pidfile, ineligible):
    mark = uuid.uuid4().hex
    pidfile = detached_pidfile
    script = _DETACHED_GRANDCHILD.replace("start_new_session=True", "env=" + (
        "{k: v for k, v in os.environ.items() if k != 'RALPH_EXECUTION_MARK'}"
        if ineligible == "unmarked" else "os.environ"
    ))
    original_open = builtins.open

    def open_environ(path, *args, **kwargs):
        if pidfile.exists():
            proc = f"/proc/{_read_detached_pid(pidfile)}"
            if ineligible == "unreadable" and path == f"{proc}/environ":
                raise PermissionError
            if ineligible == "other_user" and path == f"{proc}/status":
                uid = os.geteuid() + 1
                return io.BytesIO(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n".encode())
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_environ)
    asyncio.run(run_in_new_process_group(
        [sys.executable, "-c", script, str(pidfile)], tmp_path, 5,
        env=_marked_env(mark), mark=mark,
    ))
    assert _pid_running(_read_detached_pid(pidfile))


def test_sweep_never_signals_a_recycled_process_number(monkeypatch):
    mark = uuid.uuid4().hex
    with subprocess.Popen(["sleep", "60"], env=_marked_env(mark), start_new_session=True) as marked:
        try:
            with subprocess.Popen(["sleep", "60"], env={}, start_new_session=True) as foreign:
                try:
                    original_label = posix._process_label
                    original_kill = os.kill
                    misdirected = []

                    def recycle(pid):
                        if pid == marked.pid and marked.poll() is None:
                            marked.kill()
                            marked.wait(timeout=5)
                        return original_label(pid)

                    def kill_by_number(pid, sig):
                        if pid == marked.pid and marked.returncode is not None:
                            misdirected.append((foreign.pid, sig))
                        else:
                            original_kill(pid, sig)

                    monkeypatch.setattr(posix, "_process_label", recycle)
                    monkeypatch.setattr(os, "kill", kill_by_number)
                    asyncio.run(posix._sweep_marked_processes([mark], 0.1))
                    assert marked.poll() == -signal.SIGKILL
                    assert misdirected == []
                    assert _pid_alive(foreign.pid) and foreign.poll() is None
                finally:
                    foreign.kill()
        finally:
            marked.kill()


def test_sweep_terminates_all_previous_execution_marks_and_spares_unmarked(tmp_path):
    """WI-PROC-02: a run-start sweep targets every previous execution's mark,
    not just one. Processes bearing any of the marks are terminated; an
    unmarked foreign process survives."""
    mark_a = uuid.uuid4().hex
    mark_b = uuid.uuid4().hex
    with subprocess.Popen(["sleep", "60"], env=_marked_env(mark_a), start_new_session=True) as proc_a, \
         subprocess.Popen(["sleep", "60"], env=_marked_env(mark_b), start_new_session=True) as proc_b, \
         subprocess.Popen(["sleep", "60"], env={}, start_new_session=True) as foreign:
        try:
            terminated, survivors = asyncio.run(
                posix._sweep_marked_processes([mark_a, mark_b], 0.1),
            )
            terminated_pids = {int(label.split()[0]) for label in terminated}
            assert terminated_pids == {proc_a.pid, proc_b.pid}
            assert proc_a.poll() is not None and proc_b.poll() is not None
            assert foreign.poll() is None
            assert all(pid not in {proc_a.pid, proc_b.pid} for pid in
                       {int(label.split()[0]) for label in survivors})
        finally:
            foreign.kill()


class TestCrossSessionMarkedSweep:
    """WI-PROC-01: descendants that detached into their own session still
    bear the mark and are terminated at the end of the execution."""

    def test_detached_descendant_bearing_the_mark_is_terminated_on_normal_completion(
        self, tmp_path: Path, detached_pidfile,
    ) -> None:
        mark = "wi-p1-" + uuid.uuid4().hex
        pidfile = detached_pidfile
        code, _, _ = asyncio.run(run_in_new_process_group(
            [sys.executable, "-c", _DETACHED_GRANDCHILD, str(pidfile)], tmp_path, 10,
            env=_marked_env(mark), mark=mark,
        ))
        assert code == 0
        pid = _read_detached_pid(pidfile)
        assert not _pid_running(pid)

    @pytest.mark.parametrize("inactive", [False, True])
    def test_detached_descendant_is_terminated_on_timeout(self, tmp_path: Path, detached_pidfile, inactive) -> None:
        mark = "wi-p1-" + uuid.uuid4().hex
        pidfile = detached_pidfile
        script = (
            _DETACHED_GRANDCHILD.replace("import os, subprocess, sys\n", "import os, subprocess, sys, time\n")
            .replace("sys.exit(0)", "time.sleep(30)")
        )
        error = SubprocessInactivityError if inactive else asyncio.TimeoutError
        with pytest.raises(error) as caught:
            asyncio.run(run_in_new_process_group(
                [sys.executable, "-c", script, str(pidfile)], tmp_path, 5 if inactive else 0.5,
                inactivity_timeout=0.5 if inactive else None,
                env=_marked_env(mark), mark=mark,
            ))
        assert type(caught.value) is error
        pid = _read_detached_pid(pidfile)
        assert not _pid_running(pid)

    def test_detached_descendant_is_terminated_on_repeated_cancellation(
        self, tmp_path: Path, detached_pidfile, monkeypatch,
    ) -> None:
        monkeypatch.setattr(posix, "GRACE_PERIOD_SECONDS", 0.4)
        mark = "wi-p1-" + uuid.uuid4().hex
        pidfile = detached_pidfile
        term_file = tmp_path / "term"
        late_term_file = tmp_path / "late-term"
        late_child = (
            "import signal, sys, time\n"
            "def on_term(*_):\n"
            "    time.sleep(0.1)\n"
            f"    open({str(late_term_file)!r}, 'w').close()\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})\n"
            "time.sleep(60)\n"
        )
        child = (
            "import signal, subprocess, sys, time\n"
            "def on_term(*_):\n"
            "    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n"
            f"    late = subprocess.Popen([sys.executable, '-c', {late_child!r}], start_new_session=True)\n"
            f"    with open({str(pidfile)!r}, 'a') as pids: pids.write(f'\\n{{late.pid}}')\n"
            f"    open({str(term_file)!r}, 'w').close()\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})\n"
            "time.sleep(60)\n"
        )
        script = _DETACHED_GRANDCHILD.replace(
            "'import time; time.sleep(60)'", repr(child),
        ).replace(
            "import os, subprocess, sys\n",
            "import os, signal, subprocess, sys\nsignal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n",
        )

        async def _drive() -> None:
            task = asyncio.ensure_future(run_in_new_process_group(
                [sys.executable, "-c", script, str(pidfile)], tmp_path, 10,
                env=_marked_env(mark), mark=mark,
            ))
            try:
                async with asyncio.timeout(3):
                    while not term_file.exists():
                        await asyncio.sleep(0.01)
                    task.cancel()
                    await asyncio.sleep(0)
                    task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(_drive())
        child_pid, late_pid = map(int, pidfile.read_text().splitlines())
        assert not _pid_running(child_pid)
        assert not _pid_running(late_pid)
        assert late_term_file.exists()

    def test_foreign_process_with_a_different_mark_survives(self, tmp_path: Path, detached_pidfile) -> None:
        """Only processes bearing this execution's mark are stopped: a process
        carrying another mark is never touched."""
        mark = "wi-p1-" + uuid.uuid4().hex
        foreign_mark = f"{mark}-different"
        foreign = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "RALPH_EXECUTION_MARK": foreign_mark},
        )
        pidfile = detached_pidfile
        try:
            asyncio.run(run_in_new_process_group(
                [sys.executable, "-c", _DETACHED_GRANDCHILD, str(pidfile)], tmp_path, 10,
                env=_marked_env(mark), mark=mark,
            ))
            assert foreign.poll() is None  # still alive: another mark
        finally:
            foreign.kill()
            foreign.wait()

    def test_unmarked_foreign_process_survives(self, tmp_path: Path, detached_pidfile) -> None:
        """A process without the mark is never stopped, even though it runs
        under the same user as the execution."""
        foreign = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        pidfile = detached_pidfile
        try:
            mark = "wi-p1-" + uuid.uuid4().hex
            asyncio.run(run_in_new_process_group(
                [sys.executable, "-c", _DETACHED_GRANDCHILD, str(pidfile)], tmp_path, 10,
                env=_marked_env(mark), mark=mark,
            ))
            assert foreign.poll() is None  # still alive: no mark at all
        finally:
            foreign.kill()
            foreign.wait()
