#!/usr/bin/env python3
"""Cron entry point: solar dashboard render and Nextcloud publish."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.charts import main

if __name__ == "__main__":
    sys.exit(main())
