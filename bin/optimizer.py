#!/usr/bin/env python3
"""Cron entry point: LuxPower optimizer pass (Pass 1 morning / Pass 2 evening)."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.optimizer import _run_post_pass_charts_hook, run_optimization

if __name__ == "__main__":
    pass_mode = sys.argv[1] if len(sys.argv) > 1 else "PASS_1_MORNING"
    dry_run_flag = "--execute" not in sys.argv
    print(f"=== LuxPower Optimizer Engine v2.2 ({pass_mode} | Dry Run: {dry_run_flag}) ===")
    res = run_optimization(mode=pass_mode, dry_run=dry_run_flag)
    print(json.dumps(res, indent=2))
    if res.get("status") != "API_TIMEOUT_FALLBACK":
        _run_post_pass_charts_hook()
