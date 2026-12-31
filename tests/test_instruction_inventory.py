"""Tests for instruction_inventory module."""

from __future__ import annotations

import json
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from orchestrator.instruction_inventory import (
    SourceCategory,
    LoadingCondition,
    SourceStatus,
    InstructionSource,
    _estimate_tokens,
    _hash_content,
    inventory_aido_prompt_sources,
    inventory_scoped_guides,
    inventory_ralph_injections,
    inventory_backend_native_sources,
    inventory_full_instruction_sources,
    summarize_inventory,
    export_inventory_json,
)
from orchestrator.project_state import MVP, WorkItem, WorkItemStatus, MVPStatus
from orchestrator.git_governance import GitGovernanceService, GitWorkItemStore, GitGovernancePolicy
from orchestrator.worker_selector import Worker, ExecutionProfile, QualityTier


class TestEstimateTokens:
    def test_estimate_tokens_basic(self):
        assert _estimate_tokens(0) == 0
        assert _estimate_tokens(1) == 1
        assert _estimate_tokens(4) == 1
        assert _estimate_tokens(5) == 2
        assert _estimate_tokens(100) == 25
        assert _estimate_tokens(1000) == 250


class TestHashContent:
    def test_hash_content_consistent(self):
        content = "test content"
        hash1 = _hash_content(content)
        hash2 = _hash_content(content)
        assert hash1 == hash2
        assert len(hash1) == 16
    
    def test_hash_content_different(self):
        hash1 = _hash_content("content 1")
        hash2 = _hash_content("content 2")
        assert hash1 != hash2


class TestInventoryAIDOPromptSources:
    def _make_mvp(self) -> MVP:
        return MVP(
            mvp_id="test-mvp",
            project_id="test-project",
            objective="Test objective for the milestone.",
            acceptance_criteria=["Criterion 1", "Criterion 2"],
            status=MVPStatus.PLANNED,
        )
    
    def _make_work_item(self) -> WorkItem:
        return WorkItem(
            work_item_id="wi-1",
            mvp_id="test-mvp",
            title="Test WorkItem",
            required_capabilities=("development",),
            dependencies=(),
            acceptance_criteria=["Acceptance 1", "Acceptance 2"],
            status=WorkItemStatus.READY,
            blocked_reason=None,
            instruction_scope=None,
        )
    
    def test_dev_a_inventory(self):
        mvp = self._make_mvp()
        wi = self._make_work_item()
        sources = inventory_aido_prompt_sources(mvp, wi, "dev_a")
        
        assert len(sources) == 2  # mvp_context_block + dev_instructions
        assert sources[0].name == "mvp_context_block"
        assert sources[1].name == "dev_instructions"
        assert all(s.category == SourceCategory.AIDO_PROMPT for s in sources)
        assert all(s.status == SourceStatus.INJECTED for s in sources)
        assert all(s.phase == "dev_a" for s in sources)
    
    def test_dev_b_inventory(self):
        mvp = self._make_mvp()
        wi = self._make_work_item()
        sources = inventory_aido_prompt_sources(mvp, wi, "dev_b", dev_a_worker_id="dev-a-worker")
        
        assert len(sources) == 2
        assert sources[0].name == "mvp_context_block"
        assert sources[1].name == "dev_b_instructions"
        assert all(s.phase == "dev_b" for s in sources)
    
    def test_dev_fix_inventory(self):
        mvp = self._make_mvp()
        wi = self._make_work_item()
        sources = inventory_aido_prompt_sources(mvp, wi, "dev_fix", resume_context="Previous context")
        
        assert len(sources) == 2
        assert sources[0].name == "mvp_context_block"
        assert sources[1].name == "dev_instructions"
        assert sources[1].phase == "dev_fix"
    
    def test_dev_b_requires_dev_a_worker_id(self):
        mvp = self._make_mvp()
        wi = self._make_work_item()
        with pytest.raises(ValueError, match="dev_a_worker_id required"):
            inventory_aido_prompt_sources(mvp, wi, "dev_b")
    
    def test_content_hashes_present(self):
        mvp = self._make_mvp()
        wi = self._make_work_item()
        sources = inventory_aido_prompt_sources(mvp, wi, "dev_a")
        
        for src in sources:
            assert src.content_hash is not None
            assert len(src.content_hash) == 16
            assert src.size_chars > 0
            assert src.estimated_tokens > 0


class TestInventoryScopedGuides:
    def _make_work_item(self, scope: str | None = None) -> WorkItem:
        return WorkItem(
            work_item_id="wi-1",
            mvp_id="test-mvp",
            title="Test WorkItem",
            required_capabilities=("development",),
            dependencies=(),
            acceptance_criteria=["Acceptance 1"],
            status=WorkItemStatus.READY,
            blocked_reason=None,
            instruction_scope=scope,
        )
    
    def test_no_scope_returns_empty(self):
        wi = self._make_work_item(scope=None)
        sources = inventory_scoped_guides(wi, Path("/tmp"), "abc123", "dev_a", None)
        assert sources == []
    
    def test_missing_git_governance_returns_empty(self):
        wi = self._make_work_item(scope="backend")
        sources = inventory_scoped_guides(wi, Path("/tmp"), "abc123", "dev_a", None)
        assert sources == []

    def _init_repo(self, tmp_path: Path, name: str = "repo") -> Path:
        repo = tmp_path / name
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), capture_output=True, check=True)
        (repo / "README.md").write_text("hello\n")
        subprocess.run(["git", "add", "README.md"], cwd=str(repo), capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo), capture_output=True, check=True)
        return repo

    def _head_sha(self, repo: Path) -> str:
        result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def test_scoped_guides_load_qa_guide_for_dev_b(self, tmp_path: Path) -> None:
        repo = self._init_repo(tmp_path)
        qa_dir = repo / "resources" / "roles" / "qa"
        qa_dir.mkdir(parents=True)
        (qa_dir / "AGENTS.md").write_text("# QA guide\nfor DEV B reviewer\n")
        subprocess.run(["git", "add", "resources/roles/qa/AGENTS.md"], cwd=str(repo), capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "add qa guide"], cwd=str(repo), capture_output=True, check=True)
        base_sha = self._head_sha(repo)

        store = GitWorkItemStore(tmp_path / "store.sqlite3", clock=lambda: datetime(2026, 9, 13, 18, 0, tzinfo=timezone.utc))
        git_governance = GitGovernanceService(store)

        wi = self._make_work_item(scope="backend")
        sources = inventory_scoped_guides(wi, repo, base_sha, "dev_b", git_governance)

        qa_sources = [s for s in sources if s.path == "resources/roles/qa/AGENTS.md"]
        assert len(qa_sources) == 1
        assert qa_sources[0].status == SourceStatus.INJECTED
        assert qa_sources[0].phase == "dev_b"
        assert qa_sources[0].size_chars > 0
        assert qa_sources[0].content_hash is not None
        assert qa_sources[0].loading_condition == LoadingCondition.CONDITIONAL_SCOPE

    def test_scoped_guides_qa_guide_absent_for_dev_a(self, tmp_path: Path) -> None:
        repo = self._init_repo(tmp_path)
        base_sha = self._head_sha(repo)

        store = GitWorkItemStore(tmp_path / "store.sqlite3", clock=lambda: datetime(2026, 9, 13, 18, 0, tzinfo=timezone.utc))
        git_governance = GitGovernanceService(store)

        wi = self._make_work_item(scope="backend")
        sources = inventory_scoped_guides(wi, repo, base_sha, "dev_a", git_governance)

        assert not any(s.path == "resources/roles/qa/AGENTS.md" for s in sources)


class TestInventoryRalphInjections:
    def test_all_enabled(self):
        sources = inventory_ralph_injections("codex", "dev_a", memories_enabled=True, tasks_enabled=True, skills_enabled=True)
        
        assert len(sources) == 5  # memories, tasks, skills, scratchpad, handoff
        names = {s.name for s in sources}
        assert names == {"memories", "tasks", "skills", "scratchpad", "handoff"}
        assert all(s.status == SourceStatus.INJECTED for s in sources)
        assert all(s.category == SourceCategory.RALPH_INJECTION for s in sources)
    
    def test_memories_disabled(self):
        sources = inventory_ralph_injections("codex", "dev_a", memories_enabled=False, tasks_enabled=True, skills_enabled=True)
        
        memory_src = next(s for s in sources if s.name == "memories")
        assert memory_src.status == SourceStatus.AVAILABLE
        assert memory_src.loading_details["enabled"] is False
    
    def test_backend_specific(self):
        sources = inventory_ralph_injections("opencode", "dev_b")
        assert all(s.backend == "opencode" for s in sources)
        assert all(s.phase == "dev_b" for s in sources)


class TestInventoryBackendNativeSources:
    def test_codex_finds_agents_md(self, tmp_path: Path):
        (tmp_path / "AGENTS.md").write_text("# AGENTS\nContent here")
        sources = inventory_backend_native_sources("codex", tmp_path, "dev_a")
        
        agents_src = next((s for s in sources if s.name == "AGENTS.md"), None)
        assert agents_src is not None
        assert agents_src.status == SourceStatus.DISCOVERED
        assert agents_src.size_chars > 0
        assert agents_src.content_hash is not None
    
    def test_codex_missing_agents_md(self, tmp_path: Path):
        sources = inventory_backend_native_sources("codex", tmp_path, "dev_a")
        
        agents_src = next((s for s in sources if s.name == "AGENTS.md"), None)
        assert agents_src is not None
        assert agents_src.status == SourceStatus.AVAILABLE
        assert agents_src.size_chars == 0
        assert agents_src.content_hash is None
    
    def test_unknown_backend_returns_empty(self, tmp_path: Path):
        sources = inventory_backend_native_sources("unknown_backend", tmp_path, "dev_a")
        assert sources == []


class TestInventoryFullInstructionSources:
    def _make_mvp(self) -> MVP:
        return MVP(
            mvp_id="test-mvp",
            project_id="test-project",
            objective="Test objective for the milestone with some detail.",
            acceptance_criteria=["Criterion 1", "Criterion 2"],
            status=MVPStatus.PLANNED,
        )
    
    def _make_work_item(self) -> WorkItem:
        return WorkItem(
            work_item_id="wi-1",
            mvp_id="test-mvp",
            title="Test WorkItem Title",
            required_capabilities=("development",),
            dependencies=(),
            acceptance_criteria=["Acceptance 1", "Acceptance 2"],
            status=WorkItemStatus.READY,
            blocked_reason=None,
            instruction_scope=None,
        )
    
    def test_full_inventory_dev_a(self, tmp_path: Path):
        mvp = self._make_mvp()
        wi = self._make_work_item()
        (tmp_path / "AGENTS.md").write_text("# AGENTS\nProject guide")
        
        sources = inventory_full_instruction_sources(
            mvp, wi, "dev_a", tmp_path, "codex",
            memories_enabled=True, tasks_enabled=True, skills_enabled=True,
        )
        
        assert len(sources) >= 7  # 2 AIDO + 5 Ralph + at least 1 backend
        categories = {s.category for s in sources}
        assert SourceCategory.AIDO_PROMPT in categories
        assert SourceCategory.RALPH_INJECTION in categories
        assert SourceCategory.BACKEND_NATIVE in categories
    
    def test_summary_counts(self, tmp_path: Path):
        mvp = self._make_mvp()
        wi = self._make_work_item()
        (tmp_path / "AGENTS.md").write_text("# AGENTS\nProject guide")
        
        sources = inventory_full_instruction_sources(
            mvp, wi, "dev_a", tmp_path, "codex",
        )
        summary = summarize_inventory(sources)
        
        assert summary["total_sources"] == len(sources)
        assert summary["total_chars"] > 0
        assert summary["total_estimated_tokens"] > 0
        assert "aido_prompt" in summary["by_category"]
        assert "ralph_injection" in summary["by_category"]
        assert "backend_native" in summary["by_category"]
        assert "injected" in summary["by_status"]
        assert "available" in summary["by_status"] or "discovered" in summary["by_status"]


class TestExportInventoryJson:
    def test_export_creates_valid_json(self, tmp_path: Path):
        sources = [
            InstructionSource(
                category=SourceCategory.AIDO_PROMPT,
                name="test_source",
                path=None,
                content_hash="abc123",
                size_chars=100,
                estimated_tokens=25,
                loading_condition=LoadingCondition.ALWAYS,
                status=SourceStatus.INJECTED,
                phase="dev_a",
                backend="codex",
                description="Test source",
            )
        ]
        output_path = tmp_path / "inventory.json"
        export_inventory_json(sources, output_path)

        assert output_path.exists()
        data = json.loads(output_path.read_text())
        assert "sources" in data
        assert "summary" in data
        assert "cli_versions" in data
        assert len(data["sources"]) == 1
        assert data["sources"][0]["name"] == "test_source"
        assert data["summary"]["total_sources"] == 1

    def test_export_records_cli_versions(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        import orchestrator.instruction_inventory as mod

        monkeypatch.setattr(mod, "_cli_version", lambda executable: f"version-of-{executable}")
        sources = [
            InstructionSource(
                category=SourceCategory.BACKEND_NATIVE,
                name="AGENTS.md",
                path="AGENTS.md",
                content_hash="abc123",
                size_chars=10,
                estimated_tokens=3,
                loading_condition=LoadingCondition.BACKEND_DISCOVERY,
                status=SourceStatus.DISCOVERED,
                phase="dev_a",
                backend="codex",
                description="discovered guide",
            ),
            InstructionSource(
                category=SourceCategory.BACKEND_NATIVE,
                name="AGENTS.md",
                path="AGENTS.md",
                content_hash="abc123",
                size_chars=10,
                estimated_tokens=3,
                loading_condition=LoadingCondition.BACKEND_DISCOVERY,
                status=SourceStatus.DISCOVERED,
                phase="dev_b",
                backend="opencode",
                description="discovered guide",
            ),
        ]
        output_path = tmp_path / "inventory.json"
        export_inventory_json(sources, output_path)
        data = json.loads(output_path.read_text())
        assert data["cli_versions"] == {
            "codex": "version-of-codex",
            "opencode": "version-of-opencode",
            "ralph": "version-of-ralph",
        }


class TestNoDoubleAgentsMdInjection:
    """AGENTS.md discovered natively by a backend must never also be injected
    by the engine prompt for the same worker execution."""

    def _make_mvp(self) -> MVP:
        return MVP(
            mvp_id="test-mvp",
            project_id="test-project",
            objective="Test objective for the milestone.",
            acceptance_criteria=["Criterion 1"],
            status=MVPStatus.PLANNED,
        )

    def _make_work_item(self) -> WorkItem:
        return WorkItem(
            work_item_id="wi-1",
            mvp_id="test-mvp",
            title="Test WorkItem",
            required_capabilities=("development",),
            dependencies=(),
            acceptance_criteria=["Acceptance 1"],
            status=WorkItemStatus.READY,
            blocked_reason=None,
            instruction_scope=None,
        )

    @pytest.mark.parametrize(
        "backend", ["codex", "opencode", "claude_code", "ollama", "vibe", "gravity"]
    )
    def test_agents_md_listed_once_as_discovered(self, tmp_path: Path, backend: str):
        (tmp_path / "AGENTS.md").write_text("# AGENTS\nProject guide")
        sources = inventory_full_instruction_sources(
            self._make_mvp(), self._make_work_item(), "dev_a", tmp_path, backend,
            dev_a_worker_id="dev-a-worker-1",
        )
        agents = [s for s in sources if s.name == "AGENTS.md"]
        assert len(agents) == 1, f"AGENTS.md listed {len(agents)} times for {backend}"
        entry = agents[0]
        assert entry.category == SourceCategory.BACKEND_NATIVE
        assert entry.status == SourceStatus.DISCOVERED
        assert entry.path == "AGENTS.md"
        assert entry.size_chars > 0
        # The engine prompt never injects AGENTS.md itself (no scope declared):
        assert not any(
            s.category == SourceCategory.AIDO_PROMPT and "AGENTS" in s.name
            for s in sources
        )

    def test_scoped_guide_requires_instruction_scope(self, tmp_path: Path):
        (tmp_path / "AGENTS.md").write_text("# AGENTS\nProject guide")
        sources = inventory_full_instruction_sources(
            self._make_mvp(), self._make_work_item(), "dev_b", tmp_path, "codex",
            dev_a_worker_id="dev-a-worker-1",
        )
        assert not any(s.name.startswith("scoped_guide_") for s in sources)