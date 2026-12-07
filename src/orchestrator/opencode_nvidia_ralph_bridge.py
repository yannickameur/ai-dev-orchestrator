"""Translate Ralph's custom prompt-file invocation into OpenCode JSON mode.

Only assistant text events are forwarded. OpenCode diagnostics, tool output,
and malformed records stay private; Ralph remains the sole business-event
and execution-verdict authority.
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


def _assistant_text(stdout: bytes) -> list[str]:
    try:
        lines = stdout.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return []
    output = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        part = event.get("part") if isinstance(event, dict) else None
        text = part.get("text") if isinstance(part, dict) and event.get("type") == "text" else None
        if isinstance(text, str) and text.strip():
            output.append(text)
    return output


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
            for text in _assistant_text(line):
                # Emit progress while OpenCode runs so Ralph's inactivity
                # timeout and output observers keep their existing meaning.
                print(re.sub(re.escape(key), "[REDACTED]", text), flush=True)
        returncode = process.wait()
    except (OSError, ValueError):
        print("opencode: launch_failed", file=sys.stderr)
        return 2
    if returncode:
        print("opencode: failed", file=sys.stderr)
    return returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
