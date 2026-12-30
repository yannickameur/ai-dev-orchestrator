"""Wiring of the Codex activity bridge into ``RalphExecutionEngine`` (offline).

OpenAI/Codex executions only get a per-execution ``codex`` launcher plus a
private event counter. It renews the 360 s sliding window without changing
the request's absolute deadline or Ralph's ``max_runtime_seconds``.
A fake ``codex`` replaces the real CLI: no network, no provider, no Ralph.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from orchestrator import ralph_execution_engine as module
from orchestrator.execution_store import ExecutionStore
from orchestrator.ralph_execution_engine import (
    ExecutionRequest,
    RalphExecutionEngine,
    RalphInactivityError,
    RalphTimeoutError,
    _default_subprocess_runner,
    _prepare_codex_bridge,
)
from orchestrator.worker_selector import Worker

UTC_NOW = datetime(2026, 9, 12, 15, 0, tzinfo=timezone.utc)

_FAKE_CODEX = (
    f"#!{sys.executable}\n"
    "import json, sys\n"
    "if sys.argv[1:2] == ['exec']:\n"
    "    events = [\n"
    "        {'type': 'turn.started'},\n"
    "        {'type': 'item.completed', 'item': {'type': 'command_execution', 'command': 'cat secret',"
    " 'aggregated_output': 'TOPSECRET'}},\n"
    "        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'native text'}},\n"
    "        {'type': 'turn.completed'},\n"
    "    ]\n"
    "    for event in events:\n"
    "        print(json.dumps(event), flush=True)\n"
    "    sys.stderr.write('args=' + ' '.join(sys.argv[1:]) + '\\n')\n"
    "else:\n"
    "    print('real-codex ' + ' '.join(sys.argv[1:]))\n"
)


def _worker(provider: str, backend: str, model: str = "gpt-5.6-terra", effort: str | None = "high") -> Worker:
    return Worker.with_single_profile(
        worker_id=f"{provider}_{backend}_01", display_name="W", provider=provider, backend=backend,
        model=model, reasoning_effort=effort, capabilities=frozenset({"developer"}),
    )


def _request(tmp_path: Path, worker: Worker, timeout: float) -> ExecutionRequest:
    profile = worker.profile()
    return ExecutionRequest(
        execution_id="exec-001", task_id="task-001", worker=worker, role="developer", workspace=tmp_path,
        instructions="Do the thing.", initial_event_topic="work.start",
        success_topics=frozenset({"work.completed"}), failure_topics=frozenset({"work.failed"}),
        timeout_seconds=timeout, model=profile.model, reasoning_effort=profile.reasoning_effort,
    )


OPENAI_CODEX = _worker("openai", "codex")
OLLAMA_CODEX = _worker("ollama", "codex", model="qwen3.5:9b", effort=None)
ANTHROPIC = _worker("anthropic", "claude_code", model="sonnet", effort=None)
MISTRAL = _worker("mistral", "vibe", model="vibe-default", effort=None)
GRAVITY = _worker("gravity", "gravity", model="claude-sonnet-4-6", effort=None)
NVIDIA = _worker("nvidia", "opencode", model="nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", effort=None)


@pytest.fixture()
def real_codex(tmp_path: Path, monkeypatch) -> Path:
    bin_dir = tmp_path / "real-bin"
    bin_dir.mkdir()
    codex = bin_dir / "codex"
    codex.write_text(_FAKE_CODEX)
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return codex


def _capture(monkeypatch, after=None) -> dict:
    captured: dict = {}

    async def fake_default(args, cwd, timeout, *, env=None, on_output=None, on_heartbeat=None, activity_probe=None):
        captured.update(
            timeout=timeout, env=env, probe=activity_probe,
            config=yaml.safe_load(Path(args[args.index("-c") + 1]).read_text()),
        )
        if after is not None:
            after(captured)
        return 0, b"", b""

    monkeypatch.setattr(module, "_default_subprocess_runner", fake_default)
    return captured


def _execute(tmp_path: Path, worker: Worker, timeout: float) -> None:
    store = ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW)
    asyncio.run(RalphExecutionEngine(store, clock=lambda: UTC_NOW).execute(_request(tmp_path, worker, timeout)))


def test_openai_codex_is_armed_and_the_absolute_limit_is_shared_with_ralph(
    tmp_path: Path, monkeypatch, real_codex: Path,
) -> None:
    original_path = os.environ["PATH"]
    seen: dict = {}

    def after(captured: dict) -> None:
        shim = Path(captured["env"]["PATH"].split(os.pathsep)[0])
        launcher = shim / "codex"
        seen["launcher"] = launcher.read_text()
        seen["executable"] = os.access(launcher, os.X_OK)
        env = {**os.environ, "PATH": captured["env"]["PATH"]}
        seen["version"] = subprocess.run([str(launcher), "--version"], env=env, capture_output=True, text=True)
        seen["before"] = captured["probe"]()
        seen["exec"] = subprocess.run(
            [str(launcher), "exec", "--yolo", "task"], env=env, capture_output=True, text=True,
        )
        seen["after"] = captured["probe"]()

    captured = _capture(monkeypatch, after)
    _execute(tmp_path, OPENAI_CODEX, 900.0)

    assert captured["timeout"] == 900.0
    assert captured["config"]["event_loop"]["max_runtime_seconds"] == 900
    assert captured["env"]["PATH"].endswith(os.pathsep + original_path)  # a prefix only
    # The real binary was resolved BEFORE the PATH change, never the launcher itself.
    assert str(real_codex) in seen["launcher"] and "codex-bridge" in captured["env"]["PATH"]
    assert seen["executable"]
    assert seen["version"].stdout == "real-codex --version\n"
    assert (seen["before"], seen["after"]) == (0, 4)  # one count per valid Codex event
    assert seen["exec"].stdout == "native text\n"
    assert seen["exec"].stderr == "args=exec --json --yolo task\n"
    assert "TOPSECRET" not in seen["exec"].stdout + seen["exec"].stderr
    assert captured["config"]["cli"]["backend"] == "codex"  # routing untouched


@pytest.mark.parametrize("worker, timeout", [
    (OLLAMA_CODEX, 900.0),
    (ANTHROPIC, 900.0),
    (MISTRAL, 900.0),
    (GRAVITY, 900.0),
    (NVIDIA, 900.0),
    (OPENAI_CODEX, 359.0),
    (OPENAI_CODEX, 30.0),
])
def test_nothing_else_is_armed(tmp_path: Path, real_codex: Path, worker: Worker, timeout: float) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    assert _prepare_codex_bridge(runtime, _request(tmp_path, worker, timeout)) is None
    assert list(runtime.iterdir()) == []


def test_no_real_codex_means_no_bridge(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    assert _prepare_codex_bridge(runtime, _request(tmp_path, OPENAI_CODEX, 900.0)) is None


@pytest.mark.parametrize("worker, timeout", [(ANTHROPIC, 900.0), (OPENAI_CODEX, 30.0), (OPENAI_CODEX, 359.0)])
def test_unarmed_executions_keep_limits_environment_and_runner_arguments(
    tmp_path: Path, monkeypatch, real_codex: Path, worker: Worker, timeout: float,
) -> None:
    captured = _capture(monkeypatch)
    _execute(tmp_path, worker, timeout)
    assert captured["timeout"] == timeout
    assert captured["config"]["event_loop"]["max_runtime_seconds"] == int(timeout)
    assert captured["probe"] is None
    assert "PATH" not in captured["env"]


def test_runner_window_follows_the_probe_and_the_absolute_limit(tmp_path: Path, monkeypatch) -> None:
    seen = []

    async def fake_run(args, cwd, timeout, **kwargs):
        seen.append((timeout, kwargs["inactivity_timeout"], kwargs.get("activity_probe"), kwargs.get("probe_interval")))
        return 0, b"", b""

    monkeypatch.setattr(module, "run_in_new_process_group", fake_run)

    def probe() -> int:
        return 0

    for timeout, with_probe in ((900.0, True), (360.0, True), (900.0, False)):
        asyncio.run(_default_subprocess_runner(
            ["ralph"], tmp_path, timeout, **({"activity_probe": probe} if with_probe else {}),
        ))
    assert seen == [
        (900.0, 360.0, probe, 60.0),  # armed: 360 s sliding window, 60 s probe cadence
        (360.0, None, None, None),     # a limit not above the window adds no supervision
        (900.0, 360.0, None, None),   # without the probe: the historical 360 s, unchanged
    ]


def test_accelerated_runner_distinguishes_signal_silence_and_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(module, "_RALPH_INACTIVITY_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(module, "PROGRESS_PROBE_INTERVAL_SECONDS", 0.1)
    counter = tmp_path / "counter"
    counter.touch()
    ticker = (
        "import sys, time\n"
        "end = time.time() + float(sys.argv[2])\n"
        "while time.time() < end:\n"
        "    open(sys.argv[1], 'ab').write(b'.'); time.sleep(0.1)\n"
    )

    def probe() -> int:
        return os.stat(counter).st_size

    def run(command: list[str], timeout: float):
        return asyncio.run(_default_subprocess_runner(command, tmp_path, timeout, activity_probe=probe))

    # Real signal: silent on stdout/stderr for three windows, never interrupted.
    assert run([sys.executable, "-c", ticker, str(counter), "1.6"], 5.0)[0] == 0
    # Real silence: interrupted as inactivity, not as the absolute limit.
    with pytest.raises(RalphInactivityError):
        run(["sh", "-c", "sleep 5"], 5.0)
    # Absolute limit: activity never extends it.
    with pytest.raises(RalphTimeoutError) as exc:
        run([sys.executable, "-c", ticker, str(counter), "30"], 1.2)
    assert not isinstance(exc.value, RalphInactivityError)


def test_ralph_never_stops_a_quiet_codex_before_the_execution_limit(
    tmp_path: Path, monkeypatch, real_codex: Path,
) -> None:
    """Codex prints nothing until its last message. Ralph's own 300 s silence
    limit would restart it while it works; AIDO's activity window decides."""
    captured = _capture(monkeypatch)
    _execute(tmp_path, OPENAI_CODEX, 1500.0)
    assert captured["config"].get("adapters", {}).get("codex", {}).get("timeout") == 1500


def test_ralph_keeps_its_own_limit_for_other_backends(tmp_path: Path, monkeypatch) -> None:
    captured = _capture(monkeypatch)
    _execute(tmp_path, ANTHROPIC, 1500.0)
    assert "adapters" not in captured["config"]
