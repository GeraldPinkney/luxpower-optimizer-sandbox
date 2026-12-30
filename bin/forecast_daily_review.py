#!/usr/bin/env python3
"""Cron entry point: daily forecast performance review (P-41)."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.forecast_daily_review import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
