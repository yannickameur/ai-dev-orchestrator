import json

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

    class Completed:
        returncode = 0
        stdout = "\n".join(map(json.dumps, records)).encode()

    class Process:
        returncode = 0

        def __init__(self, *_args, **_kwargs):
            pass

        def communicate(self):
            return Completed.stdout, b"private diagnostic"

    monkeypatch.setattr("orchestrator.opencode_nvidia_ralph_bridge.subprocess.Popen", Process)
    assert main(["--model", "some-configured-model", f"Please read {prompt}"]) == 0

    captured = capsys.readouterr()
    assert captured.out == "safe [REDACTED]\n"
    assert key not in captured.out + captured.err
    assert "private tool output" not in captured.out + captured.err
    assert _assistant_text(b"not-json") == []
