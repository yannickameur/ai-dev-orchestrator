#!/usr/bin/env python3
"""Capturing backend for Ralph prompt composition measurement.

This backend reads the prompt file from Ralph, writes it to a capture location,
emits a completion event, and exits successfully. No model is called.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="capture_prompt_bridge")
    parser.add_argument("--model", required=True)
    parser.add_argument("--permission-mode")
    parser.add_argument("task")
    args = parser.parse_args(argv)

    # The task argument contains the prompt file path as the last token
    prompt_path_str = args.task.split()[-1] if args.task.split() else ""
    if not prompt_path_str:
        print("capture_prompt_bridge: no prompt file path in task", file=sys.stderr)
        return 2

    prompt_path = Path(prompt_path_str)
    try:
        prompt_content = prompt_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"capture_prompt_bridge: failed to read prompt: {exc}", file=sys.stderr)
        return 2

    # Write captured prompt to a known location
    capture_dir = Path(os.environ.get("CAPTURE_DIR", "."))
    capture_dir.mkdir(parents=True, exist_ok=True)
    capture_file = capture_dir / "captured_prompt.md"
    try:
        capture_file.write_text(prompt_content, encoding="utf-8")
    except OSError as exc:
        print(f"capture_prompt_bridge: failed to write capture: {exc}", file=sys.stderr)
        return 2

    # Emit completion event so Ralph thinks the run succeeded
    print('{"topic": "work.completed", "ts": "2026-01-01T00:00:00+00:00", "payload": "captured"}', flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
