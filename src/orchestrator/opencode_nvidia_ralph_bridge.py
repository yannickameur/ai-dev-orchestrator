"""Translate Ralph's custom prompt-file invocation into OpenCode JSON mode.

Assistant text events are forwarded with API key redaction. Non-text events
(tool use, step start/finish) emit a short neutral progress line on stdout
containing only the event type and tool name, so Ralph's inactivity watchdog
observes activity while OpenCode runs tools. Tool input, output, file content,
command lines, paths, and environment values are never printed. Malformed
records are ignored. When AIDO names a private file in ``AIDO_ACTION_EVIDENCE``,
a digest of each completed tool input (never the input itself) is appended to
it, so that new work can be told from repetition. Ralph remains the sole business-event and execution-verdict
authority.

Real OpenCode events (observed from `opencode run --format json`):
- `step_start` — model turn begins
- `tool_use` with `part.type == "tool"` and `part.tool` holding the tool name
- `step_finish` — model turn ends
- `text` — assistant text output
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys


def build_opencode_command(*, model: str, prompt: str, unrestricted: bool = False) -> list[str]:
    if not model.strip() or not prompt.strip():
        raise ValueError("model and prompt must be non-empty")
    # `opencode run --auto` auto-approves permissions not explicitly denied
    # (OpenCode 1.19.6), so native deny rules still apply.
    auto = ["--auto"] if unrestricted else []
    return ["opencode", "run", "--format", "json", *auto, "--model", model, prompt]


# Conservative tool name pattern: letters, digits, underscore, hyphen, dot
_TOOL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
_MAX_TOOL_NAME_LEN = 64


def _sanitize_tool_name(name: str) -> str | None:
    """Validate and sanitize a tool name.

    Returns the name if it matches the conservative pattern and length limit,
    otherwise returns None to indicate the name should not be printed.
    """
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not name or len(name) > _MAX_TOOL_NAME_LEN:
        return None
    if _TOOL_NAME_PATTERN.fullmatch(name):
        return name
    return None


def _extract_tool_name(event: dict) -> str | None:
    """Extract tool name from a real OpenCode tool_use event.

    Real format: {"type": "tool_use", "part": {"type": "tool", "tool": "read", ...}}
    """
    if event.get("type") != "tool_use":
        return None

    part = event.get("part")
    if not isinstance(part, dict):
        return None

    # Real OpenCode format: part.type == "tool" and part.tool holds the name
    if part.get("type") != "tool":
        return None

    tool = part.get("tool")
    if isinstance(tool, str) and tool.strip():
        return tool.strip()

    return None


def action_digest(line: bytes) -> str | None:
    """Digest of a successfully completed tool call's input, else ``None``."""
    try:
        event = json.loads(line)
        if event["type"] != "tool_use" or event["part"]["type"] != "tool":
            return None
        state = event["part"]["state"]
        if state["status"] != "completed" or not isinstance(state["input"], dict):
            return None
        relevant = {k: v for k, v in state["input"].items() if k not in ("description", "timeout")}
        payload = json.dumps([event["part"]["tool"], relevant], sort_keys=True)
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    return hashlib.sha256(payload.encode()).hexdigest()


def _process_event_line(line: bytes, api_key: str) -> list[str]:
    """Process a single JSON event line from OpenCode stdout.

    Returns a list of output lines to print (empty if nothing to emit).
    """
    try:
        decoded = line.decode("utf-8")
    except UnicodeDecodeError:
        return []

    try:
        event = json.loads(decoded)
    except ValueError:
        return []

    if not isinstance(event, dict):
        return []

    event_type = event.get("type")
    if not isinstance(event_type, str):
        return []

    # Assistant text event: forward with API key redaction
    if event_type == "text":
        part = event.get("part")
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                redacted = re.sub(re.escape(api_key), "[REDACTED]", text)
                return [redacted]
        return []

    # Tool event (real OpenCode format): emit progress line with sanitized tool name
    if event_type == "tool_use":
        tool_name = _extract_tool_name(event)
        sanitized = _sanitize_tool_name(tool_name) if tool_name else None
        # Additional protection: reject tool names that contain the API key
        if sanitized and api_key and api_key in sanitized:
            sanitized = None
        if sanitized:
            return [f"tool_use {sanitized}"]
        # Fallback: bare event type if tool name invalid or missing
        return ["tool_use"]

    # Step events: step_start and step_finish are separate event types
    if event_type in ("step_start", "step_finish"):
        return [event_type]

    # Other event types: ignore silently (diagnostics, etc.)
    return []


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="opencode_nvidia_ralph_bridge")
    parser.add_argument("--model", required=True)
    parser.add_argument("--permission-mode")
    parser.add_argument("task")
    args = parser.parse_args(argv)
    if args.permission_mode not in (None, "unrestricted"):
        # STANDARD has no verified OpenCode translation: refuse before launch.
        print("opencode: unsupported_permission_mode", file=sys.stderr)
        return 2
    key = os.environ.get("NVIDIA_API_KEY")
    if not key:
        print("opencode: unavailable", file=sys.stderr)
        return 2
    evidence = os.environ.pop("AIDO_ACTION_EVIDENCE", None)  # never inherited by OpenCode
    prompt_path = args.task.split()[-1] if args.task.split() else ""
    try:
        with open(prompt_path, encoding="utf-8") as prompt_file:
            prompt = prompt_file.read()
        process = subprocess.Popen(
            build_opencode_command(
                model=args.model, prompt=prompt, unrestricted=args.permission_mode == "unrestricted",
            ),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        assert process.stdout is not None
        for line in process.stdout:
            digest = action_digest(line) if evidence else None
            if digest is not None:
                try:
                    with open(evidence, "a", encoding="ascii") as actions:
                        actions.write(digest + "\n")
                except OSError:
                    pass  # observation only: never stops the worker
            for output in _process_event_line(line, key):
                print(output, flush=True)
        returncode = process.wait()
    except (OSError, ValueError):
        print("opencode: launch_failed", file=sys.stderr)
        return 2
    if returncode:
        print("opencode: failed", file=sys.stderr)
    return returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
