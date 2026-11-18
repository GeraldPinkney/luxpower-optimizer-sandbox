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
