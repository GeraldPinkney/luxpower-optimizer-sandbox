#!/usr/bin/env python3
"""CLI entry point: post-pass analysis and performance reporting (TASK-5)."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.post_analysis import main

if __name__ == "__main__":
    arg_day = sys.argv[1] if len(sys.argv) > 1 else None
    sys.exit(main(day=arg_day))
