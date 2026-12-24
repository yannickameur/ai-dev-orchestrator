"""Evidence of *new* work, the only thing that can extend a DEV budget.

Activity (bytes, event counters, heartbeats) proves that a process is alive,
and a loop produces as much of it as real work does. Novelty is stricter:

- a tool action that **succeeded** and was never seen in this execution,
  identified by a digest of its input (never of its output, which often
  carries timestamps);
- a content state of the repository (tracked and untracked, non-ignored
  files) never seen in this execution. Going back to an earlier state, or
  staging/committing content already seen, is not new. (The ``git commit``
  command itself is a tool action like any other.)

A reading that fails proves nothing and never stops the execution.

Each proof is consumed by the :meth:`ProgressEvidence.advanced` call that
first sees it, so it can never justify two extensions. This cannot recognise
a business loop that keeps inventing new actions; the finite number of
extensions stops that one.

Sources per backend: Claude's ``stream-json`` records, and for OpenAI/Codex
and NVIDIA/OpenCode a private file of digests written by their bridge. Other
backends only have the repository state.
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Callable

from orchestrator.public_output import ClaudePublicOutputFilter

#: Planning and bookkeeping tools: their input changes without any work.
_CLAUDE_IGNORED_TOOLS = frozenset({"TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "ToolSearch"})
#: Input fields a model rewrites freely for the very same action.
_COSMETIC_INPUT_KEYS = frozenset({"description", "timeout"})


class _ClaudeActions(ClaudePublicOutputFilter):
    """Same bounded NDJSON reassembly as the public filter; publishes nothing."""

    def __init__(self, found: Callable[[str], None]) -> None:
        super().__init__(lambda _stream, _text: None)
        self._found = found
        self._pending_actions: dict[str, str] = {}

    def _publish(self, line: str) -> None:
        try:
            record = json.loads(line)
            content = record["message"]["content"]
            kind = record["type"]
        except (ValueError, TypeError, KeyError, RecursionError):
            return
        if kind not in ("assistant", "user") or not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            if kind == "assistant" and block.get("type") == "tool_use":
                name, tool_input, use_id = block.get("name"), block.get("input"), block.get("id")
                if (
                    isinstance(name, str) and name not in _CLAUDE_IGNORED_TOOLS
                    and isinstance(tool_input, dict) and isinstance(use_id, str)
                ):
                    relevant = {k: v for k, v in tool_input.items() if k not in _COSMETIC_INPUT_KEYS}
                    action = json.dumps([name, relevant], sort_keys=True)
                    self._pending_actions[use_id] = hashlib.sha256(action.encode()).hexdigest()
            elif kind == "user" and block.get("type") == "tool_result":
                use_id = block.get("tool_use_id")
                digest = self._pending_actions.pop(use_id, None) if isinstance(use_id, str) else None
                if digest is not None and not block.get("is_error"):
                    self._found(digest)


class ProgressEvidence:
    def __init__(
        self, *, repo_state: Callable[[], str | None], actions_file: Path | None = None,
        claude_stream: bool = False,
    ) -> None:
        self._repo_state = repo_state
        self._actions_file = actions_file
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._new = False
        self._repo_baselined = False
        self._claude = _ClaudeActions(self._record) if claude_stream else None
        self.advanced()  # the starting state is never progress

    def feed(self, stream: str, text: str) -> None:
        if self._claude is not None:
            self._claude.feed(stream, text)

    def _record(self, proof: str) -> None:
        with self._lock:
            if proof not in self._seen:
                self._seen.add(proof)
                self._new = True

    def advanced(self) -> bool:
        """Whether anything never seen before appeared since the last call."""
        if self._actions_file is not None:
            try:
                lines = self._actions_file.read_text(errors="replace").split("\n")[:-1]
            except (OSError, ValueError):
                lines = []
            for line in lines:
                self._record(f"action:{line}")
        try:
            state = self._repo_state()
        except Exception:  # fail-soft; details may name files, so none are logged
            state = None
        if state is not None:
            with self._lock:
                if not self._repo_baselined:
                    self._repo_baselined = True
                    self._seen.add(f"repo:{state}")
            self._record(f"repo:{state}")
        with self._lock:
            new, self._new = self._new, False
        return new
