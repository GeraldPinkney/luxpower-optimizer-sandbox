#!/usr/bin/env python3
"""Cron entry point: 2-minute LuxPower telemetry sync into Home Assistant."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.ha_sync import run_cli

if __name__ == "__main__":
    sys.exit(run_cli())
