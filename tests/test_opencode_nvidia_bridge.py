import json
import subprocess

from orchestrator.opencode_nvidia_ralph_bridge import (
    _process_event_line,
    _sanitize_tool_name,
    build_opencode_command,
    main,
)


def test_command_uses_validated_opencode_nvidia_shape():
    assert build_opencode_command(model="nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", prompt="Do work") == [
        "opencode",
        "run",
        "--format",
        "json",
        "--model",
        "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",
        "Do work",
    ]


def test_bridge_publishes_text_redacts_key_and_emits_tool_progress(monkeypatch, tmp_path, capsys):
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    # Real OpenCode event shapes
    records = [
        {"type": "text", "part": {"text": f"safe {key}"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "read"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "write"}},
        {"type": "text", "part": {"text": "done"}},
    ]

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            assert command == [
                "opencode",
                "run",
                "--format",
                "json",
                "--model",
                "some-configured-model",
                "Do work",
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
    # Tool events emit progress lines with event type and sanitized tool name
    assert "tool_use read\n" in captured.out
    assert "tool_use write\n" in captured.out
    # Secrets and tool output never printed
    assert key not in captured.out + captured.err
    assert "private tool output" not in captured.out + captured.err
    assert "more output" not in captured.out + captured.err


def test_bridge_handles_step_start_and_finish(monkeypatch, tmp_path, capsys):
    """Test real OpenCode step_start and step_finish event types."""
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    records = [
        {"type": "step_start"},
        {"type": "step_finish"},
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
    assert "step_start\n" in captured.out
    assert "step_finish\n" in captured.out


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
        {"type": "tool_use", "part": {"type": "tool", "tool": "read"}},  # no output field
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
    # Tool event should still emit progress
    assert "tool_use read\n" in captured.out


def test_process_event_line_text_event():
    """Unit test for _process_event_line with text event."""
    key = "secret-key"
    line = b'{"type": "text", "part": {"text": "hello secret-key world"}}\n'
    result = _process_event_line(line, key)
    assert result == ["hello [REDACTED] world"]


def test_process_event_line_real_tool_use_event():
    """Unit test for real OpenCode tool_use event format."""
    key = "secret-key"
    line = b'{"type": "tool_use", "part": {"type": "tool", "tool": "read"}}\n'
    result = _process_event_line(line, key)
    assert result == ["tool_use read"]


def test_process_event_line_tool_use_with_invalid_part_type():
    """tool_use with part.type != 'tool' emits bare event type."""
    key = "secret-key"
    line = b'{"type": "tool_use", "part": {"type": "other", "tool": "read"}}\n'
    result = _process_event_line(line, key)
    assert result == ["tool_use"]


def test_process_event_line_tool_use_missing_tool_name():
    """tool_use with missing tool name emits bare event type."""
    key = "secret-key"
    line = b'{"type": "tool_use", "part": {"type": "tool"}}\n'
    result = _process_event_line(line, key)
    assert result == ["tool_use"]


def test_process_event_line_step_start():
    """Unit test for step_start event."""
    key = "secret-key"
    line = b'{"type": "step_start"}\n'
    result = _process_event_line(line, key)
    assert result == ["step_start"]


def test_process_event_line_step_finish():
    """Unit test for step_finish event."""
    key = "secret-key"
    line = b'{"type": "step_finish"}\n'
    result = _process_event_line(line, key)
    assert result == ["step_finish"]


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
        "opencode",
        "run",
        "--format",
        "json",
        "--auto",
        "--model",
        "m",
        "p",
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


# Tool name sanitization tests


def test_sanitize_tool_name_valid():
    assert _sanitize_tool_name("read") == "read"
    assert _sanitize_tool_name("write") == "write"
    assert _sanitize_tool_name("bash") == "bash"
    assert _sanitize_tool_name("edit_file") == "edit_file"
    assert _sanitize_tool_name("tool-name") == "tool-name"
    assert _sanitize_tool_name("tool.name") == "tool.name"
    assert _sanitize_tool_name("tool123") == "tool123"
    assert _sanitize_tool_name("a" * 64) == "a" * 64


def test_sanitize_tool_name_invalid_chars():
    assert _sanitize_tool_name("tool name") is None  # space
    assert _sanitize_tool_name("tool/path") is None  # slash
    assert _sanitize_tool_name("tool\\path") is None  # backslash
    assert _sanitize_tool_name("tool\nname") is None  # newline
    assert _sanitize_tool_name("tool@name") is None  # at sign
    assert _sanitize_tool_name("tool$name") is None  # dollar
    assert _sanitize_tool_name("tool!name") is None  # exclamation
    assert _sanitize_tool_name("tool#name") is None  # hash
    assert _sanitize_tool_name("tool%name") is None  # percent
    assert _sanitize_tool_name("tool^name") is None  # caret
    assert _sanitize_tool_name("tool&name") is None  # ampersand
    assert _sanitize_tool_name("tool*name") is None  # asterisk
    assert _sanitize_tool_name("tool(name)") is None  # parentheses
    assert _sanitize_tool_name("tool[name]") is None  # brackets
    assert _sanitize_tool_name("tool{name}") is None  # braces
    assert _sanitize_tool_name("tool|name") is None  # pipe
    assert _sanitize_tool_name("tool;name") is None  # semicolon
    assert _sanitize_tool_name("tool:name") is None  # colon
    assert _sanitize_tool_name("tool'name") is None  # quote
    assert _sanitize_tool_name('tool"name') is None  # double quote
    assert _sanitize_tool_name("tool<name>") is None  # angle brackets
    assert _sanitize_tool_name("tool,name") is None  # comma
    assert _sanitize_tool_name("tool?name") is None  # question mark
    assert _sanitize_tool_name("tool=name") is None  # equals
    assert _sanitize_tool_name("tool+name") is None  # plus


def test_sanitize_tool_name_too_long():
    assert _sanitize_tool_name("a" * 65) is None
    assert _sanitize_tool_name("a" * 100) is None


def test_sanitize_tool_name_empty_or_none():
    assert _sanitize_tool_name("") is None
    assert _sanitize_tool_name("   ") is None
    assert _sanitize_tool_name(None) is None  # type: ignore[arg-type]
    assert _sanitize_tool_name(123) is None  # type: ignore[arg-type]


def test_process_event_line_tool_use_sanitizes_invalid_tool_name(monkeypatch, tmp_path, capsys):
    """Tool name with invalid characters prints bare event type only."""
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    # Tool name contains space, path, newline, and API key - none should be printed
    records = [
        {"type": "tool_use", "part": {"type": "tool", "tool": "read file"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "/usr/bin/read"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "read\nwrite"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": f"read{key}"}},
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
    # Each invalid tool name should produce bare "tool_use" line
    assert captured.out.count("tool_use\n") == 4
    # No malicious content should appear in output
    assert "read file" not in captured.out
    assert "/usr/bin/read" not in captured.out
    assert "read\nwrite" not in captured.out
    assert key not in captured.out
    # Newline should not create extra lines
    assert captured.out == "tool_use\n" * 4


def test_process_event_line_tool_use_valid_tool_name(monkeypatch, tmp_path, capsys):
    """Valid tool names are printed with event type."""
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    records = [
        {"type": "tool_use", "part": {"type": "tool", "tool": "read"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "write"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "bash"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "edit_file"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "tool-name"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "tool.name"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "tool123"}},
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
    assert "tool_use read\n" in captured.out
    assert "tool_use write\n" in captured.out
    assert "tool_use bash\n" in captured.out
    assert "tool_use edit_file\n" in captured.out
    assert "tool_use tool-name\n" in captured.out
    assert "tool_use tool.name\n" in captured.out
    assert "tool_use tool123\n" in captured.out


def test_process_event_line_max_tool_name_length():
    """Tool name at max length (64) is accepted, 65 is rejected."""
    key = "secret-key"
    # 64 chars - should work
    name_64 = "a" * 64
    line_64 = f'{{"type": "tool_use", "part": {{"type": "tool", "tool": "{name_64}"}}}}\n'.encode()
    assert _process_event_line(line_64, key) == [f"tool_use {name_64}"]

    # 65 chars - should be rejected (bare event type)
    name_65 = "a" * 65
    line_65 = f'{{"type": "tool_use", "part": {{"type": "tool", "tool": "{name_65}"}}}}\n'.encode()
    assert _process_event_line(line_65, key) == ["tool_use"]
