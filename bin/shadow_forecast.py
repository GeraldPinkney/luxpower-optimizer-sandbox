#!/usr/bin/env python3
"""Cron entry point: daily shadow forecast capture and scoring."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.shadow_forecast import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
