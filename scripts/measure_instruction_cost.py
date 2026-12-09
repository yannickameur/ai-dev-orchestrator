#!/usr/bin/env python3
"""Measure instruction cost for WI-MEAS-01.

Runs a bounded real DEV A and DEV B phase on non-paid NVIDIA workers,
collecting observed tokens, reads, iterations, inactivity kills, duration.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

# Add src to path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from orchestrator.engine import OrchestratorEngine
from orchestrator.worker_registry import WorkerRegistry
from orchestrator.project_config import ProjectConfig
from orchestrator.instruction_inventory import (
    inventory_full_instruction_sources,
    summarize_inventory,
    export_inventory_json,
    SourceCategory,
    SourceStatus,
)
from orchestrator.project_state import MVP, WorkItem, WorkItemStatus, MVPStatus


def create_temp_aido_yaml(
    workspace: Path,
    worker_registry_path: Path,
    enable_nvidia: bool = True,
) -> Path:
    """Create a temporary aido.yaml for measurement.
    
    The workspace must be an existing Git repo (the actual project workspace).
    The temp directory is used for config files only.
    """
    
    # Read the original worker registry
    import yaml
    with open(worker_registry_path) as f:
        workers_doc = yaml.safe_load(f)
    
    # Enable NVIDIA worker if requested
    if enable_nvidia:
        for worker in workers_doc.get("workers", []):
            if worker.get("worker_id") == "nvidia_opencode":
                worker["enabled"] = True
                print("Enabled NVIDIA OpenCode worker")
    
    # Write modified worker registry to temp location
    temp_workers_path = workspace / "workers.yaml"
    with open(temp_workers_path, "w") as f:
        yaml.dump(workers_doc, f)
    
    # Use the actual project workspace (which is a Git repo)
    actual_workspace = Path(".").resolve()
    
    # Create aido.yaml - use the actual workspace (which is a Git repo)
    aido_yaml = f"""schema_version: 1

project:
  id: measure-instruction-cost
  name: Instruction Cost Measurement
  workspace: "{actual_workspace}"
  state_dir: "{actual_workspace / '.aido-state-measure'}"

workers:
  registry: "{temp_workers_path}"

execution:
  permission_mode: unrestricted

git:
  base_branch: main

mvp:
  id: mvp-measure
  objective: |
    Measure the instruction context cost for a worker execution.
    This is a simple test WorkItem to observe tokens, reads, iterations.
  acceptance_criteria:
    - "Execute a simple file creation task"

work_items:
  - id: wi-measure-dev-a
    title: "Create a simple test file"
    required_capabilities: [development]
    dependencies: []
    acceptance_criteria:
      - "Create a file test_output.txt with content 'hello world'"

qa:
  - id: qa-verify
    kind: unit_test
    argv: ["test", "-f", "test_output.txt"]
    timeout_seconds: 60
    required: true
"""
    aido_path = workspace / "aido-measure.yaml"
    aido_path.write_text(aido_yaml)
    return aido_path


async def run_measurement(
    aido_path: Path,
    worker_registry: WorkerRegistry,
    max_cycles: int = 2,
) -> dict:
    """Run the measurement and collect metrics."""
    
    print(f"Opening engine with {aido_path}")
    engine = OrchestratorEngine.open(
        str(aido_path),
        worker_registry=worker_registry,
    )
    
    print("Validating configuration...")
    snapshot = engine.validate()
    print(f"Project: {snapshot.name}, Workers: {snapshot.enabled_worker_count}, Providers: {snapshot.providers}")
    
    print("Probing workers...")
    provider_snapshots = engine.probe_workers()
    for ps in provider_snapshots:
        print(f"  {ps.provider}: available={ps.available}, reason={ps.reason}")
        if ps.installed_models:
            print(f"    Installed models: {ps.installed_models}")
    
    # Run the work item
    print(f"Running up to {max_cycles} cycles...")
    start_time = time.time()
    result = engine.run(max_cycles=max_cycles)
    duration = time.time() - start_time
    
    print(f"Run completed in {duration:.1f}s")
    print(f"Cycles run: {result.cycles_run}")
    print(f"All terminal: {result.all_terminal}")
    print(f"Reached max cycles: {result.reached_max_cycles}")
    
    for wi in result.work_items:
        print(f"  WorkItem {wi.work_item_id}: status={wi.status}")
        if wi.last_execution:
            print(f"    Execution: worker={wi.last_execution.worker_id}, provider={wi.last_execution.provider}, status={wi.last_execution.status}")
            print(f"    Duration: {wi.last_execution.started_at} -> {wi.last_execution.finished_at}")
    
    return {
        "duration_seconds": duration,
        "cycles_run": result.cycles_run,
        "all_terminal": result.all_terminal,
        "reached_max_cycles": result.reached_max_cycles,
        "work_items": [
            {
                "work_item_id": wi.work_item_id,
                "status": wi.status,
                "execution": {
                    "worker_id": wi.last_execution.worker_id if wi.last_execution else None,
                    "provider": wi.last_execution.provider if wi.last_execution else None,
                    "status": wi.last_execution.status if wi.last_execution else None,
                    "started_at": wi.last_execution.started_at if wi.last_execution else None,
                    "finished_at": wi.last_execution.finished_at if wi.last_execution else None,
                } if wi.last_execution else None,
            }
            for wi in result.work_items
        ],
        "events": [
            {"kind": e.kind, "timestamp": e.timestamp, "work_item_id": e.work_item_id}
            for e in result.events
        ],
        "diagnostics": [
            {
                "work_item_id": d.work_item_id,
                "phase": d.phase,
                "worker_id": d.worker_id,
                "provider": d.provider,
                "backend": d.backend,
                "execution_status": d.execution_status,
                "business_verdict": d.business_verdict,
                "summary": d.summary,
            }
            for d in result.diagnostics
        ],
    }


def inventory_instructions(
    workspace: Path,
    aido_path: Path,
) -> list:
    """Inventory all instruction sources."""
    print("Loading configuration for instruction inventory...")
    config = ProjectConfig.load(str(aido_path))
    mvp = config.mvp
    
    # Create MVP object
    mvp_obj = MVP(
        mvp_id=mvp.id,
        project_id=config.project.id,
        objective=mvp.objective,
        acceptance_criteria=mvp.acceptance_criteria,
        status=MVPStatus.PLANNED,
    )
    
    # Create WorkItem objects
    work_items = []
    for wi_config in config.work_items:
        work_items.append(WorkItem(
            work_item_id=wi_config.id,
            mvp_id=mvp.id,
            title=wi_config.title,
            required_capabilities=wi_config.required_capabilities,
            dependencies=wi_config.dependencies,
            acceptance_criteria=wi_config.acceptance_criteria,
            status=WorkItemStatus.READY,
            blocked_reason=None,
            instruction_scope=wi_config.instruction_scope,
        ))
    
    # Inventory for each phase and backend - use the actual project workspace
    project_workspace = config.project.workspace
    all_sources = []
    for wi in work_items:
        for phase in ["dev_a", "dev_b"]:
            for backend in ["opencode"]:  # NVIDIA uses opencode backend
                dev_a_worker_id = "dummy-dev-a-worker" if phase == "dev_b" else None
                sources = inventory_full_instruction_sources(
                    mvp_obj, wi, phase, project_workspace, backend,
                    memories_enabled=True,
                    tasks_enabled=True,
                    skills_enabled=True,
                    dev_a_worker_id=dev_a_worker_id,
                )
                all_sources.extend(sources)
    
    return all_sources


def main():
    parser = argparse.ArgumentParser(description="Measure instruction cost for WI-MEAS-01")
    parser.add_argument("--output", type=Path, default=Path("measurement_results.json"), help="Output file")
    parser.add_argument("--inventory-output", type=Path, default=Path("instruction_inventory.json"), help="Inventory output file")
    parser.add_argument("--max-cycles", type=int, default=2, help="Max cycles to run")
    parser.add_argument("--skip-run", action="store_true", help="Skip actual run, only do inventory")
    args = parser.parse_args()
    
    workspace = Path(".").resolve()
    worker_registry_path = workspace / "config" / "workers.yaml"
    
    print("=== WI-MEAS-01: Measure instruction cost ===")
    print(f"Workspace: {workspace}")
    print(f"Worker registry: {worker_registry_path}")
    
    # Create temporary configuration
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir_path = Path(tmpdir)
        aido_path = create_temp_aido_yaml(tmpdir_path, worker_registry_path)
        print(f"Created temp aido.yaml: {aido_path}")
        
        # Load worker registry
        worker_registry = WorkerRegistry.load(str(aido_path.parent / "workers.yaml"))
        print(f"Loaded worker registry: {len(worker_registry.enabled_workers())} enabled workers")
        
        # Inventory instruction sources
        print("\n--- Instruction Inventory ---")
        sources = inventory_instructions(tmpdir_path, aido_path)
        summary = summarize_inventory(sources)
        
        print(f"Total sources: {summary['total_sources']}")
        print(f"Total chars: {summary['total_chars']}")
        print(f"Total estimated tokens: {summary['total_estimated_tokens']}")
        print(f"Injected chars: {summary['injected_chars']} ({summary['injected_tokens']} tokens)")
        print(f"Discovered chars: {summary['discovered_chars']} ({summary['discovered_tokens']} tokens)")
        print("\nBy category:")
        for cat, data in summary["by_category"].items():
            print(f"  {cat}: {data['count']} sources, {data['chars']} chars, {data['tokens']} tokens")
        print("\nBy status:")
        for status, data in summary["by_status"].items():
            print(f"  {status}: {data['count']} sources, {data['chars']} chars, {data['tokens']} tokens")
        
        # Export inventory
        export_inventory_json(sources, args.inventory_output)
        print(f"\nInventory exported to {args.inventory_output}")
        
        if not args.skip_run:
            # Run actual measurement
            print("\n--- Running Measurement ---")
            run_results = asyncio.run(run_measurement(aido_path, worker_registry, args.max_cycles))
            
            # Combine results
            final_results = {
                "inventory_summary": summary,
                "run_results": run_results,
            }
            
            with open(args.output, "w") as f:
                json.dump(final_results, f, indent=2)
            print(f"\nResults exported to {args.output}")
        else:
            with open(args.output, "w") as f:
                json.dump({"inventory_summary": summary}, f, indent=2)
            print(f"\nInventory-only results exported to {args.output}")


if __name__ == "__main__":
    main()