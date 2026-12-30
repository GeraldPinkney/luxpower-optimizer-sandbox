#!/usr/bin/env python3
"""Service entry point: strictly read-only LuxPower HTTP monitoring API."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.status_server import main

if __name__ == "__main__":
    sys.exit(main())
