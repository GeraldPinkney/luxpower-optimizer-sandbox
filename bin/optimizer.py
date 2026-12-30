#!/usr/bin/env python3
"""Cron entry point: LuxPower optimizer pass (Pass 1 morning / Pass 2 evening)."""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.optimizer import _run_post_pass_charts_hook, run_optimization


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    pass_mode = args[0] if args else "PASS_1_MORNING"
    dry_run_flag = "--execute" not in args
    print(f"=== LuxPower Optimizer Engine v2.1 ({pass_mode} | Dry Run: {dry_run_flag}) ===")
    res = run_optimization(mode=pass_mode, dry_run=dry_run_flag)
    print(json.dumps(res, indent=2))
    if res.get("status") == "API_TIMEOUT_FALLBACK":
        return 1
    _run_post_pass_charts_hook()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
