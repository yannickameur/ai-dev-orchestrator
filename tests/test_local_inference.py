import json

import pytest

from orchestrator import local_inference
from orchestrator.local_inference import LocalAdmissionError, LocalInferenceSupervisor


def test_inference_budget_excludes_swap_and_honors_tightest_ancestor(tmp_path, monkeypatch):
    root = tmp_path / "cgroups"
    parent = root / "app.slice"
    group = parent / "run.service"
    group.mkdir(parents=True)
    for path, current, maximum in ((parent, 20, 70), (group, 5, 100)):
        (path / "memory.current").write_text(str(current))
        (path / "memory.max").write_text(str(maximum))
        (path / "memory.high").write_text("max")
    monkeypatch.setattr(local_inference, "_CGROUP", root)
    monkeypatch.setattr(local_inference, "_available", lambda: 160)
    assert local_inference._budget(group, 20) == 50
    (parent / "memory.high").write_text("30")
    assert local_inference._budget(group, 20) == 10


def test_bootstrap_refuses_wrong_cgroup_before_any_inference(tmp_path, monkeypatch):
    group = tmp_path / "group"
    group.mkdir()
    (group / "memory.max").write_text("123")
    (group / "memory.swap.max").write_text("0")
    (group / "memory.oom.group").write_text("1")
    spec = tmp_path / "launch.json"
    spec.write_text(json.dumps({"cap": 124}))
    monkeypatch.setattr(local_inference, "_group", lambda: group)
    monkeypatch.setattr(local_inference.subprocess, "Popen", lambda *a, **k: pytest.fail("launched inference"))
    with pytest.raises(LocalAdmissionError, match="hard cap"):
        local_inference._bootstrap(spec)


def test_remote_inventory_cannot_enable_local_supervisor(monkeypatch, tmp_path):
    monkeypatch.setenv("AIDO_LOCAL_INFERENCE_CONFIG", str(tmp_path / "runtime.json"))
    monkeypatch.setenv("CODEX_OSS_BASE_URL", "https://remote.example/v1")
    assert LocalInferenceSupervisor.from_environment() is None
