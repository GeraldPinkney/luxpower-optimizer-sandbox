#!/usr/bin/env python3
"""Cron entry point: Stage 0 trial logger."""

import datetime
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.trial_log import default_operating_day, main

if __name__ == "__main__":
    args = list(sys.argv[1:])
    force = "--force" in args
    days = [a for a in args if not a.startswith("--")]
    day = datetime.date.fromisoformat(days[0]) if days else default_operating_day()
    sys.exit(main(day=day, force=force))
