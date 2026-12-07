import json
import subprocess

from orchestrator.opencode_nvidia_ralph_bridge import _assistant_text, build_opencode_command, main


def test_command_uses_validated_opencode_nvidia_shape():
    assert build_opencode_command(model="nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", prompt="Do work") == [
        "opencode", "run", "--format", "json", "--model",
        "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", "Do work",
    ]


def test_bridge_only_publishes_assistant_text_and_redacts_key(monkeypatch, tmp_path, capsys):
    key = "nvidia-secret-value"
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("Do work")
    monkeypatch.setenv("NVIDIA_API_KEY", key)
    records = [
        {"type": "text", "part": {"text": f"safe {key}"}},
        {"type": "tool", "part": {"text": "private tool output"}},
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
    assert captured.out == "safe [REDACTED]\n"
    assert key not in captured.out + captured.err
    assert "private tool output" not in captured.out + captured.err
    assert _assistant_text(b"not-json") == []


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
