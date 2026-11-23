#!/usr/bin/env python3
"""Cron compatibility entry point; implementation and tests live in /opt/data/ops."""
import runpy

runpy.run_path("/opt/data/ops/kitchen_panel_watch.py", run_name="__main__")
