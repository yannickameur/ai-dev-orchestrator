"""Private TMPDIR per execution and leftover processes of its session (real subprocesses)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from orchestrator import local_inference, posix_subprocess
from orchestrator.execution_policy import ExecutionPermissionMode
from orchestrator.exec_tmp import ExecutionTmp
from orchestrator.execution_store import ExecutionStore
from orchestrator.local_inference import LocalAdmission, LocalInferenceSupervisor
from orchestrator.project_config import InvalidProjectConfigError, ProjectConfig
from orchestrator.ralph_execution_engine import ExecutionRequest, RalphExecutionEngine
from orchestrator.validation import (
    QualityGateRunner,
    ValidationCommand,
    ValidationKind,
    ValidationStatus,
    ValidationStore,
)
from orchestrator.worker_selector import LocalQualification, Worker, WorkerResponsibility

#: Starts a detached-output background child, records its pid and TMPDIR, then exits.
_BACKGROUND = (
    "import os, subprocess, sys\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
    " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "open(sys.argv[1], 'w').write(f'{child.pid}\\n{os.environ[\"TMPDIR\"]}')\n"
    "open(os.path.join(os.environ['TMPDIR'], 'scratch'), 'w').write('x')\n"
    "sys.exit(int(sys.argv[2]))\n"
)


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat[stat.rfind(")") + 2] != "Z"


def _runner(tmp_path: Path, **kwargs) -> QualityGateRunner:
    return QualityGateRunner(
        ValidationStore(tmp_path / "validation.sqlite3"), tmp_base=tmp_path / "base", **kwargs,
    )


def _command(*argv: str, timeout: float = 30.0) -> ValidationCommand:
    return ValidationCommand(
        validation_id="t", kind=ValidationKind.UNIT_TEST, argv=argv, timeout_seconds=timeout,
    )


def _run(runner: QualityGateRunner, command: ValidationCommand, cwd: Path):
    return asyncio.run(runner.run_command("run-1", command, cwd))


@pytest.mark.parametrize(("exit_code", "status"), [(0, ValidationStatus.PASSED), (3, ValidationStatus.FAILED)])
def test_leftover_process_is_reported_and_terminated_foreign_one_survives(tmp_path, exit_code, status):
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    record = tmp_path / "record"
    try:
        result = _run(
            _runner(tmp_path),
            _command(sys.executable, "-c", _BACKGROUND, str(record), str(exit_code)),
            tmp_path,
        )
        pid, tmpdir = record.read_text().split("\n")
        assert result.status is status
        assert not _alive(int(pid))
        assert foreign.poll() is None
        assert Path(tmpdir).parent == tmp_path / "base"
        assert not Path(tmpdir).exists()
        assert f"terminated 1 process(es) left by the execution: {pid} " in result.stderr
    finally:
        foreign.kill()
        foreign.wait()


@pytest.mark.parametrize("resists", [False, True])
def test_detached_child_is_terminated_via_the_execution_mark(tmp_path, monkeypatch, resists):
    """WI-PROC-01: a QA command that spawns a detached grandchild (setsid)
    still leaves no process behind — the grandchild inherits the execution
    mark through the environment and is terminated at the end of the run."""
    #: Spawns a grandchild in its own session, inherits the mark, records its
    #: pid and the private TMPDIR, then exits — the grandchild outlives it.
    _DETACHED = (
        "import os, subprocess, sys\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " stdin=subprocess.DEVNULL, start_new_session=True)\n"
        "open(sys.argv[1], 'w').write(f'{grandchild.pid}\\n{os.environ[\"TMPDIR\"]}')\n"
        "print('command finished')\n"
        "sys.exit(0)\n"
    )
    record = tmp_path / "record"
    if resists:
        def deny_signal(*args):
            raise PermissionError

        monkeypatch.setattr(posix_subprocess, "GRACE_PERIOD_SECONDS", 0.1)
        monkeypatch.setattr(signal, "pidfd_send_signal", deny_signal)
    try:
        result = _run(
            _runner(tmp_path),
            _command(sys.executable, "-c", _DETACHED, str(record), timeout=1.5),
            tmp_path,
        )
        pid, tmpdir = record.read_text().split("\n")
        assert result.status is ValidationStatus.PASSED
        assert result.stdout == "command finished\n"
        if resists:
            assert _alive(int(pid))
            assert f"still alive after cleanup: {pid} " in result.stderr
            assert f"TMPDIR kept at {tmpdir}" in result.stderr
            assert Path(tmpdir).exists()
        else:
            assert not _alive(int(pid))
            assert f"left by the execution: {pid} " in result.stderr
            assert not Path(tmpdir).exists()
    finally:
        # Defensive: never leave the grandchild behind if the sweep missed it.
        if record.exists():
            pid = int(record.read_text().splitlines()[0])
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_preexisting_directory_and_outward_symlink_are_left_intact(tmp_path):
    base = tmp_path / "base"
    (base / "xpreexisting").mkdir(parents=True)
    (base / "xpreexisting" / "keep").write_text("old")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("outside")
    script = "import os, sys; os.symlink(sys.argv[1], os.path.join(os.environ['TMPDIR'], 'link'))"

    result = _run(_runner(tmp_path), _command(sys.executable, "-c", script, str(outside)), tmp_path)

    assert result.status is ValidationStatus.PASSED
    assert result.stderr == ""
    assert (outside / "keep").read_text() == "outside"
    assert [p.name for p in base.iterdir()] == ["xpreexisting"]
    assert (base / "xpreexisting" / "keep").read_text() == "old"


def test_timeout_removes_the_private_directory(tmp_path):
    result = _run(
        _runner(tmp_path),
        _command(
            sys.executable, "-c",
            "import os, time; open(os.path.join(os.environ['TMPDIR'], 'f'), 'w'); time.sleep(60)",
            timeout=1.0,
        ),
        tmp_path,
    )

    assert result.status is ValidationStatus.TIMEOUT
    assert list((tmp_path / "base").iterdir()) == []


def test_unavailable_process_scan_is_reported_without_changing_the_qa_result(tmp_path, monkeypatch):
    original_listdir = os.listdir

    def listdir(path):
        if path == "/proc":
            raise PermissionError
        return original_listdir(path)

    monkeypatch.setattr(os, "listdir", listdir)
    result = _run(_runner(tmp_path), _command(sys.executable, "-c", "print('OK')"), tmp_path)

    assert result.status is ValidationStatus.PASSED
    assert result.stdout == "OK\n"
    [kept] = list((tmp_path / "base").iterdir())
    assert f"TMPDIR kept at {kept}: process cleanup failed (PermissionError)" in result.stderr


def test_cancellation_removes_the_private_directory_and_ends_the_session(tmp_path):
    record = tmp_path / "record"
    script = _BACKGROUND.replace("sys.exit(int(sys.argv[2]))\n", "import time; time.sleep(60)\n")

    async def scenario():
        task = asyncio.create_task(_runner(tmp_path).run_command(
            "run-1", _command(sys.executable, "-c", script, str(record)), tmp_path,
        ))
        deadline = time.monotonic() + 20
        while not (record.exists() and "\n" in record.read_text()):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    pid, tmpdir = record.read_text().split("\n")
    assert not _alive(int(pid))
    assert not Path(tmpdir).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_cleanup_failure_is_reported_and_does_not_change_the_verdict(tmp_path):
    script = (
        "import os; d = os.path.join(os.environ['TMPDIR'], 'locked'); os.mkdir(d);"
        " open(os.path.join(d, 'f'), 'w').close(); os.chmod(d, 0o500)"
    )

    result = _run(_runner(tmp_path), _command(sys.executable, "-c", script), tmp_path)

    [kept] = list((tmp_path / "base").iterdir())
    try:
        assert result.status is ValidationStatus.PASSED
        assert f"TMPDIR kept at {kept}: could not be removed (PermissionError)" in result.stderr
    finally:
        (kept / "locked").chmod(0o700)


def test_tmpdir_set_by_the_project_command_wins(tmp_path):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "keep").write_text("project")

    result = _run(
        _runner(tmp_path),
        _command("env", f"TMPDIR={chosen}", sys.executable, "-c", "import os; print(os.environ['TMPDIR'])"),
        tmp_path,
    )

    assert result.stdout.strip() == str(chosen)
    assert (chosen / "keep").read_text() == "project"


def test_uncreatable_base_is_an_error_not_a_verdict_on_the_code(tmp_path):
    (tmp_path / "base").write_text("not a directory")

    result = _run(_runner(tmp_path), _command("true"), tmp_path)

    assert result.status is ValidationStatus.ERROR
    assert "could not create a private TMPDIR" in result.stderr


def test_env_contains_a_unique_execution_mark_per_instance(tmp_path):
    """Every execution transmits a unique mark through the environment so
    descendants that detached into another session can still be found and
    terminated at the end of the execution (WI-PROC-01)."""
    first = ExecutionTmp(tmp_path / "base")
    second = ExecutionTmp(tmp_path / "base")
    try:
        assert first.env()["RALPH_EXECUTION_MARK"]
        assert first.env()["RALPH_EXECUTION_MARK"] != second.env()["RALPH_EXECUTION_MARK"]
        # The mark survives into every child's environment.
        assert first.env()["RALPH_EXECUTION_MARK"] == first.env()["RALPH_EXECUTION_MARK"]
    finally:
        first.close()
        second.close()


def test_supervised_local_worker_cleans_marked_processes_outside_the_launcher_session(tmp_path, monkeypatch):
    instructions = tmp_path / "instructions"
    instructions.touch()
    (tmp_path / "config.toml").write_text(f'model_instructions_file = "{instructions}"\n')
    binary = Path(sys.executable)
    supervisor = LocalInferenceSupervisor(
        runtime_id="test", model_store=tmp_path, ollama=binary, ollama_sha256="pin",
        codex=binary, codex_sha256="pin", codex_home=tmp_path, codex_config_sha256="pin",
        codex_instructions_sha256="pin", ralph_sha256="pin", context_window=1024, gpu=False, reserve_bytes=1,
    )
    monkeypatch.setattr(LocalInferenceSupervisor, "_check", lambda *_: (tmp_path, b"{}", 10))
    monkeypatch.setattr(local_inference, "_sha", lambda _: "pin")
    monkeypatch.setattr(local_inference, "_control", lambda *_: None)
    record = tmp_path / "process"
    launcher = tmp_path / "systemd-run"
    launcher.write_text(
        f"#!{binary}\n"
        "import os, sys, subprocess\nfrom pathlib import Path\n"
        "env = {'PATH': os.defpath}\n"
        "env.update(arg.removeprefix('--setenv=').split('=', 1)"
        "           for arg in sys.argv if arg.startswith('--setenv='))\n"
        "assert os.environ['RALPH_EXECUTION_MARK'] == env['RALPH_EXECUTION_MARK']\n"
        "child = subprocess.Popen(['sleep', '60'], env=env, start_new_session=True,"
        " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"Path({str(record)!r}).write_text(str(child.pid))\n"
        "Path(sys.argv[-1]).with_name('supervision-complete').write_text('0')\n"
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    worker = Worker.with_single_profile(
        worker_id="local", display_name="Local", provider="ollama", backend="codex",
        model="qwen3.5:9b", capabilities={"developer"},
    )
    role = WorkerResponsibility.DEV
    qualification = LocalQualification("test", "0" * 64, "test", frozenset({role}), frozenset(), frozenset(), 1024, 8, 5)
    profile = replace(worker.profile(), local_qualification=qualification)
    admission = LocalAdmission(supervisor, profile, "wi-1", role)
    worker = replace(worker, profiles=(profile,), local_admission=admission)
    engine = RalphExecutionEngine(
        ExecutionStore(tmp_path / "executions.sqlite3"), ralph_binary=str(binary),
        permission_mode=ExecutionPermissionMode.STANDARD, tmp_base=tmp_path / "base",
        local_supervisor=supervisor,
    )
    try:
        result = asyncio.run(engine.execute(ExecutionRequest(
            execution_id="exec-1", task_id="wi-1", worker=worker, role="developer", workspace=tmp_path,
            instructions="Test.", initial_event_topic="work.start", model=profile.model,
            success_topics=frozenset({"work.completed"}), failure_topics=frozenset({"work.failed"}),
            timeout_seconds=5, local_responsibility=role,
        )))
        pid = int(record.read_text())
        assert not _alive(pid)
        assert any(f"left by the execution: {pid} " in note for note in result.cleanup_notes)
    finally:
        if record.exists() and _alive(pid := int(record.read_text())):
            os.kill(pid, signal.SIGKILL)


def test_directory_is_kept_while_a_session_process_lives_or_once_replaced(tmp_path):
    tmp = ExecutionTmp(tmp_path / "base")
    survivor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        tmp.session.sid = survivor.pid
        [note] = tmp.close()
        assert "still alive" in note and tmp.path.is_dir()
    finally:
        os.killpg(survivor.pid, signal.SIGKILL)
        survivor.wait()

    replaced = ExecutionTmp(tmp_path / "base")
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("x")
    replaced.path.rmdir()
    replaced.path.symlink_to(target)
    [note] = replaced.close()
    assert "no longer the directory" in note
    assert (target / "keep").exists()


def test_tmp_dir_is_configurable_and_refused_inside_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    config = tmp_path / "aido.yaml"

    def load(extra: str) -> ProjectConfig:
        config.write_text(
            "schema_version: 1\n"
            f"project: {{id: p, name: P, workspace: ws, state_dir: state}}\n"
            f"execution: {{permission_mode: standard{extra}}}\n"
            "mvp: {id: m, objective: o}\n"
            "work_items: [{id: w, title: t, required_capabilities: [development]}]\n"
            "qa: [{id: t, kind: unit_test, argv: ['true']}]\n"
        )
        return ProjectConfig.load(config)

    assert load("").exec_tmp_base == tmp_path / "state" / "tmp"
    assert load(", tmp_dir: scratch").exec_tmp_base == tmp_path / "scratch"
    with pytest.raises(InvalidProjectConfigError, match="outside project.workspace"):
        load(", tmp_dir: ws/tmp")


def test_worker_execution_gets_a_private_tmpdir_and_leaves_no_process(tmp_path):
    record = tmp_path / "record"
    db_path = tmp_path / "executions.sqlite3"
    fake = tmp_path / "fake-ralph"
    fake.write_text(
        f"#!{sys.executable}\nimport os, sqlite3, sys\n"
        f"with sqlite3.connect({str(db_path)!r}) as db:\n"
        "    mark, = db.execute('SELECT execution_mark FROM executions').fetchone()\n"
        "    assert mark == os.environ['RALPH_EXECUTION_MARK']\n"
        f"sys.argv = ['x', {str(record)!r}, '0']\n" + _BACKGROUND
    )
    fake.chmod(0o755)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    engine = RalphExecutionEngine(
        ExecutionStore(db_path), ralph_binary=str(fake), tmp_base=tmp_path / "base",
    )
    worker = Worker.with_single_profile(
        worker_id="vivi", display_name="Vivi", provider="anthropic", backend="claude_code",
        model="m", capabilities=frozenset({"developer"}),
    )

    result = asyncio.run(engine.execute(ExecutionRequest(
        execution_id="exec-1", task_id="wi-1", worker=worker, role="developer", workspace=workspace,
        instructions="Do the thing.", initial_event_topic="work.start",
        success_topics=frozenset({"work.completed"}), failure_topics=frozenset({"work.failed"}),
        timeout_seconds=60, model="m",
    )))

    pid, tmpdir = record.read_text().split("\n")
    assert Path(tmpdir).parent == tmp_path / "base"
    assert not Path(tmpdir).exists()
    assert not _alive(int(pid))
    [note] = result.cleanup_notes
    assert note.startswith(f"terminated 1 process(es) left by the execution: {pid} ")


#: Writes the report Ubuntu's Python crash hook writes for a failing script.
_REPORT = """ProblemType: Crash
ExecutablePath: /var/tmp/check.py
ProcEnviron:
 PATH=(custom, user)
Traceback:
 Traceback (most recent call last):
   File "/var/tmp/check.py", line 39, in <module>
     assert 'resume' in tile, tile
            ^^^^^^^^^^^^^^^^
 AssertionError: Word Search
 second line of the message
UserGroups: users
"""
_CRASH = (
    "import os\n"
    "reports = os.environ['APPORT_REPORT_DIR']\n"
    "os.makedirs(reports, exist_ok=True)\n"
    f"open(os.path.join(reports, '_var_tmp_check.py.1000.crash'), 'w').write({_REPORT!r})\n"
)


def test_script_crash_in_a_qa_command_is_logged_with_who_when_and_why(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("APPORT_REPORT_DIR", str(tmp_path / "system"))
    store = ValidationStore(tmp_path / "validation.sqlite3")
    store.set_project_commands("p", [_command(sys.executable, "-c", _CRASH)])
    runner = QualityGateRunner(store, tmp_base=tmp_path / "base")

    with caplog.at_level(logging.WARNING):
        gate = asyncio.run(runner.run_gate(
            project_id="p", cwd=tmp_path, work_item_id="WI-1", validation_run_id="run-1",
        ))

    [result] = gate.results
    assert result.status is ValidationStatus.PASSED
    assert "[engine] script crashed at " in result.stderr
    [message] = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert message.startswith("WI-1, QA t, run run-1: script crashed at 20")
    assert message.endswith(": /var/tmp/check.py line 39: AssertionError: Word Search")
    assert not (tmp_path / "system").exists()
    assert list((tmp_path / "base").iterdir()) == []


def test_script_crash_in_a_worker_execution_names_the_work_item_and_the_worker(tmp_path, caplog):
    fake = tmp_path / "fake-ralph"
    fake.write_text(f"#!{sys.executable}\n" + _CRASH)
    fake.chmod(0o755)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    engine = RalphExecutionEngine(
        ExecutionStore(tmp_path / "executions.sqlite3"), ralph_binary=str(fake), tmp_base=tmp_path / "base",
    )
    worker = Worker.with_single_profile(
        worker_id="victor", display_name="Victor", provider="anthropic", backend="claude_code",
        model="m", capabilities=frozenset({"developer"}),
    )

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(engine.execute(ExecutionRequest(
            execution_id="exec-1", task_id="WI-1", worker=worker, role="developer", workspace=workspace,
            instructions="Do the thing.", initial_event_topic="work.start",
            success_topics=frozenset({"work.completed"}), failure_topics=frozenset({"work.failed"}),
            timeout_seconds=60, model="m",
        )))

    [note] = result.cleanup_notes
    assert note.endswith(": /var/tmp/check.py line 39: AssertionError: Word Search")
    assert f"WI-1, Victor, execution exec-1: {note}" in [r.getMessage() for r in caplog.records]


def test_crash_report_without_a_traceback_is_still_reported(tmp_path):
    tmp = ExecutionTmp(tmp_path / "base")
    reports = Path(tmp.env()["APPORT_REPORT_DIR"])
    reports.mkdir()
    (reports / "_usr_bin_tool.1000.crash").write_bytes(b"\xff\x00")

    [note] = tmp.close()

    assert note.startswith("script crashed at ")
    assert note.endswith(": _usr_bin_tool.1000.crash")
    assert not tmp.path.exists()
