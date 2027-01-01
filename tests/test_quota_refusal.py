"""Quota refusal during an execution (offline).

The fixtures under ``fixtures/codex_quota_refusal`` were captured from
``codex-cli 0.180.0`` answering a local fake endpoint, then anonymized: the
``exec --json`` stream carries the refusal as prose only, the thread's rollout
file carries the structured ``codex_error_info`` code. No provider is called:
``codex`` and ``ralph`` are small fake programs.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orchestrator.codex_ralph_bridge import refusal_code, thread_id, turn_failed
from orchestrator.execution_store import ExecutionStatus, ExecutionStore
from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import (
    ProviderAvailability,
    ProviderState,
    QuotaWindow,
    UnavailabilityReason,
)
from orchestrator.quota_manager import QuotaManager, QuotaPolicy
from orchestrator.ralph_execution_engine import ExecutionRequest, RalphExecutionEngine
from orchestrator.worker_selector import Worker

FIXTURES = Path(__file__).parent / "fixtures" / "codex_quota_refusal"
STREAM = (FIXTURES / "exec_stream.jsonl").read_text()
ROLLOUT = (FIXTURES / "rollout_tail.jsonl").read_text()
THREAD = json.loads(STREAM.splitlines()[0])["thread_id"]
NOW = datetime(2026, 9, 12, 15, 0, tzinfo=timezone.utc)


def _rollout(codex_home: Path, content: str) -> None:
    folder = codex_home / "sessions" / "2026" / "01" / "01"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"rollout-2026-01-01T00-00-00-{THREAD}.jsonl").write_text(content)


class TestStructuredSignal:
    def test_the_stream_names_the_thread_and_the_failed_turn(self) -> None:
        lines = [line.encode() for line in STREAM.splitlines()]
        assert thread_id(lines[0]) == THREAD
        assert [turn_failed(line) for line in lines] == [False, False, False, True]
        assert thread_id(b'{"type":"thread.started","thread_id":"../../etc"}') is None

    def test_the_code_comes_from_the_thread_rollout(self, tmp_path: Path) -> None:
        _rollout(tmp_path, ROLLOUT)
        assert refusal_code(str(tmp_path), THREAD) == "usage_limit_exceeded"

    @pytest.mark.parametrize("content", [
        "",
        ROLLOUT.replace("usage_limit_exceeded", "context_window_exceeded"),
        # The refusal text quoted by an agent proves nothing.
        json.dumps({"type": "response_item", "payload": {"type": "message", "content": [
            {"text": 'error codex_error_info: "usage_limit_exceeded"'},
        ]}}) + "\n",
        # A later turn that ended well supersedes an earlier refusal.
        ROLLOUT + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "error": None}}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "error": {
            "codex_error_info": "other",
        }}}) + "\n",
    ])
    def test_nothing_else_is_a_refusal(self, tmp_path: Path, content: str) -> None:
        _rollout(tmp_path, content)
        assert refusal_code(str(tmp_path), THREAD) is None


_FAKE_CODEX = """#!{python}
import json, os, sys, pathlib
root = pathlib.Path({root!r})
with open(root / "codex.calls", "a") as calls:
    calls.write("x\\n")
mode = (root / "mode").read_text()
stream = pathlib.Path({stream!r}).read_text().splitlines()
if mode == "quoted":
    print(stream[0]); print(json.dumps({{"type": "turn.started"}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message",
        "text": "codex_error_info usage_limit_exceeded: You've hit your usage limit."}}}}))
    print(json.dumps({{"type": "turn.completed"}}))
    sys.exit(0)
folder = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "01" / "01"
folder.mkdir(parents=True, exist_ok=True)
(folder / "rollout-2026-01-01T00-00-00-{thread}.jsonl").write_text(pathlib.Path({rollout!r}).read_text())
print("\\n".join(stream))
sys.exit(1)
"""

#: Like Ralph: one ``codex exec`` per iteration, whatever the previous one did.
_FAKE_RALPH = """#!{python}
import subprocess, time
from pathlib import Path
root = Path({root!r})
if (root / "mode").read_text() == "refused":
    child = subprocess.Popen(["sleep", "60"], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "child.pid").write_text(str(child.pid))
for _ in range(5):
    subprocess.run(["codex", "exec", "do it"], stdin=subprocess.DEVNULL, capture_output=True)
    time.sleep(0.3)
"""


@pytest.fixture()
def fake_cli(tmp_path: Path, monkeypatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    codex_home = tmp_path / "codex-home"
    for name, body in (("codex", _FAKE_CODEX), ("fake-ralph", _FAKE_RALPH)):
        program = bin_dir / name
        program.write_text(body.format(
            python=sys.executable, root=str(tmp_path), thread=THREAD,
            stream=str(FIXTURES / "exec_stream.jsonl"), rollout=str(FIXTURES / "rollout_tail.jsonl"),
        ))
        program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    try:
        yield tmp_path
    finally:
        pidfile = tmp_path / "child.pid"
        if pidfile.exists():
            try:
                fd = os.pidfd_open(int(pidfile.read_text()))
            except ProcessLookupError:
                pass
            else:
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                finally:
                    os.close(fd)


def _execute(root: Path, mode: str):
    (root / "mode").write_text(mode)
    workspace = root / "workspace"
    workspace.mkdir()
    store = ExecutionStore(root / "executions.sqlite3")
    engine = RalphExecutionEngine(store, ralph_binary=str(root / "bin" / "fake-ralph"), tmp_base=root / "tmp")
    worker = Worker.with_single_profile(
        worker_id="victor", display_name="Victor", provider="openai", backend="codex",
        model="m", capabilities=frozenset({"developer"}),
    )
    request = ExecutionRequest(
        execution_id="exec-1", task_id="wi-1", worker=worker, role="developer", workspace=workspace,
        instructions="Do the thing.", initial_event_topic="work.start",
        success_topics=frozenset({"work.completed"}), failure_topics=frozenset({"work.failed"}),
        timeout_seconds=900, model="m",
    )
    started = time.monotonic()
    result = asyncio.run(engine.execute(request))
    return result, time.monotonic() - started


class TestExecutionStopsAtTheFirstRefusal:
    def test_the_refusal_is_typed_and_no_other_iteration_runs(self, fake_cli: Path) -> None:
        result, elapsed = _execute(fake_cli, "refused")
        assert result.quota_refusal == "usage_limit_exceeded"
        assert result.record.status is ExecutionStatus.INTERRUPTED
        assert result.record.provider == "openai"
        assert (fake_cli / "codex.calls").read_text() == "x\n"
        pid = (fake_cli / "child.pid").read_text()
        stat = Path(f"/proc/{pid}/stat")
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except FileNotFoundError:
            pass
        else:
            assert fields[0] == "Z"
        assert any(f"{pid} sleep" in note for note in result.cleanup_notes)
        assert elapsed < 15

    def test_a_message_quoted_by_the_agent_triggers_nothing(self, fake_cli: Path) -> None:
        result, _ = _execute(fake_cli, "quoted")
        assert result.quota_refusal is None
        assert (fake_cli / "codex.calls").read_text() == "x\n" * 5


class _Probe(ProviderAdapter):
    def __init__(self, provider: str = "openai") -> None:
        self.provider, self.probes, self.reset_at = provider, 0, None

    async def probe(self) -> ProviderState:
        self.probes += 1
        if self.reset_at is None:
            return ProviderState(
                provider=self.provider, observed_at=NOW,
                availability=ProviderAvailability(available=True, observed_at=NOW),
            )
        return ProviderState(
            provider=self.provider, observed_at=NOW,
            availability=ProviderAvailability(
                available=False, observed_at=NOW, reason=UnavailabilityReason.QUOTA_EXHAUSTED,
            ),
            quota_windows=(QuotaWindow(
                window_type="primary", source="probe", observed_at=NOW, utilization=1.0, reset_at=self.reset_at,
            ),),
        )


class TestRefusedProviderIsExcluded:
    def _manager(self, probe: _Probe, clock: dict) -> QuotaManager:
        return QuotaManager({"openai": probe}, QuotaPolicy(state_ttl=timedelta(hours=1)), clock=lambda: clock["now"])

    def test_without_an_announced_reset_it_stays_excluded_for_the_run(self) -> None:
        probe, clock = _Probe(), {"now": NOW}
        manager = self._manager(probe, clock)

        async def scenario() -> None:
            assert (await manager.get("openai")).availability.available  # cached, positive
            assert await manager.record_refusal("openai") is None
            clock["now"] = NOW + timedelta(days=3)
            for state in (await manager.get("openai"), await manager.refresh("openai")):
                assert state.availability.reason is UnavailabilityReason.QUOTA_EXHAUSTED
                assert state.quota_windows == ()  # no invented reset

        asyncio.run(scenario())

    def test_an_announced_reset_ends_the_exclusion(self) -> None:
        probe, clock = _Probe(), {"now": NOW}
        manager = self._manager(probe, clock)
        reset = NOW + timedelta(hours=2)

        async def scenario() -> None:
            probe.reset_at = reset
            assert await manager.record_refusal("openai") == reset
            probe.reset_at = None  # a probe turning positive early changes nothing
            state = await manager.refresh("openai")
            assert not state.availability.available and state.quota_windows[0].reset_at == reset
            clock["now"] = reset
            assert (await manager.get("openai")).availability.available

        asyncio.run(scenario())
