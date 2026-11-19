#!/bin/bash
# Daily: score yesterday's per-plane forecasts, then capture today's (P-43).
# No wrapper may pipe its script: a pipeline reports the last command's status, which is how an
# ImportError was recorded as success on 19 Nov (P-72). Let cron capture the output.
cd /opt/data/scripts || exit 1
exec /opt/hermes/.venv/bin/python3 bin/forecast_plane_probe.py run
