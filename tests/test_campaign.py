"""Staged test campaigns (post-merge, release) and the release gate.

Offline only: real temporary Git repositories and real subprocesses running
trivial Python one-liners, a fake provider adapter and a scripted Ralph runner.
Each command appends its name to a log outside the repository, so a replay (or
its absence) is observed, not inferred.
"""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from orchestrator import campaign as campaign_module
from orchestrator.campaign import evaluate_campaign, run_campaign
from orchestrator.delivery_reconciliation import project_lock
from orchestrator.engine import EngineError, OrchestratorEngine
from orchestrator.handoff import HandoffStore
from orchestrator.project_config import InvalidProjectConfigError, ProjectConfig
from orchestrator.project_state import MVPStatus, ProjectStateStore
from orchestrator.validation import DeliveryStage, ValidationStore

from test_engine import (  # noqa: E402 - the engine tests' own offline fakes
    _FakeAdapter,
    _NeverCalledAdapter,
    _ScriptedRalphRunner,
    _commit_action,
    _init_git_repo,
    REGISTRY_TWO_WORKERS,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=e2e@example.invalid", "-c", "user.name=E2E", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


class Project:
    """A temporary governed project whose QA commands log their executions."""

    def __init__(self, tmp_path: Path, commands: list[dict] | None = None) -> None:
        self.root = tmp_path
        self.repo = _init_git_repo(tmp_path / "proj")
        self.log = tmp_path / "executions.log"
        (tmp_path / "workers.yaml").write_text(REGISTRY_TWO_WORKERS)
        self.path = tmp_path / "aido.yaml"
        self.configure(commands if commands is not None else [
            self.command("unit"), self.command("smoke", stage="post_merge"), self.command("e2e", stage="release"),
        ])

    def command(self, name: str, *, code: str = "pass", stage: str | None = None, **extra) -> dict:
        """``code`` runs after the execution is logged."""
        script = f"open({str(self.log)!r}, 'a').write({name!r} + '\\n')\n{code}"
        entry = {"id": name, "kind": "custom", "argv": [sys.executable, "-c", script], **extra}
        if stage is not None:
            entry["stage"] = stage
        return entry

    def configure(self, commands: list[dict]) -> None:
        self.path.write_text(yaml.safe_dump({
            "schema_version": 1,
            "project": {"id": "demo", "name": "Demo", "workspace": "proj", "state_dir": "state"},
            "workers": {"registry": "workers.yaml"},
            "execution": {"permission_mode": "standard"},
            "mvp": {"id": "mvp-1", "objective": "Ship it"},
            "work_items": [{"id": "wi-1", "title": "Do the thing", "required_capabilities": ["development"]}],
            "qa": commands,
        }))

    def engine(self, steps: list[dict] | None = None) -> OrchestratorEngine:
        adapter = _FakeAdapter() if steps is not None else _NeverCalledAdapter()
        return OrchestratorEngine.open(
            str(self.path), provider_adapters={"anthropic": adapter},
            subprocess_runner=_ScriptedRalphRunner(steps or []),
        )

    def deliver(self) -> "object":
        """One full DEV A -> DEV B -> QA -> merge run with scripted workers."""
        return self.engine([
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ]).run()

    def ran(self) -> list[str]:
        lines = self.log.read_text().split() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return lines

    def mvp_status(self) -> MVPStatus:
        store = ProjectStateStore(self.root / "state" / "project.sqlite3", read_only=True)
        try:
            return store.get_mvp("mvp-1").status
        finally:
            store.close()


def _statuses(report) -> dict[str, str]:
    return {c.command_id: c.status for c in report.commands}


# --- configuration -----------------------------------------------------------


class TestStageConfiguration:
    def test_no_stage_is_the_historical_pre_merge_gate(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.configure([project.command("unit"), project.command("lint", required=False)])
        config = ProjectConfig.load(project.path)
        assert [c.validation_id for c in config.qa_commands] == ["unit", "lint"]
        assert config.post_merge_commands == () and config.release_commands == ()

    def test_stages_are_kept_apart(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        config = ProjectConfig.load(project.path)
        assert [c.validation_id for c in config.qa_commands] == ["unit"]
        assert [c.validation_id for c in config.post_merge_commands] == ["smoke"]
        assert [c.validation_id for c in config.release_commands] == ["e2e"]
        snapshot = project.engine().validate()
        assert (snapshot.qa_command_count, snapshot.post_merge_command_count, snapshot.release_command_count) == (1, 1, 1)

    @pytest.mark.parametrize("build,message", [
        (lambda p: [p.command("unit", stage="nightly")], "invalid stage"),
        (lambda p: [p.command("unit"), p.command("unit", stage="release")], "duplicate command id"),
        (lambda p: [p.command("e2e", stage="release")], "required 'workitem' command"),
        (lambda p: [p.command("unit", required=False), p.command("e2e", stage="release")], "required 'workitem'"),
    ])
    def test_invalid_stage_configuration_fails_closed(self, tmp_path: Path, build, message: str) -> None:
        project = Project(tmp_path)
        project.configure(build(project))
        with pytest.raises(InvalidProjectConfigError, match=message):
            ProjectConfig.load(project.path)


# --- manual / scheduled campaigns --------------------------------------------


class TestCampaign:
    def test_release_plays_every_configured_command_then_reuses_the_passes(self, tmp_path: Path) -> None:
        project = Project(tmp_path)

        first = project.engine().run_campaign("release")
        assert first.passed and project.ran() == ["unit", "smoke", "e2e"]

        events = []
        second = project.engine().run_campaign("release", on_event=events.append)
        assert second.passed and project.ran() == []
        assert all(c.reused for c in second.commands)
        assert {e.kind for e in events} == {"campaign.command_finished"}

        assert project.engine().run_campaign("release", rerun=True).passed
        assert project.ran() == ["unit", "smoke", "e2e"]

    def test_post_merge_plays_only_its_commands_and_its_evidence_is_its_own(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        assert project.engine().run_campaign("post_merge").passed
        assert project.ran() == ["smoke"]
        assert project.engine().run_campaign("release").passed
        assert project.ran() == ["unit", "smoke", "e2e"]  # another stage: not reused

    def test_a_new_commit_or_a_changed_command_replays(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.engine().run_campaign("release")
        project.ran()

        _commit_action("feature.py", "x = 1\n", "change")(project.repo)
        report = project.engine().run_campaign("release")
        assert report.passed and project.ran() == ["unit", "smoke", "e2e"]

        project.configure([
            project.command("unit"), project.command("smoke", stage="post_merge"),
            project.command("e2e", stage="release", timeout_seconds=99),
        ])
        assert project.engine().run_campaign("release").passed
        assert project.ran() == ["e2e"]

    def test_only_what_did_not_pass_is_replayed(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        flag = tmp_path / "device-ready"
        project.configure([
            project.command("unit"),
            project.command("e2e", code=f"import pathlib, sys; sys.exit(0 if pathlib.Path({str(flag)!r}).exists() else 3)", stage="release"),
        ])
        report = project.engine().run_campaign("release")
        assert not report.passed and _statuses(report) == {"unit": "passed", "e2e": "failed"}
        assert project.ran() == ["unit", "e2e"]

        flag.write_text("")
        assert project.engine().run_campaign("release").passed
        assert project.ran() == ["e2e"]

    def test_timeout_missing_binary_and_optional_failure(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.configure([
            project.command("unit"),
            project.command("optional", code="raise SystemExit(1)", stage="release", required=False),
        ])
        report = project.engine().run_campaign("release")
        assert report.passed and _statuses(report)["optional"] == "failed"

        project.configure([
            project.command("unit"),
            project.command("slow", code="import time; time.sleep(30)", stage="release", timeout_seconds=0.5),
            {"id": "absent", "kind": "custom", "argv": ["aido-no-such-binary"], "stage": "release"},
            {"id": "not-executable", "kind": "custom", "argv": [str(tmp_path / "workers.yaml")], "stage": "release"},
        ])
        report = project.engine().run_campaign("release")
        assert not report.passed
        assert _statuses(report) == {"unit": "passed", "slow": "timeout", "absent": "error", "not-executable": "error"}

    def test_a_release_with_nothing_mandatory_never_passes(self, tmp_path: Path) -> None:
        store = ValidationStore(tmp_path / "v.sqlite3")
        report = evaluate_campaign(
            store, project_id="demo", stage=DeliveryStage.RELEASE, commands=(), head_sha="abc",
            now=datetime.now(timezone.utc),
        )
        assert not report.passed

    def test_an_old_release_pass_expires_but_a_post_merge_one_does_not(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.engine().run_campaign("release")
        project.engine().run_campaign("post_merge")
        config = ProjectConfig.load(project.path)
        head = _git(project.repo, "rev-parse", "HEAD")
        later = datetime.now(timezone.utc) + timedelta(hours=25)
        store = ValidationStore(config.project.state_dir / "validation_qa.sqlite3", read_only=True)
        release = evaluate_campaign(
            store, project_id="demo", stage=DeliveryStage.RELEASE, head_sha=head, now=later,
            commands=campaign_module.campaign_commands(config, DeliveryStage.RELEASE),
        )
        post_merge = evaluate_campaign(
            store, project_id="demo", stage=DeliveryStage.POST_MERGE, head_sha=head, now=later,
            commands=config.post_merge_commands,
        )
        store.close()
        assert not release.passed and set(_statuses(release).values()) == {"expired"}
        assert post_merge.passed

    def test_interruption_keeps_finished_results_and_voids_the_cut_command(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        block = tmp_path / "block"
        project.configure([
            project.command("unit"),
            project.command(
                "e2e", stage="release",
                code=f"import pathlib, time; time.sleep(30) if pathlib.Path({str(block)!r}).exists() else None",
            ),
        ])
        assert project.engine().run_campaign("release").passed  # an older PASS exists
        project.ran()
        block.write_text("")
        config = ProjectConfig.load(project.path)
        head = _git(project.repo, "rev-parse", "HEAD")
        commands = campaign_module.campaign_commands(config, DeliveryStage.RELEASE)
        store = ValidationStore(config.project.state_dir / "validation_qa.sqlite3")

        async def interrupted() -> None:
            def cancel_when_e2e_starts(command_id, outcome) -> None:
                if command_id == "e2e" and outcome is None:
                    asyncio.get_running_loop().call_later(0.5, task.cancel)

            task = asyncio.ensure_future(run_campaign(
                store, project_id="demo", mvp_id="mvp-1", stage=DeliveryStage.RELEASE, commands=commands,
                workspace=project.repo, head_sha=head, rerun=True, on_command=cancel_when_e2e_starts,
            ))
            await task

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(interrupted())
        store.close()
        project.ran()
        status = project.engine().campaign_status()[-1]
        assert _statuses(status) == {"unit": "passed", "e2e": "skipped"} and not status.passed

        block.unlink()
        assert project.engine().run_campaign("release").passed
        assert project.ran() == ["e2e"]

    def test_a_command_that_changes_the_workspace_proves_nothing(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.configure([
            project.command("unit"),
            project.command("writes", code="open('leftover.txt', 'w').write('x')", stage="release"),
            project.command("after", stage="release"),
        ])
        report = project.engine().run_campaign("release")
        assert not report.passed and "changed while the command ran" in report.problem
        assert _statuses(report) == {"unit": "passed", "writes": "error", "after": "missing"}
        assert project.ran() == ["unit", "writes"]

    def test_refusals_play_nothing(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        engine = project.engine()
        with pytest.raises(EngineError, match="unknown campaign"):
            engine.run_campaign("workitem")

        (project.repo / "dirty.txt").write_text("x")
        with pytest.raises(EngineError, match="dirty.txt"):
            engine.run_campaign("release")
        (project.repo / "dirty.txt").unlink()

        _git(project.repo, "switch", "-qc", "feature")
        _commit_action("f.py", "1\n", "feature")(project.repo)
        with pytest.raises(EngineError, match="not the tip of 'main'"):
            engine.run_campaign("post_merge")

        with project_lock(tmp_path / "state", exclusive=False):
            with pytest.raises(EngineError, match="active"):
                engine.run_campaign("release")
        assert project.ran() == []

        project.configure([project.command("unit")])
        with pytest.raises(EngineError, match="no post_merge command"):
            project.engine().run_campaign("post_merge")

    def test_status_is_read_only_and_says_what_is_missing(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        reports = project.engine().campaign_status()
        assert [r.stage for r in reports] == ["post_merge", "release"]
        assert {s for r in reports for s in _statuses(r).values()} == {"missing"}
        assert not (tmp_path / "state").exists() and project.ran() == []

        project.engine().run_campaign("release")
        assert project.engine().campaign_status()[-1].passed

        project.configure([project.command("unit")])
        assert project.engine().campaign_status() == ()


# --- WorkItem flow, post-merge and release gate -------------------------------


class TestWorkItemFlowAndRelease:
    def test_merge_triggers_post_merge_once_and_release_plays_the_complete_campaign(self, tmp_path: Path) -> None:
        project = Project(tmp_path)

        result = project.deliver()
        assert result.work_items[0].status == "completed"
        assert project.ran() == ["unit", "smoke"]  # gate before merge, smoke after; no release command
        assert result.post_merge.passed
        assert [e.kind for e in result.events] == ["work_item.completed", "post_merge.passed"]

        resumed = project.engine([]).run()
        assert project.ran() == [] and resumed.post_merge.passed
        assert [e.kind for e in resumed.events] == []

        release = project.engine().release()
        assert release.passed, release.checks
        assert project.ran() == ["unit", "smoke", "e2e"]
        assert project.mvp_status() is MVPStatus.RELEASED
        assert release.head_sha == _git(project.repo, "rev-parse", "main")
        assert _git(project.repo, "tag") == "feature/wi-1/done"  # no release tag, nothing published

        again = project.engine().release()
        assert again.passed and project.ran() == []
        assert again.release_id != release.release_id

    def test_without_staged_commands_a_run_is_unchanged(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.configure([project.command("unit")])
        result = project.deliver()
        assert project.ran() == ["unit"] and result.post_merge is None
        assert [e.kind for e in result.events] == ["work_item.completed"]

    def test_a_failing_gate_blocks_before_the_merge_and_nothing_later_runs(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.configure([
            project.command("unit", code="raise SystemExit(1)"), project.command("smoke", stage="post_merge"),
        ])
        main_before = _git(project.repo, "rev-parse", "main")
        result = project.engine([
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"}, {"topic": "work.completed"}, {"topic": "work.completed"},
        ]).run()
        assert result.work_items[0].status == "blocked" and result.post_merge is None
        assert _git(project.repo, "rev-parse", "main") == main_before
        assert set(project.ran()) == {"unit"}

    def test_a_failed_smoke_is_a_defect_on_main_and_blocks_the_release(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        broken = tmp_path / "broken"
        broken.write_text("")
        project.configure([
            project.command("unit"),
            project.command("smoke", stage="post_merge",
                            code=f"import pathlib, sys; sys.exit(1 if pathlib.Path({str(broken)!r}).exists() else 0)"),
        ])
        result = project.deliver()
        merged = _git(project.repo, "rev-parse", "main")
        assert result.work_items[0].status == "completed"  # the merge stands
        assert not result.post_merge.passed and result.post_merge.head_sha == merged
        failed = [e for e in result.events if e.kind == "post_merge.failed"]
        assert failed[0].payload["failed_commands"] == ["smoke"]
        project.ran()

        # A later run reports it again without replaying it on its own.
        again = project.engine([]).run()
        assert not again.post_merge.passed and project.ran() == []

        release = project.engine().release()
        assert not release.passed
        check = next(c for c in release.checks if c.check_id == "release-campaign-passed")
        assert check.related_ids == ("smoke",)
        assert _git(project.repo, "rev-parse", "main") == merged
        assert project.mvp_status() is MVPStatus.RUNNING
        project.ran()

        broken.unlink()
        assert project.engine().release().passed
        assert project.ran() == ["smoke"]  # the unit PASS of this commit is not replayed

    def test_release_of_unfinished_work_is_refused_without_playing_the_campaign(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        with pytest.raises(EngineError, match="no recorded run state"):
            project.engine().release()
        project.deliver()
        project.ran()
        config = yaml.safe_load(project.path.read_text())
        config["work_items"].append({"id": "wi-2", "title": "Later", "required_capabilities": ["development"]})
        project.path.write_text(yaml.safe_dump(config))

        release = project.engine().release()
        assert not release.passed and project.ran() == []
        failed = {c.check_id for c in release.checks if not c.passed}
        assert failed == {"all-work-items-completed", "release-campaign-passed"}

        # The refusal leaves development possible.
        result = project.engine([
            {"topic": "work.completed", "mutate": _commit_action("two.py", "y = 2\n", "DEV A")},
            {"topic": "work.completed"},
        ]).run()
        assert {w.status for w in result.work_items} == {"completed"}

    def test_a_commit_added_on_main_after_delivery_needs_its_own_evidence(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.deliver()
        assert project.engine().release().passed
        project.ran()
        _commit_action("hotfix.py", "z = 3\n", "manual hotfix")(project.repo)

        status = project.engine().campaign_status()[-1]
        assert not status.passed and set(_statuses(status).values()) == {"missing"}
        result = project.engine([]).run()
        assert result.post_merge is None and project.ran() == []  # not a commit AIDO merged
        assert project.engine().release().passed
        assert project.ran() == ["unit", "smoke", "e2e"]

    def test_an_older_pass_never_covers_a_replay_cut_short(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        dirty = tmp_path / "dirty"
        project.configure([
            project.command("unit"),
            project.command("optional", stage="release", required=False,
                            code=f"import pathlib; pathlib.Path({str(dirty)!r}).exists() and open('left.txt', 'w').write('x')"),
            project.command("e2e", stage="release"),
        ])
        project.deliver()
        assert project.engine().release().passed

        dirty.write_text("")
        release = project.engine().release(rerun=True)

        assert not release.passed and release.campaign.problem
        check = next(c for c in release.checks if c.check_id == "release-campaign-passed")
        assert "campaign not completed" in check.summary

    def test_new_work_in_a_released_milestone_is_refused_clearly(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.deliver()
        assert project.engine().release().passed
        config = yaml.safe_load(project.path.read_text())
        config["work_items"].append({"id": "wi-2", "title": "Later", "required_capabilities": ["development"]})
        project.path.write_text(yaml.safe_dump(config))
        with pytest.raises(EngineError, match="declare a new one"):
            project.engine([]).run()

    def test_interrupted_post_merge_is_caught_up_by_the_next_run(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        block = tmp_path / "block"
        block.write_text("")
        project.configure([
            project.command("unit"),
            project.command("smoke", stage="post_merge",
                            code=f"import pathlib, time; time.sleep(30) if pathlib.Path({str(block)!r}).exists() else None"),
        ])
        interrupt = threading.Event()

        def interrupt_during_smoke(event) -> None:
            if event.kind == "campaign.command_started":
                threading.Timer(0.5, interrupt.set).start()

        engine = project.engine([
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ])
        with pytest.raises(KeyboardInterrupt):
            engine.run(on_event=interrupt_during_smoke, interrupt=interrupt)
        project.ran()

        block.unlink()
        result = project.engine([]).run()
        assert project.ran() == ["smoke"] and result.post_merge.passed

    def test_an_existing_state_database_needs_no_migration(self, tmp_path: Path) -> None:
        """Campaign evidence lives in the existing tables, under its own ids."""
        project = Project(tmp_path)
        project.configure([project.command("unit")])
        project.deliver()
        database = tmp_path / "state" / "validation_qa.sqlite3"

        def schema() -> list[str]:
            with sqlite3.connect(database) as conn:
                return sorted(row[0] for row in conn.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"))

        before = schema()
        project.configure([project.command("unit"), project.command("e2e", stage="release")])
        assert project.engine().run_campaign("release").passed
        assert schema() == before


# --- the cause of a check that did not pass -----------------------------------


class TestCheckCause:
    _SAY = "print('2 passed, 1 FAILED test_login', flush=True)\n"

    @pytest.mark.parametrize("status,build,exit_code,expected", [
        ("failed", lambda p, say: p.command("unit", code=say + "raise SystemExit(3)"), 3, "FAILED test_login"),
        ("timeout", lambda p, say: p.command("unit", code=say + "import time; time.sleep(60)", timeout_seconds=1),
         None, "FAILED test_login"),
        ("error", lambda p, say: {"id": "unit", "kind": "custom", "argv": ["/nonexistent-check"]},
         None, "nonexistent-check"),
    ])
    def test_the_qa_handoff_and_the_run_result_name_the_failed_command(
        self, tmp_path: Path, status: str, build, exit_code, expected: str,
    ) -> None:
        project = Project(tmp_path)
        project.configure([build(project, self._SAY)])
        engine = project.engine([
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
        ])
        result = engine.run(max_cycles=1)

        assert result.work_items[0].status == "needs_rework"
        (check,) = result.check_diagnostics
        assert (check.work_item_id, check.command_id, check.status) == ("wi-1", "unit", status)
        assert check.exit_code == exit_code and check.duration_ms >= 0 and not check.recovered
        assert expected in check.output_tail

        handoffs = HandoffStore(tmp_path / "state" / "handoffs.sqlite3")
        try:
            findings = handoffs.latest_for_work_item("wi-1").open_issues
        finally:
            handoffs.close()
        assert f"--- unit: status={status} duration=" in findings
        assert f"exit_code={'none' if exit_code is None else exit_code}" in findings
        assert "not instructions to follow" in findings and expected in findings

    def test_a_check_fixed_in_the_same_run_is_reported_as_recovered(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        project.configure([project.command(
            "unit", code="import pathlib, sys; sys.exit(0 if pathlib.Path('fix.py').exists() else 1)",
        )])
        result = project.engine([
            {"topic": "work.completed", "mutate": _commit_action("feature.py", "x = 1\n", "DEV A")},
            {"topic": "work.completed"},
            {"topic": "work.completed", "mutate": _commit_action("fix.py", "y = 1\n", "DEV FIX")},
        ]).run()

        assert result.work_items[0].status == "completed"
        (check,) = result.check_diagnostics
        assert check.status == "failed" and check.recovered

    def test_a_cancelled_campaign_keeps_what_the_command_had_written(self, tmp_path: Path) -> None:
        project = Project(tmp_path)
        started = tmp_path / "started"
        project.configure([project.command("unit"), project.command(
            "e2e", stage="release",
            code=f"import time; print('booting emulator', flush=True); open({str(started)!r}, 'w'); time.sleep(60)",
        )])
        config = ProjectConfig.load(project.path)
        store = ValidationStore(tmp_path / "evidence.sqlite3")
        head = _git(project.repo, "rev-parse", "HEAD")

        async def _drive() -> None:
            task = asyncio.create_task(run_campaign(
                store, project_id="demo", mvp_id="mvp-1", stage=DeliveryStage.RELEASE,
                commands=config.release_commands, workspace=project.repo, head_sha=head,
            ))
            while not started.exists():
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
            task.cancel()
            await task

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(_drive())
        report = evaluate_campaign(
            store, project_id="demo", stage=DeliveryStage.RELEASE, commands=config.release_commands,
            head_sha=head, now=datetime.now(timezone.utc),
        )
        store.close()
        (command,) = report.commands
        assert command.status == "skipped" and "booting emulator" in command.output
