import datetime
import xml.etree.ElementTree as ET

import pytest


def test_compute_metrics_normal_and_zero_expected():
    from luxpower import post_analysis as pa

    m = pa.compute_metrics(
        expected_solar_kwh=10.0,
        actual_solar_kwh=8.5,
        expected_load_kwh=12.0,
        actual_load_kwh=13.0,
        expected_soc_pct=60.0,
        actual_soc_pct=55.0,
        expected_gbp=2.0,
        realized_gbp=1.5,
    )
    assert m["delta_solar_kwh"] == pytest.approx(-1.5)
    assert m["delta_load_kwh"] == pytest.approx(1.0)
    assert m["delta_soc_pct"] == pytest.approx(-5.0)
    assert m["realization_ratio"] == pytest.approx(0.75)

    m_zero = pa.compute_metrics(
        expected_solar_kwh=1.0,
        actual_solar_kwh=1.0,
        expected_load_kwh=1.0,
        actual_load_kwh=1.0,
        expected_soc_pct=50.0,
        actual_soc_pct=50.0,
        expected_gbp=0.0,
        realized_gbp=0.5,
    )
    assert m_zero["realization_ratio"] is None


def test_no_csv_left_in_post_analysis():
    from luxpower import post_analysis as pa

    assert not hasattr(pa, "append_csv_row")
    assert not hasattr(pa, "DEFAULT_CSV_PATH")


def test_db_upsert_is_idempotent_and_withholds_faulted_ratio(tmp_path):
    from luxpower import db as ldb
    from luxpower import post_analysis as pa

    db_file = str(tmp_path / "test.db")
    con = ldb.connect(db_file)
    ldb.ensure_schema(con)
    con.close()

    pa.upsert_row(
        {
            "day": "2026-11-17",
            "expected_solar_kwh": 3.36,
            "actual_solar_kwh": 4.174,
            "delta_solar_kwh": 0.814,
            "expected_load_kwh": 6.602,
            "actual_load_kwh": 10.615,
            "delta_load_kwh": 4.013,
            "expected_soc_pct": 45.0,
            "actual_soc_pct": 21.0,
            "delta_soc_pct": -24.0,
            "expected_gbp": 0.41,
            "realized_gbp": -0.28,
            "realization_ratio": -0.6829,
            "data_quality": "FAULTED",
        },
        db_path=db_file,
    )
    # Second run for the same day must upsert (no duplicate) and withhold FAULTED ratio
    pa.upsert_row(
        {
            "day": "2026-11-17",
            "expected_solar_kwh": 3.36,
            "actual_solar_kwh": 4.174,
            "delta_solar_kwh": 0.814,
            "expected_load_kwh": 6.602,
            "actual_load_kwh": 10.615,
            "delta_load_kwh": 4.013,
            "expected_soc_pct": 45.0,
            "actual_soc_pct": 21.0,
            "delta_soc_pct": -24.0,
            "expected_gbp": 0.41,
            "realized_gbp": -0.28,
            "realization_ratio": None,
            "data_quality": "FAULTED",
        },
        db_path=db_file,
    )
    rows = ldb.post_analysis_rows(db_file)
    assert len(rows) == 1
    assert rows[0]["day"] == "2026-11-17"
    assert rows[0]["data_quality"] == "FAULTED"
    assert rows[0]["realization_ratio"] is None


def test_render_performance_page_includes_scorecard_and_svg():
    from luxpower import post_analysis as pa

    rows = [
        {
            "day": "2026-11-16",
            "expected_solar_kwh": 4.0,
            "actual_solar_kwh": 4.2,
            "delta_solar_kwh": 0.2,
            "expected_load_kwh": 8.0,
            "actual_load_kwh": 7.5,
            "delta_load_kwh": -0.5,
            "expected_soc_pct": 55.0,
            "actual_soc_pct": 56.0,
            "delta_soc_pct": 1.0,
            "expected_gbp": 1.20,
            "realized_gbp": 1.08,
            "realization_ratio": 0.90,
            "data_quality": "MEASURED",
        },
        {
            "day": "2026-11-17",
            "expected_solar_kwh": 3.36,
            "actual_solar_kwh": 4.174,
            "delta_solar_kwh": 0.814,
            "expected_load_kwh": 6.602,
            "actual_load_kwh": 10.615,
            "delta_load_kwh": 4.013,
            "expected_soc_pct": 45.0,
            "actual_soc_pct": 21.0,
            "delta_soc_pct": -24.0,
            "expected_gbp": 0.41,
            "realized_gbp": -0.28,
            "realization_ratio": None,
            "data_quality": "FAULTED",
        },
    ]
    html = pa.render_performance_page(rows)
    assert "Optimizer Performance" in html
    assert "<svg" in html
    assert "90%" in html or "0.90" in html
    assert "FAULTED" in html


def test_publish_performance_sensor_posts_expected_payload(monkeypatch):
    from luxpower import post_analysis as pa

    posted = []
    monkeypatch.setattr(
        pa.lpc,
        "update_ha_sensor",
        lambda env, entity_id, state, attrs: posted.append((entity_id, state, attrs)) or True,
    )
    ok = pa.publish_performance_sensor(
        {"HA_URL": "http://ha.test", "HA_TOKEN": "tok"},
        {"day": "2026-11-18", "realization_ratio": 0.75, "delta_solar_kwh": -1.5, "data_quality": "MEASURED"},
    )
    assert ok is True
    assert len(posted) == 1
    assert posted[0][0] == "sensor.luxpower_optimizer_performance"
    assert posted[0][1] == 0.75
    assert posted[0][2]["day"] == "2026-11-18"


def test_main_missing_ha_env_exits_1_and_prints_one_line(tmp_path, capsys):
    from luxpower import post_analysis as pa

    rc = pa.main(
        ha_env_file=str(tmp_path / "missing.env"),
        db_path=str(tmp_path / "test.db"),
    )
    out = capsys.readouterr().out.strip().splitlines()
    assert rc == 1
    assert len(out) == 1


def test_optimizer_post_pass_charts_hook_is_non_fatal(monkeypatch):
    from luxpower import optimizer as opt
    from luxpower import charts

    called = []

    def _boom():
        called.append(True)
        raise RuntimeError("webdav down")

    monkeypatch.setattr(charts, "main", _boom)
    opt._run_post_pass_charts_hook()
    assert called == [True]


def test_render_performance_page_includes_chart_legends():
    from luxpower import post_analysis as pa

    html = pa.render_performance_page(
        rows=[
            {
                "day": "2026-11-18",
                "expected_gbp": 1.0,
                "realized_gbp": 0.8,
                "realization_ratio": 0.8,
                "delta_solar_kwh": 0.5,
                "delta_load_kwh": -0.3,
                "delta_soc_pct": 1.0,
                "data_quality": "MEASURED",
            }
        ],
        rolling_24h=[{"hour": "00", "expected_kwh": 0.25, "actual_kwh": 0.30}],
    )
    for label in ("Expected £", "Realized £", "Solar Δ", "Load Δ", "Expected kWh/h", "Actual kWh/h"):
        assert label in html


def _init_temp_db(tmp_path):
    from luxpower import db as ldb

    db_file = str(tmp_path / "test.db")
    con = ldb.connect(db_file)
    try:
        ldb.ensure_schema(con)
    finally:
        con.close()
    return db_file


def test_evaluate_day_missing_p1_returns_none_expectations_and_deltas(tmp_path, monkeypatch):
    from luxpower import post_analysis as pa
    from luxpower import trial_log as tl

    db_file = _init_temp_db(tmp_path)
    day = datetime.date(2026, 11, 18)

    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    def fake_fetch(env, entity, start, end):
        if entity == tl.ENTITY_SOC:
            return [
                (datetime.datetime(2026, 11, 18, 10, 0, tzinfo=datetime.timezone.utc), 40.0),
                (datetime.datetime(2026, 11, 18, 14, 0, tzinfo=datetime.timezone.utc), 55.0),
            ]
        if entity == tl.ENTITY_SOLAR:
            return [(datetime.datetime(2026, 11, 18, 12, 0, tzinfo=datetime.timezone.utc), 1000.0)]
        return []

    monkeypatch.setattr(pa.lpc, "fetch_history", fake_fetch)

    row = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file, events=[])
    assert row["expected_solar_kwh"] is None
    assert row["delta_solar_kwh"] is None
    assert row["expected_soc_pct"] is None
    assert row["actual_soc_pct"] == 55.0
    assert row["delta_soc_pct"] is None
    assert row["expected_gbp"] is None
    assert row["realization_ratio"] is None


def test_evaluate_day_no_soc_before_1530_leaves_actual_and_delta_soc_none(tmp_path, monkeypatch):
    from luxpower import db as ldb
    from luxpower import post_analysis as pa
    from luxpower import trial_log as tl

    db_file = _init_temp_db(tmp_path)
    con = ldb.connect(db_file)
    try:
        ldb.upsert_history(
            con,
            {
                "timestamp": "2026-11-18T02:00:00+00:00",
                "execution_pass": "PASS_1_MORNING",
                "solar_forecast_today_kwh": 5.0,
                "expected_soc_1530": 60.0,
                "estimated_savings_gbp": 1.20,
            },
        )
        con.commit()
    finally:
        con.close()

    day = datetime.date(2026, 11, 18)
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    def fake_fetch(env, entity, start, end):
        if entity == tl.ENTITY_SOC:
            return [
                (datetime.datetime(2026, 11, 18, 16, 0, tzinfo=datetime.timezone.utc), 50.0),
                (datetime.datetime(2026, 11, 18, 17, 0, tzinfo=datetime.timezone.utc), 45.0),
            ]
        return []

    monkeypatch.setattr(pa.lpc, "fetch_history", fake_fetch)

    row = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file, events=[])
    assert row["expected_soc_pct"] == 60.0
    assert row["actual_soc_pct"] is None
    assert row["delta_soc_pct"] is None

    pa.upsert_row(row, db_path=db_file)
    stored = ldb.post_analysis_rows(db_file)
    assert len(stored) == 1
    assert stored[0]["actual_soc_pct"] is None
    assert stored[0]["delta_soc_pct"] is None

    html = pa.render_performance_page(stored)
    assert "SoC \u2014" in html


def test_evaluate_day_dst_window_bounds_utc(tmp_path, monkeypatch):
    from luxpower import post_analysis as pa
    from luxpower import trial_log as tl

    db_file = _init_temp_db(tmp_path)
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    cases = [
        (
            datetime.date(2026, 3, 29),
            datetime.datetime(2026, 3, 30, 1, 0, tzinfo=datetime.timezone.utc),
            datetime.datetime(2026, 3, 29, 0, 0, tzinfo=datetime.timezone.utc),
            datetime.datetime(2026, 3, 29, 23, 0, tzinfo=datetime.timezone.utc),
        ),
        (
            datetime.date(2026, 10, 25),
            datetime.datetime(2026, 10, 26, 2, 0, tzinfo=datetime.timezone.utc),
            datetime.datetime(2026, 10, 24, 23, 0, tzinfo=datetime.timezone.utc),
            datetime.datetime(2026, 10, 26, 0, 0, tzinfo=datetime.timezone.utc),
        ),
    ]

    for day, exp_day_end_utc, exp_solar_start_utc, exp_solar_end_utc in cases:
        seen = {}

        def fake_fetch(env, entity, start, end, _seen=seen):
            _seen[entity] = (start, end)
            return []

        monkeypatch.setattr(pa.lpc, "fetch_history", fake_fetch)
        pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file, events=[])

        _, day_end = seen[tl.ENTITY_SOC]
        solar_start, solar_end = seen[tl.ENTITY_SOLAR]
        assert day_end.astimezone(datetime.timezone.utc) == exp_day_end_utc
        assert solar_start.astimezone(datetime.timezone.utc) == exp_solar_start_utc
        assert solar_end.astimezone(datetime.timezone.utc) == exp_solar_end_utc


def test_render_gbp_svg_negative_realized_stays_inside_plot_bounds():
    from luxpower import post_analysis as pa

    svg = pa._render_gbp_svg(
        [
            {
                "day": "2026-11-17",
                "expected_gbp": 0.41,
                "realized_gbp": -2.50,
                "realization_ratio": None,
                "data_quality": "MEASURED",
            },
            {
                "day": "2026-11-18",
                "expected_gbp": 2.00,
                "realized_gbp": 1.50,
                "realization_ratio": 0.75,
                "data_quality": "MEASURED",
            },
        ]
    )
    root = ET.fromstring(svg)
    rects = root.findall(".//rect")
    assert len(rects) == 4
    for rect in rects:
        y = float(rect.attrib["y"])
        h = float(rect.attrib["height"])
        assert y >= 20.0
        assert y + h <= 195.0


def _seed_post_analysis_expectations(db_file, day):
    from luxpower import db as ldb

    local = datetime.datetime.now().astimezone().tzinfo
    con = ldb.connect(db_file)
    try:
        ldb.upsert_history(
            con,
            {
                "timestamp": datetime.datetime.combine(day, datetime.time(2, 0), tzinfo=local).isoformat(),
                "execution_pass": "PASS_1_MORNING",
                "solar_forecast_today_kwh": 6.0,
                "expected_soc_1530": 60.0,
                "estimated_savings_gbp": 0.50,
            },
        )
        ldb.upsert_history(
            con,
            {
                "timestamp": datetime.datetime.combine(day, datetime.time(15, 30), tzinfo=local).isoformat(),
                "execution_pass": "PASS_2_EVENING",
                "solar_forecast_today_kwh": 6.0,
                "expected_soc_1530": 60.0,
                "estimated_savings_gbp": 0.70,
            },
        )
        con.commit()
    finally:
        con.close()


def _mock_pa_ha_history(day, soc_hm_vals):
    local = datetime.datetime.now().astimezone().tzinfo

    def at(hh, mm):
        return datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local)

    soc_samples = [(at(hh, mm), val) for hh, mm, val in soc_hm_vals]
    solar_samples = [(at(10, 0), 2000.0), (at(12, 0), 0.0)]
    cons_samples = [(at(8, 0), 1000.0), (at(12, 0), 0.0)]
    export_samples = [(at(16, 0), 1000.0), (at(18, 0), 0.0)]
    import_samples = [(at(2, 0), 500.0), (at(4, 0), 0.0)]

    def fetch(env, entity, start, end):
        from luxpower import trial_log as tl

        if entity == tl.ENTITY_SOC:
            return soc_samples
        if entity == tl.ENTITY_SOLAR:
            return solar_samples
        if entity == tl.ENTITY_CONSUMPTION:
            return cons_samples
        if entity == tl.ENTITY_EXPORT:
            return export_samples
        if entity == tl.ENTITY_IMPORT:
            return import_samples
        return []

    return fetch


def test_evaluate_day_w000_faulted_grades_faulted_and_nulls_derived_fields(tmp_path, monkeypatch):
    from luxpower import db as ldb
    from luxpower import post_analysis as pa

    db_file = _init_temp_db(tmp_path)
    day = datetime.date(2026, 11, 18)
    _seed_post_analysis_expectations(db_file, day)

    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})
    monkeypatch.setattr(
        pa.lpc,
        "fetch_history",
        _mock_pa_ha_history(day, [(2, 0, 21.0), (10, 51, 18.0), (15, 30, 20.0), (18, 0, 25.0)]),
    )
    events = [
        {
            "id": "71007422",
            "event": "W000",
            "status": "CLOSE",
            "startTime": "2026-11-18 02:00:00",
            "renormalTime": "2026-11-18 22:00:00",
        }
    ]
    env = {"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}
    row = pa.evaluate_day(env, day, db_path=db_file, events=events)

    assert row["data_quality"] == "FAULTED"
    assert row["realization_ratio"] is None
    assert row["delta_soc_pct"] is None
    assert row["actual_soc_pct"] == 20.0
    assert row["actual_solar_kwh"] == 4.0
    assert row["actual_load_kwh"] == 4.0
    assert row["expected_solar_kwh"] == 6.0
    assert row["expected_load_kwh"] == 12.0
    assert row["expected_soc_pct"] == 60.0
    assert row["expected_gbp"] == 1.2
    assert row["realized_gbp"] is not None
    assert "W000 20.0h in day (#71007422)" in row["notes"]

    pa.upsert_row(row, db_path=db_file)
    stored = ldb.post_analysis_rows(db_file)
    assert len(stored) == 1
    assert stored[0]["data_quality"] == "FAULTED"
    assert stored[0]["realization_ratio"] is None
    assert stored[0]["delta_soc_pct"] is None
    assert stored[0]["actual_soc_pct"] == 20.0
    assert stored[0]["actual_solar_kwh"] == 4.0
    assert stored[0]["actual_load_kwh"] == 4.0
    assert stored[0]["realized_gbp"] == row["realized_gbp"]

    posted = []
    monkeypatch.setattr(
        pa.lpc,
        "update_ha_sensor",
        lambda e, entity_id, state, attrs: posted.append((entity_id, state, attrs)) or True,
    )
    pa.publish_performance_sensor(env, row)
    assert len(posted) == 1
    assert posted[0][0] == "sensor.luxpower_optimizer_performance"
    assert posted[0][1] is None
    assert posted[0][2]["realization_ratio"] is None
    assert posted[0][2]["delta_soc_pct"] is None


def test_upsert_and_publish_withhold_faulted_ratio_and_delta_soc(tmp_path, monkeypatch):
    from luxpower import db as ldb
    from luxpower import post_analysis as pa

    db_file = _init_temp_db(tmp_path)
    faulted_payload = {
        "day": "2026-11-18",
        "expected_solar_kwh": 6.0,
        "actual_solar_kwh": 4.0,
        "delta_solar_kwh": -2.0,
        "expected_load_kwh": 12.0,
        "actual_load_kwh": 4.0,
        "delta_load_kwh": -8.0,
        "expected_soc_pct": 60.0,
        "actual_soc_pct": 20.0,
        "delta_soc_pct": -40.0,
        "expected_gbp": 1.2,
        "realized_gbp": 0.44,
        "realization_ratio": 0.3667,
        "data_quality": "FAULTED",
    }
    res = pa.upsert_row(faulted_payload, db_path=db_file)
    assert res["realization_ratio"] is None
    assert res["delta_soc_pct"] is None

    stored = ldb.post_analysis_rows(db_file)
    assert len(stored) == 1
    assert stored[0]["realization_ratio"] is None
    assert stored[0]["delta_soc_pct"] is None
    assert stored[0]["actual_soc_pct"] == 20.0

    posted = []
    monkeypatch.setattr(
        pa.lpc,
        "update_ha_sensor",
        lambda e, entity_id, state, attrs: posted.append((entity_id, state, attrs)) or True,
    )
    pa.publish_performance_sensor({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, faulted_payload)
    assert posted[0][1] is None
    assert posted[0][2]["realization_ratio"] is None
    assert posted[0][2]["delta_soc_pct"] is None


def test_evaluate_day_clean_day_grades_measured_with_ratio(tmp_path, monkeypatch):
    from luxpower import post_analysis as pa

    db_file = _init_temp_db(tmp_path)
    day = datetime.date(2026, 11, 16)
    _seed_post_analysis_expectations(db_file, day)

    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})
    monkeypatch.setattr(
        pa.lpc,
        "fetch_history",
        _mock_pa_ha_history(day, [(2, 0, 25.0), (10, 0, 40.0), (15, 30, 55.0), (18, 0, 35.0)]),
    )

    row = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file, events=[])
    assert row["data_quality"] == "MEASURED"
    assert row["realization_ratio"] is not None
    assert row["delta_soc_pct"] == pytest.approx(-5.0)
    assert row["notes"] == ""


def test_evaluate_day_portal_error_fails_closed_as_faulted(tmp_path, monkeypatch):
    from luxpower import post_analysis as pa
    from luxpower import trial_log as tl

    db_file = _init_temp_db(tmp_path)
    day = datetime.date(2026, 11, 18)
    _seed_post_analysis_expectations(db_file, day)

    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})
    monkeypatch.setattr(
        pa.lpc,
        "fetch_history",
        _mock_pa_ha_history(day, [(2, 0, 25.0), (10, 0, 40.0), (15, 30, 55.0), (18, 0, 35.0)]),
    )

    def boom():
        raise RuntimeError("portal unreachable")

    monkeypatch.setattr(tl, "fetch_portal_events", boom, raising=False)
    monkeypatch.setattr(tl, "_fetch_portal_events", boom)

    row = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file)
    assert row["data_quality"] == "FAULTED"
    assert row["realization_ratio"] is None
    assert row["delta_soc_pct"] is None
    assert "PORTAL_UNREADABLE: portal unreachable" in row["notes"]


@pytest.mark.usefixtures("isolated_state")
def test_post_analysis_and_trial_log_agree_on_fault_verdict(monkeypatch):
    from luxpower import post_analysis as pa
    from luxpower import trial_log as tl

    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    cases = [
        (
            "clean",
            datetime.date(2026, 11, 14),
            [(2, 0, 25.0), (10, 0, 40.0), (15, 30, 55.0), (18, 0, 35.0)],
            [],
            "MEASURED",
        ),
        (
            "1h_overlap",
            datetime.date(2026, 11, 15),
            [(2, 0, 25.0), (10, 0, 40.0), (15, 30, 55.0), (18, 0, 35.0)],
            [
                {
                    "id": "1001",
                    "event": "W000",
                    "status": "CLOSE",
                    "startTime": "2026-11-15 10:00:00",
                    "renormalTime": "2026-11-15 11:00:00",
                }
            ],
            "FAULTED",
        ),
        (
            "20h_overlap",
            datetime.date(2026, 11, 16),
            [(2, 0, 25.0), (10, 0, 40.0), (15, 30, 55.0), (18, 0, 35.0)],
            [
                {
                    "id": "1002",
                    "event": "W000",
                    "status": "CLOSE",
                    "startTime": "2026-11-16 02:00:00",
                    "renormalTime": "2026-11-16 22:00:00",
                }
            ],
            "FAULTED",
        ),
        (
            "frozen_soc",
            datetime.date(2026, 11, 17),
            [(2, 0, 50.0), (15, 30, 50.0)],
            [],
            "FAULTED",
        ),
        (
            "unreadable_portal",
            datetime.date(2026, 11, 18),
            [(2, 0, 25.0), (10, 0, 40.0), (15, 30, 55.0), (18, 0, 35.0)],
            None,
            "FAULTED",
        ),
    ]

    def boom():
        raise RuntimeError("portal unreachable")

    monkeypatch.setattr(tl, "fetch_portal_events", boom, raising=False)
    monkeypatch.setattr(tl, "_fetch_portal_events", boom)

    env = {"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}
    for label, day, soc_hm, events, expected_verdict in cases:
        _seed_post_analysis_expectations(None, day)
        fetch = _mock_pa_ha_history(day, soc_hm)
        monkeypatch.setattr(pa.lpc, "fetch_history", fetch)
        monkeypatch.setattr(tl, "fetch_history", fetch)

        pa_row = pa.evaluate_day(env, day, events=events)
        tl_row = tl.evaluate(env, day, events=events)

        assert pa_row["data_quality"] == tl_row["data_quality"] == expected_verdict, (
            f"{label}: post_analysis={pa_row['data_quality']} vs trial_log={tl_row['data_quality']}"
        )
