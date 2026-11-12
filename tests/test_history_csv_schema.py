"""Tests for the optimizer history CSV schema contract and its repair tool.

Three schema versions (12/14/20 columns) share one header in the live file, so a
row's width is the only record of what wrote it. These tests pin the append guard,
the lossless repair tool (including its refusal to guess an unknown width), the
gate's ability to count a day once the file is repaired, and the fail-open fixes
around a missing evening row.

Converted from the script-style runner (TASK-41). Labels are kept verbatim as
assertion messages; the order-dependent narrative became independent cases, each
rebuilding the fixture file it needs, so the apply step can no longer change what a
later assertion sees. tempfile became tmp_path.
"""
import csv
import importlib.util
import os

import pytest

import luxpower_common as lpc
import luxpower_optimizer_trial_log as tl

V1 = lpc.HISTORY_CSV_SCHEMA_VERSIONS[12][1]
V2 = lpc.HISTORY_CSV_SCHEMA_VERSIONS[14][1]
V3 = lpc.HISTORY_CSV_SCHEMA_VERSIONS[20][1]
FIELDS = list(lpc.HISTORY_CSV_FIELDS)
IDX = {c: i for i, c in enumerate(FIELDS)}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DRIFTED_ROWS = [
    list(V1),
    ["2026-10-08T11:29:00+00:00", "PASS_1_MORNING", "99.0", "65.0", "5.24", "65.0",
     "ENABLED", "0.0", "0", "True", "0.5", "DRY_RUN_SUCCESS"],
    ["2026-10-15T02:00:00+00:00", "PASS_1_MORNING", "20.0", "20.0", "6.1", "60.0",
     "ENABLED", "1.5", "120", "True", "0.31", "SUCCESS", "0.0", "False"],
    ["2026-10-17T15:30:00+00:00", "PASS_2_EVENING", "80.0", "79.0", "10.7", "55.0",
     "DISABLED", "5.8", "400", "True", "0.70", "SUCCESS", "-1.0", "False",
     "2", "42.0", "MEASURED", "0.98", "7", "True"],
]


@pytest.fixture(scope="module")
def tool():
    path = os.path.join(ROOT, "tools", "repair_optimizer_history_schema.py")
    spec = importlib.util.spec_from_file_location("repair_history", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def drifted(tmp_path):
    """A file exactly like the live one: v1 header, rows of 12/14/20 values."""
    path = tmp_path / "drifted.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(DRIFTED_ROWS)
    return path


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


# --- guard: drift is refused, match is allowed, new file is allowed --------------

def test_a_drifted_header_raises(drifted):
    detail = ""
    try:
        lpc.guard_csv_header(str(drifted), lpc.HISTORY_CSV_FIELDS)
    except lpc.SchemaDriftError as exc:
        detail = str(exc)
    assert detail, "drifted header raises SchemaDriftError"
    assert "forecast_parser_version" in detail, "the error names the missing column"


def test_a_matching_header_is_allowed_to_append(tmp_path):
    matched = tmp_path / "matched.csv"
    with open(matched, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(lpc.HISTORY_CSV_FIELDS)
    allowed = True
    try:
        lpc.guard_csv_header(str(matched), lpc.HISTORY_CSV_FIELDS)
    except lpc.SchemaDriftError:
        allowed = False
    assert allowed, "matching header is allowed to append"


def test_a_new_or_absent_file_is_allowed(tmp_path):
    fresh = tmp_path / "fresh.csv"
    lpc.guard_csv_header(str(fresh), lpc.HISTORY_CSV_FIELDS)  # raises if refused
    assert not os.path.exists(fresh), "a new/absent file is allowed"


# --- writer refuses to append into a drifted file --------------------------------

def test_the_optimizer_writer_calls_the_schema_guard():
    with open(os.path.join(ROOT, "luxpower_optimizer.py"), encoding="utf-8") as f:
        src = f.read()
    assert "guard_csv_header(CSV_LOG_FILE" in src, \
        "the optimizer writer calls the schema guard"


# --- repair tool: lossless, refuses unknown widths -------------------------------

def test_the_repair_plan_is_lossless(tool, drifted):
    rows_out, _, unresolved = tool.plan_migration(str(drifted))
    assert not unresolved and len(rows_out) == 3, "repair reads every known width"
    assert all(len(r) == 20 for r in rows_out), "all rows come out 20 wide"
    assert rows_out[0][IDX["status"]] == "DRY_RUN_SUCCESS", \
        "a v1 row keeps its status column"
    assert (rows_out[1][IDX["soc_drift_percent"]] == "0.0"
            and rows_out[1][IDX["status"]] == "SUCCESS"), \
        "a v2 row keeps soc_drift_percent at its own name"
    assert rows_out[2][IDX["forecast_parser_version"]] == "2", \
        "a v3 row keeps its parser version"
    assert rows_out[0][IDX["forecast_parser_version"]] == "", \
        "no value is invented for a column the row predates"
    before = read_rows(drifted)[1:]
    assert tool.verify(before, rows_out) == [], "the migration verifies lossless"


def test_an_unknown_row_width_is_refused(tool, tmp_path):
    weird = tmp_path / "weird.csv"
    with open(weird, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([list(V1), ["x"] * 13])
    _, _, unresolved = tool.plan_migration(str(weird))
    assert len(unresolved) == 1, "an unknown row width is refused, not guessed"
    rc = tool.main(["--file", str(weird), "--apply"])
    assert rc == 2, "the tool exits non-zero on an unknown width"
    assert len(read_rows(weird)[1][0]) == 1, "nothing was written when refusing"


# --- apply writes a backup and a readable file -----------------------------------

def test_apply_writes_a_backup_and_a_readable_file(tool, drifted):
    rc = tool.main(["--file", str(drifted), "--apply"])
    assert rc == 0, "apply exits 0"
    backups = [f for f in os.listdir(drifted.parent) if f.startswith("drifted.csv.bak.")]
    assert len(backups) == 1, "apply leaves a timestamped backup"
    with open(drifted, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        stored = list(reader)
    assert all(r.get("forecast_parser_version") is not None for r in stored), \
        "after migration every row is readable by column name"
    assert reader.fieldnames == FIELDS, "the migrated file no longer drifts"


# --- the gate can finally count a day -------------------------------------------

def test_the_gate_counts_a_day_once_the_schema_is_current():
    gate_rows = [
        {"operating_day": "2026-10-18", "soc_err_pts": "3.0",
         "forecast_parser_version": str(lpc.FORECAST_PARSER_VERSION)},
        {"operating_day": "2026-10-17", "soc_err_pts": "62.0",
         "forecast_parser_version": "1"},
    ]
    ok, considered, _ = tl.stage1_gate(rows=gate_rows)
    assert (ok, considered) == (1, 1), "a current-parser day can count towards the gate"
    _, cons0, detail0 = tl.stage1_gate(rows=gate_rows[1:])
    assert cons0 == 0, "legacy-parser days still do not count"
    assert any("no qualifying days" in d for d in detail0), \
        "the gate explains why nothing counted"


# --- fail-open fixes -------------------------------------------------------------

def test_the_fail_open_fixes_are_in_place():
    with open(os.path.join(ROOT, "luxpower_optimizer_trial_log.py"), encoding="utf-8") as f:
        tlsrc = f.read()
    assert 'fnum(p2, "exportable_surplus_kwh", 0.0)' not in tlsrc, \
        "missing Pass 2 no longer becomes 0 kWh expected export"
    assert '"floor_breach": ("" if min_soc_evening is None' in tlsrc, \
        "a missing evening SoC is stored as unknown, not as no-breach"
    assert "Evening SoC floor: UNKNOWN" in tlsrc, \
        "the report says UNKNOWN instead of ok"
