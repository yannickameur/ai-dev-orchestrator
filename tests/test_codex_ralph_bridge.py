"""Offline tests of ``orchestrator.codex_ralph_bridge``.

A fake ``codex`` (a tiny Python script) stands in for the real CLI: no
network, no provider, no Ralph. Every test drives the bridge exactly as the
generated launcher does: ``bridge.py <real-codex> <marker> <shim-dir> <args>``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from orchestrator import codex_ralph_bridge as bridge

BRIDGE = Path(bridge.__file__).resolve()
SECRET = "sk-live-SECRET-TOKEN-123"
PRIVATE = "private chain of thought"

_FAKE_CODEX = f"""#!{sys.executable}
import json, os, signal, sys, time

record = os.environ.get("FAKE_RECORD")
stdin = sys.stdin.read() if os.environ.get("FAKE_READ_STDIN") else None
if record:
    with open(record, "w") as handle:
        json.dump({{
            "argv": sys.argv[1:], "cwd": os.getcwd(), "path": os.environ.get("PATH"),
            "key": os.environ.get("OPENAI_API_KEY"), "home": os.environ.get("CODEX_HOME"),
            "stdin": stdin, "pgid": os.getpgid(0), "sid": os.getsid(0),
        }}, handle)

def emit(path):
    with open(path, "rb") as handle:
        sys.stdout.buffer.write(handle.read())
    sys.stdout.buffer.flush()

mode = os.environ.get("FAKE_MODE", "")
if os.environ.get("FAKE_SLEEP"):
    time.sleep(float(os.environ["FAKE_SLEEP"]))
if mode == "wait_signal":
    def handler(number, frame):
        with open(os.environ["FAKE_SIGNAL_FILE"], "w") as out:
            out.write(str(number))
        sys.exit(7)
    signal.signal(signal.SIGTERM, handler)
    open(os.environ["FAKE_READY"], "w").write("1")
    time.sleep(30)
elif mode == "gate":
    events = open(os.environ["FAKE_EVENTS"], "rb").read().splitlines(True)
    sys.stdout.buffer.write(events[0]); sys.stdout.buffer.flush()
    open(os.environ["FAKE_READY"], "w").write("1")
    deadline = time.time() + 20
    while not os.path.exists(os.environ["FAKE_GO"]) and time.time() < deadline:
        time.sleep(0.02)
    for line in events[1:]:
        sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
elif os.environ.get("FAKE_EVENTS"):
    emit(os.environ["FAKE_EVENTS"])
if os.environ.get("FAKE_STDERR"):
    sys.stderr.write(os.environ["FAKE_STDERR"]); sys.stderr.flush()
if mode == "die_by_signal":
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(5)
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


def ev(kind: str, **fields) -> str:
    return json.dumps({"type": kind, **fields})


def item(kind: str, event: str = "item.completed", **fields) -> str:
    return ev(event, item={"id": "item_0", "type": kind, **fields})


def agent(text: str) -> str:
    return item("agent_message", text=text)


COMPLETED = ev("turn.completed", usage={"input_tokens": 1})


class Harness:
    def __init__(self, tmp_path: Path, name: str = "run") -> None:
        self.root = tmp_path / name
        self.root.mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.shim = self.root / "shim"
        self.shim.mkdir()
        self.real = self.root / "real-codex"
        self.real.write_text(_FAKE_CODEX)
        self.real.chmod(0o755)
        self.marker = self.root / "marker"
        self.marker.touch()
        self.record = self.root / "record.json"
        self.events = self.root / "events.jsonl"
        self.original_path = os.environ.get("PATH", os.defpath)

    def write_events(self, lines: list[str], raw: bytes | None = None) -> None:
        self.events.write_bytes(raw if raw is not None else ("\n".join(lines) + "\n").encode())

    def popen(self, args: list[str], *, real: Path | None = None, marker: Path | None = None, **env) -> subprocess.Popen:
        full_env = {
            **os.environ, "PATH": f"{self.shim}{os.pathsep}{self.original_path}",
            "FAKE_RECORD": str(self.record), "OPENAI_API_KEY": "fake-key", "CODEX_HOME": "/fake/home",
        }
        if self.events.exists():
            full_env["FAKE_EVENTS"] = str(self.events)
        full_env.update({key: str(value) for key, value in env.items()})
        return subprocess.Popen(
            [sys.executable, "-I", "-B", str(BRIDGE), str(real or self.real), str(marker or self.marker),
             str(self.shim), *args],
            cwd=self.work, env=full_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True,
        )

    def run(self, args: list[str], stdin: bytes = b"", **env):
        process = self.popen(args, **env)
        out, err = process.communicate(stdin, timeout=60)
        return process.returncode, out, err

    @property
    def count(self) -> int:
        return self.marker.stat().st_size

    def recorded(self) -> dict:
        return json.loads(self.record.read_text())


def wait_for(path: Path, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


class TestTransparency:
    def test_exec_gets_json_once_and_everything_else_is_preserved(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.write_events([ev("thread.started", thread_id="t"), agent("done"), COMPLETED])
        args = ["exec", "--yolo", "--model", "gpt-x", "-c", 'model_reasoning_effort="high"', "do the thing"]
        process = h.popen(args, FAKE_READ_STDIN="1", FAKE_STDERR="progress on stderr\n", FAKE_EXIT="0")
        out, err = process.communicate(b"stdin payload", timeout=60)
        seen = h.recorded()
        assert seen["argv"] == ["exec", "--json", *args[1:]]
        assert seen["cwd"] == str(h.work.resolve())
        assert seen["key"] == "fake-key" and seen["home"] == "/fake/home"
        assert seen["stdin"] == "stdin payload"
        # Only the shim directory leaves the PATH.
        assert seen["path"] == h.original_path
        # Same session and process group as the bridge: never detached.
        assert seen["sid"] == process.pid and seen["pgid"] == process.pid
        assert err == b"progress on stderr\n"
        assert out == b"done\n" and process.returncode == 0

    @pytest.mark.parametrize("code", [0, 1, 3, 130])
    def test_exit_code_is_transmitted(self, tmp_path: Path, code: int) -> None:
        h = Harness(tmp_path)
        h.write_events([agent("x"), COMPLETED])
        returncode, _, _ = h.run(["exec", "p"], FAKE_EXIT=code)
        assert returncode == code

    @pytest.mark.parametrize("args", [
        ["--version"],
        ["login", "status"],
        ["exec", "--json", "p"],
        ["exec", "resume", "--last"],
        ["exec", "--help"],
    ])
    def test_everything_but_a_plain_exec_is_a_pure_passthrough(self, tmp_path: Path, args: list[str]) -> None:
        h = Harness(tmp_path)
        raw = (ev("turn.started") + "\n" + agent("native") + "\n" + COMPLETED + "\n").encode()
        h.write_events([], raw=raw)
        returncode, out, _ = h.run(args, FAKE_STDERR="e\n")
        assert h.recorded()["argv"] == args  # no second --json, nothing added
        assert out == raw  # stdout untouched, not translated
        assert h.count == 0 and returncode == 0

    def test_unavailable_marker_never_stops_the_worker(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.write_events([ev("turn.started"), agent("still fine"), COMPLETED])
        process = h.popen(["exec", "p"], marker=h.root / "missing" / "marker")
        out, _ = process.communicate(timeout=60)
        assert process.returncode == 0 and out == b"still fine\n"

    def test_missing_real_binary_fails_like_a_shell(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        for args in (["exec", "p"], ["--version"]):
            process = h.popen(args, real=h.root / "nope")
            _, err = process.communicate(timeout=60)
            assert process.returncode == 127 and b"not found" in err
        assert h.count == 0

    def test_bridge_creates_no_file(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.write_events([ev("turn.started"), item("command_execution", command="ls", aggregated_output=SECRET),
                        agent("ok"), COMPLETED])
        before = {p for p in h.root.rglob("*")}
        h.run(["exec", "p"])
        created = {p for p in h.root.rglob("*")} - before
        assert created == {h.record}  # the fake's own record only; the bridge wrote nothing


class TestEventsAndSensitiveData:
    VALID = [
        ev("thread.started", thread_id="t"), ev("turn.started"),
        item("command_execution", event="item.started", command="cat secrets", status="in_progress"),
        item("command_execution", command="cat secrets", aggregated_output=SECRET, exit_code=0),
        item("file_change", changes=[{"path": "/home/u/.ssh/id_rsa", "kind": "update"}]),
        item("reasoning", text=PRIVATE),
        agent("first note"), agent("final answer"), COMPLETED,
    ]

    def test_marker_counts_each_valid_event_and_nothing_else(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.write_events([
            *self.VALID, "not json at all", "[]", "42", ev("unknown.event"), ev("error", message=SECRET),
            ev("turn.failed", error={"message": SECRET}), json.dumps({"no": "type"}),
            ev("item.completed"), ev("item.completed", item="x"), ev("item.completed", item={"type": 3}),
        ])
        h.run(["exec", "p"])
        assert h.count == len(self.VALID)
        assert h.marker.read_bytes() == b"." * len(self.VALID)  # a count, never content

    def test_only_the_final_agent_message_reaches_stdout_and_no_secret_is_relayed(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.write_events([
            *self.VALID, ev("error", message=SECRET),
        ])
        returncode, out, err = h.run(["exec", "p"])
        assert out == b"final answer\n" and err == b"" and returncode == 0
        for secret in (SECRET, PRIVATE, "cat secrets", "id_rsa", "first note"):
            assert secret.encode() not in out + err + h.marker.read_bytes()

    def test_no_stdout_without_a_completed_turn_and_failure_is_not_progress(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.write_events([ev("turn.started"), agent("half"), ev("turn.failed", error={"message": "boom"})])
        returncode, out, _ = h.run(["exec", "p"], FAKE_EXIT=1)
        assert out == b"" and returncode == 1 and h.count == 2

    def test_oversized_line_is_counted_by_prefix_and_never_relayed(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        huge = json.dumps(  # compact, like Codex's own serializer
            {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": SECRET * 100_000}},
            separators=(",", ":"),
        )
        assert len(huge) > bridge.MAX_LINE_BYTES
        junk = "x" * (bridge.MAX_LINE_BYTES + 10)
        h.write_events([ev("turn.started"), huge, junk, agent("after"), COMPLETED])
        returncode, out, err = h.run(["exec", "p"])
        assert (returncode, out, err) == (0, b"after\n", b"")
        assert h.count == 4  # turn.started, huge item, agent message, turn.completed

    def test_marker_advances_while_codex_is_still_running(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.write_events([ev("turn.started"), item("command_execution", event="item.started", command="sleep"),
                        agent("end"), COMPLETED])
        ready, go = h.root / "ready", h.root / "go"
        process = h.popen(["exec", "p"], FAKE_MODE="gate", FAKE_READY=ready, FAKE_GO=go)
        try:
            wait_for(ready)
            deadline = time.monotonic() + 10
            while h.count < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert h.count == 1 and process.poll() is None  # per event, not at exit
            go.touch()
            out, _ = process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
        assert h.count == 4 and out == b"end\n"

    def test_silent_codex_never_moves_the_marker(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        returncode, out, _ = h.run(["exec", "p"], FAKE_SLEEP="0.3")
        assert (returncode, out, h.count) == (0, b"", 0)

    def test_concurrent_calls_are_isolated(self, tmp_path: Path) -> None:
        first, second = Harness(tmp_path, "a"), Harness(tmp_path, "b")
        first.write_events([ev("turn.started"), agent("from a"), COMPLETED])
        second.write_events([ev("turn.started"), ev("item.started", item={"type": "x"}),
                             ev("item.updated", item={"type": "x"}), agent("from b"), COMPLETED])
        runs = [(h, h.popen(["exec", "p"], FAKE_SLEEP="0.3")) for h in (first, second)]
        outputs = [process.communicate(timeout=60)[0] for _, process in runs]
        assert outputs == [b"from a\n", b"from b\n"]
        assert (first.count, second.count) == (3, 5)


class TestSignals:
    def test_signal_sent_to_the_bridge_reaches_codex_and_its_exit_code_is_kept(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        ready, received = h.root / "ready", h.root / "received"
        process = h.popen(["exec", "p"], FAKE_MODE="wait_signal", FAKE_READY=ready, FAKE_SIGNAL_FILE=received)
        try:
            wait_for(ready)
            process.send_signal(signal.SIGTERM)
            process.communicate(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
        assert received.read_text() == str(int(signal.SIGTERM))
        assert process.returncode == 7

    def test_death_of_codex_by_signal_is_reproduced(self, tmp_path: Path) -> None:
        h = Harness(tmp_path)
        h.write_events([ev("turn.started")])
        process = h.popen(["exec", "p"], FAKE_MODE="die_by_signal")
        process.communicate(timeout=30)
        assert process.returncode == -int(signal.SIGTERM)
        assert h.count == 1


class TestClassification:
    @pytest.mark.parametrize("args, expected", [
        (["exec", "p"], True),
        (["exec"], True),
        ([], False),
        (["--version"], False),
        (["exec", "--json", "p"], False),
        (["exec", "resume"], False),
        (["exec", "-h"], False),
        (["exec", "--", "--help"], True),
        (["login"], False),
    ])
    def test_should_translate(self, args: list[str], expected: bool) -> None:
        assert bridge.should_translate(args) is expected

    def test_classify_rejects_non_progress_and_malformed_input(self) -> None:
        assert bridge.classify(b"\xff\xfe not utf8") == (None, None)
        assert bridge.classify(("[" * 100_000).encode()) == (None, None)
        assert bridge.classify(ev("error", message="x").encode()) == (None, None)
        assert bridge.classify(agent("hi").encode()) == ("item.completed", "hi")
        assert bridge.classify(item("agent_message", event="item.started", text="x").encode()) == ("item.started", None)
