"""Translate Ralph's custom backend prompt file into one local Kiro V3 run.

Only allowlisted ACP fields leave this bridge. Ralph still owns business events.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass

DEFAULT_MODEL = "qwen3-coder-next"
_ID = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_MAX_TEXT = 4000


@dataclass(frozen=True)
class ACPResult:
    successful: bool
    message: str = ""
    session_id: str | None = None
    model: str | None = None
    error: str | None = None
    tool_status: tuple[str, ...] = ()
    usage: float | None = None


def build_kiro_command(*, cli: str, model: str, prompt: str,
                       permission_mode: str = "standard", trust_all_tools: bool = False) -> list[str]:
    if not cli.strip() or not model.strip() or not prompt.strip():
        raise ValueError("Kiro CLI, model, and prompt must be non-empty")
    if permission_mode not in ("standard", "unrestricted"):
        raise ValueError("unsupported Kiro permission mode")
    return [cli, "chat", "--v3", "--no-interactive",
            *(["--trust-all-tools"] if permission_mode == "unrestricted" and trust_all_tools else []),
            "--model", model, "--output-format", "stream-json", prompt]


def _identifier(value: object) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def parse_kiro_stream(stdout: bytes | str) -> ACPResult:
    """Fail closed on malformed or incomplete JSONL; ignore unknown event kinds."""
    if isinstance(stdout, bytes):
        try:
            stdout = stdout.decode("utf-8")
        except UnicodeDecodeError:
            return ACPResult(False, error="malformed_output")
    chunks: list[str] = []
    session_id = model = None
    usage = None
    statuses: list[str] = []
    terminal: str | None = None
    error: str | None = None
    final_text: str | None = None
    activity = False

    def select_model(observed: str | None) -> bool:
        nonlocal model
        if observed is None:
            return True
        if model and observed != model:
            if model != "auto" or observed == "auto" or activity:
                return False
        model = observed
        return True

    for line in stdout.splitlines():
        if not line.strip() or len(line) > 262_144:
            return ACPResult(False, error="malformed_output")
        try:
            event = json.loads(line)
        except ValueError:
            return ACPResult(False, error="malformed_output")
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            return ACPResult(False, error="malformed_output")
        kind = event["type"]
        data = event.get("data")
        if terminal is not None and kind in ("sessionUpdate", "runStarted", "runStart"):
            return ACPResult(False, error="contradictory_terminal")
        if kind in ("sessionUpdate", "runFinished", "runError") and not isinstance(data, dict):
            return ACPResult(False, error="malformed_output")
        if isinstance(data, dict):
            event_session_id = _identifier(data.get("sessionId"))
            if event_session_id and session_id and event_session_id != session_id:
                return ACPResult(False, error="contradictory_session")
            session_id = event_session_id or session_id
            observed_model = _identifier(data.get("model"))
            if not select_model(observed_model):
                return ACPResult(False, error="contradictory_model")
        if kind == "runStarted" and isinstance(data, dict) and data.get("engine") not in (None, "v3"):
            error = "wrong_engine"
        elif kind == "sessionUpdate":
            update = data.get("update")
            if not isinstance(update, dict):
                return ACPResult(False, error="malformed_output")
            update_kind = update.get("sessionUpdate")
            if update_kind == "agent_message_chunk":
                content = update.get("content")
                if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
                    activity = True
                    chunks.append(content["text"])
            elif update_kind == "session_info_update":
                observed_model = _identifier(update.get("model"))
                if not select_model(observed_model):
                    return ACPResult(False, error="contradictory_model")
                meta = update.get("_meta")
                kiro = meta.get("kiro") if isinstance(meta, dict) else None
                if isinstance(kiro, dict):
                    if kiro.get("status") in ("failed", "error", "interrupted", "cancelled"):
                        error = "failed_session"
            elif update_kind in ("tool_call", "tool_call_update"):
                activity = True
                status = update.get("status")
                if status in ("pending", "in_progress", "completed", "failed") and len(statuses) < 20:
                    statuses.append(status)
            elif update_kind in ("pending_interaction", "interaction_required", "permission_request"):
                error = "unattended_interaction"
            elif update_kind == "config_option_update":
                options = update.get("configOptions")
                if isinstance(options, list):
                    selected = [option.get("currentValue") for option in options
                                if isinstance(option, dict) and option.get("id") == "model"]
                    if len(selected) == 1:
                        observed_model = _identifier(selected[0])
                        if not select_model(observed_model):
                            return ACPResult(False, error="contradictory_model")
        elif kind in ("interactionRequired", "pendingInteraction", "permissionRequest"):
            error = "unattended_interaction"
        elif kind == "metadata" and isinstance(data, dict):
            metering = data.get("meteringUsage")
            if isinstance(metering, list):
                credits = [item["value"] for item in metering if isinstance(item, dict)
                           and item.get("unit") == "credit" and isinstance(item.get("value"), (int, float))
                           and not isinstance(item["value"], bool) and 0 <= item["value"] <= 1000
                           and math.isfinite(item["value"])]
                if credits and len(credits) == len(metering):
                    total = sum(credits)
                    usage = float(total) if total <= 1000 else None
        elif kind in ("runFinished", "runError"):
            if terminal is not None:
                return ACPResult(False, error="contradictory_terminal")
            terminal = kind
            if kind == "runError":
                error = _identifier(data.get("errorType")) or _identifier(data.get("stage")) or "runError"
            else:
                if data.get("status") != "success" or data.get("stopReason") != "end_turn" or data.get("finalTextTruncated") is True:
                    error = "incomplete_run"
                final_text = data.get("finalText") if isinstance(data.get("finalText"), str) else None
    if terminal is None:
        error = error or "incomplete_run"
    message = "".join(chunks)
    if final_text is not None:
        if message and message != final_text:
            error = "contradictory_message"
        message = final_text
    return ACPResult(error is None and terminal == "runFinished", message[:_MAX_TEXT], session_id,
                     model, error, tuple(statuses), usage)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="kiro_ralph_bridge")
    parser.add_argument("--cli", default="kiro-cli")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--permission-mode", choices=("standard", "unrestricted"), default="standard")
    parser.add_argument("--trust-all-tools", action="store_true")
    parser.add_argument("--result-file")
    parser.add_argument("--execution-id")
    parser.add_argument("task")
    args = parser.parse_args(argv)
    def finish(code: int, result: ACPResult, error: str | None = None) -> int:
        if args.result_file and args.execution_id:
            evidence = {"execution_id": args.execution_id, "model": args.model,
                        "successful": code == 0, "error": error or result.error,
                        "usage": result.usage if result.successful else None, "time": time.time()}
            with open(args.result_file, "a", encoding="utf-8", opener=lambda path, flags:
                      os.open(path, flags, 0o600)) as output:
                output.write(json.dumps(evidence, separators=(",", ":")) + "\n")
        return code
    words = args.task.split()
    if not words:
        print("kiro.acp: missing_prompt_file", file=sys.stderr)
        return finish(2, ACPResult(False, error="missing_prompt_file"))
    prompt_file = words[-1]
    try:
        prompt = open(prompt_file, encoding="utf-8").read()
        command = build_kiro_command(cli=args.cli, model=args.model, prompt=prompt,
                                     permission_mode=args.permission_mode,
                                     trust_all_tools=args.trust_all_tools)
        completed = subprocess.run(command, capture_output=True,
                                   env={key: value for key, value in os.environ.items() if key != "KIRO_API_KEY"})
    except (OSError, ValueError):
        print("kiro.acp: launch_failed", file=sys.stderr)
        return finish(2, ACPResult(False, error="launch_failed"))
    result = parse_kiro_stream(completed.stdout)
    if result.successful and args.model != "auto" and result.model != args.model:
        print("kiro.acp: model_mismatch", file=sys.stderr)
        return finish(1, result, "model_mismatch")
    if completed.returncode != 0 or not result.successful:
        detail = completed.stderr.decode("utf-8", "replace").lower()
        exhausted = any(marker in detail for marker in ("credits exhausted", "credits_exhausted", "insufficient credits", "quota exceeded", "quota_exceeded"))
        print(f"kiro.acp: {'credits_exhausted' if exhausted else result.error or 'process_failed'}", file=sys.stderr)
        return finish(1, result, "credits_exhausted" if exhausted else result.error or "process_failed")
    if result.session_id:
        print(f"kiro.session: {result.session_id}")
    if result.model:
        print(f"kiro.model: {result.model}")
    if result.usage is not None:
        print(f"kiro.credits: {result.usage:g}")
    for status in result.tool_status:
        print(f"kiro.tool: {status}")
    print("kiro.acp: success")
    return finish(0, result)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
