from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import json
from threading import Thread
from urllib.error import HTTPError
from urllib.request import urlopen, Request

import pytest

from app.backend import AppService, make_handler
from app.methods import configured_version
from app.model import ForecastRun, ForecastPoint
from app.storage import Store
from app.weather import regional_inputs


NOW = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)


@pytest.fixture
def service(tmp_path):
    app = AppService(store=Store(tmp_path), clock=lambda: NOW)
    app.put_settings(dict(price_source="energy_charts_nl", weather_enabled=True,
                          forecast_methods=dict(timestral=True, epex=True),
                          timestral_model="123M", active_method="timestral"))
    return app


def test_defaults_and_opt_out(service):
    cfg = service.get_settings()
    assert cfg["tariff_unit"] == ""
    from app.forecast_review import report
    assert report(service)["unit"] == "EUR/kWh"
    assert cfg["weather_research_enabled"]
    service.store.set_settings({"timestral_variant_ab": True, "timestral_ned_ab": True})
    assert not {"timestral_variant_ab", "timestral_ned_ab"}.intersection(service.get_settings())
    assert not cfg["season_enabled"]
    assert configured_version("timestral", cfg).endswith(":solar-wind-correction-1")
    with pytest.raises(ValueError):
        service.put_settings({"timestral_variant": "random"})
    with pytest.raises(ValueError):
        service.put_research_settings({"season_enabled": 1})
    runtime = service._runtime_settings(cfg, "timestral")
    assert not runtime["_cancel"]()
    service.put_settings(dict(timestral_variant="original", timestral_variant_ab=False))
    service.put_research_settings(dict(season_enabled=True, weather_research_enabled=False))
    assert runtime["_cancel"]()
    after = service.get_settings()
    assert after["season_enabled"] and not after["weather_research_enabled"]
    assert "timestral_variant_ab" not in after
    assert configured_version("timestral", after) != configured_version("timestral", cfg)
    assert configured_version("epex", after) == configured_version("epex", cfg)
    service.put_research_settings({"season_enabled": False})
    assert not service.get_settings()["season_enabled"]


def test_morning_pair_once_and_failed_secondary_visible(service, monkeypatch):
    cfg = service.get_settings()
    entity = service._price_identity(cfg)
    calls = []

    def runner(name):
        def run(rows, issued, runtime):
            calls.append((name, issued))
            if name == "epex" and issued == NOW:
                raise ValueError("bron niet bereikbaar")
            runtime["_usage"].update(peak_mib=100, cpu_s=2, elapsed_s=3)
            return ForecastRun(configured_version(name, runtime), issued,
                               [ForecastPoint(NOW+timedelta(days=1), NOW+timedelta(days=1,minutes=15), .22)],
                               "voorlopig", [])
        return run

    for name in ("timestral", "epex"):
        monkeypatch.setattr("app.methods." + name + "_forecast", runner(name))
    for minutes in (-5, 0, 5):
        result = service._run_methods([], NOW + timedelta(minutes=minutes), None, None, cfg, entity, False, [])
        assert result["ok"]
    assert len(calls) == 4
    status = service.status()["method_status"]
    assert status["epex"]["error"] == "bron niet bereikbaar"
    assert status["epex"]["last_success"] == "2026-12-04T07:55:00Z"
    assert status["epex"]["retry_after"] == "2026-12-04T09:00:00Z"
    assert status["timestral"]["usage"]["peak_mib"] == 100
    live, _ = service._latest_forecast(entity, cfg["price_field"], cfg["tariff_unit"])
    assert live["inputs"]["timestral_context_days"] == 28
    assert live["inputs"]["timestral_variant"] == "improved"


def test_changed_count_distinguishes_price_updates_and_repeated_checks(service):
    row = dict(start_utc=NOW, end_utc=NOW+timedelta(minutes=15), entity_id="sensor.test",
               price=.22, observed_at=NOW)
    assert service.store.upsert_quarters([row], count_changed=True) == 1
    row["observed_at"] += timedelta(minutes=5)
    assert service.store.upsert_quarters([row], count_changed=True) == 0
    assert service.store.upsert_quarters([row]) == 1
    assert service.store.upsert_quarters([{**row, "price": .23}], count_changed=True) == 1


def test_research_grid_skips_bad_units_and_does_not_duplicate_context():
    payload = {"hourly": {"time": ["2026-12-04T07:00", "2026-12-04T08:00", "2026-12-04T09:00"],
                          "wind_speed_80m": [1, 2, float("nan")], "pressure_msl": [1, 2, 3]},
               "hourly_units": {"wind_speed_80m": "m/s", "pressure_msl": "Pa"}}
    snap = regional_inputs(payload, {"locations": [{"name": "test"}], "profile": "local",
                                     "observed_at": "2026-12-04T08:10:00Z"})
    assert snap["locations"][0]["values"] == {"wind_speed_80m": [2, None]}
    json.dumps(snap, allow_nan=False)


def test_research_coverage_counts_unique_quarters_before_first_observation(service):
    from app.data_management import storage_status
    from app.storage import utc_iso
    cfg = service.get_settings()
    archive = service._archive_entity(service._price_identity(cfg), cfg)
    start = NOW - timedelta(hours=2)
    step = timedelta(minutes=15)
    service.store.upsert_quarters([dict(start_utc=start+i*step, end_utc=start+(i+1)*step, price=.20,
        entity_id=archive, observed_at=start-timedelta(hours=2 if i == 0 else 1)) for i in range(4)])
    for m in (120, 110, 30):
        observed = start-timedelta(minutes=m)
        service.store.save_snapshot(observed, "energy_charts_nl_forecast:load",
            dict(interval_minutes=60, observed_at=utc_iso(observed), unit="MW", values={utc_iso(start): 10}))
    row, = storage_status(service)["research"]
    assert (row["timely_quarters"], row["known_quarters"]) == (3, 4)


def test_reports_and_diagnosis_have_no_implicit_inference(service, monkeypatch):
    jobs = []

    def worker(name, payload, config, **kwargs):
        jobs.append(name)
        return {"sources": []}

    monkeypatch.setattr("app.local_runtime.run_local", worker)
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service)) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            root = f"http://127.0.0.1:{server.server_port}/api/"
            for path, key in [("forecast-review", "daily"), ("forecast-review/day?date=2026-12-04", "quarters"),
                              ("quarter-analysis", "rows"), ("contributions", "groups"),
                              ("seasons", "seasons"), ("status", "method_status")]:
                with urlopen(root + path, timeout=5) as response:
                    assert key in json.load(response)
            for path in ("timestral-variant", "timestral-ab"):
                with pytest.raises(HTTPError) as exc:
                    urlopen(root + path, timeout=5)
                assert exc.value.code == 404
            assert not jobs
            with urlopen(Request(root+"epex/diagnose", method="POST"), timeout=5) as response:
                assert json.load(response) == {"sources": []}
            assert jobs == ["epex_diagnose"]
        finally:
            server.shutdown()


def test_research_api_is_separate_and_never_returns_or_tests_a_saved_secret_implicitly(service, monkeypatch):
    checked = []
    def test_connection(key, clock):
        checked.append(key)
        return {"ok": True, "hours": 3, "checked_at": clock().isoformat()}
    monkeypatch.setattr("app.ned.test_connection", test_connection)
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service)) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            root = f"http://127.0.0.1:{server.server_port}/api/"
            def put(path, body, method="PUT"):
                request = Request(root+path, data=json.dumps(body).encode(), method=method,
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    return json.load(response)
            with urlopen(root+"settings?location=0", timeout=5) as response:
                cfg = json.load(response)
            assert "ned_data_enabled" not in cfg
            result = put("research-settings", {"ned_data_enabled": True, "ned_api_key": "test-key"})
            assert result["ned_key_configured"] and "test-key" not in json.dumps(result) and checked == []
            assert put("research-settings/ned-test", {"ned_api_key": "unsaved"}, "POST")["ok"]
            assert put("research-settings/ned-test", {}, "POST")["ok"]
            assert checked == ["unsaved", "test-key"]
            with pytest.raises(HTTPError) as exc:
                put("settings", {"ned_data_enabled": False})
            assert exc.value.code == 400
            assert service.get_settings()["ned_data_enabled"]
        finally:
            server.shutdown()
