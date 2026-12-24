"""Configurable DEV budget and its progress-gated extensions (offline).

Supervision tests use real subprocesses with the clock scaled down to tenths
of a second; no provider, no Ralph, no network.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from orchestrator import codex_ralph_bridge, opencode_nvidia_ralph_bridge
from orchestrator import ralph_execution_engine as module
from orchestrator.dev_budget import INACTIVITY_TIMEOUT_SECONDS, DevBudget, parse_dev_budget
from orchestrator.execution_store import ExecutionStatus, ExecutionStore
from orchestrator.posix_subprocess import (
    DeadlineExtension,
    SubprocessInactivityError,
    run_in_new_process_group,
)
from orchestrator.progress_evidence import ProgressEvidence
from orchestrator.project_config import InvalidProjectConfigError, ProjectConfig
from orchestrator.ralph_execution_engine import (
    ExecutionRequest,
    RalphExecutionEngine,
    _repo_content_state,
)
from orchestrator.worker_selector import Worker

UTC_NOW = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)


# ── Configuration ───────────────────────────────────────────────────────


def test_default_budget_is_900s_with_two_300s_extensions() -> None:
    budget = DevBudget()
    assert (budget.timeout_seconds, budget.extension_seconds, budget.max_extensions) == (900, 300, 2)
    assert budget.ceiling_seconds == 1500
    assert INACTIVITY_TIMEOUT_SECONDS == module._RALPH_INACTIVITY_TIMEOUT_SECONDS == 360


def test_configured_and_disabled_budgets() -> None:
    assert parse_dev_budget({"timeout_seconds": 1500, "extension_seconds": 300}).ceiling_seconds == 2100
    disabled = parse_dev_budget({"max_extensions": 0, "timeout_seconds": 120})
    assert disabled.ceiling_seconds == 120
    assert disabled.describe() == "120s, extensions disabled"


@pytest.mark.parametrize("data", [
    None, [], "900", {"timeout": 900}, {"timeout_seconds": "900"}, {"timeout_seconds": 900.5},
    {"timeout_seconds": True}, {"timeout_seconds": 0}, {"extension_seconds": 0}, {"extension_seconds": 59},
    {"max_extensions": -1}, {"max_extensions": None}, {"timeout_seconds": 360},
    {"timeout_seconds": 21600}, {"max_extensions": 100},
])
def test_invalid_budgets_are_refused(data: object) -> None:
    with pytest.raises(ValueError):
        parse_dev_budget(data)


def _project_yaml(tmp_path: Path, execution: str) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=10)
    path = tmp_path / "aido.yaml"
    path.write_text(
        "schema_version: 1\nproject: {id: p, name: P, workspace: '.'}\n"
        f"execution: {execution}\nmvp: {{id: m, objective: o}}\n"
    )
    return path


@pytest.mark.parametrize("execution, expected", [
    ("{permission_mode: standard}", DevBudget()),  # an existing project: nothing to change
    ("{permission_mode: standard, dev_budget: {}}", DevBudget()),
    ("{permission_mode: standard, dev_budget: {timeout_seconds: 1500, max_extensions: 0}}",
     DevBudget(timeout_seconds=1500, max_extensions=0)),
])
def test_project_file_budget(tmp_path: Path, execution: str, expected: DevBudget) -> None:
    assert ProjectConfig.load(_project_yaml(tmp_path, execution)).execution.dev_budget == expected


@pytest.mark.parametrize("budget", ["null", "{timeout_second: 900}", "{timeout_seconds: -1}", "900"])
def test_project_file_refuses_an_invalid_budget(tmp_path: Path, budget: str) -> None:
    with pytest.raises(InvalidProjectConfigError, match="dev_budget"):
        ProjectConfig.load(_project_yaml(tmp_path, f"{{permission_mode: standard, dev_budget: {budget}}}"))


# ── Evidence ────────────────────────────────────────────────────────────


def _claude_call(evidence: ProgressEvidence, use_id: str, command: str, *, error: bool = False, **cosmetic) -> None:
    for record in (
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": use_id, "name": "Bash", "input": {"command": command, **cosmetic}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": use_id, "content": f"at {time.monotonic()}", "is_error": error},
        ]}},
    ):
        line = json.dumps(record) + "\n"
        evidence.feed("stdout", line[:7])  # records arrive split across chunks
        evidence.feed("stdout", line[7:])


def test_only_new_successful_claude_actions_count() -> None:
    evidence = ProgressEvidence(repo_state=lambda: None, claude_stream=True)
    _claude_call(evidence, "1", "adb shell input tap 1 2", description="tap")
    assert evidence.advanced()
    assert not evidence.advanced()  # one proof, one extension at most
    # The same command again, whatever its wording or output: nothing new.
    _claude_call(evidence, "2", "adb shell input tap 1 2", description="tap once more", timeout=5)
    _claude_call(evidence, "3", "ls /nowhere", error=True)
    evidence.feed("stdout", "tool_use Bash ran fine, lots of progress\n")
    evidence.feed("stderr", '{"type":"assistant"}\n')
    assert not evidence.advanced()
    _claude_call(evidence, "4", "pytest -q")
    assert evidence.advanced()


def test_unfinished_and_planning_tools_do_not_count() -> None:
    evidence = ProgressEvidence(repo_state=lambda: None, claude_stream=True)
    evidence.feed("stdout", json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "1", "name": "Bash", "input": {"command": "sleep 900"}},
        {"type": "tool_use", "id": "2", "name": "TodoWrite", "input": {"todos": ["x"]}},
    ]}}) + "\n")
    evidence.feed("stdout", json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "2"},
    ]}}) + "\n")
    assert not evidence.advanced()


def test_bridge_digests_count_once(tmp_path: Path) -> None:
    actions = tmp_path / "actions"
    actions.touch()
    evidence = ProgressEvidence(repo_state=lambda: None, actions_file=actions)
    actions.write_text("aaa\n")
    assert evidence.advanced() and not evidence.advanced()
    actions.write_text("aaa\naaa\nbb")  # a repetition and a partial line
    assert not evidence.advanced()
    actions.write_text("aaa\naaa\nbbb\n")
    assert evidence.advanced()


def test_repository_content_must_be_new(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True,
            capture_output=True, timeout=10,
        )

    git("init", "-q")
    code = tmp_path / "code.py"
    code.write_text("a = 1\n")
    git("add", "code.py")
    git("commit", "-qm", "start")
    evidence = ProgressEvidence(repo_state=lambda: _repo_content_state(tmp_path))

    git("commit", "-qm", "empty", "--allow-empty")
    (tmp_path / ".ralph").mkdir()
    (tmp_path / ".ralph" / "events.jsonl").write_text("noise\n")
    assert not evidence.advanced()
    code.write_text("a = 2\n")
    assert evidence.advanced()
    code.write_text("a = 1\n")  # toggling back to an already seen state
    assert not evidence.advanced()
    (tmp_path / "new.py").write_text("b = 1\n")
    assert evidence.advanced()
    assert _repo_content_state(tmp_path / "missing") is None


def _codex_item(**item) -> bytes:
    return json.dumps({"type": "item.completed", "item": item}).encode()


def test_codex_digest_covers_the_action_and_ignores_its_result() -> None:
    digest = codex_ralph_bridge.action_digest
    first = digest(_codex_item(id="1", type="command_execution", command="ls", aggregated_output="a", exit_code=0))
    again = digest(_codex_item(id="2", type="command_execution", command="ls", aggregated_output="b", exit_code=0))
    assert first == again is not None
    assert digest(_codex_item(type="file_change", changes=[{"path": "a", "kind": "update"}])) not in (None, first)
    for ignored in (
        _codex_item(type="command_execution", command="ls", exit_code=1),
        _codex_item(type="agent_message", text="still working"),
        _codex_item(type="reasoning", text="hmm"),
        _codex_item(type="todo_list", items=[]),
        b'{"type":"item.started","item":{"type":"command_execution","command":"ls"}}',
        b"not json",
    ):
        assert digest(ignored) is None


def test_codex_bridge_writes_digests_to_the_private_file(tmp_path: Path) -> None:
    real = tmp_path / "codex"
    event = _codex_item(type="command_execution", command="cat TOPSECRET", exit_code=0).decode()
    real.write_text(f"#!{sys.executable}\nprint('{event}')\n")
    real.chmod(0o755)
    marker = tmp_path / "marker"
    marker.touch()
    (tmp_path / "marker-actions").touch()
    subprocess.run(
        [sys.executable, "-I", str(Path(codex_ralph_bridge.__file__)), str(real), str(marker), str(tmp_path / "shim"),
         "exec", "task"], check=True, capture_output=True, timeout=30,
    )
    written = (tmp_path / "marker-actions").read_text()
    assert len(written) == 65 and "TOPSECRET" not in written
    assert marker.read_bytes() == b"."


def test_opencode_digest_requires_a_completed_call_with_input() -> None:
    def event(**state) -> bytes:
        return json.dumps({"type": "tool_use", "part": {"type": "tool", "tool": "bash", "state": state}}).encode()

    digest = opencode_nvidia_ralph_bridge.action_digest
    assert digest(event(status="completed", input={"command": "ls"}, output="a")) == digest(
        event(status="completed", input={"command": "ls", "description": "list"}, output="b")
    ) is not None
    assert digest(event(status="error", input={"command": "ls"})) is None
    assert digest(event(status="completed")) is None
    assert digest(b'{"type":"tool_use","part":{"type":"tool","tool":"read"}}') is None


# ── Supervision ─────────────────────────────────────────────────────────

_TICKER = "import time\nwhile True:\n    print('working', flush=True); time.sleep(0.05)\n"


def _supervise(tmp_path: Path, script: str, answers, *, budget=1.0, step=0.5, maximum=2, silence=30.0):
    decisions: list[tuple[str | None, int]] = []
    calls: list[float] = []
    started = time.monotonic()

    def progressed() -> bool:
        calls.append(time.monotonic() - started)
        return next(answers, False)

    extension = DeadlineExtension(step, maximum, progressed, lambda why, used, _: decisions.append((why, used)))
    failure = None
    try:
        asyncio.run(run_in_new_process_group(
            [sys.executable, "-c", script], tmp_path, budget, inactivity_timeout=silence, extension=extension,
        ))
    except asyncio.TimeoutError as exc:
        failure = exc
    return failure, decisions, calls, time.monotonic() - started


def test_progress_extends_up_to_the_ceiling_then_stops(tmp_path: Path) -> None:
    failure, decisions, calls, elapsed = _supervise(tmp_path, _TICKER, iter([True] * 10))
    assert type(failure) is asyncio.TimeoutError
    assert decisions == [(None, 1), (None, 2), ("max_extensions", 2)]
    assert len(calls) == 3  # one baseline, then one check per granted extension
    assert 0.4 <= calls[0] < 0.9
    assert 2.0 <= elapsed < 8.0  # 1.0 + 2 x 0.5


def test_no_new_progress_stops_at_the_initial_budget_despite_output(tmp_path: Path) -> None:
    failure, decisions, _, elapsed = _supervise(tmp_path, _TICKER, iter([True]))  # only old progress
    assert type(failure) is asyncio.TimeoutError
    assert decisions == [("no_new_progress", 0)]
    assert elapsed < 1.9


def test_extension_is_not_renewed_without_newer_progress(tmp_path: Path) -> None:
    _, decisions, _, _ = _supervise(tmp_path, _TICKER, iter([False, True, False]))
    assert decisions == [(None, 1), ("no_new_progress", 1)]


def test_silent_worker_is_stopped_for_inactivity_whatever_the_progress_check_says(tmp_path: Path) -> None:
    failure, decisions, _, elapsed = _supervise(
        tmp_path, "import time; time.sleep(30)", iter([True] * 10), budget=5.0, silence=0.5,
    )
    assert isinstance(failure, SubprocessInactivityError)
    assert decisions == [] and elapsed < 4


def test_failing_progress_check_earns_nothing(tmp_path: Path) -> None:
    def broken():
        raise OSError("git unavailable")
        yield

    _, decisions, _, _ = _supervise(tmp_path, _TICKER, broken())
    assert decisions == [("no_new_progress", 0)]


def test_cancellation_during_an_extension_reaps_the_process(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    script = f"import os; open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n" + _TICKER

    async def scenario() -> None:
        extended = asyncio.Event()
        loop = asyncio.get_running_loop()
        extension = DeadlineExtension(
            0.5, 5, lambda: True, lambda why, used, _: loop.call_soon(extended.set),
        )
        task = asyncio.create_task(run_in_new_process_group(
            [sys.executable, "-c", script], tmp_path, 0.6, inactivity_timeout=30, extension=extension,
        ))
        await asyncio.wait_for(extended.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_extension_requires_a_silence_window(tmp_path: Path) -> None:
    extension = DeadlineExtension(1, 1, lambda: True, lambda *_: None)
    with pytest.raises(ValueError):
        asyncio.run(run_in_new_process_group(["true"], tmp_path, 1, extension=extension))


# ── Engine wiring ───────────────────────────────────────────────────────


def _worker(provider: str, backend: str) -> Worker:
    return Worker.with_single_profile(
        worker_id=f"{provider}_01", display_name="W", provider=provider, backend=backend,
        model="m", reasoning_effort=None, capabilities=frozenset({"developer"}),
    )


def _request(workspace: Path, worker: Worker, **budget) -> ExecutionRequest:
    return ExecutionRequest(
        execution_id="exec-001", task_id="task-001", worker=worker, role="developer", workspace=workspace,
        instructions="Do.", initial_event_topic="work.start", success_topics=frozenset({"work.completed"}),
        failure_topics=frozenset({"work.failed"}), model="m", **budget,
    )


@pytest.mark.parametrize("worker, budget", [
    (_worker("ollama", "codex"), dict(timeout_seconds=900, extension_seconds=300, max_extensions=1)),
    (_worker("anthropic", "claude_code"), dict(timeout_seconds=300, extension_seconds=300, max_extensions=1)),
    (_worker("anthropic", "claude_code"), dict(timeout_seconds=900, max_extensions=1)),
    (_worker("anthropic", "claude_code"), dict(timeout_seconds=900, max_extensions=-1)),
])
def test_requests_that_cannot_be_extended_are_refused(tmp_path: Path, worker: Worker, budget: dict) -> None:
    with pytest.raises(ValueError):
        _request(tmp_path, worker, **budget)


@pytest.mark.parametrize("new_work, expected_extensions, reason", [
    (True, 1, "no_new_progress"),
    (False, 0, "no_new_progress"),
])
def test_claude_execution_end_to_end(
    tmp_path: Path, monkeypatch, new_work: bool, expected_extensions: int, reason: str,
) -> None:
    """Real runner and real process: the ``ralph`` fake speaks stream-json."""
    monkeypatch.setattr(module, "_RALPH_INACTIVITY_TIMEOUT_SECONDS", 0.4)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ralph = tmp_path / "ralph"
    config_copy = tmp_path / "config.yml"
    ralph.write_text(
        f"#!{sys.executable}\n"
        "import json, shutil, sys, time\n"
        f"shutil.copy(sys.argv[sys.argv.index('-c') + 1], {str(config_copy)!r})\n"
        "start = time.monotonic(); n = 0\n"
        "while time.monotonic() - start < 30:\n"
        "    n += 1\n"
        # New commands only before the first deadline (1.5s), then a loop.
        f"    fresh = {new_work} and time.monotonic() - start < 1.1\n"
        "    command = f'step {n}' if fresh else 'same'\n"
        "    for kind, block in (('assistant', {'type': 'tool_use', 'id': str(n), 'name': 'Bash',\n"
        "                          'input': {'command': command}}),\n"
        "                        ('user', {'type': 'tool_result', 'tool_use_id': str(n)})):\n"
        "        print(json.dumps({'type': kind, 'message': {'content': [block]}}), flush=True)\n"
        "    time.sleep(0.1)\n"
    )
    ralph.chmod(0o755)
    events: list[tuple[str, dict]] = []
    store = ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW)
    engine = RalphExecutionEngine(store, ralph_binary=str(ralph), clock=lambda: UTC_NOW)

    result = asyncio.run(engine.execute(_request(
        workspace, _worker("anthropic", "claude_code"), timeout_seconds=1.5, extension_seconds=1.0,
        max_extensions=3, deadline_observer=lambda kind, payload: events.append((kind, payload)),
    )))

    assert result.record.status is ExecutionStatus.INTERRUPTED
    assert result.interruption_reason == "timeout"
    assert (result.deadline_extensions, result.deadline_stop_reason) == (expected_extensions, reason)
    assert [kind for kind, _ in events] == ["deadline_extended"] * expected_extensions + ["deadline_reached"]
    assert yaml.safe_load(config_copy.read_text())["event_loop"]["max_runtime_seconds"] == 4  # the ceiling


def test_disabled_extensions_keep_the_previous_runner_call(tmp_path: Path, monkeypatch) -> None:
    seen: dict = {}

    async def fake(args, cwd, timeout, **kwargs):
        seen.update(kwargs, timeout=timeout, config=yaml.safe_load(Path(args[args.index("-c") + 1]).read_text()))
        return 0, b"", b""

    monkeypatch.setattr(module, "_default_subprocess_runner", fake)
    store = ExecutionStore(tmp_path / "executions.sqlite3", clock=lambda: UTC_NOW)
    engine = RalphExecutionEngine(store, clock=lambda: UTC_NOW)
    result = asyncio.run(engine.execute(
        _request(tmp_path, _worker("anthropic", "claude_code"), timeout_seconds=900),
    ))

    assert "extension" not in seen and seen["on_output"] is None
    assert seen["config"]["event_loop"]["max_runtime_seconds"] == seen["timeout"] == 900
    assert (result.deadline_extensions, result.deadline_stop_reason) == (0, None)


# ── Review follow-ups ───────────────────────────────────────────────────


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "protocol.file.allow=always", *args],
        cwd=cwd, check=True, capture_output=True, timeout=10,
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    (path / "code.py").write_text("a = 1\n")
    (path / "old.py").write_text("old\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "start")
    return path


def test_staging_or_committing_known_content_is_not_progress(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    evidence = ProgressEvidence(repo_state=lambda: _repo_content_state(repo))
    (repo / "code.py").write_text("a = 2\n")
    (repo / "old.py").unlink()
    (repo / "new file.py").write_text("n\n")
    (repo / "tool.sh").write_text("#!/bin/sh\n")
    (repo / "tool.sh").chmod(0o755)
    (repo / "link").symlink_to("code.py")
    Path(os.fsdecode(os.path.join(os.fsencode(repo), b"caf\xe9.txt"))).write_text("latin-1 name\n")
    assert evidence.advanced()
    index = (repo / ".git" / "index").read_bytes()
    assert not evidence.advanced()
    assert (repo / ".git" / "index").read_bytes() == index  # reading never writes it
    dirty = _repo_content_state(repo)
    _git(repo, "add", "-A")
    assert _repo_content_state(repo) == dirty
    _git(repo, "commit", "-qm", "same content")
    assert _repo_content_state(repo) == dirty
    assert not evidence.advanced()
    _git(repo, "rm", "-q", "--cached", "code.py")  # still on disk: same content
    assert _repo_content_state(repo) == dirty
    (repo / "tool.sh").chmod(0o644)
    assert evidence.advanced()


def test_subdirectory_workspace_and_submodule(tmp_path: Path) -> None:
    library = _repo(tmp_path / "library")
    repo = _repo(tmp_path / "repo")
    _git(repo, "submodule", "add", "-q", str(library), "app/lib")
    _git(repo, "commit", "-qm", "sub")
    app = repo / "app"
    start = _repo_content_state(app)
    (repo / "outside.py").write_text("x\n")
    assert _repo_content_state(app) == start  # outside the workspace
    (app / "inside.py").write_text("x\n")
    (app / "lib" / "code.py").write_text("a = 3\n")
    _git(app / "lib", "commit", "-aqm", "move submodule")
    dirty = _repo_content_state(app)
    assert dirty not in (None, start)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "same content")
    assert _repo_content_state(app) == dirty


def test_unreadable_repository_is_fail_soft(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path / "repo")
    (repo / "code.py").write_text("a = 2\n")
    real = module._git_bytes

    def vanishing(cwd, *args, **kwargs):
        if args[0] == "hash-object":
            (repo / "code.py").unlink(missing_ok=True)  # deleted while being read
        return real(cwd, *args, **kwargs)

    monkeypatch.setattr(module, "_git_bytes", vanishing)
    assert _repo_content_state(repo) is None
    assert _repo_content_state(tmp_path) is None  # not a repository


def test_a_first_reading_that_arrives_late_is_a_baseline(tmp_path: Path) -> None:
    readings = iter([OSError("secret/path"), None, "one", "one", "two"])

    def state():
        value = next(readings)
        if isinstance(value, Exception):
            raise value
        return value

    evidence = ProgressEvidence(repo_state=state)  # the failure does not escape
    assert not evidence.advanced()
    assert not evidence.advanced()  # first successful reading
    assert not evidence.advanced()
    assert evidence.advanced()


@pytest.mark.parametrize("script, silence, inactive", [
    ("import time; time.sleep(30)", 1.5, True),
    ("import time\nfor _ in range(12):\n    print('.', flush=True); time.sleep(0.1)\n", 30.0, False),
])
def test_a_slow_check_neither_prolongs_silence_nor_discards_a_finished_run(
    tmp_path: Path, script: str, silence: float, inactive: bool,
) -> None:
    release = threading.Event()
    calls: list[int] = []
    decisions: list[str | None] = []

    def slow() -> bool:
        calls.append(1)
        if len(calls) > 1:
            release.wait(0.8 if not inactive else 20)
        return True

    async def scenario():
        started = time.monotonic()
        try:
            result = await run_in_new_process_group(
                [sys.executable, "-c", script], tmp_path, 1.0, inactivity_timeout=silence,
                extension=DeadlineExtension(0.5, 2, slow, lambda why, *_: decisions.append(why)),
            )
        except asyncio.TimeoutError as exc:
            result = exc
        finally:
            release.set()  # lets the abandoned thread end before the loop closes
        return result, time.monotonic() - started

    result, elapsed = asyncio.run(scenario())
    if inactive:
        assert isinstance(result, SubprocessInactivityError)
        assert elapsed < 6
    else:
        assert result[0] == 0
    assert decisions == [] and len(calls) == 2
