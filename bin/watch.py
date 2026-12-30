#!/usr/bin/env python3
"""Cron entry point: hourly inverter active-event watchdog."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.watch import main

if __name__ == "__main__":
    sys.exit(main())
