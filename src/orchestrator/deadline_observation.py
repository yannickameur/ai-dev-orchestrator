"""One local, best-effort record per eligible development attempt."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from orchestrator.posix_subprocess import TimedObservation


def dev_deadline_observation(phase: str, execution_id: str, workspace: Path) -> TimedObservation | None:
    directory = os.environ.get("AIDO_DEV_DEADLINE_DIR")
    if phase not in ("dev_a", "dev_b") or not directory or not os.path.isabs(directory):
        return None
    # Only the engine's opaque UUID, never arbitrary caller/worker text.
    if not re.fullmatch("[0-9a-f]{32}", execution_id):
        return None

    def record(elapsed: float) -> None:
        # All filesystem access stays off the supervision loop. Keep the
        # journal outside the audited worktree, even through symlinks.
        root = Path(directory).resolve(strict=True)
        tree = workspace.resolve(strict=True)
        for parent in (tree, *tree.parents):
            if (parent / ".git").exists():
                tree = parent
                break
        if root.is_relative_to(tree):
            return
        event = {
            "kind": "execution.dev_deadline_observation",
            "execution_id": execution_id,
            "phase": phase,
            "elapsed_seconds": round(elapsed, 3),
            "local_signal": "indeterminate",
            "cloud_judge": "unavailable",
            "cloud_requested": False,
            "simulated_decision": "stop",
            "reason": "Arrêt par défaut. Juge non sollicité et aucune preuve fiable de progression.",
        }
        data = (json.dumps(event, ensure_ascii=False) + "\n").encode()
        fd = os.open(root / f"{execution_id}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)

    return TimedObservation(840.0, record)
