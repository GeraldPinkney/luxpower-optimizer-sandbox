#!/bin/bash
# Daily forecast-performance review shim (P-41). Hermes cron runs this;
# stdout is delivered verbatim, non-zero exit alerts.
cd /opt/data/scripts || exit 1
exec /opt/hermes/.venv/bin/python3 tools/forecast_daily_review.py "$@"