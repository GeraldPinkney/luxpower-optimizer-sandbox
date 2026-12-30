#!/usr/bin/env python3
"""Cron entry point: P-64 daily catch-up verification."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.verify_daily_catchup import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
