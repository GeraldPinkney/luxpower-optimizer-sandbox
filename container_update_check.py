#!/usr/bin/env python3
"""Cron compatibility entry point; implementation and tests live in /opt/data/ops."""
import runpy

runpy.run_path("/opt/data/ops/container_update_check.py", run_name="__main__")
