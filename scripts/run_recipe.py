#!/usr/bin/env python3
"""Run a Python acceptance ("recette") script and handle its failure here.

    python3 run_recipe.py SCRIPT [ARGS...]

The script runs as with ``python3 SCRIPT ARGS``. An uncaught exception prints
its traceback and exits 1, so it stays a failure without reaching the system
crash reporter. ``SystemExit`` keeps its own code. Standard library only.
"""

import os
import runpy
import sys
import traceback


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: run_recipe.py SCRIPT [ARGS...]", file=sys.stderr)
        return 2
    script = sys.argv[1]
    sys.argv = sys.argv[1:]
    if not sys.flags.safe_path:  # sibling imports resolve as in a direct run
        sys.path[0] = os.path.dirname(os.path.realpath(script))
    try:
        runpy.run_path(os.path.abspath(script), run_name="__main__")
    except (SystemExit, KeyboardInterrupt):
        raise
    except BaseException as exc:
        sys.stdout.flush()
        traceback.print_exc()
        print(f"RECIPE FAILED: {script}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
