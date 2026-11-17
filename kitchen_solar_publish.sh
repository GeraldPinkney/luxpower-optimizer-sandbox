#!/usr/bin/env bash
# Kitchen panel solar page: render and publish to the Pi. Silent on success; a
# failed publish prints one body line at exit 0 so the scheduler delivers it.
set -euo pipefail

cd /opt/data/scripts
exec /opt/data/venvs/luxpower-tests/bin/python bin/solar_page.py
