"""One private ``TMPDIR`` per governed execution (QA command or worker).

The engine removes only the directory it created itself, and only once no
process of the launched session or marked descendant is known to be alive.
Anything that cannot be removed is kept and reported.

A throwaway script that fails makes Ubuntu's Python crash hook (Apport) write a
report to ``/var/crash``, which pops up a desktop alert. ``APPORT_REPORT_DIR``
keeps those reports in the private directory; ``close()`` logs them instead.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

from orchestrator.posix_subprocess import EXECUTION_MARK_ENV, SessionReport

logger = logging.getLogger(__name__)

_MAX_REPORTS = 10
_MAX_REPORT_BYTES = 1_000_000
_MAX_REASON_CHARS = 300


def _describe_crash(report: Path) -> str:
    """Which script failed, when and why, on one bounded line."""
    when = datetime.fromtimestamp(report.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    with report.open("rb") as stream:
        text = stream.read(_MAX_REPORT_BYTES).decode("utf-8", errors="replace")
    script = re.search(r"^ExecutablePath: (.+)$", text, re.M)
    what = script.group(1) if script else report.name
    traceback = re.search(r"^Traceback:.*\n((?: .*\n?)+)", text, re.M)
    if traceback:
        # The script's own line (outermost frame) and the exception, the first
        # line back at the margin; the last pair when exceptions are chained.
        frames = re.findall(r"^   File .*, line (\d+).*\n(?:  .*\n)*(?: (\S.*))?", traceback.group(1), re.M)
        if frames:
            what += f" line {frames[-1][0]}: {frames[-1][1]}"
    return f"script crashed at {when}: {what[:_MAX_REASON_CHARS]}"


class ExecutionTmp:
    """Creates the directory; ``close()`` removes it and says what happened.

    Raises ``OSError`` when the directory cannot be created."""

    def __init__(self, base: Path, *, context: str = "") -> None:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A short name: Unix socket paths built under TMPDIR are length-limited.
        self.path = Path(tempfile.mkdtemp(prefix="x", dir=base))
        created = os.lstat(self.path)
        self._identity = (created.st_dev, created.st_ino)
        #: Unique mark of this execution, transmitted to every descendant via
        #: the environment so processes that detached into another session can
        #: still be found and terminated at the end of the execution (WI-PROC-01).
        self.mark = uuid.uuid4().hex
        self._crash_dir = self.path / "crash"
        #: Who the logged notes are about: WorkItem, worker or check, run.
        self._context = f"{context}: " if context else ""
        self.session = SessionReport()
        #: Set by a caller that cannot prove its processes are gone.
        self.keep_reason: str | None = None

    def env(self) -> dict[str, str]:
        return {
            "TMPDIR": str(self.path),
            "APPORT_REPORT_DIR": str(self._crash_dir),
            #: Every descendant inherits this mark; the end-of-execution sweep
            #: terminates every same-user process that still bears it, even
            #: outside the launched session (WI-PROC-01).
            EXECUTION_MARK_ENV: self.mark,
        }

    def close(self) -> tuple[str, ...]:
        """Never raises: a cleanup problem is a note, never a verdict."""
        notes = self._crash_notes()
        if self.session.leftovers:
            notes.append(
                f"terminated {len(self.session.leftovers)} process(es) left by the execution: "
                + ", ".join(self.session.leftovers[:10])
            )
        if self.session.survivors:
            notes.append(
                f"{len(self.session.survivors)} marked process(es) still alive after cleanup: "
                + ", ".join(self.session.survivors[:10])
            )
        problem = self.keep_reason or self.session.cleanup_error or self._remove()
        if problem is not None:
            notes.append(f"TMPDIR kept at {self.path}: {problem}")
        for note in notes:
            logger.warning("%s%s", self._context, note)
        return tuple(notes)

    def _crash_notes(self) -> list[str]:
        try:
            reports = sorted(p for p in self._crash_dir.glob("*.crash") if stat.S_ISREG(p.lstat().st_mode))
            return [_describe_crash(report) for report in reports[:_MAX_REPORTS]]
        except OSError as exc:
            return [f"crash reports could not be read ({type(exc).__name__})"]

    def _remove(self) -> str | None:
        if self.session.survivors:
            return "marked processes are still alive"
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
