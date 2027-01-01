"""Tests for OrchestratorEngine: the public façade P13 introduces for a
frontend (AIDO Code) to drive a project without touching ProjectRuntime/
MVPManager/WorkerSelector/QuotaManager/ProviderAdapters/
GitGovernanceService/InternalQAEngine/Store directly.

Offline only: real Git repos/worker registries under pytest's ``tmp_path``,
fake provider adapters (never real Claude/Codex/Vibe/Gravity probes),
a scripted fake Ralph subprocess runner (never real Ralph); same fixtures
and conventions as ``tests/test_cli.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import select
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from textwrap import dedent

import pytest

from orchestrator.engine import (
    EngineConfigError,
    EngineError,
    EngineEvent,
    EngineNoEligibleWorkerError,
    ExecutionTimeSnapshot,
    OrchestratorEngine,
    ProjectSnapshot,
    ProjectStatusSnapshot,
)
from dataclasses import replace
from orchestrator.ralph_execution_engine import RalphExecutionEngine
from orchestrator.execution_policy import ExecutionPermissionMode
from orchestrator.git_governance import LocalGitWorkspace
from orchestrator.project_state import ProjectStateStore
from orchestrator.project_config import (
    ExecutionConfig,
    GitConfig,
    MVPConfig,
    NoWorkerRegistryConfiguredError,
    ProjectConfig,
    ProjectIdentity,
    WorkItemConfig,
)
from orchestrator.providers.adapter import ProviderAdapter
from orchestrator.providers.contracts import ProviderAvailability, ProviderState, UnavailabilityReason
from orchestrator.validation import ValidationCommand, ValidationKind
from orchestrator.worker_registry import WorkerRegistry
from orchestrator.worker_selector import Worker
from orchestrator.worker_health import WorkerHealth
from orchestrator.stop_cause import StopCause

UTC_T0 = datetime(2026, 9, 19, 10, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


class _FixedClock:
    """Clock fixed at a chosen instant (advanced manually by the test)."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _FakeAdapter(ProviderAdapter):
    def __init__(self, *, available: bool = True) -> None:
        self.probe_calls = 0
        self._available = available

    async def probe(self) -> ProviderState:
        self.probe_calls += 1
        return ProviderState(
            provider="fake",
            availability=ProviderAvailability(
                available=self._available, observed_at=UTC_T0,
                reason=None if self._available else UnavailabilityReason.QUOTA_EXHAUSTED,
            ),
            observed_at=UTC_T0,
        )


class _NeverCalledAdapter(ProviderAdapter):
    async def probe(self) -> ProviderState:
        raise AssertionError("provider probe must never be called by this command")


class _ScriptedRalphRunner:
    """Same shape as ``tests/test_cli.py``'s own: genuinely mutates the
    workspace and writes real Ralph event files, never a real Ralph/Claude/
    Codex/Vibe subprocess."""

    def __init__(self, steps: list[dict]) -> None:
        self._steps = list(steps)
        self.calls: list[tuple] = []

    async def __call__(self, args: list[str], cwd: Path, timeout: float) -> tuple[int, bytes, bytes]:
        self.calls.append((args, cwd, timeout))
        assert self._steps, "fake Ralph runner called more times than scripted"
        step = self._steps.pop(0)
        mutate = step.get("mutate")
        if mutate is not None:
            mutate(Path(cwd))

        ralph_dir = Path(cwd) / ".ralph"
        ralph_dir.mkdir(parents=True, exist_ok=True)
        (ralph_dir / "current-loop-id").write_text(step.get("loop_id", "engine-test-loop"))
        events_filename = f"events-{len(self.calls)}.jsonl"
        (ralph_dir / "current-events").write_text(f".ralph/{events_filename}")
        line = json.dumps({"topic": step["topic"], "ts": UTC_T0.isoformat(), "payload": step.get("payload")})
        (ralph_dir / events_filename).write_text(line + "\n")
        return step.get("exit_code", 0), step.get("stdout", b""), step.get("stderr", b"")


def _commit_action(repo_cwd_relative_file: str, content: str, message: str):
    def _mutate(cwd: Path) -> None:
        (cwd / repo_cwd_relative_file).write_text(content)
        subprocess.run(["git", "add", "-A"], cwd=str(cwd), check=True)
        subprocess.run(
            ["git", "-c", "user.email=e2e@example.invalid", "-c", "user.name=E2E", "commit", "-q", "-m", message],
            cwd=str(cwd), check=True,
        )
    return _mutate


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(path), check=True)
    subprocess.run(
        ["git", "-c", "user.email=e2e@example.invalid", "-c", "user.name=E2E", "add", "-A"],
        cwd=str(path), check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=e2e@example.invalid", "-c", "user.name=E2E", "commit", "-q", "-m", "init"],
        cwd=str(path), check=True,
    )
    return path


REGISTRY_TWO_WORKERS = dedent(
    """
    workers:
      - worker_id: alice
        display_name: Alice
        provider: anthropic
        backend: claude_code
        capabilities: [development]
        profiles:
          standard: {quality_tier: STANDARD, model: sonnet}
      - worker_id: bob
        display_name: Bob
        provider: anthropic
        backend: claude_code
        capabilities: [development]
        profiles:
          standard: {quality_tier: STANDARD, model: opus}
    """
)


def _write_config(
    tmp_path: Path, *, state_dir: str = "state", permission_mode: str = "standard",
    registry: str = REGISTRY_TWO_WORKERS, project_id: str = "demo",
    include_workers_section: bool = True,
) -> Path:
    _init_git_repo(tmp_path / "proj")
    if include_workers_section:
        (tmp_path / "workers.yaml").write_text(registry)
        body = dedent(
            f"""
            schema_version: 1
            project:
              id: {project_id}
              name: Demo
              workspace: proj
              state_dir: {state_dir}
            workers:
              registry: workers.yaml
            execution:
              permission_mode: {permission_mode}
            git:
              base_branch: main
            mvp:
              id: mvp-1
              objective: Ship it
            work_items:
              - id: wi-1
                title: Do the thing
                required_capabilities: [development]
            qa:
              - id: qa-1
                kind: unit_test
                argv: ["{sys.executable}", "-c", "pass"]
            """
        )
    else:
        # No `workers:` section at all — the modern engine boundary: the
        # caller injects a WorkerRegistry directly, and this ProjectConfig
        # never needs a workers.registry path to be valid.
        body = dedent(
            f"""
            schema_version: 1
            project:
              id: {project_id}
              name: Demo
              workspace: proj
              state_dir: {state_dir}
            execution:
              permission_mode: {permission_mode}
            git:
              base_branch: main
            mvp:
              id: mvp-1
              objective: Ship it
            work_items:
              - id: wi-1
                title: Do the thing
                required_capabilities: [development]
            qa:
              - id: qa-1
                kind: unit_test
                argv: ["{sys.executable}", "-c", "pass"]
            """
        )
    config_path = tmp_path / "aido.yaml"
    config_path.write_text(body)
    return config_path


def _worker_registry(*worker_ids: str) -> WorkerRegistry:
    """A ``WorkerRegistry`` built directly in Python — never read from a
    YAML file — exactly the shape an embedding application (AIDO Code)
    constructs/owns itself and injects into ``OrchestratorEngine``."""
    return WorkerRegistry([
        Worker.with_single_profile(
            worker_id=worker_id, display_name=worker_id.title(), provider="anthropic",
            backend="claude_code", model="sonnet" if index == 0 else f"sonnet-{worker_id}",
            capabilities=["development"],
        )
        for index, worker_id in enumerate(worker_ids)
    ])


class TestOpen:
    def test_open_loads_valid_config(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(str(config_path))
        assert isinstance(engine, OrchestratorEngine)

    def test_open_raises_engine_config_error_for_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(EngineConfigError):
            OrchestratorEngine.open(str(tmp_path / "does-not-exist.yaml"))

    def test_open_raises_engine_config_error_for_bad_worker_registry(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path, registry="workers:\n  - worker_id: alice\n")
        with pytest.raises(EngineConfigError):
            OrchestratorEngine.open(str(config_path))

    def test_open_never_touches_provider_or_state_dir(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)
        OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        assert not config.project.state_dir.exists()


class TestValidate:
    def test_validate_returns_project_snapshot(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        snapshot = engine.validate()
        assert isinstance(snapshot, ProjectSnapshot)
        assert snapshot.project_id == "demo"
        assert snapshot.mvp_id == "mvp-1"
        assert snapshot.work_item_count == 1
        assert snapshot.qa_command_count == 1
        assert snapshot.enabled_worker_count == 2
        assert snapshot.providers == ("anthropic",)
        assert snapshot.permission_mode == "standard"
        assert snapshot.base_branch == "main"

    def test_validate_never_touches_a_provider(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        engine.validate()  # would raise via _NeverCalledAdapter.probe if ever called


class TestValidateRejectsUnlaunchableProfiles:
    @staticmethod
    def _engine(
        tmp_path: Path, *, permission_mode=ExecutionPermissionMode.UNRESTRICTED, **worker_fields,
    ) -> OrchestratorEngine:
        # The project states no restriction stronger than the worker's declaration.
        config_path = _write_config(tmp_path, include_workers_section=False, permission_mode="unrestricted")
        worker = Worker.with_single_profile(
            worker_id="vivi", display_name="Vivi", provider="nvidia", backend="opencode",
            model="nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", capabilities=["development"], **worker_fields,
        )
        worker = replace(worker, permission_mode=permission_mode)
        return OrchestratorEngine.open(str(config_path), worker_registry=WorkerRegistry([worker]))

    def test_unsupported_reasoning_effort_is_refused_before_launch(self, tmp_path: Path) -> None:
        with pytest.raises(EngineConfigError, match="vivi.*reasoning_effort"):
            self._engine(tmp_path, reasoning_effort="high").validate()

    def test_profile_without_the_option_is_accepted(self, tmp_path: Path) -> None:
        assert self._engine(tmp_path).validate().providers == ("nvidia",)

    def test_disabled_worker_is_not_checked(self, tmp_path: Path) -> None:
        self._engine(tmp_path, reasoning_effort="high", enabled=False).validate()

    def test_opencode_worker_without_declared_permission_is_refused_cleanly(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path, include_workers_section=False)  # states `standard`
        worker = replace(Worker.with_single_profile(
            worker_id="vivi", display_name="Vivi", provider="nvidia", backend="opencode",
            model="nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", capabilities=["development"],
        ), permission_mode=None)
        engine = OrchestratorEngine.open(str(config_path), worker_registry=WorkerRegistry([worker]))
        with pytest.raises(EngineConfigError, match="vivi.*standard"):
            engine.validate()

    def test_explicit_standard_project_refuses_a_worker_declared_unrestricted(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path, include_workers_section=False)  # states `standard`
        worker = replace(Worker.with_single_profile(
            worker_id="vivi", display_name="Vivi", provider="nvidia", backend="opencode",
            model="nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", capabilities=["development"],
        ), permission_mode=ExecutionPermissionMode.UNRESTRICTED)
        engine = OrchestratorEngine.open(str(config_path), worker_registry=WorkerRegistry([worker]))
        with pytest.raises(EngineConfigError, match="restricts execution to 'standard'"):
            engine.validate()


class TestWorkers:
    def test_workers_lists_every_configured_worker(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        workers = engine.workers()
        assert {w.worker_id for w in workers} == {"alice", "bob"}
        alice = next(w for w in workers if w.worker_id == "alice")
        assert alice.enabled is True
        assert alice.provider == "anthropic"
        assert alice.backend == "claude_code"
        assert alice.capabilities == ("development",)
        assert alice.model == "sonnet"

    def test_workers_includes_disabled_workers(self, tmp_path: Path) -> None:
        registry = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                enabled: false
                provider: anthropic
                backend: claude_code
                capabilities: [development]
                profiles:
                  standard: {quality_tier: STANDARD, model: sonnet}
            """
        )
        config_path = _write_config(tmp_path, registry=registry)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={})
        workers = engine.workers()
        assert len(workers) == 1
        assert workers[0].enabled is False

    def test_workers_never_touches_a_provider(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        engine.workers()  # would raise via _NeverCalledAdapter.probe if ever called


@pytest.fixture
def worker_pause_health(tmp_path: Path):
    clock = _FixedClock(NOW)
    health = WorkerHealth(tmp_path / "worker_health.sqlite", clock=clock)
    try:
        yield health, clock
    finally:
        health.close()


class TestWorkerPauseExposure:
    """workers()/status() expose each worker's pause (cause, tier, end or no
    end) read-only, without creating or writing the health database file."""

    def _engine(self, tmp_path: Path, *, worker_health: WorkerHealth | None = None) -> OrchestratorEngine:
        config_path = _write_config(tmp_path, include_workers_section=False)
        return OrchestratorEngine.open(
            str(config_path),
            worker_registry=_worker_registry("alice", "bob"),
            worker_health=worker_health,
            provider_adapters={"anthropic": _NeverCalledAdapter()},
        )

    def _pause_alice(self, health: WorkerHealth, clock: _FixedClock) -> None:
        clock.now = NOW
        for item in ("wi-alpha", "wi-beta", "wi-gamma"):
            health.record_failure("alice", item, StopCause.TECHNICAL_ERROR)

    def test_workers_exposes_pause_cause_tier_and_end(self, tmp_path: Path, worker_pause_health) -> None:
        health, _ = worker_pause_health
        engine = self._engine(tmp_path, worker_health=health)
        for item in ("wi-alpha", "wi-beta"):
            health.record_failure("alice", item, StopCause.TECHNICAL_ERROR)
        health.record_failure("alice", "wi-gamma", StopCause.INACTIVITY, produced_output=False)

        workers = {w.worker_id: w for w in engine.workers()}
        alice = workers["alice"]
        assert alice.paused is True
        assert alice.tier == 1
        assert alice.cause == "inactivity"
        assert alice.pause_until == (NOW + timedelta(hours=1)).isoformat()
        assert alice.out_of_service is False
        bob = workers["bob"]
        assert bob.paused is False
        assert bob.tier == 0
        assert bob.cause is None
        assert bob.pause_until is None
        assert bob.out_of_service is False

    def test_reads_never_create_health_db(self, tmp_path: Path, runtime_worker_health_db: Path) -> None:
        engine = self._engine(tmp_path)
        assert not runtime_worker_health_db.exists()
        assert engine.workers() == engine.status().workers
        assert not runtime_worker_health_db.exists()

    def test_uninitialized_status_exposes_worker_pause_without_creating_project_state(
        self, tmp_path: Path, worker_pause_health,
    ) -> None:
        health, clock = worker_pause_health
        engine = self._engine(tmp_path, worker_health=health)
        self._pause_alice(health, clock)

        snapshot = engine.status()

        assert snapshot.initialized is False
        assert snapshot.workers == engine.workers()
        assert next(w for w in snapshot.workers if w.worker_id == "alice").paused
        assert not ProjectConfig.load(tmp_path / "aido.yaml").project.state_dir.exists()

    def test_status_exposes_worker_pause(self, tmp_path: Path, worker_pause_health) -> None:
        health, clock = worker_pause_health
        registry = _worker_registry("alice", "bob")
        engine = self._engine(tmp_path, worker_health=health)
        from orchestrator.project_runtime import ProjectRuntime

        config = ProjectConfig.load(tmp_path / "aido.yaml")
        with ProjectRuntime.open(
            config, clock=lambda: UTC_T0, worker_registry=registry,
            provider_adapters={"anthropic": _FakeAdapter()},
        ) as rt:
            rt.bootstrap()
        self._pause_alice(health, clock)

        snapshot = engine.status()
        workers = {w.worker_id: w for w in snapshot.workers}
        assert workers["alice"].paused is True
        assert workers["alice"].tier == 1
        assert workers["alice"].cause == "technical_error"
        assert workers["alice"].pause_until == (NOW + timedelta(hours=1)).isoformat()
        assert workers["bob"].paused is False

    def test_out_of_service_worker_shows_no_end_date(self, tmp_path: Path, worker_pause_health) -> None:
        health, clock = worker_pause_health
        engine = self._engine(tmp_path, worker_health=health)
        health.record_failure("alice", "wi-alpha", StopCause.TECHNICAL_ERROR)
        health.record_failure("alice", "wi-beta", StopCause.TECHNICAL_ERROR)
        health.record_failure("alice", "wi-gamma", StopCause.TECHNICAL_ERROR)
        clock.now = NOW + timedelta(hours=1, seconds=1)
        health.record_failure("alice", "wi-delta", StopCause.TECHNICAL_ERROR)  # tier 2
        clock.now = NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1)
        health.record_failure("alice", "wi-epsilon", StopCause.TECHNICAL_ERROR)  # tier 3
        clock.now = (
            NOW + timedelta(hours=1, seconds=1) + timedelta(hours=24, seconds=1) + timedelta(days=7, seconds=1)
        )
        health.record_failure("alice", "wi-zeta", StopCause.TECHNICAL_ERROR)  # tier 4

        workers = {w.worker_id: w for w in engine.workers()}
        alice = workers["alice"]
        assert alice.paused is True
        assert alice.tier == 4
        assert alice.out_of_service is True
        assert alice.pause_until is None  # no end date
        assert alice.cause == "technical_error"


class TestReactivateWorker:
    """reactivate_worker() puts a paused worker back in service with a
    mandatory reason and refuses unknown / not-paused workers clearly."""

    @pytest.fixture
    def paused_engine(self, tmp_path: Path, worker_pause_health) -> OrchestratorEngine:
        health, clock = worker_pause_health
        engine = self._make_engine(tmp_path, health)
        self._pause_alice(health, clock)
        assert health.pause_state("alice").paused is True
        return engine

    def _make_engine(self, tmp_path: Path, health: WorkerHealth) -> OrchestratorEngine:
        config_path = _write_config(tmp_path, include_workers_section=False)
        return OrchestratorEngine.open(
            str(config_path),
            worker_registry=_worker_registry("alice", "bob"),
            worker_health=health,
            provider_adapters={"anthropic": _NeverCalledAdapter()},
        )

    def _pause_alice(self, health: WorkerHealth, clock: _FixedClock) -> None:
        clock.now = NOW
        for item in ("wi-alpha", "wi-beta", "wi-gamma"):
            health.record_failure("alice", item, StopCause.TECHNICAL_ERROR)

    def test_reactivate_returns_not_paused_tier_zero(self, paused_engine: OrchestratorEngine) -> None:
        engine = paused_engine
        state = engine.reactivate_worker("alice", reason="clé API renouvelée, worker de nouveau fiable")
        assert state.tier == 0
        assert state.paused is False
        assert state.pause_until is None
        assert state.out_of_service is False
        assert state.failed_work_items == ()
        alice = next(w for w in engine.workers() if w.worker_id == "alice")
        assert alice.paused is False
        assert alice.tier == 0
        assert alice.cause is None

    def test_default_api_reads_and_reactivates_shared_pause(
        self, tmp_path: Path, runtime_worker_health_db: Path,
    ) -> None:
        config_path = _write_config(tmp_path)
        health = WorkerHealth()
        try:
            for item in ("wi-alpha", "wi-beta", "wi-gamma"):
                health.record_failure("alice", item, StopCause.TECHNICAL_ERROR)
        finally:
            health.close()
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={})
        before = runtime_worker_health_db.read_bytes()
        mtime = runtime_worker_health_db.stat().st_mtime_ns

        workers = engine.workers()
        assert engine.status().workers == workers
        assert next(w for w in workers if w.worker_id == "alice").paused
        assert runtime_worker_health_db.read_bytes() == before
        assert runtime_worker_health_db.stat().st_mtime_ns == mtime

        engine.reactivate_worker("alice", reason="operator check")
        assert not WorkerHealth.pause_state_for("alice").paused

    def test_reactivate_requires_non_empty_reason(self, paused_engine: OrchestratorEngine) -> None:
        for bad in ("", "   ", None):  # type: ignore[list-item]
            with pytest.raises(EngineError, match="non-empty reason"):
                paused_engine.reactivate_worker("alice", reason=bad)  # type: ignore[arg-type]

    def test_reactivate_refuses_unknown_worker(self, paused_engine: OrchestratorEngine) -> None:
        with pytest.raises(EngineError, match="unknown worker"):
            paused_engine.reactivate_worker("nobody", reason="opérateur")

    def test_reactivate_refuses_not_paused_worker(self, paused_engine: OrchestratorEngine) -> None:
        with pytest.raises(EngineError, match="is not paused"):
            paused_engine.reactivate_worker("bob", reason="opérateur")

    def test_reactivate_reports_failed_storage_write(self, tmp_path: Path, worker_pause_health) -> None:
        health, clock = worker_pause_health
        engine = self._make_engine(tmp_path, health)
        self._pause_alice(health, clock)

        def deny_delete(action, *_args):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_DELETE else sqlite3.SQLITE_OK

        health._conn.set_authorizer(deny_delete)

        with pytest.raises(EngineError, match="could not reactivate"):
            engine.reactivate_worker("alice", reason="operator check")
        assert WorkerHealth.pause_state_for(
            "alice", db_path=tmp_path / "worker_health.sqlite", clock=clock,
        ).paused

    def test_reactivate_preserves_failure_recorded_after_concurrent_reset(
        self, tmp_path: Path, worker_pause_health, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        health, clock = worker_pause_health
        engine = self._make_engine(tmp_path, health)
        self._pause_alice(health, clock)
        reactivate = health.reactivate

        def after_concurrent_reset(*args, **kwargs):
            other = WorkerHealth(tmp_path / "worker_health.sqlite", clock=clock)
            try:
                other.record_success("alice")
                other.record_failure("alice", "wi-new", StopCause.TECHNICAL_ERROR)
            finally:
                other.close()
            return reactivate(*args, **kwargs)

        monkeypatch.setattr(health, "reactivate", after_concurrent_reset)

        with pytest.raises(EngineError, match="is not paused"):
            engine.reactivate_worker("alice", reason="operator check")
        assert health.pause_state("alice").failed_work_items == (("wi-new", "technical_error"),)


class TestStatus:
    @pytest.mark.parametrize("invalid_contents", [None, b"\xff"])
    def test_uninitialized_status_survives_unreadable_registry(
        self, tmp_path: Path, invalid_contents: bytes | None,
    ) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={})
        registry_path = tmp_path / "workers.yaml"
        if invalid_contents is None:
            registry_path.unlink()
        else:
            registry_path.write_bytes(invalid_contents)

        snapshot = engine.status()

        assert snapshot.initialized is False
        assert snapshot.workers == ()

    def test_uninitialized_project_reports_not_initialized(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        snapshot = engine.status()
        assert isinstance(snapshot, ProjectStatusSnapshot)
        assert snapshot.initialized is False
        assert snapshot.mvp is None
        assert snapshot.work_items == ()

    def test_uninitialized_status_does_not_create_state_dir(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)
        assert not config.project.state_dir.exists()
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        engine.status()
        assert not config.project.state_dir.exists()

    def test_initialized_project_reports_workitem_status(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)
        from orchestrator.project_runtime import ProjectRuntime

        with ProjectRuntime.open(config, clock=lambda: UTC_T0, provider_adapters={"anthropic": _FakeAdapter()}) as rt:
            rt.bootstrap()

        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        snapshot = engine.status()
        assert snapshot.initialized is True
        assert snapshot.mvp.status == "planned"
        assert len(snapshot.work_items) == 1
        assert snapshot.work_items[0].work_item_id == "wi-1"
        assert snapshot.work_items[0].status == "ready"

    def test_status_never_touches_a_provider(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)
        from orchestrator.project_runtime import ProjectRuntime

        with ProjectRuntime.open(config, clock=lambda: UTC_T0, provider_adapters={"anthropic": _FakeAdapter()}) as rt:
            rt.bootstrap()

        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        engine.status()  # would raise via _NeverCalledAdapter.probe if ever called

    def test_status_never_instantiates_a_real_provider_adapter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from orchestrator.providers import claude_code_adapter

        def _boom(self, *a, **k):
            raise AssertionError("no provider adapter may ever be instantiated by status()")

        monkeypatch.setattr(claude_code_adapter.ClaudeCodeAdapter, "__init__", _boom)

        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)
        from orchestrator.project_runtime import ProjectRuntime

        with ProjectRuntime.open(config, clock=lambda: UTC_T0, provider_adapters={"anthropic": _FakeAdapter()}) as rt:
            rt.bootstrap()

        engine = OrchestratorEngine.open(str(config_path))
        engine.status()  # would raise via the patched __init__ if status ever built a real adapter

    def test_genuine_read_failure_never_masquerades_as_not_initialized(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AUD-3: a real read failure (corrupted state, I/O error, a bug —
        anything other than the project genuinely never having been
        bootstrapped) must propagate, never be silently folded into
        ``initialized=False``. Only the one real, typed "project truly
        does not exist yet" case (``UnknownProjectError``) may produce
        that snapshot."""
        from orchestrator.project_state import ProjectStateStore

        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)
        from orchestrator.project_runtime import ProjectRuntime

        with ProjectRuntime.open(config, clock=lambda: UTC_T0, provider_adapters={"anthropic": _FakeAdapter()}) as rt:
            rt.bootstrap()

        def _boom(self, project_id):
            raise RuntimeError("simulated corrupted project store")

        monkeypatch.setattr(ProjectStateStore, "get_project", _boom)

        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        with pytest.raises(RuntimeError, match="simulated corrupted project store"):
            engine.status()


class TestExecutionTimes:
    def _bootstrapped(self, tmp_path: Path):
        from orchestrator.execution_store import ExecutionStore
        from orchestrator.project_runtime import STORE_FILENAMES, ProjectRuntime

        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)
        with ProjectRuntime.open(config, clock=lambda: UTC_T0, provider_adapters={"anthropic": _FakeAdapter()}) as rt:
            rt.bootstrap()
        store = ExecutionStore(config.project.state_dir / STORE_FILENAMES["executions"])
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        return engine, store

    @staticmethod
    def _add(store, eid: str, provider: str, seconds: float | None, *, task="wi-1", role="developer", fail=False):
        store.create(
            execution_id=eid, task_id=task, worker_id="w", provider=provider, backend="b", model="m",
            role=role, started_at=UTC_T0,
        )
        if seconds is None:
            return
        end = UTC_T0 + timedelta(seconds=seconds)
        if fail == "interrupted":
            store.mark_interrupted(eid, finished_at=end)
        elif fail == "recovered":
            store.mark_recovery_required(eid, finished_at=end)
        elif fail:
            store.mark_failed(eid, finished_at=end)
        else:
            store.mark_succeeded(eid, finished_at=end)

    def test_not_bootstrapped_is_empty_and_creates_nothing(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        snap = engine.execution_times()
        assert isinstance(snap, ExecutionTimeSnapshot)
        assert snap == ExecutionTimeSnapshot(mvp_id="mvp-1", providers=(), total_seconds=None, unknown_executions=0)
        assert not config.project.state_dir.exists()

    def test_bootstrapped_without_executions_is_empty(self, tmp_path: Path) -> None:
        engine, store = self._bootstrapped(tmp_path)
        store.close()
        snap = engine.execution_times()
        assert snap.providers == () and snap.total_seconds is None and snap.unknown_executions == 0

    def test_one_provider_sums_every_attempt(self, tmp_path: Path) -> None:
        engine, store = self._bootstrapped(tmp_path)
        self._add(store, "e1", "anthropic", 10)
        self._add(store, "e2", "anthropic", 5.5)
        store.close()
        snap = engine.execution_times()
        assert [(p.provider, p.seconds, p.executions, p.unknown_executions) for p in snap.providers] == [
            ("anthropic", 15.5, 2, 0)
        ]
        assert snap.total_seconds == 15.5 and snap.unknown_executions == 0

    def test_several_providers_sorted(self, tmp_path: Path) -> None:
        engine, store = self._bootstrapped(tmp_path)
        self._add(store, "e1", "openai", 3)
        self._add(store, "e2", "anthropic", 4)
        self._add(store, "e3", "mistral", 5)
        store.close()
        snap = engine.execution_times()
        assert [p.provider for p in snap.providers] == ["anthropic", "mistral", "openai"]
        assert snap.total_seconds == 12

    def test_failed_interrupted_and_recovered_are_counted(self, tmp_path: Path) -> None:
        engine, store = self._bootstrapped(tmp_path)
        self._add(store, "e1", "anthropic", 2, fail=True)
        self._add(store, "e2", "anthropic", 3, fail="interrupted")
        self._add(store, "e3", "anthropic", 4, fail="recovered")
        store.close()
        snap = engine.execution_times()
        assert snap.providers[0].executions == 3 and snap.providers[0].seconds == 9

    def test_running_execution_is_unknown_not_zero(self, tmp_path: Path) -> None:
        engine, store = self._bootstrapped(tmp_path)
        self._add(store, "e1", "anthropic", None)
        self._add(store, "e2", "openai", 7)
        self._add(store, "e3", "openai", None)
        store.close()
        snap = engine.execution_times()
        by = {p.provider: p for p in snap.providers}
        assert by["anthropic"].seconds is None and by["anthropic"].unknown_executions == 1
        assert by["openai"].seconds == 7 and by["openai"].executions == 2 and by["openai"].unknown_executions == 1
        assert snap.total_seconds == 7 and snap.unknown_executions == 2

    def test_only_unknown_gives_no_total(self, tmp_path: Path) -> None:
        engine, store = self._bootstrapped(tmp_path)
        self._add(store, "e1", "anthropic", None)
        store.close()
        snap = engine.execution_times()
        assert snap.total_seconds is None and snap.unknown_executions == 1

    def test_non_work_item_roles_excluded(self, tmp_path: Path) -> None:
        engine, store = self._bootstrapped(tmp_path)
        self._add(store, "e1", "anthropic", 4)
        self._add(store, "e2", "openai", 100, role="estimator")
        self._add(store, "e3", "mistral", 100, role="qa")
        store.close()
        snap = engine.execution_times()
        assert [p.provider for p in snap.providers] == ["anthropic"]
        assert snap.total_seconds == 4

    def test_other_mvp_executions_excluded(self, tmp_path: Path) -> None:
        from orchestrator.project_runtime import STORE_FILENAMES
        from orchestrator.project_state import ProjectStateStore

        engine, store = self._bootstrapped(tmp_path)
        config = ProjectConfig.load(tmp_path / "aido.yaml")
        projects = ProjectStateStore(config.project.state_dir / STORE_FILENAMES["project"])
        try:
            projects.create_mvp(mvp_id="mvp-2", project_id=config.project.id, objective="Other MVP")
            projects.create_work_item(work_item_id="wi-2", mvp_id="mvp-2", title="Other work")
        finally:
            projects.close()
        self._add(store, "e1", "anthropic", 4)
        self._add(store, "e2", "openai", 50, task="wi-2")
        store.close()
        snap = engine.execution_times()
        assert [p.provider for p in snap.providers] == ["anthropic"]

    def test_never_calls_a_provider(self, tmp_path: Path) -> None:
        engine, store = self._bootstrapped(tmp_path)
        self._add(store, "e1", "anthropic", 1)
        store.close()
        engine.execution_times()  # _NeverCalledAdapter.probe would raise


class TestProbeWorkers:
    @pytest.mark.parametrize(("installed", "expected"), [
        (frozenset({"sonnet:latest"}), ("alice",)),
        (frozenset({"other:latest"}), ()),
    ])
    def test_ollama_reports_installed_worker_profiles(self, tmp_path: Path, installed, expected) -> None:
        from dataclasses import replace

        class OllamaAdapter(_FakeAdapter):
            async def probe(self):
                return replace(await super().probe(), installed_models=installed)

        registry = REGISTRY_TWO_WORKERS.replace("provider: anthropic", "provider: ollama")
        registry = registry.replace("backend: claude_code", "backend: codex", 1)
        config_path = _write_config(tmp_path, registry=registry)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"ollama": OllamaAdapter()})
        snapshot, = engine.probe_workers()
        assert snapshot.available
        assert snapshot.workers_with_installed_profiles == expected

    def test_independent_probes_overlap_and_preserve_partial_failure(self, tmp_path: Path) -> None:
        started = set()
        both_started = None

        class BarrierAdapter(_FakeAdapter):
            def __init__(self, name):
                super().__init__()
                self.name = name

            async def probe(self):
                nonlocal both_started
                if both_started is None:
                    both_started = asyncio.Event()
                started.add(self.name)
                if len(started) == 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), timeout=1)
                if self.name == "openai":
                    self.probe_calls += 1
                    raise RuntimeError("probe unavailable")
                return await super().probe()

        registry = REGISTRY_TWO_WORKERS.replace("provider: anthropic", "provider: openai", 1)
        config_path = _write_config(tmp_path, registry=registry)
        adapters = {p: BarrierAdapter(p) for p in ("anthropic", "openai")}
        engine = OrchestratorEngine.open(str(config_path), provider_adapters=adapters)

        # Explicit probes stay fresh on each call, with one attempt per provider.
        for count in (1, 2):
            started.clear()
            both_started = None
            snapshots = engine.probe_workers()
            assert [s.provider for s in snapshots] == ["anthropic", "openai"]
            assert snapshots[0].available is True
            assert snapshots[1].available is False
            assert "probe unavailable" in snapshots[1].reason
            assert all(a.probe_calls == count for a in adapters.values())

    def test_probe_returns_a_snapshot_per_provider_of_enabled_workers(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        adapter = _FakeAdapter(available=True)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": adapter})
        snapshots = engine.probe_workers()
        assert len(snapshots) == 1
        assert snapshots[0].provider == "anthropic"
        assert snapshots[0].available is True
        assert snapshots[0].reason == "available"
        assert adapter.probe_calls == 1

    def test_probe_reports_unavailable_honestly(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=False)}
        )
        snapshots = engine.probe_workers()
        assert snapshots[0].available is False
        assert snapshots[0].reason == "quota_exhausted"

    def test_probe_never_fabricates_availability_on_probe_error(self, tmp_path: Path) -> None:
        class _BoomAdapter(ProviderAdapter):
            async def probe(self):
                raise RuntimeError("simulated network failure")

        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _BoomAdapter()})
        snapshots = engine.probe_workers()
        assert snapshots[0].available is False
        assert snapshots[0].reason.startswith("probe_error:")

    def test_probe_with_no_enabled_workers_returns_empty(self, tmp_path: Path) -> None:
        registry = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                enabled: false
                provider: anthropic
                backend: claude_code
                capabilities: [development]
                profiles:
                  standard: {quality_tier: STANDARD, model: sonnet}
            """
        )
        config_path = _write_config(tmp_path, registry=registry)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={})
        assert engine.probe_workers() == ()

    def test_probe_never_launches_ralph(self, tmp_path: Path) -> None:
        class _NeverCalledRunner:
            def __call__(self, *a, **k):
                raise AssertionError("probe_workers must never launch a Ralph subprocess")

        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(
            str(config_path),
            provider_adapters={"anthropic": _FakeAdapter()},
            subprocess_runner=_NeverCalledRunner(),
        )
        engine.probe_workers()  # would raise if it ever touched the Ralph subprocess seam


class TestRun:
    def test_run_drives_full_workitem_flow_to_completed(self, tmp_path: Path, monkeypatch) -> None:
        from orchestrator.internal_qa_engine import InternalQAEngine

        plans = []
        build_plan = InternalQAEngine.build_plan

        def record_plan(self, request, **kwargs):
            plan = build_plan(self, request, **kwargs)
            plans.append(plan)
            return plan

        monkeypatch.setattr(InternalQAEngine, "build_plan", record_plan)
        config_path = _write_config(tmp_path)
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )
        result = engine.run()
        assert result.all_terminal is True
        assert result.reached_max_cycles is False
        assert len(result.work_items) == 1
        assert result.work_items[0].status == "completed"
        assert len(runner.calls) == 2
        assert len(plans) == 1  # same plan supplies the manifest and the actual QA run
        assert [e.kind for e in result.events] == ["work_item.completed"]

    def test_run_is_also_resume_and_never_reruns_a_completed_workitem(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )
        engine.run()

        second_runner = _ScriptedRalphRunner([])
        engine2 = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=second_runner,
        )
        result = engine2.run()
        # cycles_run == 1 here (not 0): matches `aido run`'s own established
        # semantics. One cycle is attempted, finds nothing eligible, and
        # stops; it is not a count of WorkItems actually executed.
        assert result.cycles_run == 1
        assert result.all_terminal is True
        assert len(second_runner.calls) == 0

    def test_run_sweeps_only_this_projects_leftover_processes(self, tmp_path: Path, caplog) -> None:
        from orchestrator.project_runtime import ProjectRuntime

        config_path = _write_config(tmp_path)
        adapter = _FakeAdapter()
        mark, foreign_mark = uuid.uuid4().hex, uuid.uuid4().hex

        def verify_before_launch(cwd):
            assert marked.poll() is not None
            assert foreign.poll() is None
            assert unmarked.poll() is None
            _commit_action("feature.py", "x = 1\n", "DEV A")(cwd)

        runner = _ScriptedRalphRunner([
            {"topic": "work.completed", "mutate": verify_before_launch},
            {"topic": "work.completed"},
        ])
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": adapter}, subprocess_runner=runner,
        )

        with ProjectRuntime.open(ProjectConfig.load(config_path), provider_adapters={"anthropic": adapter}) as runtime:
            runtime.bootstrap()
            state = runtime.project_store
            state.create_project(project_id="foreign", name="Foreign", workspace=tmp_path)
            for project_id, mvp_id, task_id in (("demo", "mvp-old", "wi-old"), ("foreign", "mvp-other", "wi-other")):
                state.create_mvp(mvp_id=mvp_id, project_id=project_id, objective="Previous milestone")
                state.create_work_item(work_item_id=task_id, mvp_id=mvp_id, title="Previous work")

            for task_id, execution_mark in (("wi-old", mark), ("wi-other", foreign_mark)):
                runtime.execution_store.create(
                    execution_id=task_id, task_id=task_id, worker_id="alice", provider="anthropic",
                    backend="claude_code", model="sonnet", role="developer", execution_mark=execution_mark,
                )
            runtime.validation_store.record_execution_mark("foreign", foreign_mark)

        with ExitStack() as processes:
            def sleeper(env):
                process = subprocess.Popen(["sleep", "60"], env=env, start_new_session=True)
                processes.callback(process.wait, timeout=5)
                processes.callback(process.kill)
                return process

            marked = sleeper({"RALPH_EXECUTION_MARK": mark})
            foreign = sleeper({"RALPH_EXECUTION_MARK": foreign_mark})
            unmarked = sleeper({})
            engine.status()
            engine.validate()
            assert marked.poll() is None
            assert engine.run().all_terminal
            assert foreign.poll() is None
            assert unmarked.poll() is None
            assert "terminated 1 leftover process(es) from a previous execution of this project" in caplog.text
            assert f"{marked.pid} sleep" in caplog.text

    def test_run_refuses_while_an_older_run_holds_a_shared_lock(self, tmp_path: Path) -> None:
        from orchestrator.delivery_reconciliation import project_lock

        engine = OrchestratorEngine.open(
            str(_write_config(tmp_path)), provider_adapters={"anthropic": _NeverCalledAdapter()},
            subprocess_runner=_ScriptedRalphRunner([]),
        )
        with project_lock(tmp_path / "state", exclusive=False):
            with pytest.raises(EngineError, match="another run or reconciliation"):
                engine.run()

    @pytest.mark.parametrize("inspection_fails", [False, True])
    def test_run_refuses_to_launch_when_recovery_cannot_finish(self, tmp_path: Path, monkeypatch, inspection_fails):
        from orchestrator import engine as engine_module
        from orchestrator.project_runtime import ProjectRuntime

        config_path = _write_config(tmp_path)
        adapter = _FakeAdapter()
        with ProjectRuntime.open(ProjectConfig.load(config_path), provider_adapters={"anthropic": adapter}) as runtime:
            runtime.bootstrap()
            runtime.validation_store.record_execution_mark("demo", "leftover")

        async def incomplete_sweep(marks, grace):
            assert marks == ["leftover"]
            if inspection_fails:
                raise OSError("/proc unavailable")
            return [], ["42 sleep"]

        monkeypatch.setattr(engine_module, "_sweep_marked_processes", incomplete_sweep)
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": adapter}, subprocess_runner=_ScriptedRalphRunner([]),
        )
        message = "could not inspect marked processes" if inspection_fails else "still alive after cleanup: 42 sleep"
        with pytest.raises(EngineError, match=message):
            engine.run()
        assert adapter.probe_calls == 0

    @pytest.mark.parametrize("mode", ["workitem", "campaign"])
    def test_run_recovers_a_real_qa_command_after_sigkill(self, tmp_path: Path, caplog, mode: str) -> None:
        config_path = _write_config(tmp_path)
        state_dir = tmp_path / "state"
        pidfile = tmp_path / "qa.pid"
        qa_code = (
            "import os, pathlib, sys, time\n"
            "pidfile = pathlib.Path(sys.argv[1])\n"
            "pending = pidfile.with_suffix('.tmp')\n"
            "pending.write_text(str(os.getpid()), encoding='ascii')\n"
            "pending.replace(pidfile)\n"
            "time.sleep(30)\n"
        )
        controller_code = dedent("""
            import asyncio, sys
            from contextlib import closing
            from pathlib import Path
            from orchestrator.campaign import run_campaign
            from orchestrator.delivery_reconciliation import project_lock
            from orchestrator.project_runtime import STORE_FILENAMES
            from orchestrator.validation import DeliveryStage, QualityGateRunner, ValidationCommand, ValidationKind, ValidationStore

            state, workspace, pidfile = map(Path, sys.argv[1:4])
            mode, qa_code = sys.argv[4:]
            command = ValidationCommand('crash-test', ValidationKind.UNIT_TEST, (sys.executable, '-c', qa_code, str(pidfile)))
            with project_lock(state, exclusive=True), closing(ValidationStore(state / STORE_FILENAMES['validation'])) as store:
                if mode == 'workitem':
                    store.set_project_commands('demo', [command])
                    runner = QualityGateRunner(store, tmp_base=state / 'tmp')
                    asyncio.run(runner.run_gate(project_id='demo', cwd=workspace))
                else:
                    asyncio.run(run_campaign(
                        store, project_id='demo', mvp_id='mvp-1', stage=DeliveryStage.RELEASE,
                        commands=[command], workspace=workspace, head_sha='HEAD', tmp_base=state / 'tmp',
                    ))
        """)
        runner = _ScriptedRalphRunner([
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ])
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter()}, subprocess_runner=runner,
        )
        with subprocess.Popen([
            sys.executable, "-c", controller_code, str(state_dir), str(tmp_path / "proj"), str(pidfile), mode, qa_code,
        ]) as controller:
            try:
                deadline = time.monotonic() + 10
                while not pidfile.exists():
                    assert controller.poll() is None
                    assert time.monotonic() < deadline, "QA command did not start"
                    time.sleep(0.01)
                pid = int(pidfile.read_text(encoding="ascii"))
                fd = os.pidfd_open(pid)
                try:
                    poller = select.poll()
                    poller.register(fd, select.POLLIN)
                    controller.kill()
                    assert controller.wait(timeout=5) == -signal.SIGKILL
                    assert not poller.poll(0)
                    assert engine.run().all_terminal
                    assert poller.poll(0), "QA command survived the next run"
                    assert f"{pid} " in caplog.text
                finally:
                    with suppress(ProcessLookupError):
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                    os.close(fd)
            finally:
                controller.kill()

    @pytest.mark.parametrize("legacy", [False, True])
    def test_refused_merge_is_readable_then_resumed_by_the_next_run(self, tmp_path: Path, monkeypatch, legacy) -> None:
        from orchestrator.git_governance import DirtyWorkingTreeError, GitGovernanceService
        from orchestrator.project_state import ProjectStateStore

        real_merge = GitGovernanceService.merge

        def refuse(self, *a, **k):
            raise DirtyWorkingTreeError(["__pycache__/x.pyc"])

        monkeypatch.setattr(GitGovernanceService, "merge", refuse)
        if legacy:
            monkeypatch.setattr(
                ProjectStateStore, "mark_work_item_integration_pending", ProjectStateStore.mark_work_item_completed,
            )
        config_path = _write_config(tmp_path)
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )
        with pytest.raises(EngineError, match=r"merge is pending.*__pycache__/x\.pyc.*run again") as excinfo:
            engine.run()
        assert isinstance(excinfo.value.__cause__.__cause__, DirtyWorkingTreeError)
        assert engine.status().work_items[0].status == "integration_pending"
        pending = engine.run(max_cycles=0)
        assert not pending.all_terminal
        assert pending.work_items[0].status == "integration_pending"

        monkeypatch.setattr(GitGovernanceService, "merge", real_merge)
        second_runner = _ScriptedRalphRunner([])
        seen: list[EngineEvent] = []
        result = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=second_runner,
        ).run(on_event=seen.append)

        assert [e.kind for e in seen] == ["git.merge_ready", "git.merge_completed", "work_item.completed"]
        assert seen[1].payload == {"tag": "feature/wi-1/done"}
        assert result.all_terminal is True
        assert result.work_items[0].status == "completed"
        assert len(second_runner.calls) == 0

    def test_base_diverged_before_eligibility_never_completes_work_item(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        repo = tmp_path / "proj"
        base = subprocess.check_output(["git", "rev-parse", "main"], cwd=repo, text=True).strip()
        diverged = subprocess.check_output([
            "git", "-c", "user.name=E2E", "-c", "user.email=e2e@example.invalid", "commit-tree",
            "main^{tree}", "-p", base, "-m", "Concurrent base update",
        ], cwd=repo, text=True).strip()
        runner = _ScriptedRalphRunner([
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ])
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter()}, subprocess_runner=runner,
        )
        seen = []

        def on_event(event):
            seen.append(event.kind)
            if event.kind == "qa.pass":
                subprocess.run(["git", "update-ref", "refs/heads/main", diverged, base], cwd=repo, check=True)

        with pytest.raises(EngineError, match="base branch has diverged"):
            engine.run(max_cycles=1, on_event=on_event)

        (item,) = engine.status().work_items
        assert item.status == "integration_pending"
        assert "base branch advanced incompatibly" in item.blocked_reason
        assert seen[-1] == "git.merge_blocked"
        assert not {"work_item.completed", "git.merge_completed"} & set(seen)
        assert len(runner.calls) == 2
        assert subprocess.check_output(["git", "rev-parse", "main"], cwd=repo, text=True).strip() == diverged
        assert not subprocess.check_output(["git", "tag", "--list"], cwd=repo, text=True)

        with pytest.raises(EngineError, match="base branch advanced incompatibly"):
            engine.run()
        assert len(runner.calls) == 2

    @pytest.mark.parametrize("checkpoint", ["qa_saved", "git_fast_forwarded", "merge_tagged"])
    def test_resume_interrupted_delivery(self, tmp_path: Path, monkeypatch, checkpoint) -> None:
        from orchestrator.git_governance import GitWorkItemStore
        from orchestrator.project_runtime import STORE_FILENAMES
        from orchestrator.project_state import ProjectStateStore

        runner = _ScriptedRalphRunner([
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ])
        engine = OrchestratorEngine.open(
            str(_write_config(tmp_path)), provider_adapters={"anthropic": _FakeAdapter()}, subprocess_runner=runner,
        )
        def stop(*args):
            raise KeyboardInterrupt

        update_git = GitWorkItemStore._update

        def stop_before_merge_record(store, work_item_id, *, event, **fields):
            if event[0] == "merged":
                raise KeyboardInterrupt
            return update_git(store, work_item_id, event=event, **fields)

        with monkeypatch.context() as interrupted:
            if checkpoint == "qa_saved":
                interrupted.setattr(ProjectStateStore, "mark_work_item_integration_pending", stop)
            elif checkpoint == "git_fast_forwarded":
                interrupted.setattr(GitWorkItemStore, "_update", stop_before_merge_record)
            else:
                interrupted.setattr(ProjectStateStore, "mark_work_item_completed", stop)
            with pytest.raises(KeyboardInterrupt):
                engine.run()

        public_status = engine.status().work_items[0].status
        assert public_status == ("running" if checkpoint == "qa_saved" else "integration_pending")
        if checkpoint == "git_fast_forwarded":
            store = GitWorkItemStore(tmp_path / "state" / STORE_FILENAMES["git_governance"], read_only=True)
            try:
                assert store.get("wi-1").status.value == "merge_ready"
            finally:
                store.close()
        seen = []
        result = engine.run(on_event=seen.append)
        assert result.work_items[0].status == "completed"
        assert [event.kind for event in seen][-2:] == ["git.merge_completed", "work_item.completed"]
        assert all(event.kind.startswith(("git.", "work_item.completed")) for event in seen)
        assert len(runner.calls) == 2

    def test_run_reports_waiting_when_no_provider_available(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=False)},
        )
        with pytest.raises(Exception):
            # No eligible worker and no diagnosable reset -> NoEligibleWorkerError
            # propagates, exactly like the underlying MVPManager/CLI behavior.
            engine.run()


class TestThreadInterrupt:
    """``run(interrupt=...)`` gives a caller running the engine off the
    main thread (where Ctrl+C never reaches ``asyncio.run()``) the same
    graceful interruption as a real Ctrl+C."""

    def test_interrupt_set_from_another_thread_cancels_dev_a_like_ctrl_c(self, tmp_path: Path) -> None:
        import threading

        started = threading.Event()

        class BlockingRunner:
            calls = 0

            async def __call__(self, args, cwd, timeout, *, on_output=None):
                BlockingRunner.calls += 1
                started.set()
                await asyncio.sleep(30)
                raise AssertionError("the blocked worker must be cancelled, never complete")

        engine = OrchestratorEngine.open(
            str(_write_config(tmp_path)),
            provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=BlockingRunner(),
        )
        interrupt = threading.Event()
        seen: list = []
        outcome: dict = {}

        def drive() -> None:
            try:
                engine.run(on_event=seen.append, interrupt=interrupt)
            except BaseException as exc:  # noqa: BLE001 - the outcome under test
                outcome["exc"] = exc

        thread = threading.Thread(target=drive)
        thread.start()
        assert started.wait(10)
        interrupt.set()
        thread.join(10)

        assert not thread.is_alive()
        assert isinstance(outcome.get("exc"), KeyboardInterrupt)
        assert BlockingRunner.calls == 1
        kinds = [e.kind for e in seen]
        assert kinds[-3:] == ["run.interruption_requested", "dev_a.interrupted", "run.interrupted"]
        assert not any(k.startswith("qa.") or k.endswith(".completed") for k in kinds)

    def test_interrupt_already_set_starts_no_cycle(self, tmp_path: Path) -> None:
        import threading

        runner = _ScriptedRalphRunner([])
        engine = OrchestratorEngine.open(
            str(_write_config(tmp_path)),
            provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )
        interrupt = threading.Event()
        interrupt.set()
        with pytest.raises(KeyboardInterrupt):
            engine.run(interrupt=interrupt)
        assert runner.calls == []


class TestOnEvent:
    """P18-01: the optional, synchronous ``on_event`` live channel.

    ``RunResult``/``RunResult.events`` must stay byte-for-byte identical
    to pre-P18 behavior in every scenario here — ``on_event`` is a
    strictly additive, live delivery channel, never a replacement.
    """

    def test_on_event_none_is_byte_for_byte_the_pre_p18_behavior(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )
        result = engine.run()  # on_event omitted entirely, exactly like every pre-P18 caller
        assert result.all_terminal is True
        assert result.reached_max_cycles is False
        assert result.work_items[0].status == "completed"
        assert [e.kind for e in result.events] == ["work_item.completed"]

    def test_on_event_receives_started_live_before_run_returns_and_events_unchanged(
        self, tmp_path: Path,
    ) -> None:
        config_path = _write_config(tmp_path)
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )
        seen: list[EngineEvent] = []
        result = engine.run(on_event=seen.append)

        # Live channel: work_item.started fires first (P18-01), the
        # historical work_item.completed fires last (real emission
        # order) - fine-grained DEV/QA/Git events in between are P18-02's
        # own scope, asserted in detail elsewhere.
        kinds = [e.kind for e in seen]
        assert kinds[0] == "work_item.started"
        assert kinds[-1] == "work_item.completed"
        for event in seen:
            assert event.project_id == "demo"
            assert event.mvp_id == "mvp-1"
            assert event.work_item_id == "wi-1"

        # RunResult.events is untouched by on_event: still only the one
        # coarse historical event, never the fine "started" one.
        assert [e.kind for e in result.events] == ["work_item.completed"]
        assert result.events == (seen[-1],)

    def test_on_event_exception_propagates_immediately_before_any_development_runs(
        self, tmp_path: Path,
    ) -> None:
        config_path = _write_config(tmp_path)
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )

        class _Boom(RuntimeError):
            pass

        def _raise(event: EngineEvent) -> None:
            raise _Boom(f"frontend callback failure on {event.kind}")

        with pytest.raises(_Boom):
            engine.run(on_event=_raise)

        # The callback raised on the very first event (work_item.started,
        # before DEV A ever ran) -> no development execution was ever
        # launched, and the exception was never swallowed/converted.
        assert runner.calls == []

    def test_on_event_deterministic_order_across_two_cycles(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )
        seen: list[EngineEvent] = []
        engine.run(on_event=seen.append)
        # A single WorkItem, one fresh attempt: exactly the real order the
        # facts occurred in, never reordered/batched.
        kinds = [e.kind for e in seen]
        assert kinds.index("work_item.started") < kinds.index("work_item.completed")

    def test_on_event_receives_recovery_required_for_an_orphaned_execution(
        self, tmp_path: Path,
    ) -> None:
        """A WorkItem left RUNNING behind an orphaned execution (e.g. a
        crashed prior process — the exact scenario ``RecoveryCoordinator``
        already reconciles, see ``test_recovery.py``) must surface
        ``work_item.recovery_required`` live, before the resumed attempt's
        own events."""
        from orchestrator.project_runtime import ProjectRuntime

        config_path = _write_config(tmp_path)
        config = ProjectConfig.load(config_path)

        with ProjectRuntime.open(
            config, clock=lambda: UTC_T0, provider_adapters={"anthropic": _FakeAdapter()},
        ) as rt:
            rt.bootstrap()
            rt.project_store.refresh_readiness("mvp-1")
            rt.project_store.mark_mvp_running("mvp-1")
            rt.project_store.mark_work_item_running("wi-1")
            rt.execution_store.create(
                execution_id="orphan-exec-1", task_id="wi-1", worker_id="alice",
                provider="anthropic", backend="claude_code", model="sonnet", role="developer",
                started_at=UTC_T0,
            )  # never finalized — simulates a crashed prior process

        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=runner,
        )
        seen: list[EngineEvent] = []
        result = engine.run(on_event=seen.append)

        assert [e.kind for e in seen][:2] == ["work_item.recovery_required", "work_item.started"]
        assert seen[0].work_item_id == "wi-1"
        assert seen[0].project_id == "demo"
        assert seen[0].mvp_id == "mvp-1"
        # RunResult.events (the coarse historical tuple) is unaffected by
        # this new live-only event: still only the terminal outcome.
        assert [e.kind for e in result.events] == ["work_item.completed"]


class TestEngineEventLayering:
    """P18-01: EngineEvent lives in a neutral module so MVPManager never
    has to import the orchestrator.engine façade to construct one."""

    def test_engine_event_historical_import_path_still_works(self) -> None:
        from orchestrator.engine import EngineEvent as FromEngine
        from orchestrator.engine_events import EngineEvent as FromNeutralModule

        assert FromEngine is FromNeutralModule  # exactly one public type, never two

    def test_mvp_manager_does_not_import_the_engine_facade(self) -> None:
        import ast
        from pathlib import Path

        import orchestrator.mvp_manager as mvp_manager_module

        source = Path(mvp_manager_module.__file__).read_text()
        tree = ast.parse(source)
        imported_modules = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        }
        assert "orchestrator.engine" not in imported_modules
        assert "orchestrator.engine_events" in imported_modules


class TestWorkerRegistryInjection:
    """Engine/library boundary: a caller-constructed ``WorkerRegistry`` can
    be injected directly into ``OrchestratorEngine``, entirely independent
    of any ``workers.registry`` path in ``aido.yaml`` — see
    ``project_config.py``'s module docstring."""

    def test_injected_registry_is_used_without_a_workers_section(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path, include_workers_section=False)
        assert not (tmp_path / "workers.yaml").exists()
        engine = OrchestratorEngine.open(
            str(config_path), worker_registry=_worker_registry("alice", "bob"),
            provider_adapters={"anthropic": _NeverCalledAdapter()},
        )
        workers = engine.workers()
        assert {w.worker_id for w in workers} == {"alice", "bob"}

    def test_injected_registry_reaches_validate_and_probe(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path, include_workers_section=False)
        engine = OrchestratorEngine.open(
            str(config_path), worker_registry=_worker_registry("alice"),
            provider_adapters={"anthropic": _FakeAdapter(available=True)},
        )
        snapshot = engine.validate()
        assert snapshot.enabled_worker_count == 1
        assert snapshot.providers == ("anthropic",)
        probes = engine.probe_workers()
        assert [p.provider for p in probes] == ["anthropic"]

    def test_project_without_workers_section_is_independent_of_any_registry_path(
        self, tmp_path: Path,
    ) -> None:
        config_path = _write_config(tmp_path, include_workers_section=False)
        config = ProjectConfig.load(config_path)
        assert config.workers_registry_path is None
        with pytest.raises(NoWorkerRegistryConfiguredError):
            config.load_worker_registry()

    def test_engine_without_injection_and_without_workers_section_fails_closed(
        self, tmp_path: Path,
    ) -> None:
        config_path = _write_config(tmp_path, include_workers_section=False)
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={})
        with pytest.raises(EngineConfigError):
            engine.workers()

    def test_legacy_workers_section_still_works_when_no_registry_is_injected(
        self, tmp_path: Path,
    ) -> None:
        config_path = _write_config(tmp_path)  # includes workers: registry: workers.yaml
        engine = OrchestratorEngine.open(str(config_path), provider_adapters={"anthropic": _NeverCalledAdapter()})
        assert {w.worker_id for w in engine.workers()} == {"alice", "bob"}

    def test_two_projects_share_one_injected_registry(self, tmp_path: Path) -> None:
        registry = _worker_registry("alice")
        config_a = _write_config(
            tmp_path / "a", project_id="proj-a", state_dir="state", include_workers_section=False,
        )
        config_b = _write_config(
            tmp_path / "b", project_id="proj-b", state_dir="state", include_workers_section=False,
        )
        engine_a = OrchestratorEngine.open(
            str(config_a), worker_registry=registry, provider_adapters={"anthropic": _NeverCalledAdapter()},
        )
        engine_b = OrchestratorEngine.open(
            str(config_b), worker_registry=registry, provider_adapters={"anthropic": _NeverCalledAdapter()},
        )
        assert engine_a.validate().project_id == "proj-a"
        assert engine_b.validate().project_id == "proj-b"
        assert {w.worker_id for w in engine_a.workers()} == {"alice"}
        assert {w.worker_id for w in engine_b.workers()} == {"alice"}

    def test_run_completes_workitem_flow_using_only_an_injected_registry(self, tmp_path: Path) -> None:
        """Selection is unchanged end to end: DEV A != DEV B still holds
        with two injected workers, and no workers.yaml is ever written or
        read — the exact same WorkItem Flow WorkerSelector already runs,
        never a second, façade-reimplemented selection."""
        config_path = _write_config(tmp_path, include_workers_section=False)
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine.open(
            str(config_path), worker_registry=_worker_registry("alice", "bob"),
            provider_adapters={"anthropic": _FakeAdapter(available=True)}, subprocess_runner=runner,
        )
        result = engine.run()
        assert result.all_terminal is True
        assert result.work_items[0].status == "completed"
        assert not (tmp_path / "workers.yaml").exists()


class TestEngineLibraryBoundaryIntegration:
    """§11: one offline integration test proving a caller can build its
    own WorkerRegistry + its own typed project plan (``ProjectConfig``'s
    own plain constructor — never a second, parallel "plan" type, REUSE
    FIRST) and open a valid OrchestratorEngine runtime from them, without
    ``aido.yaml``/``workers.yaml`` ever being read from disk."""

    def test_registry_and_plan_built_entirely_in_python_produce_a_valid_runtime(
        self, tmp_path: Path,
    ) -> None:
        workspace = tmp_path / "proj"
        _init_git_repo(workspace)
        state_dir = tmp_path / "state"

        config = ProjectConfig(
            schema_version=1,
            project=ProjectIdentity(id="demo", name="Demo", workspace=workspace, state_dir=state_dir),
            execution=ExecutionConfig(permission_mode=ExecutionPermissionMode.STANDARD),
            git=GitConfig(base_branch="main"),
            mvp=MVPConfig(id="mvp-1", objective="Ship it", acceptance_criteria=()),
            work_items=(
                WorkItemConfig(
                    id="wi-1", title="Do the thing", required_capabilities=("development",),
                    dependencies=(), acceptance_criteria=(),
                ),
            ),
            qa_commands=(
                ValidationCommand(
                    validation_id="qa-1", kind=ValidationKind.UNIT_TEST,
                    argv=(sys.executable, "-c", "pass"), timeout_seconds=300.0, required=True,
                ),
            ),
            source_path=tmp_path / "in-memory-plan",
        )
        assert config.workers_registry_path is None

        registry = _worker_registry("alice", "bob")
        runner = _ScriptedRalphRunner(
            [
                {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
                {"topic": "work.completed"},
            ]
        )
        engine = OrchestratorEngine(
            config, worker_registry=registry,
            provider_adapters={"anthropic": _FakeAdapter(available=True)}, subprocess_runner=runner,
        )

        snapshot = engine.validate()
        assert snapshot.project_id == "demo"
        assert snapshot.enabled_worker_count == 2

        result = engine.run()
        assert result.all_terminal is True
        assert result.work_items[0].status == "completed"
        assert not (tmp_path / "workers.yaml").exists()
        assert not (tmp_path / "aido.yaml").exists()


class TestDevBudgetWiring:
    """The project's DEV budget reaches DEV A and DEV B, and nothing else."""

    @pytest.mark.parametrize("budget, expected", [
        (None, (900, 300, 2)),
        ("{timeout_seconds: 1500, extension_seconds: 300}", (1500, 300, 2)),
        ("{max_extensions: 0}", (900, 300, 0)),
    ])
    def test_budget_and_deadline_events(self, tmp_path: Path, monkeypatch, budget, expected) -> None:
        path = _write_config(tmp_path)
        if budget is not None:
            path.write_text(path.read_text().replace("execution:\n", f"execution:\n  dev_budget: {budget}\n", 1))
        requests = []
        execute = RalphExecutionEngine.execute

        async def spy(self, request):
            requests.append(request)
            request.deadline_observer("deadline_extended", {"extensions": 1})
            return await execute(self, request)

        monkeypatch.setattr(RalphExecutionEngine, "execute", spy)
        engine = OrchestratorEngine.open(
            str(path), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=_two_step_runner(),
        )
        assert engine.validate().dev_budget.startswith(f"{expected[0]}s")
        events = []
        engine.run(on_event=events.append)

        assert [(r.timeout_seconds, r.extension_seconds, r.max_extensions) for r in requests] == [expected] * 2
        extended = [e for e in events if e.kind == "execution.deadline_extended"]
        assert [(e.phase, e.payload) for e in extended] == [
            ("dev_a", {"extensions": 1}), ("dev_b", {"extensions": 1}),
        ]


def _claude_ndjson(text: str) -> str:
    """One public assistant text record, as a Claude worker emits it."""
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": text.rstrip("\n")}]}}) + "\n"


class _StreamingRalphRunner(_ScriptedRalphRunner):
    """Same as ``_ScriptedRalphRunner`` but opts into progressive
    observation (``on_output``) and replays scripted ``output`` chunks."""

    async def __call__(self, args, cwd, timeout, *, on_output=None, on_heartbeat=None):
        for item in self._steps[0].get("output", ()):
            if item[0] == "heartbeat":
                on_heartbeat(item[1])
            elif item[0] == "stdout":
                # Scripted plain text stands for one public Claude text block.
                on_output("stdout", _claude_ndjson(item[1]))
            else:
                on_output(*item)
        return await super().__call__(args, cwd, timeout)


_MAX_ITERATIONS_TERMINATE = (
    "## Reason\nmax_iterations\n\n## Status\nLoop stopped.\n\n"
    "## Summary\n- Iterations: 5\n- Duration: 1m\n- Exit code: 2"
)


def _open_engine(tmp_path: Path, steps: list[dict]) -> OrchestratorEngine:
    return OrchestratorEngine.open(
        str(_write_config(tmp_path)), provider_adapters={"anthropic": _FakeAdapter(available=True)},
        subprocess_runner=_StreamingRalphRunner(steps),
    )


class TestExecutionOutputAndDiagnostics:
    """P21-02: ``execution.output`` live events and typed failure diagnostics."""

    def test_execution_output_reaches_on_event_with_real_identity(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "work.completed", "mutate": _commit_action("f.py", "x = 1\n", "DEV A"),
             "output": [("stdout", "hello\n"), ("stderr", "warn\n")]},
            {"topic": "work.completed"},
        ])
        seen: list[EngineEvent] = []
        result = engine.run(on_event=seen.append)

        outputs = [e for e in seen if e.kind == "execution.output"]
        # Claude stderr is never published (P21.1).
        assert [(e.payload["stream"], e.payload["text"]) for e in outputs] == [("stdout", "hello\n")]
        first = outputs[0]
        assert first.phase == "dev_a"
        assert first.execution_id is not None
        assert first.worker_display_name in {"Alice", "Bob"}
        assert (first.provider, first.backend) == ("anthropic", "claude_code")
        assert (first.profile_id, first.model) == ("standard", "sonnet")
        assert (first.project_id, first.mvp_id, first.work_item_id) == ("demo", "mvp-1", "wi-1")
        # Output comes between dev_a.started and dev_a.completed, and
        # never enters RunResult.events nor diagnostics on success.
        kinds = [e.kind for e in seen]
        assert kinds.index("dev_a.started") < kinds.index("execution.output") < kinds.index("dev_a.completed")
        assert all(e.kind != "execution.output" for e in result.events)
        assert result.diagnostics == ()

    def test_heartbeat_event_carries_identity_and_elapsed_only_then_output_resumes(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "work.completed", "mutate": _commit_action("f.py", "x = 1\n", "DEV A"),
             "output": [("heartbeat", 15.25), ("stdout", "back\n")]},
            {"topic": "work.completed"},
        ])
        seen: list[EngineEvent] = []
        result = engine.run(on_event=seen.append)

        live = [e for e in seen if e.kind.startswith("execution.")]
        assert [e.kind for e in live] == ["execution.heartbeat", "execution.output"]
        beat = live[0]
        assert beat.payload == {"elapsed_seconds": 15.25}
        assert beat.phase == "dev_a" and beat.execution_id is not None
        assert (beat.provider, beat.backend, beat.model) == ("anthropic", "claude_code", "sonnet")
        assert beat.execution_id == live[1].execution_id
        assert all(not e.kind.startswith("execution.") for e in result.events)
        assert result.work_items[0].status == "completed"

    def test_failing_heartbeat_callback_is_counted_not_fatal(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "loop.terminate", "payload": _MAX_ITERATIONS_TERMINATE, "exit_code": 2,
             "output": [("heartbeat", 1.0)]},
        ])

        def _on_event(event: EngineEvent) -> None:
            if event.kind == "execution.heartbeat":
                raise RuntimeError("renderer bug")

        (diag,) = engine.run(max_cycles=1, on_event=_on_event).diagnostics
        assert diag.output_delivery_failures == 1
        assert diag.business_verdict == "absent"

    def test_non_live_run_result_explains_max_iterations_failure(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "loop.terminate", "payload": _MAX_ITERATIONS_TERMINATE, "exit_code": 2,
             "stdout": _claude_ndjson("backend said something").encode(), "stderr": b"line 1\nraw stderr\n"},
        ])
        seen = []
        result = engine.run(max_cycles=1, on_event=lambda event: seen.append(event.kind))

        assert result.work_items[0].status == "recovery_required"
        assert "work_item.completed" not in seen and "git.merge_completed" not in seen
        (diag,) = result.diagnostics
        assert diag.phase == "dev_a"
        assert diag.business_verdict == "absent"
        assert diag.exit_code == 2
        assert diag.ralph_termination_reason == "max_iterations"
        assert diag.ralph_iterations == 5
        assert diag.last_output_stream == "stdout"
        assert diag.last_output == "backend said something"
        assert diag.summary == (
            "Ralph terminated with max_iterations after 5 iterations; "
            "no work.completed/work.failed event; exit_code=2."
        )
        assert "new governed WorkItem" in diag.next_action
        assert "provider" not in diag.summary.lower()
        assert (diag.model, diag.provider, diag.backend) == ("sonnet", "anthropic", "claude_code")

    def test_untrusted_termination_reason_never_enters_public_diagnostic(self, tmp_path: Path) -> None:
        sentinel = "PRIVATE_REASONING_SENTINEL"
        engine = _open_engine(tmp_path, [{
            "topic": "loop.terminate", "payload": f"## Reason\n{sentinel}\n\n- Iterations: 5",
            "exit_code": 2, "stderr": sentinel.encode(),
        }])
        (diag,) = engine.run(max_cycles=1).diagnostics
        assert diag.ralph_termination_reason is None
        assert sentinel not in repr(diag)

    def test_unknown_termination_payload_is_reported_as_unknown(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "loop.terminate", "payload": "garbled", "exit_code": 1},
        ])
        (diag,) = engine.run(max_cycles=1).diagnostics
        assert diag.ralph_termination_reason is None
        assert diag.business_verdict == "absent"
        assert diag.summary.startswith("Ralph termination reason unknown;")

    def test_timeout_diagnostic_retains_observed_output_without_live_callback(self, tmp_path: Path) -> None:
        from orchestrator.ralph_execution_engine import RalphTimeoutError

        class TimingOutRunner:
            async def __call__(self, args, cwd, timeout, *, on_output=None):
                on_output("stdout", _claude_ndjson("worker progress before timeout"))
                raise RalphTimeoutError("timed out")

        engine = OrchestratorEngine.open(
            str(_write_config(tmp_path)),
            provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=TimingOutRunner(),
        )
        (diag,) = engine.run(max_cycles=1).diagnostics
        assert diag.execution_status == "interrupted"
        assert diag.interruption_reason == "timeout"
        assert diag.business_verdict == "absent"
        assert diag.last_output == "worker progress before timeout"
        assert diag.last_output_stream == "stdout"

    def test_inactivity_has_distinct_public_event_and_diagnostic(self, tmp_path: Path) -> None:
        from orchestrator.ralph_execution_engine import RalphInactivityError

        class InactiveRunner:
            async def __call__(self, args, cwd, timeout, *, on_output=None):
                on_output("stdout", _claude_ndjson("observed activity"))
                raise RalphInactivityError("inactive")

        engine = OrchestratorEngine.open(
            str(_write_config(tmp_path)),
            provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=InactiveRunner(),
        )
        seen: list[EngineEvent] = []
        (diag,) = engine.run(max_cycles=1, on_event=seen.append).diagnostics
        assert diag.interruption_reason == "inactivity"
        assert diag.business_verdict == "absent"
        assert diag.last_output == "observed activity"
        assert any(event.kind == "execution.inactivity" and event.payload == {"reason": "no_subprocess_output"} for event in seen)

    @pytest.mark.parametrize("produced_output", [False, True])
    def test_worker_pause_uses_subprocess_activity_before_public_filtering(
        self, tmp_path, runtime_worker_health_db, produced_output,
    ):
        from orchestrator.ralph_execution_engine import RalphInactivityError
        from orchestrator.stop_cause import StopCause
        from orchestrator.worker_health import WorkerHealth

        class InactiveRunner:
            async def __call__(self, args, cwd, timeout, *, on_output=None):
                raise RalphInactivityError("inactive", produced_output=produced_output)

        health = WorkerHealth(runtime_worker_health_db)
        try:
            for item in ("demo/wi-a", "demo/wi-b"):
                health.record_failure("alice", item, StopCause.TECHNICAL_ERROR)
            engine = OrchestratorEngine.open(
                str(_write_config(tmp_path)),
                provider_adapters={"anthropic": _FakeAdapter()},
                subprocess_runner=InactiveRunner(),
            )
            events = []
            engine.run(max_cycles=1, on_event=events.append)

            pauses = [event for event in events if event.kind == "worker.paused"]
            assert health.pause_state("alice").paused is not produced_output
            if produced_output:
                assert not pauses
            else:
                [pause] = pauses
                assert pause.payload["cause"] == "inactivity"
                assert pause.payload["work_item"] == "demo/wi-1"
        finally:
            health.close()

    def test_explicit_work_failed_keeps_business_verdict_failed(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [{"topic": "work.failed", "exit_code": 0}])
        (diag,) = engine.run(max_cycles=1).diagnostics
        assert diag.business_verdict == "failed"
        assert diag.exit_code == 0

    def test_failing_output_callback_never_kills_worker(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "work.completed", "mutate": _commit_action("f.py", "x = 1\n", "DEV A"),
             "output": [("stdout", "a\n"), ("stdout", "b\n")]},
            {"topic": "work.completed"},
        ])
        seen: list[str] = []

        def _on_event(event: EngineEvent) -> None:
            seen.append(event.kind)
            if event.kind == "execution.output":
                raise RuntimeError("renderer bug")

        result = engine.run(max_cycles=1, on_event=_on_event)
        assert result.work_items[0].status == "completed"
        assert seen.count("execution.output") == 2

    def test_failing_output_callback_is_counted_in_diagnostic_not_blamed(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "loop.terminate", "payload": _MAX_ITERATIONS_TERMINATE, "exit_code": 2,
             "output": [("stdout", "a\n")]},
        ])

        def _on_event(event: EngineEvent) -> None:
            if event.kind == "execution.output":
                raise RuntimeError("renderer bug")

        (diag,) = engine.run(max_cycles=1, on_event=_on_event).diagnostics
        assert diag.output_delivery_failures == 1
        # Type name only: an exception message may echo output text.
        assert diag.last_output_delivery_error == "RuntimeError"
        assert diag.business_verdict == "absent"

    def test_transition_callback_exception_still_propagates(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [{"topic": "work.completed"}])

        def _on_event(event: EngineEvent) -> None:
            if event.kind == "dev_a.started":
                raise RuntimeError("transition renderer bug")

        with pytest.raises(RuntimeError, match="transition renderer bug"):
            engine.run(max_cycles=1, on_event=_on_event)


class TestBoundedLiveOutput:
    """P21-04: bounded public ``execution.output`` flow, single truncation signal."""

    @staticmethod
    def _steps(output: list, *, topic: str = "work.completed", **extra) -> list[dict]:
        return [
            {"topic": topic, "mutate": _commit_action("f.py", "x = 1\n", "DEV A"), "output": output, **extra},
            {"topic": "work.completed"},
        ]

    def test_normal_flow_is_untouched(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, self._steps([("stdout", f"l{i}\n") for i in range(50)]))
        seen: list[EngineEvent] = []
        engine.run(max_cycles=1, on_event=seen.append)
        assert sum(e.kind == "execution.output" for e in seen) == 50
        assert all(e.kind != "execution.output_truncated" for e in seen)

    def test_event_burst_is_truncated_once(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, self._steps([("stdout", "x\n")] * 300))
        seen: list[EngineEvent] = []
        result = engine.run(max_cycles=1, on_event=seen.append)
        assert result.work_items[0].status == "completed"
        assert sum(e.kind == "execution.output" for e in seen) == 100
        (signal,) = [e for e in seen if e.kind == "execution.output_truncated"]
        assert signal.payload == {"reason": "max_event_rate", "delivered_events": 100, "delivered_chars": 200}
        assert signal.phase == "dev_a" and signal.execution_id is not None
        kinds = [e.kind for e in seen]
        assert kinds.index("execution.output_truncated") < kinds.index("dev_a.completed")

    def test_total_event_budget_is_shared_across_streams(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from orchestrator import mvp_manager

        # Keep the rate gate out of this case so the lifetime event gate is exercised.
        monkeypatch.setattr(mvp_manager, "_MAX_LIVE_OUTPUT_EVENTS_PER_SECOND", 1_000)
        output = [("stdout", "x") for i in range(502)]
        engine = _open_engine(tmp_path, self._steps(output))
        seen: list[EngineEvent] = []
        assert engine.run(max_cycles=1, on_event=seen.append).work_items[0].status == "completed"
        delivered = [e for e in seen if e.kind == "execution.output"]
        assert len(delivered) == 500
        assert {e.payload["stream"] for e in delivered} == {"stdout"}
        (signal,) = [e for e in seen if e.kind == "execution.output_truncated"]
        assert signal.payload == {"reason": "max_events", "delivered_events": 500, "delivered_chars": 1000}

    def test_volume_overflow_cuts_at_char_budget_with_single_signal(self, tmp_path: Path) -> None:
        big = "y" * 30_000
        engine = _open_engine(tmp_path, self._steps([("stdout", big)] * 4 + [("stdout", "tail\n")]))
        seen: list[EngineEvent] = []
        engine.run(max_cycles=1, on_event=seen.append)
        outputs = [e.payload["text"] for e in seen if e.kind == "execution.output"]
        assert sum(map(len, outputs)) == 64_000
        signals = [e for e in seen if e.kind == "execution.output_truncated"]
        assert len(signals) == 1 and signals[0].payload["reason"] == "max_chars"

    def test_timeout_diagnostic_keeps_last_output_after_live_truncation(self, tmp_path: Path) -> None:
        from orchestrator.ralph_execution_engine import RalphTimeoutError

        class NoisyTimeoutRunner:
            async def __call__(self, args, cwd, timeout, *, on_output=None):
                for _ in range(300):
                    on_output("stdout", _claude_ndjson("noise"))
                on_output("stdout", _claude_ndjson("final words"))
                raise RalphTimeoutError("timed out")

        engine = OrchestratorEngine.open(
            str(_write_config(tmp_path)), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=NoisyTimeoutRunner(),
        )
        seen: list[EngineEvent] = []
        (diag,) = engine.run(max_cycles=1, on_event=seen.append).diagnostics
        assert diag.execution_status == "interrupted"
        assert diag.last_output.endswith("noise\nfinal words") and diag.last_output_stream == "stdout"
        assert sum(e.kind == "execution.output_truncated" for e in seen) == 1
        assert all("final words" not in e.payload.get("text", "") for e in seen if e.kind == "execution.output")

    def test_final_capture_survives_live_truncation(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "work.failed", "output": [("stdout", "noise\n")] * 101 +
             [("stdout", "late diagnostic\n")], "stdout": _claude_ndjson("late diagnostic").encode()},
        ])
        seen: list[EngineEvent] = []
        result = engine.run(on_event=seen.append)
        (diag,) = result.diagnostics
        assert diag.last_output == "late diagnostic"
        assert diag.last_output_stream == "stdout"
        assert sum(e.kind == "execution.output_truncated" for e in seen) == 1
        assert all(e.payload.get("text") != "late diagnostic\n" for e in seen if e.kind == "execution.output")

    def test_failing_callback_on_truncation_signal_is_not_fatal(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, self._steps([("stdout", "x\n")] * 150))

        def _on_event(event: EngineEvent) -> None:
            if event.kind == "execution.output_truncated":
                raise RuntimeError("renderer bug")

        assert engine.run(on_event=_on_event).work_items[0].status == "completed"


class TestReopenFailedWorkItem:
    """Hotfix #58 — the only supported way out of a terminal FAILED."""

    def test_reopen_audits_then_next_run_resumes_with_a_new_execution(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "work.failed", "exit_code": 0},  # authentic failure: stays FAILED
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ])
        first = engine.run(max_cycles=1)
        assert first.work_items[0].status == "failed"

        snapshot = engine.reopen_work_item("wi-1", reason="reviewed: environment issue, not the code")
        assert snapshot.status == "recovery_required"

        result = engine.run()
        assert result.work_items[0].status == "completed"

    def test_reopen_of_a_non_failed_item_is_an_engine_error(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [{"topic": "work.completed"}])

        with pytest.raises(EngineError):
            engine.reopen_work_item("wi-1", reason="nothing failed")

    def test_audited_dev_b_recovery_requires_confirmation_and_exact_sha(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [])
        with pytest.raises(EngineError, match="confirmation"):
            engine.recover_failed_dev_b("wi-1", confirmed=False, reason="approved", approved_dev_a_sha="a" * 40)
        with pytest.raises(EngineError, match="reason"):
            engine.recover_failed_dev_b("wi-1", confirmed=True, reason="  ", approved_dev_a_sha="a" * 40)
        with pytest.raises(EngineError, match="exact lowercase Git SHA"):
            engine.recover_failed_dev_b("wi-1", confirmed=True, reason="approved", approved_dev_a_sha="not-a-sha")

    def _failed_dev_b(self, tmp_path: Path) -> tuple[OrchestratorEngine, str]:
        engine = _open_engine(tmp_path, [
            {"topic": "work.completed", "mutate": _commit_action("a.py", "a = 1\n", "DEV A")},
            {"topic": "work.failed", "exit_code": 1,
             "mutate": _commit_action("b.py", "b = 1\n", "failed DEV B")},
            {"topic": "work.completed"},
        ])
        assert engine.run().work_items[0].status == "failed"
        ws = LocalGitWorkspace(tmp_path / "proj")
        return engine, ws.head_sha("work/wi-1")

    def test_recovers_real_failed_dev_b_and_preserves_every_execution(self, tmp_path: Path) -> None:
        engine, refused = self._failed_dev_b(tmp_path)
        ws = LocalGitWorkspace(tmp_path / "proj")
        approved = subprocess.run(
            ["git", "rev-parse", "work/wi-1~1"], cwd=tmp_path / "proj", check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        with sqlite3.connect(engine._config.project.state_dir / "executions.sqlite3") as db:
            before = db.execute("SELECT execution_id, status FROM executions ORDER BY started_at").fetchall()
            # A historical runner can lose only DEV B's after-SHA; the governed
            # Git record still proves the exact refused tip.
            db.execute("UPDATE executions SET git_sha_after = NULL WHERE status = 'failed'")
        result = engine.recover_failed_dev_b(
            "wi-1", confirmed=True, reason="operator audited the failed DEV B identity",
            approved_dev_a_sha=approved,
        )
        assert result.status == "recovery_required"
        assert ws.head_sha("work/wi-1") == approved
        ref = f"refs/aido/recovery/{hashlib.sha256(b'wi-1').hexdigest()}/{before[-1][0]}"
        assert ws.head_sha(ref) == refused
        with sqlite3.connect(engine._config.project.state_dir / "handoffs.sqlite3") as db:
            audit = db.execute(
                "SELECT execution_id, open_issues, git_sha_after FROM handoffs WHERE handoff_id = ?",
                (f"recovery-{before[-1][0]}",),
            ).fetchone()
        assert audit == (before[0][0], "audited DEV B recovery: operator audited the failed DEV B identity", approved)
        with sqlite3.connect(engine._config.project.state_dir / "executions.sqlite3") as db:
            assert db.execute("SELECT execution_id, status FROM executions ORDER BY started_at").fetchall() == before
        resumed = engine.run()
        assert resumed.work_items[0].status == "completed"
        with sqlite3.connect(engine._config.project.state_dir / "executions.sqlite3") as db:
            after = db.execute("SELECT status FROM executions ORDER BY started_at").fetchall()
        assert [status for (status,) in after] == ["succeeded", "failed", "succeeded"]

    def test_recovers_running_item_with_audited_failed_dev_b(self, tmp_path: Path, monkeypatch) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "work.completed", "mutate": _commit_action("a.py", "a = 1\n", "DEV A")},
            {"topic": "work.failed", "exit_code": 1,
             "mutate": _commit_action("b.py", "b = 1\n", "identity mismatch")},
            {"topic": "work.completed"},
        ])
        # Reconstruct the persisted crash window through the public store
        # transition boundary: execution and handoff persist, item stays RUNNING.
        monkeypatch.setattr(ProjectStateStore, "mark_work_item_failed", lambda self, wid: self.get_work_item(wid))
        result = engine.run()
        assert result.work_items[0].status == "running"
        ws = LocalGitWorkspace(tmp_path / "proj")
        refused = ws.head_sha("work/wi-1")
        approved = subprocess.run(
            ["git", "rev-parse", "work/wi-1~1"], cwd=tmp_path / "proj", check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        # Restore the governed identity through its typed store API, matching
        # the audited case where only the branch and failed execution know B's tip.
        from orchestrator.project_runtime import ProjectRuntime
        with ProjectRuntime.open(engine._config, provider_adapters={"anthropic": _FakeAdapter(available=True)}) as runtime:
            runtime.bootstrap()
            records = runtime.execution_store.list_for_task("wi-1")
            interrupted_at = records[0].started_at + (records[1].started_at - records[0].started_at) / 2
            runtime.execution_store.create(
                execution_id="historical-dev-b-interrupted", task_id="wi-1", worker_id="alice",
                provider="anthropic", backend="claude_code", model="sonnet", role="developer",
                started_at=interrupted_at,
            )
            runtime.execution_store.mark_interrupted(
                "historical-dev-b-interrupted", finished_at=interrupted_at,
            )
            runtime.git_store.update_head("wi-1", approved)
        with sqlite3.connect(engine._config.project.state_dir / "executions.sqlite3") as db:
            failed_id = db.execute("SELECT execution_id FROM executions WHERE status = 'failed'").fetchone()[0]
        # A RUNNING item at DEV A's SHA is not enough by itself: before the
        # recovery transaction starts, the branch must still prove DEV B's
        # refused commit. An already-restored branch is retryable only when
        # the matching recovery ref proves that the transaction started.
        subprocess.run(
            ["git", "reset", "--hard", approved], cwd=tmp_path / "proj", check=True,
            capture_output=True,
        )
        with pytest.raises(EngineError, match="failed DEV B refused SHA"):
            engine.recover_failed_dev_b(
                "wi-1", confirmed=True, reason="audited identity mismatch", approved_dev_a_sha=approved,
            )
        subprocess.run(
            ["git", "reset", "--hard", refused], cwd=tmp_path / "proj", check=True,
            capture_output=True,
        )
        snapshot = engine.recover_failed_dev_b(
            "wi-1", confirmed=True, reason="audited identity mismatch", approved_dev_a_sha=approved,
        )
        assert snapshot.status == "recovery_required"
        assert ws.head_sha("work/wi-1") == approved
        assert ws.head_sha(f"refs/aido/recovery/{hashlib.sha256(b'wi-1').hexdigest()}/{failed_id}") == refused
        resumed = engine.run()
        assert resumed.work_items[0].status == "completed"
        with sqlite3.connect(engine._config.project.state_dir / "executions.sqlite3") as db:
            workers = db.execute("SELECT worker_id FROM executions ORDER BY started_at").fetchall()
            assert db.execute("SELECT status FROM executions ORDER BY started_at").fetchall() == [
                ("succeeded",), ("interrupted",), ("failed",), ("succeeded",),
            ]
        assert workers[-1] != workers[0]

    def test_recovery_refuses_dirty_or_unproven_branch_state(self, tmp_path: Path) -> None:
        engine, _ = self._failed_dev_b(tmp_path)
        project = tmp_path / "proj"
        approved = subprocess.run(
            ["git", "rev-parse", "work/wi-1~1"], cwd=project, check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        (project / "dirty.txt").write_text("leave me\n")
        with pytest.raises(EngineError, match="dirty"):
            engine.recover_failed_dev_b("wi-1", confirmed=True, reason="audit", approved_dev_a_sha=approved)
        (project / "dirty.txt").unlink()
        subprocess.run(["git", "reset", "--hard", "main"], cwd=project, check=True, capture_output=True)
        with pytest.raises(EngineError, match="ambiguous|lineage"):
            engine.recover_failed_dev_b("wi-1", confirmed=True, reason="audit", approved_dev_a_sha=approved)

    def test_recovery_refuses_an_active_execution(self, tmp_path: Path) -> None:
        engine, refused = self._failed_dev_b(tmp_path)
        project = tmp_path / "proj"
        approved = subprocess.run(
            ["git", "rev-parse", "work/wi-1~1"], cwd=project, check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        from orchestrator.project_runtime import ProjectRuntime
        with ProjectRuntime.open(engine._config, provider_adapters={"anthropic": _FakeAdapter(available=True)}) as runtime:
            runtime.bootstrap()
            runtime.execution_store.create(
                execution_id="active-execution", task_id="wi-1", worker_id="alice",
                provider="anthropic", backend="claude_code", model="sonnet", role="developer",
            )
        with pytest.raises(EngineError, match="no active execution"):
            engine.recover_failed_dev_b("wi-1", confirmed=True, reason="audit", approved_dev_a_sha=approved)
        assert LocalGitWorkspace(project).head_sha("work/wi-1") == refused

    def test_recovery_retry_after_git_restore_and_concurrent_callers_is_idempotent(self, tmp_path: Path, monkeypatch) -> None:
        engine, _ = self._failed_dev_b(tmp_path)
        project = tmp_path / "proj"
        approved = subprocess.run(
            ["git", "rev-parse", "work/wi-1~1"], cwd=project, check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        original = LocalGitWorkspace.preserve_and_restore
        interrupted = False

        def restore_then_interrupt(ws, *args, **kwargs):
            nonlocal interrupted
            original(ws, *args, **kwargs)
            if not interrupted:
                interrupted = True
                raise RuntimeError("simulated process interruption")

        monkeypatch.setattr(LocalGitWorkspace, "preserve_and_restore", restore_then_interrupt)
        kwargs = dict(confirmed=True, reason="operator approved retry", approved_dev_a_sha=approved)
        with pytest.raises(RuntimeError, match="interruption"):
            engine.recover_failed_dev_b("wi-1", **kwargs)
        monkeypatch.setattr(LocalGitWorkspace, "preserve_and_restore", original)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: engine.recover_failed_dev_b("wi-1", **kwargs), range(2)))
        assert [result.status for result in results] == ["recovery_required", "recovery_required"]


class TestRetryHumanReviewQAProduction:
    def test_retry_cannot_launch_qa_while_a_run_holds_the_project_lock(self, tmp_path: Path) -> None:
        from orchestrator.delivery_reconciliation import project_lock

        engine = OrchestratorEngine.open(
            str(_write_config(tmp_path)), provider_adapters={"anthropic": _NeverCalledAdapter()},
            subprocess_runner=_ScriptedRalphRunner([]),
        )
        with project_lock(tmp_path / "state", exclusive=True):
            with pytest.raises(EngineError, match="another run or reconciliation"):
                engine.retry_human_review_qa("wi-1", candidate_sha="a" * 40, reason="fixed QA", confirm=True)

    def test_production_composition_retries_missing_executable_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # The legacy classifier matches GNU env's exact English diagnostic.
        monkeypatch.setenv("LANG", "C")
        cfg = _write_config(tmp_path)
        cfg.write_text(cfg.read_text().replace(
            f'["{sys.executable}", "-c", "pass"]',
            '["env", "PYTHONPATH=src", ".venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]'))
        repo = tmp_path / "proj"
        (repo / ".git" / "info" / "exclude").write_text(".venv\n")
        engine = OrchestratorEngine.open(
            str(cfg), provider_adapters={"anthropic": _FakeAdapter(available=True)},
            subprocess_runner=_StreamingRalphRunner([
                {"topic": "work.completed",
                 "mutate": _commit_action("test_ok.py", "def test_ok():\n    assert True\n", "DEV A")},
                {"topic": "work.completed", "mutate": _commit_action("b.py", "b = 1\n", "DEV B")},
                {"topic": "work.completed"}, {"topic": "work.completed"},
            ]))
        blocked = engine.run().work_items[0]
        assert blocked.status == "blocked" and blocked.blocked_reason.startswith("HUMAN_REVIEW_REQUIRED:")
        candidate = LocalGitWorkspace(repo).head_sha("work/wi-1")

        # Operator restores the missing executable; live state is only touched via the public action.
        (repo / ".venv" / "bin").mkdir(parents=True)
        (repo / ".venv" / "bin" / "python").symlink_to(sys.executable)
        retried = engine.retry_human_review_qa(
            "wi-1", candidate_sha=candidate, reason="restored .venv", confirm=True)
        assert retried.status == "completed"
        with pytest.raises(EngineError, match="already used"):
            engine.retry_human_review_qa("wi-1", candidate_sha=candidate, reason="again", confirm=True)


class _LiveStateAdapter(ProviderAdapter):
    """A provider whose state the test flips between runs (quota out, then renewed)."""

    def __init__(self) -> None:
        self.available = True
        self.reason: UnavailabilityReason | None = None
        self.reset_in: timedelta | None = None

    async def probe(self) -> ProviderState:
        from orchestrator.providers.contracts import QuotaWindow

        now = datetime.now(timezone.utc)
        windows = () if self.reset_in is None else (
            QuotaWindow(window_type="five_hour", source="test", observed_at=now, utilization=1.0,
                        reset_at=now + self.reset_in),
        )
        return ProviderState(
            provider="anthropic", observed_at=now, quota_windows=windows,
            availability=ProviderAvailability(
                available=self.available, observed_at=now,
                reason=None if self.available else (self.reason or UnavailabilityReason.UNKNOWN),
            ),
        )


def _two_step_runner() -> _ScriptedRalphRunner:
    return _ScriptedRalphRunner([
        {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
        {"topic": "work.completed"},
    ])


class TestDynamicAvailability:
    """Eligibility follows the provider's live state; no registry edit is ever needed."""

    def test_no_eligible_worker_is_a_typed_error_naming_the_provider_and_leaves_the_item_resumable(
        self, tmp_path: Path,
    ) -> None:
        config_path = _write_config(tmp_path)
        adapter = _LiveStateAdapter()
        adapter.available, adapter.reason = False, UnavailabilityReason.PROVIDER_ERROR
        idle = _ScriptedRalphRunner([])
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": adapter}, subprocess_runner=idle,
        )

        with pytest.raises(EngineNoEligibleWorkerError, match="anthropic: provider_error"):
            engine.run()

        assert idle.calls == []  # nothing ran, nothing passed
        assert [wi.status for wi in engine.status().work_items] == ["ready"]  # still resumable as-is

        adapter.available, adapter.reason = True, None  # provider is back; workers.yaml untouched
        runner = _two_step_runner()
        result = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": adapter}, subprocess_runner=runner,
        ).run()
        assert result.work_items[0].status == "completed"
        assert len(runner.calls) == 2  # DEV A then DEV B: no reviewer skipped

    @pytest.mark.parametrize("workers_paused", [False, True])
    def test_quota_wait_rechecks_worker_eligibility_at_reset(
        self, tmp_path: Path, runtime_worker_health_db: Path, workers_paused: bool,
    ) -> None:
        import time

        from orchestrator.stop_cause import StopCause
        from orchestrator.worker_health import WorkerHealth

        config_path = _write_config(tmp_path)
        adapter = _LiveStateAdapter()
        adapter.available, adapter.reason = False, UnavailabilityReason.QUOTA_EXHAUSTED
        adapter.reset_in = timedelta(seconds=1.5)
        idle = _ScriptedRalphRunner([])
        waiting = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": adapter}, subprocess_runner=idle,
        ).run()

        assert [wi.status for wi in waiting.work_items] == ["waiting"]
        assert "wait_eligible_at" in waiting.events[0].payload  # the provider's own reset, not an invented one
        assert idle.calls == []

        time.sleep(1.7)
        adapter.available, adapter.reason, adapter.reset_in = True, None, None  # quota renewed
        if workers_paused:
            now = datetime.now(timezone.utc)
            health = WorkerHealth(runtime_worker_health_db, clock=lambda: now)
            try:
                for worker_id in ("alice", "bob"):
                    for item in ("wi-a", "wi-b", "wi-c"):
                        health.record_failure(worker_id, f"other-project/{item}", StopCause.TECHNICAL_ERROR)
                until = (now + timedelta(hours=1)).isoformat()
                result = OrchestratorEngine.open(
                    str(config_path), provider_adapters={"anthropic": adapter}, subprocess_runner=idle,
                ).run()
                assert result.work_items[0].status == "blocked"
                for worker_id in ("alice", "bob"):
                    assert f"{worker_id} (technical_error, palier 1, jusqu'au {until})" in result.work_items[0].blocked_reason
                assert idle.calls == []
            finally:
                health.close()
            return
        runner = _two_step_runner()
        result = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": adapter}, subprocess_runner=runner,
        ).run()
        assert result.work_items[0].status == "completed"
        assert len(runner.calls) == 2

    def test_probe_workers_reports_the_state_the_selector_decides_on(self, tmp_path: Path) -> None:
        config_path = _write_config(tmp_path)
        adapter = _LiveStateAdapter()
        adapter.available, adapter.reason = False, UnavailabilityReason.QUOTA_EXHAUSTED
        engine = OrchestratorEngine.open(
            str(config_path), provider_adapters={"anthropic": adapter}, subprocess_runner=_ScriptedRalphRunner([]),
        )
        (snapshot,) = engine.probe_workers()
        assert (snapshot.provider, snapshot.available, snapshot.reason) == ("anthropic", False, "quota_exhausted")
        assert snapshot.reset_at == ()  # unknown stays unknown in status as in the engine's decision
        with pytest.raises(EngineNoEligibleWorkerError, match="anthropic: quota_exhausted"):
            engine.run()


class TestRecoveredStops:
    """A stop that a later execution overcame is not an open failure."""

    def test_a_resumed_stop_is_marked_recovered(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "loop.terminate", "payload": _MAX_ITERATIONS_TERMINATE, "exit_code": 2},
            {"topic": "work.completed", "mutate": _commit_action("f.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ])
        result = engine.run()
        assert result.work_items[0].status == "completed"
        (diagnostic,) = result.diagnostics
        assert diagnostic.phase == "dev_a" and diagnostic.recovered

    def test_a_stop_still_open_is_not_recovered(self, tmp_path: Path) -> None:
        engine = _open_engine(tmp_path, [
            {"topic": "loop.terminate", "payload": _MAX_ITERATIONS_TERMINATE, "exit_code": 2},
        ])
        (diagnostic,) = engine.run(max_cycles=1).diagnostics
        assert not diagnostic.recovered
