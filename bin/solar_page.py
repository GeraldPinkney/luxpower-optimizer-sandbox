#!/usr/bin/env python3
"""CLI entry point: 1280x800 kitchen-display solar page render and SSH publish."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.solar_page import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
