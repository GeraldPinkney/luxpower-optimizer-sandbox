import csv
import datetime
from pathlib import Path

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


def test_append_post_analysis_csv_writes_header_and_row(tmp_path):
    from luxpower import post_analysis as pa

    csv_path = tmp_path / "luxpower_post_analysis.csv"
    row = {
        "day": "2026-11-18",
        "delta_solar_kwh": -1.5,
        "delta_load_kwh": 1.0,
        "delta_soc_pct": -5.0,
        "realization_ratio": 0.75,
    }
    pa.append_csv_row(row, csv_path=str(csv_path))
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["day"] == "2026-11-18"
    assert float(rows[0]["realization_ratio"]) == pytest.approx(0.75)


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
        {"day": "2026-11-18", "realization_ratio": 0.75, "delta_solar_kwh": -1.5},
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
        csv_path=str(tmp_path / "out.csv"),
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
