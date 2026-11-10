#!/usr/bin/env python3
"""Manual compatibility entry point; implementation and tests live in /opt/data/ops."""
import runpy

runpy.run_path("/opt/data/ops/github_device_auth_poll.py", run_name="__main__")
