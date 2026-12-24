"""One private ``TMPDIR`` per governed execution (QA command or worker).

The engine removes only the directory it created itself, and only once no
process of the launched session is alive. Nothing else is ever scanned, aged
out or deleted; anything that cannot be removed is kept and reported.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path

from orchestrator.posix_subprocess import SessionReport

logger = logging.getLogger(__name__)


class ExecutionTmp:
    """Creates the directory; ``close()`` removes it and says what happened.

    Raises ``OSError`` when the directory cannot be created."""

    def __init__(self, base: Path) -> None:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A short name: Unix socket paths built under TMPDIR are length-limited.
        self.path = Path(tempfile.mkdtemp(prefix="x", dir=base))
        created = os.lstat(self.path)
        self._identity = (created.st_dev, created.st_ino)
        self.session = SessionReport()
        #: Set by a caller that cannot prove its processes are gone.
        self.keep_reason: str | None = None

    def close(self) -> tuple[str, ...]:
        """Never raises: a cleanup problem is a note, never a verdict."""
        notes: list[str] = []
        if self.session.leftovers:
            notes.append(
                f"terminated {len(self.session.leftovers)} process(es) left in the session: "
                + ", ".join(self.session.leftovers[:10])
            )
        problem = self.keep_reason or self._remove()
        if problem is not None:
            notes.append(f"TMPDIR kept at {self.path}: {problem}")
        for note in notes:
            logger.warning("%s", note)
        return tuple(notes)

    def _remove(self) -> str | None:
        if self.session.alive():
            return "processes of the session are still alive"
        try:
            found = os.lstat(self.path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            return type(exc).__name__
        if not stat.S_ISDIR(found.st_mode) or (found.st_dev, found.st_ino) != self._identity:
            return "it is no longer the directory this execution created"
        try:
            shutil.rmtree(self.path)  # symlinks inside are removed, never followed
        except OSError as exc:
            return f"could not be removed ({type(exc).__name__})"
        return None
