#!/usr/bin/env python3
"""Cron entry point: daily per-plane Forecast.Solar scoring (P-43)."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.forecast_plane_probe import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
