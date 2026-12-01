"""Offline delivery checks using the real registry, adapter, quota and selector."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from orchestrator.adaptive_execution import prepare_work_item_selection
from orchestrator.project_state import WorkItem
from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import ProviderAvailability, ProviderState
from orchestrator.providers.ollama_adapter import OllamaAdapter, _inference_capacity
from orchestrator.quota_manager import QuotaManager, QuotaPolicy
from orchestrator.worker_registry import WorkerRegistry

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
URL = "https://inference.example"
DIGEST = "a" * 64


class Cloud(ProviderAdapter):
    async def probe(self):
        return ProviderState("openai", ProviderAvailability(True, NOW), NOW)


def _setup(tmp_path, *, indexes=("heavy", "light"), qualify=True, selection_time=NOW, supervised=True):
    profiles = []
    for name in indexes:
        profile = dict(model=f"{name}:v1", quality_tier="COMPLEX", cost_rank=1 if name == "light" else 10)
        if qualify:
            profile["local_qualification"] = dict(
                evidence="offline fixture evidence", digest=DIGEST, runtime_id="fixture-config",
                responsibilities=["DEV"], tools=["tests"], capabilities=["development", "qa", "qa_testing", "release_planning"],
                context_window=32768, memory_bytes=1024, timeout_seconds=120,
            )
        profiles.append(dict(
            worker_id=name, display_name=name, provider="ollama", backend="codex",
            capabilities=["development", "qa", "qa_testing", "release_planning"], priority=100, profiles={"main": profile},
        ))
    profiles.append(dict(
        worker_id="cloud", display_name="Cloud", provider="openai", backend="codex",
        capabilities=["development", "qa", "qa_testing", "release_planning"], priority=200,
        profiles={"main": dict(model="cloud", quality_tier="STANDARD")},
    ))
    path = tmp_path / "workers.yaml"
    path.write_text(yaml.safe_dump({"workers": profiles}))
    registry = WorkerRegistry.load(path)
    inventory = [dict(name=f"{name}:v1", digest=DIGEST) for name in indexes]
    sample = dict(
        ollama_url=URL, runtime_id="fixture-config", observed_at=NOW.isoformat(),
        admission_enforced=True, isolated=True, cleanup_enforced=True,
        context_window=32768, available_bytes=4096, cgroup_max_bytes=4096,
        cgroup_current_bytes=512, ancestor_headroom_bytes=None, timeout_seconds=120,
    )

    async def get(url, timeout):
        if url == URL + "/capacity":
            return 200, json.dumps(sample).encode()
        models = inventory if url.endswith("/api/tags") else []
        return 200, json.dumps(dict(models=models)).encode()

    from orchestrator.worker_selector import WorkerSelector
    quota = QuotaManager({
        "ollama": OllamaAdapter(base_url=URL, telemetry_url=URL + "/capacity", http_get=get, clock=lambda: NOW),
        "openai": Cloud(),
    }, QuotaPolicy(timedelta(minutes=2)), clock=lambda: NOW)
    class FixtureSupervisor:
        def permits(self, profile):
            capacity = _inference_capacity(json.dumps(sample).encode(), endpoint=URL, now=selection_time)
            qual = profile.local_qualification
            return (
                capacity is not None and capacity.runtime_id == qual.runtime_id
                and capacity.context_window == qual.context_window
                and capacity.budget_bytes >= qual.memory_bytes
                and capacity.timeout_seconds <= qual.timeout_seconds
            )

    selector = WorkerSelector(
        registry.enabled_workers(), quota, registry.selection_policy, clock=lambda: selection_time,
        local_supervisor=FixtureSupervisor() if supervised else None,
    )
    return selector, inventory, sample


@pytest.mark.parametrize(("title", "criteria", "expected"), [
    ("Fix label", ("Show label",), "light"),
    ("Fix access control", ("Run tests",), "light"),
    ("Investigate issue", (), "cloud"),
])
def test_selects_by_evidence_and_cost(tmp_path, title, criteria, expected):
    selector, _, _ = _setup(tmp_path)
    task = WorkItem("wi", "mvp", title, required_capabilities={"development"}, acceptance_criteria=criteria)
    assert asyncio.run(selector.select(prepare_work_item_selection(task))).worker_id == expected


@pytest.mark.parametrize("failure", [
    "model_removed", "unqualified", "changed_digest", "duplicate_digest", "host_memory",
    "cgroup", "ancestor", "context", "runtime", "wrong_host", "stale", "no_cleanup",
    "no_admission", "timeout", "wrong_role", "qa_testing", "release_planning", "ambiguous_role", "unsupported_tool",
])
def test_refuses_local_and_keeps_cloud_fallback(tmp_path, failure):
    selector, inventory, sample = _setup(tmp_path, qualify=failure != "unqualified")
    if failure == "model_removed":
        inventory.clear()
    elif failure == "changed_digest":
        for model in inventory:
            model["digest"] = "b" * 64
    elif failure == "duplicate_digest":
        inventory.extend(inventory[:])
    sample.update({
        "host_memory": dict(available_bytes=1000),
        "cgroup": dict(cgroup_max_bytes=1000),
        "ancestor": dict(ancestor_headroom_bytes=1000),
        "context": dict(context_window=2048),
        "runtime": dict(runtime_id="different-accelerator"),
        "wrong_host": dict(ollama_url="https://somewhere-else.example"),
        "stale": dict(observed_at=(NOW - timedelta(seconds=6)).isoformat()),
        "no_cleanup": dict(cleanup_enforced=False),
        "no_admission": dict(admission_enforced=False),
        "timeout": dict(timeout_seconds=121),
    }.get(failure, {}))
    capabilities = {
        "wrong_role": {"qa"}, "qa_testing": {"qa_testing"},
        "release_planning": {"release_planning"},
        "ambiguous_role": {"qa_testing", "release_planning"},
    }.get(failure, {"development"})
    criterion = "Show label in browser" if failure == "unsupported_tool" else "Show label"
    task = WorkItem("wi", "mvp", "Fix label", required_capabilities=capabilities, acceptance_criteria=(criterion,))
    assert asyncio.run(selector.select(prepare_work_item_selection(task))).worker_id == "cloud"


def test_rechecks_capacity_after_interruption(tmp_path):
    selector, _, sample = _setup(tmp_path)
    task = WorkItem("wi", "mvp", "Fix label", acceptance_criteria=("Show label",))

    async def select_twice():
        request = prepare_work_item_selection(task)
        assert (await selector.select(request)).worker_id == "light"
        sample["available_bytes"] = 1023
        assert (await selector.select(request)).worker_id == "cloud"

    asyncio.run(select_twice())


def test_ties_resolve_by_identity(tmp_path):
    selector, _, _ = _setup(tmp_path, indexes=("zeta", "alpha"))
    task = WorkItem("wi", "mvp", "Fix label", acceptance_criteria=("Show label",))
    assert asyncio.run(selector.select(prepare_work_item_selection(task))).worker_id == "alpha"


def test_capacity_can_expire_while_waiting_for_other_probes(tmp_path):
    selector, _, _ = _setup(tmp_path, selection_time=NOW + timedelta(seconds=6))
    task = WorkItem("wi", "mvp", "Fix label", acceptance_criteria=("Show label",))
    assert asyncio.run(selector.select(prepare_work_item_selection(task))).worker_id == "cloud"


def test_telemetry_alone_never_authorizes_local_execution(tmp_path):
    selector, _, _ = _setup(tmp_path, supervised=False)
    task = WorkItem("wi", "mvp", "Fix label", acceptance_criteria=("Show label",))
    assert asyncio.run(selector.select(prepare_work_item_selection(task))).worker_id == "cloud"


def test_historical_request_selects_cloud_instead_of_unsupervised_local(tmp_path):
    from orchestrator.worker_selector import WorkerSelectionRequest

    selector, _, _ = _setup(tmp_path)
    assert asyncio.run(selector.select(WorkerSelectionRequest(cloud_only=True))).worker_id == "cloud"
