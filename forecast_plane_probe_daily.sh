#!/bin/bash
# Daily: score yesterday's per-plane forecasts, then capture today's (P-43).
cd /opt/data/scripts || exit 1
/opt/hermes/.venv/bin/python3 tools/forecast_plane_probe.py run 2>&1 | tail -20
