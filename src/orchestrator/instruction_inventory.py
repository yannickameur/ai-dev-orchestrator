"""Instruction inventory — deterministic, offline accounting of what a worker receives.

This module inventories every instruction source reaching a worker, per backend
and per phase, with path, hash, size, estimated tokens, and loading condition.
It distinguishes available, discovered, injected, and used sources.

No worker is launched; this is purely static analysis of the prompt builders
and known backend discovery behaviors.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

from orchestrator.mvp_manager import (
    _MVP_CONTEXT_HEADER,
    _WORKER_EXECUTION_RULES,
    _COMMIT_GOVERNANCE_REMINDER,
    _COMPLETION_INSTRUCTIONS,
    _TRIAGE_INSTRUCTIONS,
    _ENVIRONMENT_TRIAGE,
    _APPLICATION_TRIAGE,
    _build_mvp_context_block,
    _build_dev_instructions,
    _build_dev_b_instructions,
    _MAX_MVP_OBJECTIVE_CHARS,
    _MAX_MVP_CRITERIA_CHARS,
)
from orchestrator.project_state import MVP, WorkItem
from orchestrator.git_governance import GitGovernanceService
from orchestrator.worker_selector import Worker


class SourceCategory(str, Enum):
    """Categories of instruction sources."""
    AIDO_PROMPT = "aido_prompt"           # Built by MVPManager prompt builders
    RALPH_INJECTION = "ralph_injection"   # Injected by Ralph (memories, tasks, skills, scratchpad, handoff)
    BACKEND_NATIVE = "backend_native"     # Discovered natively by the backend (AGENTS.md, CLAUDE.md, skills)


class LoadingCondition(str, Enum):
    """Condition under which a source is loaded."""
    ALWAYS = "always"                         # Always included in the prompt
    CONDITIONAL_SCOPE = "conditional_scope"   # Only when instruction_scope is set
    CONDITIONAL_RESUME = "conditional_resume" # Only on resume/rework
    CONDITIONAL_QA = "conditional_qa"         # Only when QA findings exist
    BACKEND_DEPENDENT = "backend_dependent"   # Depends on backend type/version
    BACKEND_DISCOVERY = "backend_discovery"   # Backend decides whether to read


class SourceStatus(str, Enum):
    """Whether the source is available, discovered, injected, or used."""
    AVAILABLE = "available"       # Exists and could be loaded
    DISCOVERED = "discovered"     # Backend found it (for native sources)
    INJECTED = "injected"         # Explicitly included in the prompt
    USED = "used"                 # Actually consumed by the worker (runtime observation only)


@dataclass(frozen=True, slots=True)
class InstructionSource:
    """One instruction source with its metadata."""
    category: SourceCategory
    name: str
    path: str | None
    content_hash: str | None
    size_chars: int
    estimated_tokens: int
    loading_condition: LoadingCondition
    status: SourceStatus
    phase: str  # dev_a, dev_b, dev_fix
    backend: str | None = None
    description: str = ""
    loading_details: Mapping[str, Any] = field(default_factory=dict)


def _estimate_tokens(chars: int) -> int:
    """Rough token estimate: ~4 chars per token."""
    return (chars + 3) // 4


def _hash_content(content: str) -> str:
    """SHA-256 hash of content, truncated to 16 chars."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


def _hash_file(path: Path) -> str | None:
    """SHA-256 hash of file content, truncated to 16 chars."""
    try:
        content = path.read_bytes()
        return hashlib.sha256(content).hexdigest()[:16]
    except OSError:
        return None


# --- CLI versions recorded with the inventory (criterion: per backend and
# verified CLI version) ---

_CLI_EXECUTABLES: dict[str, str] = {
    "codex": "codex",
    "opencode": "opencode",
    "claude_code": "claude",
    "ollama": "ollama",
    "vibe": "agy",
    "gravity": "agy",
}


def _cli_version(executable: str) -> str:
    """Best-effort ``<executable> --version``; never raises, never launches a worker."""
    if shutil.which(executable) is None:
        return "unknown"
    try:
        completed = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, timeout=5
        )
        text = (completed.stdout or completed.stderr or "").strip()
        return text.splitlines()[0] if text else "unknown"
    except Exception:
        return "unknown"


def collect_cli_versions(backends: Sequence[str]) -> dict[str, str]:
    """Best-effort CLI versions for the given backends, recorded with the inventory.

    Ralph's own CLI is always included; each backend CLI is probed by name only
    (no connection, no inference). Missing or unversioned CLIs are "unknown".
    """
    versions: dict[str, str] = {"ralph": _cli_version("ralph")}
    seen = set()
    for backend in backends:
        if backend in seen or backend is None:
            continue
        seen.add(backend)
        executable = _CLI_EXECUTABLES.get(backend)
        versions[backend] = _cli_version(executable) if executable else "unknown"
    return versions


# --- AIDO prompt block constants (from mvp_manager.py) ---

_AIDO_PROMPT_BLOCKS: dict[str, dict] = {
    "mvp_context_header": {
        "content": _MVP_CONTEXT_HEADER,
        "description": "Order of authority header (engine governance, project rules, milestone, task, sources)",
        "loading_condition": LoadingCondition.ALWAYS,
    },
    "mvp_objective": {
        "content": None,  # Filled per-MVP
        "description": "Milestone objective from aido.yaml",
        "loading_condition": LoadingCondition.ALWAYS,
    },
    "mvp_acceptance_criteria": {
        "content": None,  # Filled per-MVP
        "description": "Milestone acceptance criteria from aido.yaml",
        "loading_condition": LoadingCondition.ALWAYS,
    },
    "work_item_title": {
        "content": None,  # Filled per-WorkItem
        "description": "WorkItem title",
        "loading_condition": LoadingCondition.ALWAYS,
    },
    "work_item_criteria": {
        "content": None,  # Filled per-WorkItem
        "description": "WorkItem acceptance criteria",
        "loading_condition": LoadingCondition.ALWAYS,
    },
    "resume_context": {
        "content": None,  # Filled on resume
        "description": "Previous handoff context for resumed work",
        "loading_condition": LoadingCondition.CONDITIONAL_RESUME,
    },
    "triage_instructions": {
        "content": _TRIAGE_INSTRUCTIONS,
        "description": "Generic triage method for QA failures",
        "loading_condition": LoadingCondition.CONDITIONAL_QA,
    },
    "environment_triage": {
        "content": _ENVIRONMENT_TRIAGE,
        "description": "Environment-specific triage guidance",
        "loading_condition": LoadingCondition.CONDITIONAL_QA,
    },
    "application_triage": {
        "content": _APPLICATION_TRIAGE,
        "description": "Application-specific triage guidance",
        "loading_condition": LoadingCondition.CONDITIONAL_QA,
    },
    "worker_execution_rules": {
        "content": _WORKER_EXECUTION_RULES,
        "description": "Brief factual progress rules, no private reasoning",
        "loading_condition": LoadingCondition.ALWAYS,
    },
    "commit_governance_reminder": {
        "content": _COMMIT_GOVERNANCE_REMINDER,
        "description": "Git identity and commit rules",
        "loading_condition": LoadingCondition.ALWAYS,
    },
    "completion_instructions": {
        "content": _COMPLETION_INSTRUCTIONS,
        "description": "How to emit completion/failure events",
        "loading_condition": LoadingCondition.ALWAYS,
    },
    "dev_b_review_framing": {
        "content": "Corrective review of the implementation just produced by another developer",
        "description": "DEV B specific framing (corrective review, fix defects, commit)",
        "loading_condition": LoadingCondition.ALWAYS,
    },
}


# --- Ralph injection sources (known from Ralph's behavior) ---

_RALPH_INJECTION_SOURCES: dict[str, dict] = {
    "memories": {
        "description": "Ralph memories (patterns, decisions, fixes, context) injected via memory prime",
        "loading_condition": LoadingCondition.BACKEND_DEPENDENT,
        "config_key": "memories.enabled",
        "default_enabled": True,
    },
    "tasks": {
        "description": "Ralph task list injected into prompt",
        "loading_condition": LoadingCondition.BACKEND_DEPENDENT,
        "config_key": "tasks.enabled",
        "default_enabled": True,
    },
    "skills": {
        "description": "Ralph skills (built-in and custom) injected into prompt",
        "loading_condition": LoadingCondition.BACKEND_DEPENDENT,
        "config_key": "skills.enabled",
        "default_enabled": True,
    },
    "scratchpad": {
        "description": "Ralph agent scratchpad content",
        "loading_condition": LoadingCondition.BACKEND_DEPENDENT,
        "config_key": None,
        "default_enabled": True,
    },
    "handoff": {
        "description": "Ralph handoff/summary from previous iteration",
        "loading_condition": LoadingCondition.BACKEND_DEPENDENT,
        "config_key": None,
        "default_enabled": True,
    },
}


# --- Backend native discovery (per backend) ---

_BACKEND_NATIVE_SOURCES: dict[str, list[dict]] = {
    "codex": [
        {
            "name": "AGENTS.md",
            "path": "AGENTS.md",
            "description": "Project-level AGENTS.md discovered by Codex",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
        {
            "name": "nested AGENTS.md",
            "path": "*/AGENTS.md",
            "description": "Nested AGENTS.md files discovered by Codex",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
        {
            "name": "CLAUDE.md",
            "path": "CLAUDE.md",
            "description": "CLAUDE.md discovered by Codex (if present)",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
        {
            "name": "Codex skills",
            "path": ".codex/skills/",
            "description": "Codex native skills discovery",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
    ],
    "claude_code": [
        {
            "name": "CLAUDE.md",
            "path": "CLAUDE.md",
            "description": "Project-level CLAUDE.md discovered by Claude Code",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
        {
            "name": "nested CLAUDE.md",
            "path": "*/CLAUDE.md",
            "description": "Nested CLAUDE.md files discovered by Claude Code",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
        {
            "name": "AGENTS.md",
            "path": "AGENTS.md",
            "description": "AGENTS.md discovered by Claude Code (if present)",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
    ],
    "opencode": [
        {
            "name": "AGENTS.md",
            "path": "AGENTS.md",
            "description": "AGENTS.md discovered by OpenCode",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
        {
            "name": "nested AGENTS.md",
            "path": "*/AGENTS.md",
            "description": "Nested AGENTS.md files discovered by OpenCode",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
    ],
    "vibe": [
        {
            "name": "AGENTS.md",
            "path": "AGENTS.md",
            "description": "AGENTS.md discovered by Vibe",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
    ],
    "gravity": [
        {
            "name": "AGENTS.md",
            "path": "AGENTS.md",
            "description": "AGENTS.md discovered by Gravity",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
    ],
    "ollama": [
        {
            "name": "AGENTS.md",
            "path": "AGENTS.md",
            "description": "AGENTS.md discovered by Ollama/Codex",
            "loading_condition": LoadingCondition.BACKEND_DISCOVERY,
        },
    ],
}


def inventory_aido_prompt_sources(
    mvp: MVP,
    work_item: WorkItem,
    phase: str,
    *,
    resume_context: str | None = None,
    triage_type: str | None = None,
    dev_a_worker_id: str | None = None,
) -> list[InstructionSource]:
    """Inventory AIDO prompt blocks for a given phase."""
    sources = []
    
    # MVP context block
    mvp_block = _build_mvp_context_block(mvp)
    sources.append(InstructionSource(
        category=SourceCategory.AIDO_PROMPT,
        name="mvp_context_block",
        path=None,
        content_hash=_hash_content(mvp_block),
        size_chars=len(mvp_block),
        estimated_tokens=_estimate_tokens(len(mvp_block)),
        loading_condition=LoadingCondition.ALWAYS,
        status=SourceStatus.INJECTED,
        phase=phase,
        description="MVP context header + objective + acceptance criteria",
    ))
    
    # Phase-specific instructions
    if phase in ("dev_a", "dev_fix"):
        instructions = _build_dev_instructions(
            work_item, resume_context=resume_context, triage=triage_type
        )
        sources.append(InstructionSource(
            category=SourceCategory.AIDO_PROMPT,
            name="dev_instructions",
            path=None,
            content_hash=_hash_content(instructions),
            size_chars=len(instructions),
            estimated_tokens=_estimate_tokens(len(instructions)),
            loading_condition=LoadingCondition.ALWAYS,
            status=SourceStatus.INJECTED,
            phase=phase,
            description="WorkItem title, criteria, resume/triage, execution rules, commit governance, completion",
        ))
    elif phase == "dev_b":
        if dev_a_worker_id is None:
            raise ValueError("dev_a_worker_id required for dev_b phase")
        instructions = _build_dev_b_instructions(
            work_item, dev_a_worker_id=dev_a_worker_id, resume_context=resume_context
        )
        sources.append(InstructionSource(
            category=SourceCategory.AIDO_PROMPT,
            name="dev_b_instructions",
            path=None,
            content_hash=_hash_content(instructions),
            size_chars=len(instructions),
            estimated_tokens=_estimate_tokens(len(instructions)),
            loading_condition=LoadingCondition.ALWAYS,
            status=SourceStatus.INJECTED,
            phase=phase,
            description="Corrective review framing, WorkItem title, criteria, resume, execution rules, commit governance, completion",
        ))
    
    return sources


def inventory_scoped_guides(
    work_item: WorkItem,
    workspace: Path,
    base_sha: str,
    phase: str,
    git_governance: GitGovernanceService,
) -> list[InstructionSource]:
    """Inventory scoped phase guides loaded from governed base."""
    if work_item.instruction_scope is None:
        return []
    
    if git_governance is None or base_sha is None:
        return []
    
    sources = []
    role = "review" if phase == "dev_b" else "dev"
    paths = ["AGENTS.md", f"resources/roles/{role}/AGENTS.md"]
    if phase == "dev_b":
        # DEV B also receives the QA role guide when it exists at the governed base
        # (WI-QA-01 criterion 4); its absence changes nothing.
        paths.append("resources/roles/qa/AGENTS.md")
    if work_item.instruction_scope == "frontend":
        paths.extend(("resources/roles/ux/AGENTS.md", "resources/roles/ui/AGENTS.md"))
    
    for path in paths:
        try:
            blob = git_governance.read_file_at(str(workspace), ref=base_sha, path=path)
            if blob is None:
                continue
            content = blob.decode("utf-8")
            sources.append(InstructionSource(
                category=SourceCategory.AIDO_PROMPT,
                name=f"scoped_guide_{path.replace('/', '_')}",
                path=path,
                content_hash=_hash_content(content),
                size_chars=len(content),
                estimated_tokens=_estimate_tokens(len(content)),
                loading_condition=LoadingCondition.CONDITIONAL_SCOPE,
                status=SourceStatus.INJECTED,
                phase=phase,
                description=f"Scoped phase guide from governed base: {path}",
            ))
        except Exception:
            # Guide not available at governed base
            sources.append(InstructionSource(
                category=SourceCategory.AIDO_PROMPT,
                name=f"scoped_guide_{path.replace('/', '_')}",
                path=path,
                content_hash=None,
                size_chars=0,
                estimated_tokens=0,
                loading_condition=LoadingCondition.CONDITIONAL_SCOPE,
                status=SourceStatus.AVAILABLE,
                phase=phase,
                description=f"Scoped phase guide (not found at governed base): {path}",
            ))
    
    return sources


def inventory_ralph_injections(
    backend: str,
    phase: str,
    *,
    memories_enabled: bool = True,
    tasks_enabled: bool = True,
    skills_enabled: bool = True,
) -> list[InstructionSource]:
    """Inventory Ralph's injected sources based on configuration."""
    sources = []
    
    # Memories
    sources.append(InstructionSource(
        category=SourceCategory.RALPH_INJECTION,
        name="memories",
        path=None,
        content_hash=None,  # Dynamic, depends on memory store
        size_chars=0,  # Variable, bounded by memory prime budget
        estimated_tokens=0,  # Variable
        loading_condition=LoadingCondition.BACKEND_DEPENDENT,
        status=SourceStatus.INJECTED if memories_enabled else SourceStatus.AVAILABLE,
        phase=phase,
        backend=backend,
        description="Ralph memories (patterns, decisions, fixes, context) via memory prime",
        loading_details={"config_key": "memories.enabled", "enabled": memories_enabled},
    ))
    
    # Tasks
    sources.append(InstructionSource(
        category=SourceCategory.RALPH_INJECTION,
        name="tasks",
        path=None,
        content_hash=None,
        size_chars=0,
        estimated_tokens=0,
        loading_condition=LoadingCondition.BACKEND_DEPENDENT,
        status=SourceStatus.INJECTED if tasks_enabled else SourceStatus.AVAILABLE,
        phase=phase,
        backend=backend,
        description="Ralph task list injected into prompt",
        loading_details={"config_key": "tasks.enabled", "enabled": tasks_enabled},
    ))
    
    # Skills
    sources.append(InstructionSource(
        category=SourceCategory.RALPH_INJECTION,
        name="skills",
        path=None,
        content_hash=None,
        size_chars=0,
        estimated_tokens=0,
        loading_condition=LoadingCondition.BACKEND_DEPENDENT,
        status=SourceStatus.INJECTED if skills_enabled else SourceStatus.AVAILABLE,
        phase=phase,
        backend=backend,
        description="Ralph skills (built-in and custom) injected into prompt",
        loading_details={"config_key": "skills.enabled", "enabled": skills_enabled},
    ))
    
    # Scratchpad (always present in Ralph 2.10+)
    sources.append(InstructionSource(
        category=SourceCategory.RALPH_INJECTION,
        name="scratchpad",
        path=".ralph/agent/scratchpad.md",
        content_hash=None,
        size_chars=0,
        estimated_tokens=0,
        loading_condition=LoadingCondition.BACKEND_DEPENDENT,
        status=SourceStatus.INJECTED,
        phase=phase,
        backend=backend,
        description="Ralph agent scratchpad content",
    ))
    
    # Handoff (always present in Ralph 2.10+)
    sources.append(InstructionSource(
        category=SourceCategory.RALPH_INJECTION,
        name="handoff",
        path=".ralph/agent/handoff.md",
        content_hash=None,
        size_chars=0,
        estimated_tokens=0,
        loading_condition=LoadingCondition.BACKEND_DEPENDENT,
        status=SourceStatus.INJECTED,
        phase=phase,
        backend=backend,
        description="Ralph handoff/summary from previous iteration",
    ))
    
    return sources


def inventory_backend_native_sources(
    backend: str,
    workspace: Path,
    phase: str,
) -> list[InstructionSource]:
    """Inventory backend-native discovered sources."""
    sources = []
    backend_sources = _BACKEND_NATIVE_SOURCES.get(backend, [])
    
    for src in backend_sources:
        path_str = src["path"]
        full_path = workspace / path_str
        
        if full_path.exists() and full_path.is_file():
            content = full_path.read_text()
            sources.append(InstructionSource(
                category=SourceCategory.BACKEND_NATIVE,
                name=src["name"],
                path=path_str,
                content_hash=_hash_content(content),
                size_chars=len(content),
                estimated_tokens=_estimate_tokens(len(content)),
                loading_condition=LoadingCondition.BACKEND_DISCOVERY,
                status=SourceStatus.DISCOVERED,
                phase=phase,
                backend=backend,
                description=src["description"],
            ))
        elif "*" in path_str:
            # Glob pattern - check for any matches
            parent = workspace / Path(path_str).parent
            pattern = Path(path_str).name
            if parent.exists():
                for match in parent.glob(pattern):
                    if match.is_file():
                        content = match.read_text()
                        sources.append(InstructionSource(
                            category=SourceCategory.BACKEND_NATIVE,
                            name=src["name"],
                            path=str(match.relative_to(workspace)),
                            content_hash=_hash_content(content),
                            size_chars=len(content),
                            estimated_tokens=_estimate_tokens(len(content)),
                            loading_condition=LoadingCondition.BACKEND_DISCOVERY,
                            status=SourceStatus.DISCOVERED,
                            phase=phase,
                            backend=backend,
                            description=src["description"],
                        ))
        else:
            # File not found - available but not discovered
            sources.append(InstructionSource(
                category=SourceCategory.BACKEND_NATIVE,
                name=src["name"],
                path=path_str,
                content_hash=None,
                size_chars=0,
                estimated_tokens=0,
                loading_condition=LoadingCondition.BACKEND_DISCOVERY,
                status=SourceStatus.AVAILABLE,
                phase=phase,
                backend=backend,
                description=src["description"] + " (not found)",
            ))
    
    return sources


def inventory_full_instruction_sources(
    mvp: MVP,
    work_item: WorkItem,
    phase: str,
    workspace: Path,
    backend: str,
    *,
    git_governance: GitGovernanceService | None = None,
    base_sha: str | None = None,
    resume_context: str | None = None,
    triage_type: str | None = None,
    dev_a_worker_id: str | None = None,
    memories_enabled: bool = True,
    tasks_enabled: bool = True,
    skills_enabled: bool = True,
) -> list[InstructionSource]:
    """Complete inventory of all instruction sources for a worker execution."""
    all_sources = []
    
    # AIDO prompt blocks
    all_sources.extend(inventory_aido_prompt_sources(
        mvp, work_item, phase,
        resume_context=resume_context,
        triage_type=triage_type,
        dev_a_worker_id=dev_a_worker_id,
    ))
    
    # Scoped guides (if instruction_scope is set)
    if git_governance and base_sha:
        all_sources.extend(inventory_scoped_guides(
            work_item, workspace, base_sha, phase, git_governance
        ))
    
    # Ralph injections
    all_sources.extend(inventory_ralph_injections(
        backend, phase,
        memories_enabled=memories_enabled,
        tasks_enabled=tasks_enabled,
        skills_enabled=skills_enabled,
    ))
    
    # Backend native discovery
    all_sources.extend(inventory_backend_native_sources(
        backend, workspace, phase
    ))
    
    return all_sources


def summarize_inventory(sources: list[InstructionSource]) -> dict[str, Any]:
    """Summarize inventory by category and status."""
    summary = {
        "total_sources": len(sources),
        "by_category": {},
        "by_status": {},
        "by_phase": {},
        "total_chars": 0,
        "total_estimated_tokens": 0,
        "injected_chars": 0,
        "injected_tokens": 0,
        "discovered_chars": 0,
        "discovered_tokens": 0,
    }
    
    for src in sources:
        # By category
        cat = src.category.value
        if cat not in summary["by_category"]:
            summary["by_category"][cat] = {"count": 0, "chars": 0, "tokens": 0}
        summary["by_category"][cat]["count"] += 1
        summary["by_category"][cat]["chars"] += src.size_chars
        summary["by_category"][cat]["tokens"] += src.estimated_tokens
        
        # By status
        status = src.status.value
        if status not in summary["by_status"]:
            summary["by_status"][status] = {"count": 0, "chars": 0, "tokens": 0}
        summary["by_status"][status]["count"] += 1
        summary["by_status"][status]["chars"] += src.size_chars
        summary["by_status"][status]["tokens"] += src.estimated_tokens
        
        # By phase
        if src.phase not in summary["by_phase"]:
            summary["by_phase"][src.phase] = {"count": 0, "chars": 0, "tokens": 0}
        summary["by_phase"][src.phase]["count"] += 1
        summary["by_phase"][src.phase]["chars"] += src.size_chars
        summary["by_phase"][src.phase]["tokens"] += src.estimated_tokens
        
        # Totals
        summary["total_chars"] += src.size_chars
        summary["total_estimated_tokens"] += src.estimated_tokens
        
        if src.status == SourceStatus.INJECTED:
            summary["injected_chars"] += src.size_chars
            summary["injected_tokens"] += src.estimated_tokens
        elif src.status == SourceStatus.DISCOVERED:
            summary["discovered_chars"] += src.size_chars
            summary["discovered_tokens"] += src.estimated_tokens
    
    return summary


def export_inventory_json(sources: list[InstructionSource], output_path: Path) -> None:
    """Export inventory to JSON file."""
    data = {
        "sources": [
            {
                "category": src.category.value,
                "name": src.name,
                "path": src.path,
                "content_hash": src.content_hash,
                "size_chars": src.size_chars,
                "estimated_tokens": src.estimated_tokens,
                "loading_condition": src.loading_condition.value,
                "status": src.status.value,
                "phase": src.phase,
                "backend": src.backend,
                "description": src.description,
                "loading_details": dict(src.loading_details),
            }
            for src in sources
        ],
        "summary": summarize_inventory(sources),
        "cli_versions": collect_cli_versions(
            sorted({src.backend for src in sources if src.backend})
        ),
    }
    output_path.write_text(json.dumps(data, indent=2))