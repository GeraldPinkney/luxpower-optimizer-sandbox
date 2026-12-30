#!/usr/bin/env python3
"""Cron entry point: standalone LuxPower job runner (supercronic / CLI)."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.job_runner import main

if __name__ == "__main__":
    sys.exit(main())
