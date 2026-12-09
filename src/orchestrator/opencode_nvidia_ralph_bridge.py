"""Translate Ralph's custom prompt-file invocation into OpenCode JSON mode.

Assistant text events are forwarded with API key redaction. Non-text events
(tool use, step start/finish) emit a short neutral progress line on stdout
containing only the event type and tool name, so Ralph's inactivity watchdog
observes activity while OpenCode runs tools. Tool input, output, file content,
command lines, paths, and environment values are never printed. Malformed
records are ignored. Ralph remains the sole business-event and execution-verdict
authority.
"""

from __future__ import annotations

import argparse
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


def _extract_tool_name(event: dict) -> str | None:
    """Extract tool name from a tool event, trying multiple known formats."""
    # Format 1: {"type": "tool", "tool": "read", ...}
    tool = event.get("tool")
    if isinstance(tool, str) and tool.strip():
        return tool.strip()

    # Format 2: {"type": "tool", "part": {"tool": "read", ...}} or {"name": "read"}
    part = event.get("part")
    if isinstance(part, dict):
        for key in ("tool", "name", "tool_name"):
            val = part.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    # Format 3: {"type": "tool_use", "name": "read", ...} (Anthropic-style)
    if event.get("type") == "tool_use":
        name = event.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()

    return None


def _extract_step_name(event: dict) -> str | None:
    """Extract step phase from a step event."""
    # Format: {"type": "step", "phase": "start"} or {"step": "start"}
    phase = event.get("phase") or event.get("step")
    if isinstance(phase, str) and phase.strip():
        return phase.strip()
    return None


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

    # Tool event: emit progress line with event type and tool name
    if event_type in ("tool", "tool_use"):
        tool_name = _extract_tool_name(event)
        if tool_name:
            return [f"{event_type} {tool_name}"]
        # Fallback: just event type if tool name not found
        return [event_type]

    # Step event: emit progress line with step phase
    if event_type == "step":
        step_name = _extract_step_name(event)
        if step_name:
            return [f"step {step_name}"]
        return ["step"]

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
