"""Transparent ``codex`` shim that turns real Codex events into a private counter.

Ralph's native Codex backend runs ``codex exec ...`` and only sees its final
text. While Codex works through tools, nothing reaches Ralph's stdout/stderr,
so AIDO cannot tell a busy worker from a hung one. AIDO therefore puts a
launcher named ``codex`` first on the PATH of one OpenAI/Codex execution; the
launcher runs this module, which:

- resolves nothing itself: the real binary was resolved by AIDO *before* the
  PATH was changed and is passed as the first argument;
- leaves every invocation that is not ``codex exec ...`` untouched (it simply
  ``exec``s the real binary: same pid, arguments, stdio, environment);
- for ``codex exec ...`` adds ``--json`` exactly once (right after ``exec``),
  keeps every other argument, the working directory, stdin, stderr, the
  environment (credentials included; only this shim's own directory is removed
  from ``PATH``) and the process session/group;
- reads Codex's JSON event stream and, for each valid worker event, appends one
  byte to a private marker file whose path AIDO supplied. The marker holds a
  count, never content;
- rewrites nothing but stdout: it prints, once and only if a turn completed,
  the text of the last ``agent_message`` item, which is what native
  ``codex exec`` prints on stdout. Tool commands, tool output, reasoning,
  file contents, errors and every other event are consumed and dropped, never
  printed, never stored;
- forwards termination signals to Codex and mirrors its fate: a normal exit
  code is returned as is; death by a signal is re-raised on itself.

A second private file next to the marker receives one digest per tool action
that succeeded (command, file change, tool call), taken from its input only.
AIDO uses it to tell new work from repetition before extending a time budget.

``codex exec --json`` reports a refused turn as prose only. After a failed turn,
and only then, the shim reads the structured error code Codex recorded in this
thread's own rollout file, and nothing else of it. On a quota refusal it writes
that code to a third private file and waits to be terminated, so that Ralph
cannot start another iteration.

It writes no log and never emits an event of its own: if Codex is silent, the
marker does not move. Ralph remains the sole business-event and execution-verdict
authority.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time

#: Codex ``exec --json`` event types that prove the worker did something.
#: ``error`` and ``turn.failed`` are deliberately absent: a failure is not progress.
PROGRESS_EVENT_TYPES = frozenset({
    "thread.started", "turn.started", "turn.completed",
    "item.started", "item.updated", "item.completed",
})

#: Longest line parsed in full. Longer lines (huge tool output) are still
#: counted when their prefix is a progress event, but never parsed or kept.
MAX_LINE_BYTES = 1 << 20

#: ``item`` fields that describe *what was done*; results never take part.
_ACTION_KEYS = ("command", "changes", "server", "tool", "arguments", "query")

#: Structured ``codex_error_info`` codes that mean the provider refused on quota.
REFUSAL_CODES = frozenset({"usage_limit_exceeded"})
#: How long a refused invocation waits for AIDO to end the session.
REFUSAL_HOLD_SECONDS = 20.0
_ROLLOUT_TAIL_BYTES = 1 << 18
_THREAD_ID = re.compile(r"[0-9a-fA-F-]{8,64}")

_PREFIX = re.compile(rb'^\{\s*"type"\s*:\s*"([a-z_.]{1,40})"')
_FORWARDED_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGQUIT") if hasattr(signal, name)
)
#: ``codex exec`` subcommands whose output is not the agent stream.
_EXEC_SUBCOMMANDS = frozenset({"resume", "review", "help"})
_PASSTHROUGH_FLAGS = frozenset({"-h", "--help", "-V", "--version"})


def should_translate(args: list[str]) -> bool:
    """``True`` only for a plain ``codex exec ...`` that has no ``--json`` yet."""
    if not args or args[0] != "exec":
        return False
    if len(args) > 1 and args[1] in _EXEC_SUBCOMMANDS:
        return False
    options = args[1:args.index("--")] if "--" in args else args[1:]
    return not (set(options) & _PASSTHROUGH_FLAGS) and "--json" not in options


def translated_args(args: list[str]) -> list[str]:
    return ["exec", "--json", *args[1:]]


def classify(line: bytes, overlong: bool = False) -> tuple[str | None, str | None]:
    """``(progress_event_type, agent_message_text)`` for one stdout line.

    Both are ``None`` for anything that is not a valid progress event."""
    if overlong:
        match = _PREFIX.match(line[:128])
        event_type = match.group(1).decode() if match else None
        return (event_type if event_type in PROGRESS_EVENT_TYPES else None), None
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None, None
    if not isinstance(event, dict):
        return None, None
    event_type = event.get("type")
    if not isinstance(event_type, str) or event_type not in PROGRESS_EVENT_TYPES:
        return None, None
    if event_type.startswith("item."):
        item = event.get("item")
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            return None, None
        text = item.get("text")
        if event_type == "item.completed" and item["type"] == "agent_message" and isinstance(text, str):
            return event_type, text
    return event_type, None


def action_digest(line: bytes) -> str | None:
    """Digest of a successfully completed tool action, else ``None``."""
    try:
        event = json.loads(line)
        if event["type"] != "item.completed":
            return None
        item = event["item"]
        if item.get("status") in ("failed", "declined") or item.get("exit_code") not in (None, 0):
            return None
        action = {key: item[key] for key in _ACTION_KEYS if key in item}
        if not action:
            return None
        payload = json.dumps([item["type"], action], sort_keys=True)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None
    return hashlib.sha256(payload.encode()).hexdigest()


def thread_id(line: bytes) -> str | None:
    """The thread id of a ``thread.started`` line, else ``None``."""
    try:
        event = json.loads(line)
        value = event["thread_id"] if event["type"] == "thread.started" else None
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    return value if isinstance(value, str) and _THREAD_ID.fullmatch(value) else None


def turn_failed(line: bytes) -> bool:
    match = _PREFIX.match(line[:128])
    return match is not None and match.group(1) == b"turn.failed"


def refusal_code(codex_home: str, thread: str) -> str | None:
    """The quota refusal code Codex recorded for this thread's last turn."""
    paths = glob.glob(os.path.join(glob.escape(codex_home), "sessions", "*", "*", "*", f"rollout-*-{thread}.jsonl"))
    if not paths:
        return None
    try:
        with open(paths[0], "rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - _ROLLOUT_TAIL_BYTES))
            tail = handle.read()
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        try:
            record = json.loads(line)
            if record["type"] != "event_msg" or record["payload"]["type"] != "task_complete":
                continue
            code = record["payload"]["error"]["codex_error_info"]
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
        return code if isinstance(code, str) and code in REFUSAL_CODES else None
    return None


def _report_refusal(path: str, code: str) -> None:
    try:
        with open(path, "x", encoding="ascii") as handle:
            handle.write(code)
    except OSError:
        return  # nobody to wait for
    for number in _FORWARDED_SIGNALS:
        signal.signal(number, signal.SIG_DFL)
    time.sleep(REFUSAL_HOLD_SECONDS)


def _lines(stream):
    """Yields ``(line, overlong)``; memory is bounded by ``MAX_LINE_BYTES``."""
    while True:
        line = stream.readline(MAX_LINE_BYTES)
        if not line:
            return
        if line.endswith(b"\n") or len(line) < MAX_LINE_BYTES:
            yield line, False
            continue
        while True:  # swallow the rest of an overlong line
            rest = stream.readline(MAX_LINE_BYTES)
            if not rest or rest.endswith(b"\n"):
                break
        yield line, True


def _open_marker(path: str) -> int | None:
    try:
        return os.open(path, os.O_WRONLY | os.O_APPEND)
    except OSError:
        return None  # observation only: never stops the worker, never invents a count


def _child_environment(shim_dir: str) -> dict[str, str]:
    env = dict(os.environ)
    if "PATH" in env:
        shim = os.path.normpath(shim_dir)
        env["PATH"] = os.pathsep.join(
            entry for entry in env["PATH"].split(os.pathsep) if os.path.normpath(entry or ".") != shim
        )
    return env


def _die_like(returncode: int) -> int:
    if returncode >= 0:
        return returncode
    number = -returncode
    try:
        signal.signal(number, signal.SIG_DFL)
    except (OSError, ValueError):
        pass  # e.g. SIGKILL: its disposition cannot be changed and needs no change
    try:
        os.kill(os.getpid(), number)
    except OSError:
        pass
    return 128 + number


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("codex bridge: usage: <real-codex> <marker> <shim-dir> [codex args...]", file=sys.stderr)
        return 2
    real, marker_path, shim_dir, *args = argv
    env = _child_environment(shim_dir)
    translate = should_translate(args)
    command = ["codex", *(translated_args(args) if translate else args)]
    if not translate:
        try:
            os.execve(real, command, env)
        except FileNotFoundError:
            print(f"codex: {real}: not found", file=sys.stderr)
            return 127
        except OSError:
            print(f"codex: {real}: cannot execute", file=sys.stderr)
            return 126

    child: subprocess.Popen | None = None
    pending: list[int] = []

    def forward(number: int, _frame) -> None:
        if child is not None:
            try:
                os.kill(child.pid, number)
            except OSError:
                pass
        else:
            pending.append(number)

    for number in _FORWARDED_SIGNALS:
        signal.signal(number, forward)
    try:
        # stdin, stderr and cwd are inherited; no new session or process group.
        child = subprocess.Popen(command, executable=real, env=env, stdout=subprocess.PIPE)
    except FileNotFoundError:
        print(f"codex: {real}: not found", file=sys.stderr)
        return 127
    except OSError:
        print(f"codex: {real}: cannot execute", file=sys.stderr)
        return 126
    for number in pending:
        forward(number, None)
    assert child.stdout is not None

    marker = _open_marker(marker_path)
    actions = _open_marker(marker_path + "-actions")
    last_message: str | None = None
    completed = False
    thread: str | None = None
    failed = False
    for line, overlong in _lines(child.stdout):
        if not overlong:
            thread = thread or thread_id(line)
        failed = failed or turn_failed(line)
        event_type, text = classify(line, overlong)
        if event_type is None:
            continue
        if marker is not None:
            try:
                os.write(marker, b".")
            except OSError:
                pass
        digest = None if overlong else action_digest(line)
        if actions is not None and digest is not None:
            try:
                os.write(actions, f"{digest}\n".encode())
            except OSError:
                pass
        if event_type == "turn.completed":
            completed = True
        if text is not None:
            last_message = text
    returncode = child.wait()
    if completed and last_message is not None:
        try:
            sys.stdout.buffer.write(last_message.encode("utf-8", "replace") + b"\n")
            sys.stdout.buffer.flush()
        except (OSError, ValueError):
            pass
    if failed and thread is not None:
        codex_home = env.get("CODEX_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".codex")
        code = refusal_code(codex_home, thread)
        if code is not None:
            _report_refusal(marker_path + "-refusal", code)
    return _die_like(returncode)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
