"""``scripts/run_recipe.py``: a failing recipe stays a failure and never reaches ``sys.excepthook``."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_RUNNER = Path(__file__).resolve().parent.parent / "scripts" / "run_recipe.py"
_HOOKED = "GLOBAL-HOOK-REACHED"
_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x00"

# Stands in for the distribution's crash hook: records any uncaught exception.
_HARNESS = f"""
import os, runpy, sys
sys.excepthook = lambda *exc: print({_HOOKED!r}, file=sys.stderr)
sys.argv = sys.argv[1:]
sys.path[0] = os.path.dirname(sys.argv[0])
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def _script(tmp_path: Path, body: str, name: str = "recipe.py") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _run(*argv: object, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    # -S: no sitecustomize, so no system crash reporter can ever see these failures.
    return subprocess.run(
        [sys.executable, "-S", "-B", "-c", _HARNESS, *map(str, argv)], cwd=cwd, capture_output=True, timeout=30,
    )


def _adb_screencap(decode: str) -> str:
    """A recipe reading a PNG from a child process, as ``adb exec-out screencap -p`` does."""
    child = f"import sys; sys.stdout.buffer.write({_PNG!r})"
    return f"""
        import subprocess, sys
        from pathlib import Path
        fake_adb = [sys.executable, "-S", "-c", {child!r}]
        out = subprocess.run(fake_adb, capture_output=True, check=True, {decode}).stdout
        Path("screen.png").write_bytes(out)
        sys.stdout.buffer.write(out)
    """


@pytest.mark.parametrize("body,error", [
    ("after = {}\nassert after['back'] == 1", b"KeyError: 'back'"),
    (_adb_screencap("text=True, encoding='utf-8'"), b"UnicodeDecodeError"),
    ("assert 1 == 2, 'wrong screen'", b"AssertionError: wrong screen"),
    ("def broken(:\n    pass", b"SyntaxError"),
])
def test_failure_is_explicit_non_zero_and_handled(tmp_path: Path, body: str, error: bytes) -> None:
    script = _script(tmp_path, body)

    direct = _run(script, cwd=tmp_path)
    assert direct.returncode == 1 and _HOOKED.encode() in direct.stderr  # control: unhandled without the runner

    result = _run(_RUNNER, script, cwd=tmp_path)

    assert result.returncode == 1
    assert _HOOKED.encode() not in result.stderr
    assert b"Traceback (most recent call last)" in result.stderr and error in result.stderr
    assert f"RECIPE FAILED: {script}".encode() in result.stderr
    assert not (tmp_path / "screen.png").exists()


def test_binary_capture_is_byte_identical(tmp_path: Path) -> None:
    result = _run(_RUNNER, _script(tmp_path, _adb_screencap("text=False")), cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == _PNG and (tmp_path / "screen.png").read_bytes() == _PNG
    assert result.stderr == b""


@pytest.mark.parametrize("call,code,stderr", [
    ("sys.exit(0)", 0, b""), ("sys.exit(3)", 3, b""), ("sys.exit('device missing')", 1, b"device missing"),
])
def test_system_exit_is_preserved(tmp_path: Path, call: str, code: int, stderr: bytes) -> None:
    result = _run(_RUNNER, _script(tmp_path, f"import sys\n{call}"), cwd=tmp_path)

    assert result.returncode == code and result.stderr.strip() == stderr


def test_arguments_cwd_file_and_sibling_imports_match_a_direct_run(tmp_path: Path) -> None:
    (tmp_path / "recipe").mkdir()
    (tmp_path / "work").mkdir()
    _script(tmp_path / "recipe", "VALUE = 'helper'", "ui_helper.py")
    _script(tmp_path / "recipe", """
        import os, sys
        import ui_helper
        if __name__ == "__main__":
            print(sys.argv[1:], os.getcwd(), __file__, ui_helper.VALUE, sys.path[0], sep="|")
    """)
    argv = ("../recipe/recipe.py", "--scenario", "back", "two words")

    direct = _run(tmp_path / "recipe" / "recipe.py", *argv[1:], cwd=tmp_path / "work")
    result = _run(_RUNNER, *argv, cwd=tmp_path / "work")

    assert result.returncode == 0, result.stderr
    assert result.stdout == direct.stdout and b"two words" in result.stdout


@pytest.mark.parametrize("argv,code", [((), 2), (("absent.py",), 1)])
def test_no_runnable_script_is_never_a_success(tmp_path: Path, argv: tuple[str, ...], code: int) -> None:
    result = _run(_RUNNER, *argv, cwd=tmp_path)

    assert result.returncode == code and result.stderr
    assert _HOOKED.encode() not in result.stderr
