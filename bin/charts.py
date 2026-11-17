#!/usr/bin/env python3
"""Cron entry point: solar dashboard render and Nextcloud publish."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from luxpower.charts import (
    DASHBOARD_TEMPLATE_FILE,
    DAV_ENV_FILE,
    HA_ENV_FILE,
    REMOTE_DASHBOARD_PATH,
    dashboard_html_path,
    main,
)

if __name__ == "__main__":
    sys.exit(main(
        output_file=dashboard_html_path(),
        template_file=DASHBOARD_TEMPLATE_FILE,
        ha_env_file=HA_ENV_FILE,
        dav_env_file=DAV_ENV_FILE,
        remote_path=REMOTE_DASHBOARD_PATH,
    ))
