"""Offline Kiro V3 custom backend contract."""

from __future__ import annotations

import json
import subprocess

import pytest

from orchestrator.kiro_ralph_bridge import build_kiro_command, main, parse_kiro_stream


def _jsonl(*events: dict) -> bytes:
    return ("\n".join(json.dumps(event) for event in events) + "\n").encode()


def _chunk(text: str) -> dict:
    return {"type": "sessionUpdate", "data": {"sessionId": "sess_1", "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text},
    }}}


def _finished(**extra: object) -> dict:
    return {"type": "runFinished", "data": {"sessionId": "sess_1", "status": "success",
                                           "stopReason": "end_turn", **extra}}


def _config_model(model: str) -> dict:
    return {"type": "sessionUpdate", "data": {"update": {"sessionUpdate": "config_option_update",
            "configOptions": [{"id": "model", "currentValue": model}]}}}


def test_command_requires_both_permission_opt_ins() -> None:
    for mode, trust in (("standard", False), ("standard", True), ("unrestricted", False)):
        command = build_kiro_command(cli="/opt/kiro-cli", model="override", prompt="task",
                                     permission_mode=mode, trust_all_tools=trust)
        assert "--trust-all-tools" not in command
        assert command == ["/opt/kiro-cli", "chat", "--v3", "--no-interactive", "--model",
                           "override", "--output-format", "stream-json", "task"]
    command = build_kiro_command(cli="kiro-cli", model="qwen3-coder-next", prompt="task",
                                 permission_mode="unrestricted", trust_all_tools=True)
    assert command == ["kiro-cli", "chat", "--v3", "--no-interactive", "--trust-all-tools",
                       "--model", "qwen3-coder-next", "--output-format", "stream-json", "task"]
    assert "--cloud" not in command


@pytest.mark.parametrize("mode", ["", "bogus"])
def test_invalid_mode(mode: str) -> None:
    with pytest.raises(ValueError):
        build_kiro_command(cli="kiro-cli", model="m", prompt="p", permission_mode=mode)


def test_split_fragments_and_public_metadata() -> None:
    data = _jsonl(
        _chunk("he"), _chunk("llo"),
        {"type": "sessionUpdate", "data": {"update": {"sessionUpdate": "session_info_update",
            "model": "qwen3-coder-next"}}},
        {"type": "metadata", "data": {"sessionId": "sess_1", "meteringUsage": [
            {"unit": "credit", "value": 0.25}]}},
        {"type": "sessionUpdate", "data": {"update": {"sessionUpdate": "tool_call",
            "status": "completed", "rawInput": "private"}}},
        {"type": "futureEvent", "data": {"secret": "ignored"}},
        _finished(finalText="hello"),
    )
    result = parse_kiro_stream(data)
    assert result.successful and result.message == "hello"
    assert result.session_id == "sess_1" and result.model == "qwen3-coder-next"
    assert result.tool_status == ("completed",) and result.usage == 0.25
    assert "private" not in str(result)


def test_native_model_selection_and_unknown_usage() -> None:
    stream = _jsonl(
        {"type": "sessionUpdate", "data": {"update": {"sessionUpdate": "config_option_update",
            "configOptions": [{"id": "model", "currentValue": "claude-sonnet-4.5"}]}}},
        _finished(),
    )
    result = parse_kiro_stream(stream)
    assert result.successful and result.model == "claude-sonnet-4.5"
    assert result.usage is None


def test_native_auto_model_announcement_then_selection_preserves_metering() -> None:
    stream = _jsonl(
        {"type": "sessionUpdate", "data": {"update": {"sessionUpdate": "config_option_update",
            "configOptions": [{"id": "model", "currentValue": "auto"}]}}},
        {"type": "sessionUpdate", "data": {"update": {"sessionUpdate": "config_option_update",
            "configOptions": [{"id": "model", "currentValue": "claude-sonnet-4.5"}]}}},
        {"type": "metadata", "data": {"meteringUsage": [{"unit": "credit", "value": 0.25}]}},
        _finished(),
    )
    result = parse_kiro_stream(stream)
    assert result.successful and result.model == "claude-sonnet-4.5" and result.usage == 0.25


@pytest.mark.parametrize("events", [
    (_config_model("auto"), _config_model("claude-sonnet-4.5"), _config_model("gpt-5"), _finished()),
    (_config_model("auto"), _chunk("started"), _config_model("claude-sonnet-4.5"), _finished()),
])
def test_native_model_switch_is_rejected(events: tuple[dict, ...]) -> None:
    result = parse_kiro_stream(_jsonl(*events))
    assert not result.successful and result.error == "contradictory_model"


def test_native_metering_rejects_unbounded_or_non_credit_values() -> None:
    for metering in ([{"unit": "credit", "value": -1}],
                     [{"unit": "credit", "value": 1001}],
                     [{"unit": "credit", "value": 10**1000}],
                     [{"unit": "credit", "value": 600}, {"unit": "credit", "value": 600}],
                     [{"unit": "EUR", "value": 0.1}]):
        stream = _jsonl({"type": "metadata", "data": {"meteringUsage": metering}}, _finished())
        assert parse_kiro_stream(stream).usage is None


@pytest.mark.parametrize("stream,error", [
    (b"", "incomplete_run"),
    (b"not json\n", "malformed_output"),
    (_jsonl(_chunk("a"), _finished(finalText="b")), "contradictory_message"),
    (_jsonl(_finished(status="failed")), "incomplete_run"),
    (_jsonl({"type": "runStarted", "data": {"engine": "v2"}}, _finished()), "wrong_engine"),
    (_jsonl(_finished(stopReason=None)), "incomplete_run"),
    (_jsonl(_finished(), _chunk("late")), "contradictory_terminal"),
    (_jsonl(_chunk("done"), {"type": "runFinished", "data": {"sessionId": "other",
        "status": "success", "stopReason": "end_turn", "finalText": "done"}}), "contradictory_session"),
    (_jsonl(_chunk("done"), {"type": "sessionUpdate", "data": {"sessionId": "other",
        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "!"}}}},
        _finished(finalText="done!")), "contradictory_session"),
    (_jsonl(_finished(), {"type": "runError", "data": {"stage": "interrupted"}}), "contradictory_terminal"),
    (_jsonl({"type": "runError", "data": {"stage": "interrupted"}}), "interrupted"),
    (_jsonl({"type": "runError", "data": {"stage": "permission_denied"}}), "permission_denied"),
    (_jsonl({"type": "pendingInteraction"}, _finished()), "unattended_interaction"),
    (_jsonl({"type": "sessionUpdate", "data": {"update": {"sessionUpdate": "permission_request"}}},
            _finished()), "unattended_interaction"),
])
def test_rejects_bad_acp(stream: bytes, error: str) -> None:
    result = parse_kiro_stream(stream)
    assert not result.successful and result.error == error


def test_main_keeps_stderr_private_and_rejects_zero_exit_run_error(tmp_path, monkeypatch, capsys) -> None:
    task = tmp_path / "task.md"
    task.write_text("private prompt")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, _jsonl(
            {"type": "runError", "data": {"stage": "prompt", "message": "private secret"}},
        ), b"private stderr")

    monkeypatch.setattr("orchestrator.kiro_ralph_bridge.subprocess.run", fake_run)
    assert main(["--cli", "/opt/kiro-cli", "--model", "override", "--permission-mode",
                 "unrestricted", "--trust-all-tools", f"Please read {task}"]) == 1
    assert calls[0][-1] == "private prompt" and calls[0][calls[0].index("--model") + 1] == "override"
    output = capsys.readouterr()
    assert "private" not in output.out + output.err


def test_main_success_signal(tmp_path, monkeypatch, capsys) -> None:
    task = tmp_path / "task.md"
    task.write_text("task")
    monkeypatch.setattr("orchestrator.kiro_ralph_bridge.subprocess.run", lambda *a, **k:
                        subprocess.CompletedProcess(a[0], 0, _jsonl(
                            {"type": "sessionUpdate", "data": {"update": {"sessionUpdate": "session_info_update", "model": "qwen3-coder-next"}}},
                            _chunk("done"),
                            _finished(finalText="done")), b"hidden"))
    result_file = tmp_path / "acp.jsonl"
    assert main(["--result-file", str(result_file), "--execution-id", "exec-1", str(task)]) == 0
    output = capsys.readouterr()
    assert "kiro.acp: success" in output.out and "hidden" not in output.out + output.err
    evidence = json.loads(result_file.read_text())
    assert evidence["execution_id"] == "exec-1" and evidence["successful"] is True
    assert evidence["usage"] is None


def test_main_rejects_missing_exact_model_evidence(tmp_path, monkeypatch, capsys) -> None:
    task = tmp_path / "task.md"
    task.write_text("task")
    monkeypatch.setattr("orchestrator.kiro_ralph_bridge.subprocess.run", lambda *a, **k:
                        subprocess.CompletedProcess(a[0], 0, _jsonl(_finished()), b""))
    assert main(["--model", "qwen3-coder-next", str(task)]) == 1
    assert capsys.readouterr().err.strip() == "kiro.acp: model_mismatch"


def test_main_reports_stderr_credit_exhaustion_without_leaking_stderr(tmp_path, monkeypatch, capsys) -> None:
    task = tmp_path / "task.md"
    task.write_text("task")
    monkeypatch.setattr("orchestrator.kiro_ralph_bridge.subprocess.run", lambda *a, **k:
                        subprocess.CompletedProcess(a[0], 1, b"", b"credits exhausted: private detail"))
    assert main([str(task)]) == 1
    assert capsys.readouterr().err.strip() == "kiro.acp: credits_exhausted"


def test_blank_prompt_file_argument_fails_without_traceback(capsys) -> None:
    assert main(["   "]) == 2
    assert capsys.readouterr().err.strip() == "kiro.acp: missing_prompt_file"
