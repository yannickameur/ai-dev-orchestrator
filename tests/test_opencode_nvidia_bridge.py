import json
import subprocess

from orchestrator.opencode_nvidia_ralph_bridge import _process_event_line, build_opencode_command, main


def test_command_uses_validated_opencode_nvidia_shape():
    assert build_opencode_command(model="nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", prompt="Do work") == [
        "opencode", "run", "--format", "json", "--model",
        "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", "Do work",
    ]


def test_bridge_publishes_text_redacts_key_and_emits_tool_progress(monkeypatch, tmp_path, capsys):
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    records = [
        {"type": "text", "part": {"text": f"safe {key}"}},
        {"type": "tool", "tool": "read", "part": {"text": "private tool output"}},
        {"type": "tool", "tool": "write", "part": {"text": "more output"}},
        {"type": "text", "part": {"text": "done"}},
    ]

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            assert command == [
                "opencode", "run", "--format", "json", "--model", "some-configured-model", "Do work",
            ]
            assert kwargs["stderr"] == subprocess.DEVNULL
            assert "start_new_session" not in kwargs
            self.stdout = iter((record.encode() + b"\n" for record in map(json.dumps, records)))

        def wait(self):
            return self.returncode

    monkeypatch.setattr("orchestrator.opencode_nvidia_ralph_bridge.subprocess.Popen", Process)
    assert main(["--model", "some-configured-model", f"Please read {prompt}"]) == 0

    captured = capsys.readouterr()
    # Text events forwarded with redaction
    assert "safe [REDACTED]\n" in captured.out
    assert "done\n" in captured.out
    # Tool events emit progress lines with event type and tool name
    assert "tool read\n" in captured.out
    assert "tool write\n" in captured.out
    # Secrets and tool output never printed
    assert key not in captured.out + captured.err
    assert "private tool output" not in captured.out + captured.err
    assert "more output" not in captured.out + captured.err


def test_bridge_handles_tool_use_format(monkeypatch, tmp_path, capsys):
    """Test Anthropic-style tool_use event format."""
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    records = [
        {"type": "tool_use", "name": "bash", "input": {"command": "ls"}},
        {"type": "tool_use", "name": "edit", "input": {"path": "file.txt"}},
    ]

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            self.stdout = iter((record.encode() + b"\n" for record in map(json.dumps, records)))

        def wait(self):
            return self.returncode

    monkeypatch.setattr("orchestrator.opencode_nvidia_ralph_bridge.subprocess.Popen", Process)
    assert main(["--model", "m", f"Read {prompt}"]) == 0

    captured = capsys.readouterr()
    assert "tool_use bash\n" in captured.out
    assert "tool_use edit\n" in captured.out
    # Input never printed
    assert "ls" not in captured.out
    assert "file.txt" not in captured.out


def test_bridge_handles_step_events(monkeypatch, tmp_path, capsys):
    """Test step start/finish events emit progress lines."""
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    records = [
        {"type": "step", "phase": "start"},
        {"type": "step", "phase": "finish"},
    ]

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            self.stdout = iter((record.encode() + b"\n" for record in map(json.dumps, records)))

        def wait(self):
            return self.returncode

    monkeypatch.setattr("orchestrator.opencode_nvidia_ralph_bridge.subprocess.Popen", Process)
    assert main(["--model", "m", f"Read {prompt}"]) == 0

    captured = capsys.readouterr()
    assert "step start\n" in captured.out
    assert "step finish\n" in captured.out


def test_bridge_ignores_malformed_and_unknown_events(monkeypatch, tmp_path, capsys):
    """Malformed JSON and unknown event types are ignored silently."""
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    records = [
        "not json",
        {"type": "diagnostic", "message": "internal"},
        {"type": "text", "part": {"text": "visible"}},
        {"type": "tool", "tool": "read"},  # no output field
        b"bytes not decoded",  # This won't happen in practice but tests robustness
    ]

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            # Mix of valid JSON lines and invalid
            lines = []
            for r in records:
                if isinstance(r, bytes):
                    lines.append(r + b"\n")
                elif isinstance(r, str):
                    lines.append(r.encode() + b"\n")
                else:
                    lines.append(json.dumps(r).encode() + b"\n")
            self.stdout = iter(lines)

        def wait(self):
            return self.returncode

    monkeypatch.setattr("orchestrator.opencode_nvidia_ralph_bridge.subprocess.Popen", Process)
    assert main(["--model", "m", f"Read {prompt}"]) == 0

    captured = capsys.readouterr()
    assert "visible\n" in captured.out
    assert "diagnostic" not in captured.out
    assert "internal" not in captured.out
    assert "not json" not in captured.out


def test_process_event_line_text_event():
    """Unit test for _process_event_line with text event."""
    key = "secret-key"
    line = b'{"type": "text", "part": {"text": "hello secret-key world"}}\n'
    result = _process_event_line(line, key)
    assert result == ["hello [REDACTED] world"]


def test_process_event_line_tool_event():
    """Unit test for _process_event_line with tool event."""
    key = "secret-key"
    line = b'{"type": "tool", "tool": "read", "part": {"text": "output"}}\n'
    result = _process_event_line(line, key)
    assert result == ["tool read"]


def test_process_event_line_tool_event_with_name_in_part():
    """Unit test for tool event with name in part."""
    key = "secret-key"
    line = b'{"type": "tool", "part": {"name": "write", "output": "done"}}\n'
    result = _process_event_line(line, key)
    assert result == ["tool write"]


def test_process_event_line_tool_use_format():
    """Unit test for tool_use format."""
    key = "secret-key"
    line = b'{"type": "tool_use", "name": "bash", "input": {"cmd": "ls"}}\n'
    result = _process_event_line(line, key)
    assert result == ["tool_use bash"]


def test_process_event_line_step_event():
    """Unit test for step event."""
    key = "secret-key"
    line = b'{"type": "step", "phase": "start"}\n'
    result = _process_event_line(line, key)
    assert result == ["step start"]


def test_process_event_line_malformed():
    """Unit test for malformed JSON."""
    key = "secret-key"
    assert _process_event_line(b"not json\n", key) == []
    assert _process_event_line(b"{\n", key) == []
    assert _process_event_line(b"", key) == []


def test_process_event_line_non_dict():
    """Unit test for non-dict JSON."""
    key = "secret-key"
    assert _process_event_line(b'["array"]\n', key) == []
    assert _process_event_line(b'"string"\n', key) == []
    assert _process_event_line(b'123\n', key) == []


def test_process_event_line_missing_type():
    """Unit test for event without type."""
    key = "secret-key"
    assert _process_event_line(b'{"part": {"text": "hi"}}\n', key) == []


def test_process_event_line_unknown_type():
    """Unit test for unknown event type."""
    key = "secret-key"
    assert _process_event_line(b'{"type": "diagnostic", "msg": "hi"}\n', key) == []


def test_command_adds_native_auto_flag_only_when_requested():
    base = ["opencode", "run", "--format", "json", "--model", "m", "p"]
    assert build_opencode_command(model="m", prompt="p") == base
    assert build_opencode_command(model="m", prompt="p", unrestricted=True) == [
        "opencode", "run", "--format", "json", "--auto", "--model", "m", "p",
    ]


def _run_main(monkeypatch, tmp_path, extra):
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("p")
    monkeypatch.setenv("NVIDIA_API_KEY", "k")
    seen = []

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            seen.append((command, kwargs))
            self.stdout = iter([])

        def wait(self):
            return 0

    monkeypatch.setattr("orchestrator.opencode_nvidia_ralph_bridge.subprocess.Popen", Process)
    rc = main(["--model", "m", *extra, f"Read {prompt}"])
    return rc, seen


def test_bridge_unrestricted_propagates_auto(monkeypatch, tmp_path):
    rc, seen = _run_main(monkeypatch, tmp_path, ["--permission-mode", "unrestricted"])
    assert rc == 0 and "--auto" in seen[0][0]


def test_bridge_legacy_has_no_auto(monkeypatch, tmp_path):
    rc, seen = _run_main(monkeypatch, tmp_path, [])
    assert rc == 0 and "--auto" not in seen[0][0]


def test_bridge_standard_refused_without_launch(monkeypatch, tmp_path, capsys):
    rc, seen = _run_main(monkeypatch, tmp_path, ["--permission-mode", "standard"])
    assert rc == 2 and seen == []
    assert "unsupported_permission_mode" in capsys.readouterr().err
