"""Automated documentation-vs-code drift contract tests (Issue #162).

Pins objective, code-derived facts across active documentation so future schema,
grading-version, tariff, planner-constant, or entry-point changes cannot silently
drift from README/docs/runbooks in CI.

Historical archives (`docs/archive/`) and dated reviews (`docs/reviews/`) are
intentionally excluded.
"""

from __future__ import annotations

import pathlib
import re

from luxpower import common as lpc
from luxpower import db as ldb
from luxpower import planner

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


def test_current_schema_sql_file_exists():
    sql_path = REPO_ROOT / "docs" / "db" / f"schema_v{ldb.SCHEMA_VERSION}.sql"
    assert sql_path.is_file(), f"missing schema SQL file for SCHEMA_VERSION={ldb.SCHEMA_VERSION}: {sql_path}"


def test_operational_docs_reference_current_schema_and_avoid_stale_current_pins():
    cur = ldb.SCHEMA_VERSION
    checked_docs = (
        "deploy/README.md",
        "docs/deployment-architecture.md",
        "docs/return-to-service.md",
        "AGENTS.md",
    )
    stale_patterns = (
        re.compile(r"\bexpected v(\d+)\b"),
        re.compile(r"\bSCHEMA_VERSION\s*=\s*(\d+)\b"),
        re.compile(r"SCHEMA_VERSION`\s*\(`v(\d+)`\)"),
        re.compile(r"\(schema v(\d+)\)(?!.*introduced)"),
        re.compile(r"expected integer version \(`v(\d+)`"),
        re.compile(r"requires schema >= v(\d+)"),
    )
    for rel in checked_docs:
        text = _read(rel)
        assert f"v{cur}" in text, f"{rel} does not mention current schema v{cur}"
        for pat in stale_patterns:
            for m in pat.finditer(text):
                found = int(m.group(1))
                assert found == cur, (
                    f"{rel} pins stale schema v{found} in {m.group(0)!r}; "
                    f"current SCHEMA_VERSION is {cur}"
                )


def test_planner_policy_doc_matches_constants_versions_and_tariff_env_vars():
    text = _read("docs/planner-and-policy.md")

    # Parser & grading cohort versions must match src/luxpower/common.py
    assert f"FORECAST_PARSER_VERSION = {lpc.FORECAST_PARSER_VERSION}" in text
    assert f"GRADING_VERSION = {lpc.GRADING_VERSION}" in text

    # All 6 Octopus Flux env overrides read by optimizer.get_live_tariffs()
    for env_var in (
        "IMPORT_TARIFF_OFFPEAK_P",
        "IMPORT_TARIFF_DAY_P",
        "IMPORT_TARIFF_PEAK_P",
        "EXPORT_TARIFF_OFFPEAK_P",
        "EXPORT_TARIFF_DAY_P",
        "EXPORT_TARIFF_PEAK_P",
    ):
        assert env_var in text, f"docs/planner-and-policy.md missing tariff env override {env_var}"

    # #64 02:05 charge start offset, #55 raw solar calibration, #123 Option A bill-delta
    assert "AC_CHARGE_START_OFFSET_MINUTES" in text
    assert f"02:{planner.AC_CHARGE_START_OFFSET_MINUTES:02d}" in text
    assert "expected_solar_raw_kwh" in text
    assert "expected_bill_delta_gbp" in text
    assert "bill_delta_gbp" in text
    assert "exportable_kwh / ETA_CHARGE" in text

    # Core planner constants table matches src/luxpower/planner.py values
    expected_snippets = (
        f"`{planner.BATTERY_CAPACITY_KWH:.1f} kWh`",
        f"`{planner.MIN_BUFFER_PERCENT:.1f}%`",
        f"`{planner.FORCED_DISCHARGE_MIN_SOC_PERCENT:.1f}%`",
        f"`{planner.ETA_CHARGE}`",
        f"`{planner.ETA_DISCHARGE}`",
        f"`{planner.INVERTER_MAX_POWER_W:.1f} W`",
        f"`{planner.DRIFT_THRESHOLD_PCT:.1f}%`",
        f"`{planner.MIN_EXPORTABLE_KWH} kWh`",
    )
    for snippet in expected_snippets:
        assert snippet in text, f"docs/planner-and-policy.md missing or drifted constant value {snippet}"


def test_readme_and_stage2_docs_reflect_current_gate_contract():
    readme = _read("README.md")
    assert "is_current_forecast_parser" in readme
    assert "is_current_grading_version" in readme or f"GRADING_VERSION = {lpc.GRADING_VERSION}" in readme

    stage2 = _read("docs/stage2-control-path.md")
    assert "parser-v2/v3 mismatch" not in stage2, (
        "docs/stage2-control-path.md still claims the resolved parser-v2/v3 mismatch"
    )
    assert "ApprovalToken" in stage2
    assert "WManageProtocolError" in stage2


def test_script_inventory_lists_all_bin_entrypoints_and_no_active_removed_shims():
    inv = _read("docs/script-inventory.md")
    bin_scripts = sorted(p.name for p in (REPO_ROOT / "bin").glob("*.py"))
    assert bin_scripts, "expected tracked bin/*.py scripts"
    for name in bin_scripts:
        assert name in inv, f"docs/script-inventory.md missing bin/{name}"

    # Verify the active repo table does not claim removed home-infra shims still live here
    before_extracted = inv.split("## Extracted", 1)[0]
    for removed in (
        "backup_watchdog.py",
        "container_update_check.py",
        "container_log_watchdog.py",
        "bin/sync_nextcloud_log.py",
    ):
        assert removed not in before_extracted, (
            f"docs/script-inventory.md still lists removed shim {removed} in active repo section"
        )
    assert "/opt/data/cron/jobs.json" not in before_extracted


def test_adr_index_links_all_adr_files():
    adr_dir = REPO_ROOT / "docs" / "adr"
    index_text = (adr_dir / "README.md").read_text(encoding="utf-8")
    adr_files = sorted(
        p.name for p in adr_dir.glob("[0-9][0-9][0-9][0-9]-*.md") if p.name != "0000-template.md"
    )
    assert adr_files, "expected numbered ADR files"
    for fname in adr_files:
        assert fname in index_text, f"docs/adr/README.md missing link to {fname}"


def test_active_docs_avoid_deleted_sh_wrappers_and_stdlib_only_claim():
    deleted_wrappers = (
        "luxpower_sim_pass1.sh",
        "luxpower_sim_pass2.sh",
        "luxpower_trial_log.sh",
        "forecast_plane_probe_daily.sh",
        "forecast_daily_review.sh",
        "kitchen_solar_publish.sh",
        "verify_daily_catchup_daily.sh",
    )
    excluded_parts = {"archive", "reviews", "adr"}
    doc_paths = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "requirements-dev.txt",
        REPO_ROOT / "deploy" / "README.md",
        REPO_ROOT / "deploy" / "docker-compose.yml",
    ]
    for md in sorted((REPO_ROOT / "docs").rglob("*.md")):
        if excluded_parts.intersection(md.relative_to(REPO_ROOT / "docs").parts):
            continue
        doc_paths.append(md)

    for path in doc_paths:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        assert "Production code is stdlib-only" not in text, (
            f"{rel} falsely claims 'Production code is stdlib-only' (websockets is a runtime dep)"
        )
        for wrapper in deleted_wrappers:
            assert wrapper not in text, (
                f"{rel} references deleted root wrapper {wrapper!r}; use bin/*.py or job ID"
            )
