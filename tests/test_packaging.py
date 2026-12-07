"""Packaging contract for the ai-dev-orchestrator distribution.

Guards against regressions in WI: rename the PyPI distribution name away
from the third-party-owned "orchestrator" while keeping the importable
package name ("orchestrator") unchanged.

Since the engine/library boundary (P13.5) and AIDO Code's own product
cutover (that project's M1.4/M8), this distribution no longer installs
the "aido" console script itself — AIDO Code is now its sole owner (see
``README.md``/``ROADMAP.md``, "engine/library boundary"). The legacy
``orchestrator.cli`` module remains importable (existing tests still
call ``cli.main()`` directly), it is simply never installed as a
console script by a normal ``pip install ai-dev-orchestrator``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

with (REPO_ROOT / "pyproject.toml").open("rb") as pyproject_file:
    PROJECT_METADATA = tomllib.load(pyproject_file)["project"]


def test_no_product_console_script_declared():
    """AIDO Code, not this engine, owns the ``aido`` console script — a
    normal ``pip install ai-dev-orchestrator`` must never re-claim it."""
    assert "scripts" not in PROJECT_METADATA


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory) -> Path:
    out_dir = tmp_path_factory.mktemp("dist")
    # No --no-build-isolation: the CI environment isn't guaranteed to have
    # "wheel" preinstalled, so let pip create its own isolated build env
    # per build-system.requires (setuptools), same as a real `pip install`.
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(REPO_ROOT), "--no-deps", "-w", str(out_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    wheels = list(out_dir.glob("*.whl"))
    assert len(wheels) == 1, wheels
    return wheels[0]


def test_wheel_builds_with_correct_metadata(built_wheel):
    wheel_path = built_wheel
    assert wheel_path.name.startswith("ai_dev_orchestrator-0.2.8-")
