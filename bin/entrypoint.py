#!/usr/bin/env python3
"""Container entry point: fail-loud DB gate, process supervisor, and operational subcommands."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.entrypoint import main

if __name__ == "__main__":
    sys.exit(main())
