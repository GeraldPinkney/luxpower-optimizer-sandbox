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
    from luxpower import charts
    from luxpower import optimizer as opt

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
                (datetime.datetime(2026, 11, 18, 10, 0, tzinfo=datetime.UTC), 40.0),
                (datetime.datetime(2026, 11, 18, 14, 0, tzinfo=datetime.UTC), 55.0),
            ]
        if entity == tl.ENTITY_SOLAR:
            return [(datetime.datetime(2026, 11, 18, 12, 0, tzinfo=datetime.UTC), 1000.0)]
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
                (datetime.datetime(2026, 11, 18, 16, 0, tzinfo=datetime.UTC), 50.0),
                (datetime.datetime(2026, 11, 18, 17, 0, tzinfo=datetime.UTC), 45.0),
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
            datetime.datetime(2026, 3, 30, 1, 0, tzinfo=datetime.UTC),
            datetime.datetime(2026, 3, 29, 0, 0, tzinfo=datetime.UTC),
            datetime.datetime(2026, 3, 29, 23, 0, tzinfo=datetime.UTC),
        ),
        (
            datetime.date(2026, 10, 25),
            datetime.datetime(2026, 10, 26, 2, 0, tzinfo=datetime.UTC),
            datetime.datetime(2026, 10, 24, 23, 0, tzinfo=datetime.UTC),
            datetime.datetime(2026, 10, 26, 0, 0, tzinfo=datetime.UTC),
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
        solar_start, solar_fetch_end = seen[tl.ENTITY_SOLAR]
        assert day_end.astimezone(datetime.UTC) == exp_day_end_utc
        assert solar_start.astimezone(datetime.UTC) == exp_solar_start_utc
        # #123: unified [solar_start, day_end) fetch covers both solar day and operating day 02:00->02:00.
        assert solar_fetch_end.astimezone(datetime.UTC) == exp_day_end_utc
        assert exp_solar_end_utc < exp_day_end_utc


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
                "expected_bill_delta_gbp": 1.25,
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
    from luxpower import common as lpc

    local = lpc.LONDON_TZ

    def at(hh, mm):
        return datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=local)

    soc_samples = [(at(hh, mm), val) for hh, mm, val in soc_hm_vals]
    solar_samples = [(at(10, 0), 2000.0), (at(12, 0), 0.0)]
    # Dense 10-min consumption (1000 W over 08:00-12:00, 0 W otherwise = 4.0 kWh, 0s held).
    start_day, end_day = lpc.window_bounds(day, 0, 24, tz=local)
    cons_samples = []
    cur = start_day.astimezone(datetime.UTC)
    stop = end_day.astimezone(datetime.UTC)
    load_start = at(8, 0).astimezone(datetime.UTC)
    load_end = at(12, 0).astimezone(datetime.UTC)
    while cur < stop:
        cons_samples.append((cur, 1000.0 if load_start <= cur < load_end else 0.0))
        cur += datetime.timedelta(minutes=10)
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
    assert row["expected_gbp"] == 0.7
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


def test_publish_performance_sensor_serializes_faulted_state_as_unknown_json(monkeypatch):
    """#86: FAULTED publish renders JSON state 'unknown' (never 'None') over HTTP."""
    import json

    from luxpower import ha as lha
    from luxpower import post_analysis as pa

    captured_bodies: list[dict] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        captured_bodies.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    monkeypatch.setattr(lha.urllib.request, "urlopen", fake_urlopen)
    ok = pa.publish_performance_sensor(
        {"HA_URL": "http://ha.test", "HA_TOKEN": "tok"},
        {"day": "2026-11-18", "data_quality": "FAULTED", "realization_ratio": 0.9, "delta_soc_pct": 1.0},
    )
    assert ok is True
    assert len(captured_bodies) == 1
    assert captured_bodies[0]["state"] == "unknown"
    assert captured_bodies[0]["attributes"]["realization_ratio"] is None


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


# --- Issue #17: Comprehensive post_analysis coverage hardening ------------------


def test_rolling_24h_formatting_and_publish_performance_page(monkeypatch):
    from luxpower import post_analysis as pa
    from luxpower.clients import kiosk_ssh as _kiosk

    # Formatting helpers & empty rolling SVG
    assert pa._fmt_pct(None) == "\u2014"
    assert pa._fmt_gbp(None) == "\u2014"
    assert pa._fmt_gbp(-1.25) == "-\u00a31.25"
    assert pa._fmt_signed(None) == "\u2014"
    assert "No rolling 24h usage data available" in pa._render_rolling_24h_svg([])

    # compute_rolling_24h_usage with naive now, non-datetime now, and fetch_history failure
    now_naive = datetime.datetime(2026, 11, 18, 12, 0)
    monkeypatch.setattr(
        pa.lpc,
        "fetch_history",
        lambda env, entity, start, end: [
            (start + datetime.timedelta(minutes=10), 1000.0),
            (start + datetime.timedelta(minutes=50), 1000.0),
            (start + datetime.timedelta(minutes=55), 999999.0),  # glitch dropped
        ],
    )
    buckets = pa.compute_rolling_24h_usage(
        {"HA_URL": "http://ha", "HA_TOKEN": "t"}, load_profile={12: 0.4}, now=now_naive
    )
    assert len(buckets) == 24
    assert buckets[0]["actual_kwh"] > 0.0

    monkeypatch.setattr(pa.lpc, "fetch_history", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ha down")))
    buckets_err = pa.compute_rolling_24h_usage({"HA_URL": "http://ha", "HA_TOKEN": "t"}, now="not-a-dt")
    assert len(buckets_err) == 24 and all(b["actual_kwh"] == 0.0 for b in buckets_err)

    # render_performance_page with naive now and non-datetime now
    assert "Optimizer Performance" in pa.render_performance_page([], now=now_naive)
    assert "Optimizer Performance" in pa.render_performance_page([], now="not-a-dt")

    # publish_performance_page: invalid HTML, env=None, and explicit env override
    assert pa.publish_performance_page("not html") is False

    published: list[dict] = []
    monkeypatch.setattr(
        _kiosk,
        "load_kiosk_env",
        lambda **k: {
            "KIOSK_SSH_HOST": "kiosk@default",
            "KIOSK_SSH_KEY": "/tmp/id_default",
            "KIOSK_PERF_REMOTE_PATH": "/srv/perf.html",
            "KIOSK_KNOWN_HOSTS": "/tmp/kh_default",
        },
    )
    monkeypatch.setattr(
        _kiosk,
        "publish_html",
        lambda html, **kwargs: published.append(kwargs) or True,
    )
    assert pa.publish_performance_page("<!DOCTYPE html><html></html>", env=None) is True
    assert published[-1]["host"] == "kiosk@default"
    assert published[-1]["remote_path"] == "/srv/perf.html"

    assert (
        pa.publish_performance_page(
            "<!DOCTYPE html><html></html>",
            env={
                "KIOSK_SSH_HOST": "kiosk@override",
                "KIOSK_SSH_KEY": "/tmp/id_override",
                "KIOSK_PERF_REMOTE_PATH": "/srv/custom.html",
                "KIOSK_KNOWN_HOSTS": "/tmp/kh_override",
            },
        )
        is True
    )
    assert published[-1]["host"] == "kiosk@override"
    assert published[-1]["remote_path"] == "/srv/custom.html"


def test_post_analysis_main_happy_fallback_and_error_paths(tmp_path, monkeypatch, capsys):
    from luxpower import post_analysis as pa

    db_file = _init_temp_db(tmp_path)
    env_file = tmp_path / "ha.env"
    env_file.write_text("HA_URL=http://ha.test\nHA_TOKEN=tok\n", encoding="utf-8")

    day = datetime.date(2026, 11, 18)
    _seed_post_analysis_expectations(db_file, day)

    monkeypatch.setattr(pa.lpc, "update_ha_sensor", lambda *a, **k: True)
    monkeypatch.setattr(
        pa,
        "evaluate_day",
        lambda env, target_day, db_path=None: {
            "day": target_day.isoformat(),
            "expected_solar_kwh": 6.0,
            "actual_solar_kwh": 5.5,
            "delta_solar_kwh": -0.5,
            "expected_load_kwh": 10.0,
            "actual_load_kwh": 10.0,
            "delta_load_kwh": 0.0,
            "expected_soc_pct": 60.0,
            "actual_soc_pct": 58.0,
            "delta_soc_pct": -2.0,
            "expected_gbp": 1.2,
            "realized_gbp": 1.0,
            "realization_ratio": 0.8333,
            "data_quality": "MEASURED",
            "notes": "",
        },
    )

    # 1. Happy path with rolling 24h fallback + successful publish
    monkeypatch.setattr(
        pa.opt, "get_historical_load_profile", lambda env: (_ for _ in ()).throw(RuntimeError("load fail"))
    )
    monkeypatch.setattr(pa, "publish_performance_page", lambda html: True)
    assert pa.main(day="2026-11-18", ha_env_file=str(env_file), db_path=db_file) == 0
    assert capsys.readouterr().out == ""

    # 2. Page publish hook error is non-fatal (still exits 0)
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env: {h: 0.4 for h in range(24)})
    monkeypatch.setattr(
        pa,
        "compute_rolling_24h_usage",
        lambda env, load_profile=None: [{"hour": "00", "expected_kwh": 0.4, "actual_kwh": 0.3}],
    )
    monkeypatch.setattr(pa, "publish_performance_page", lambda html: (_ for _ in ()).throw(RuntimeError("ssh down")))
    assert pa.main(day="2026-11-18", ha_env_file=str(env_file), db_path=db_file) == 0

    # 3. Unhandled evaluate_day error prints 1-line FAIL and exits 1
    monkeypatch.setattr(pa, "evaluate_day", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert pa.main(day="2026-11-18", ha_env_file=str(env_file), db_path=db_file) == 1
    assert "FAIL: post_analysis error" in capsys.readouterr().out


def test_post_analysis_excludes_api_timeout_fallback_and_grades_fallback_only_faulted(tmp_path, monkeypatch):
    from luxpower import db as ldb
    from luxpower import post_analysis as pa

    db_file = _init_temp_db(tmp_path)
    day = datetime.date(2026, 11, 21)
    con = ldb.connect(db_file)
    try:
        # Day 1: PASS_1 has ONLY API_TIMEOUT_FALLBACK -> must be FAULTED with note.
        ldb.upsert_history(
            con,
            {
                "timestamp": "2026-11-21T02:00:00+00:00",
                "execution_pass": "PASS_1_MORNING",
                "physical_soc": None,
                "virtual_soc": None,
                "solar_forecast_today_kwh": None,
                "target_cutoff_soc": None,
                "ac_charge_action": None,
                "estimated_savings_gbp": None,
                "status": "API_TIMEOUT_FALLBACK",
            },
        )
        ldb.upsert_history(
            con,
            {
                "timestamp": "2026-11-21T15:30:00+00:00",
                "execution_pass": "PASS_2_EVENING",
                "physical_soc": 55.0,
                "virtual_soc": 55.0,
                "solar_forecast_today_kwh": 6.0,
                "exportable_surplus_kwh": 2.0,
                "estimated_savings_gbp": 0.4,
                "status": "DRY_RUN_SUCCESS",
            },
        )
        # Day 2: PASS_1 timed out at 02:00, then retried with INFEASIBLE_FORECAST_DRY_RUN at 02:15 -> MEASURED.
        ldb.upsert_history(
            con,
            {
                "timestamp": "2026-11-22T02:00:00+00:00",
                "execution_pass": "PASS_1_MORNING",
                "physical_soc": None,
                "virtual_soc": None,
                "solar_forecast_today_kwh": None,
                "target_cutoff_soc": None,
                "ac_charge_action": None,
                "estimated_savings_gbp": None,
                "status": "API_TIMEOUT_FALLBACK",
            },
        )
        ldb.upsert_history(
            con,
            {
                "timestamp": "2026-11-22T02:15:00+00:00",
                "execution_pass": "PASS_1_MORNING",
                "physical_soc": 40.0,
                "virtual_soc": 40.0,
                "expected_soc_1530": 58.0,
                "solar_forecast_today_kwh": 5.5,
                "estimated_savings_gbp": 0.3,
                "status": "INFEASIBLE_FORECAST_DRY_RUN",
            },
        )
        con.commit()
    finally:
        con.close()

    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    def fake_fetch(env, entity, start, end):
        d = start.astimezone(pa.lpc.LONDON_TZ).date()
        return _mock_pa_ha_history(d, [(2, 0, 40.0), (15, 30, 59.0)])(env, entity, start, end)

    monkeypatch.setattr(pa.lpc, "fetch_history", fake_fetch)

    row_faulted = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file, events=[])
    assert row_faulted["data_quality"] == "FAULTED"
    assert "API_TIMEOUT_FALLBACK" in row_faulted["notes"]
    assert row_faulted["expected_solar_kwh"] is None
    assert row_faulted["expected_soc_pct"] is None
    assert row_faulted["delta_soc_pct"] is None
    assert row_faulted["realization_ratio"] is None

    row_recovered = pa.evaluate_day(
        {"HA_URL": "http://ha.test", "HA_TOKEN": "tok"},
        datetime.date(2026, 11, 22),
        db_path=db_file,
        events=[],
    )
    assert row_recovered["data_quality"] == "MEASURED"
    assert "API_TIMEOUT_FALLBACK" not in row_recovered["notes"]
    assert row_recovered["expected_solar_kwh"] == 5.5
    assert row_recovered["expected_soc_pct"] == 58.0
    assert row_recovered["delta_soc_pct"] == 1.0


@pytest.mark.parametrize(
    "empty_attr",
    [
        "ENTITY_SOLAR",
        "ENTITY_CONSUMPTION",
        "ENTITY_EXPORT",
        "ENTITY_IMPORT",
    ],
)
def test_post_analysis_empty_energy_series_grades_faulted(tmp_path, monkeypatch, empty_attr):
    from luxpower import post_analysis as pa
    from luxpower import trial_log as tl

    db_file = _init_temp_db(tmp_path)
    day = datetime.date(2026, 11, 23)
    _seed_post_analysis_expectations(db_file, day)
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    base_fetch = _mock_pa_ha_history(day, [(2, 0, 25.0), (15, 30, 55.0), (18, 0, 35.0)])
    empty_entity = getattr(tl, empty_attr)
    monkeypatch.setattr(
        pa.lpc,
        "fetch_history",
        lambda env, entity, start, end: [] if entity == empty_entity else base_fetch(env, entity, start, end),
    )

    row = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file, events=[])
    assert row["data_quality"] == "FAULTED"
    assert "EMPTY_" in row["notes"]
    assert row["delta_soc_pct"] is None
    assert row["realization_ratio"] is None
    # #123 Option A: realized_gbp (bill_delta_gbp) requires all 4 energy series.
    assert row["realized_gbp"] is None

    # Rendering HTML/SVG with realized_gbp=None must not fail.
    html = pa.render_performance_page([row])
    assert "FAULTED" in html


def test_post_analysis_held_consumption_faults_while_held_solar_export_import_stay_measured(tmp_path, monkeypatch):
    from luxpower import post_analysis as pa
    from luxpower import trial_log as tl

    db_file = _init_temp_db(tmp_path)
    day = datetime.date(2026, 11, 24)
    _seed_post_analysis_expectations(db_file, day)
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})

    london = pa.lpc.LONDON_TZ

    def at(hh, mm):
        return datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=london)

    base_fetch = _mock_pa_ha_history(day, [(2, 0, 25.0), (15, 30, 55.0), (18, 0, 35.0)])

    # 1. Stuck home_consumption (1 sample over 24h) -> FAULTED.
    stuck = [(at(0, 0), 0.0)]
    monkeypatch.setattr(
        pa.lpc,
        "fetch_history",
        lambda env, entity, start, end: (
            stuck if entity == tl.ENTITY_CONSUMPTION else base_fetch(env, entity, start, end)
        ),
    )
    row_held = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file, events=[])
    assert row_held["data_quality"] == "FAULTED"
    assert "CONSUMPTION_HELD" in row_held["notes"]

    # 2. Long-held 0 W solar/export/import with live dense consumption -> MEASURED.
    start_day, end_day = pa.lpc.window_bounds(day, 0, 24, tz=london)
    dense_cons = []
    cur = start_day.astimezone(datetime.UTC)
    stop = end_day.astimezone(datetime.UTC)
    while cur < stop:
        dense_cons.append((cur, 400.0))
        cur += datetime.timedelta(minutes=10)

    def healthy_long_held(env, entity, start, end):
        if entity == tl.ENTITY_CONSUMPTION:
            return dense_cons
        if entity == tl.ENTITY_SOLAR:
            return [(at(0, 0), 0.0), (at(9, 0), 1000.0), (at(15, 0), 0.0)]
        if entity in (tl.ENTITY_EXPORT, tl.ENTITY_IMPORT):
            return [(at(0, 0), 0.0)]
        return base_fetch(env, entity, start, end)

    monkeypatch.setattr(pa.lpc, "fetch_history", healthy_long_held)
    row_ok = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day, db_path=db_file, events=[])
    assert row_ok["data_quality"] == "MEASURED"
    # #123 Option A: zero grid import/export -> £0 actual bill vs positive no-battery baseline bill.
    assert row_ok["actual_bill_gbp"] == 0.0
    assert row_ok["baseline_bill_gbp"] > 0.0
    assert row_ok["realized_gbp"] == row_ok["baseline_bill_gbp"]


def test_post_analysis_1530_checkpoint_freshness_via_soc_history(tmp_path, monkeypatch):
    from luxpower import db as ldb
    from luxpower import post_analysis as pa

    db_file = _init_temp_db(tmp_path)
    monkeypatch.setattr(pa.opt, "get_historical_load_profile", lambda env, now=None: {h: 0.5 for h in range(24)})
    london = pa.lpc.LONDON_TZ

    def seed_polls(day, polls):
        rows = []
        for hh, mm, soc, quality, is_held in polls:
            ts = datetime.datetime.combine(day, datetime.time(hh, mm), tzinfo=london).astimezone(datetime.UTC)
            rows.append(
                {
                    "timestamp": ts.isoformat(timespec="seconds"),
                    "sample_source": "ha_sync",
                    "operating_day": day.isoformat(),
                    "inverter_sn": "2232005016",
                    "physical_soc": soc,
                    "is_held": is_held,
                    "data_quality": quality,
                }
            )
        ldb.write("soc_history", rows, path=db_file)

    # 1. Healthy 100% plateau: HA last changed at 13:00, fresh OK soc_history poll at 15:28 -> MEASURED.
    day_ok = datetime.date(2026, 11, 26)
    _seed_post_analysis_expectations(db_file, day_ok)
    seed_polls(day_ok, [(13, 0, 100.0, "OK", 0), (15, 28, 100.0, "OK", 0)])
    monkeypatch.setattr(
        pa.lpc,
        "fetch_history",
        _mock_pa_ha_history(day_ok, [(2, 0, 41.0), (13, 0, 100.0), (17, 0, 60.0)]),
    )
    row_ok = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day_ok, db_path=db_file, events=[])
    assert row_ok["data_quality"] == "MEASURED"
    assert "SOC_1530" not in row_ok["notes"]

    # 2. Telemetry dies at 14:00 (no OK poll within 30 min of 15:30) -> FAULTED.
    day_stale = datetime.date(2026, 11, 27)
    _seed_post_analysis_expectations(db_file, day_stale)
    seed_polls(day_stale, [(2, 0, 41.0, "OK", 0), (14, 0, 88.0, "OK", 0)])
    monkeypatch.setattr(
        pa.lpc,
        "fetch_history",
        _mock_pa_ha_history(day_stale, [(2, 0, 41.0), (13, 0, 80.0), (14, 0, 88.0)]),
    )
    row_stale = pa.evaluate_day({"HA_URL": "http://ha.test", "HA_TOKEN": "tok"}, day_stale, db_path=db_file, events=[])
    assert row_stale["data_quality"] == "FAULTED"
    assert "SOC_1530_" in row_stale["notes"]
    assert row_stale["delta_soc_pct"] is None
    assert row_stale["realization_ratio"] is None


def test_rolling_24h_preserves_zoh_and_page_separates_cohorts_and_escapes_quality(monkeypatch):
    """#174/#176/#183: rolling 24h ZOH carry-forward, Option A vs pre-v8 separation, HTML escaping."""
    from luxpower import post_analysis as pa

    now_dt = datetime.datetime(2026, 7, 15, 14, 0, tzinfo=pa.lpc.LONDON_TZ)  # BST
    pre_sample = (now_dt - datetime.timedelta(hours=23, minutes=30)).astimezone(datetime.UTC)
    monkeypatch.setattr(pa.lpc, "fetch_history", lambda *_a, **_k: [(pre_sample, 1000.0)])
    buckets = pa.compute_rolling_24h_usage({"HA_URL": "http://ha.invalid", "HA_TOKEN": "t"}, now=now_dt)
    # Hour index 1 starts 23h ago (after pre_sample) with zero in-window events -> must hold 1000W = 1.0 kWh!
    assert buckets[1]["actual_kwh"] == pytest.approx(1.0, abs=0.002)

    rows = [
        {"day": "2026-11-10", "data_quality": "MEASURED", "expected_gbp": 9.99, "realized_gbp": 1.00},
        {
            "day": "2026-11-11",
            "data_quality": "FAULTED",
            "expected_bill_delta_gbp": 2.00,
            "realized_gbp": 1.50,
            "realization_ratio": 0.75,
        },
        {
            "day": "2026-11-12",
            "data_quality": "MEASURED",
            "expected_bill_delta_gbp": 3.00,
            "realized_gbp": 2.50,
            "realization_ratio": 0.83,
        },
    ]
    html = pa.render_performance_page(rows, now=now_dt)
    # Cumulative Option A expected should be £3.00 (not £9.99 + £3.00 = £12.99!)
    assert "£3.00" in html
    assert "£12.99" not in html
    assert "1 pre-v8 excl." in html

    esc_html = pa.render_performance_page(
        [
            {
                "day": "2026-11-12",
                "data_quality": "<script>bad</script>",
                "expected_bill_delta_gbp": 3.00,
                "realized_gbp": 2.50,
                "realization_ratio": 0.83,
            }
        ],
        now=now_dt,
    )
    assert "<script>bad</script>" not in esc_html
    assert "&lt;SCRIPT&gt;BAD&lt;/SCRIPT&gt;" in esc_html
