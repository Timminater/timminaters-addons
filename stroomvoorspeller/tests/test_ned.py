from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.error import HTTPError

import pytest

from app import ned
from app.backend import AppService
from app.storage import Store, utc_iso

NOW = datetime(2026, 11, 19, 13, tzinfo=timezone.utc)
STEP = timedelta(minutes=15)


@pytest.mark.parametrize(("response", "message"), [
    (b"error code: 1010", "blokkeerde de verbinding"),
    (b'{"message":"Invalid or expired API key"}', "API-sleutel ongeldig"),
    (b'{"message":"The requested parameters do not match your subscription level."}', "aanvraagparameters niet toe"),
    (b"Forbidden", "HTTP 403"),
])
def test_ned_identifies_client_and_explains_access_errors(monkeypatch, response, message):
    class Opener:
        def open(self, request, timeout):
            assert request.get_header("User-agent") == ned.USER_AGENT
            assert request.get_header("X-auth-token") == "placeholder"
            raise HTTPError(request.full_url, 403, "Forbidden", {}, BytesIO(response))

    monkeypatch.setattr(ned, "build_opener", lambda *_: Opener())
    with pytest.raises(ValueError, match=message):
        ned._request({"point": 0}, "placeholder", 5)


def test_modal_key_replaces_existing_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("NED_API_KEY", raising=False)
    (tmp_path / "options.json").write_text('{"ned_api_key":"existing"}')
    assert ned.api_key(tmp_path) == "existing"
    ned.migrate_key(tmp_path)
    (tmp_path / "options.json").write_text("{}")
    assert ned.api_key(tmp_path) == "existing"
    app = AppService(store=Store(tmp_path), clock=lambda: NOW)
    saved = app.put_research_settings({"ned_data_enabled": True,
                              "ned_api_key": " new-key "})
    assert saved["ned_data_enabled"] and "new-key" not in str(saved)
    assert ned.api_key(tmp_path) == "new-key"
    app.put_research_settings({"ned_data_enabled": False})
    monkeypatch.setattr(ned, "fetch_snapshot", lambda *args: pytest.fail("NED-dataverzameling staat uit"))
    ned.collect(app.store, app.clock, lambda: not app.get_settings()["ned_data_enabled"])
    assert ned.api_key(tmp_path) == "new-key"
    with pytest.raises(ValueError):
        ned.save_key(tmp_path, "bad\r\nkey")
    assert ned.api_key(tmp_path) == "new-key"


def test_changed_ned_request_retries_old_failure_once(tmp_path, monkeypatch):
    monkeypatch.setenv("NED_API_KEY", "test-key")
    app = AppService(store=Store(tmp_path), clock=lambda: NOW)
    app.store.set_source_status(ned.SOURCE, success=False, attempted_at=NOW, error="HTTP 403")
    attempts = []

    def fetch(key, clock):
        attempts.append(clock())
        raise ValueError("NED temporarily down")

    monkeypatch.setattr(ned, "fetch_snapshot", fetch)
    ned.collect(app.store, app.clock)
    ned.collect(app.store, app.clock)
    assert attempts == [NOW]


def test_ned_residual_load_reads_same_utc_hour_and_ignores_later_versions():
    calls = []
    capacity = {59: 16000000, 2: 2000000, 1: 3000000, 51: 4000000}

    def request(params, key, timeout):
        calls.append(params)
        assert key == "test-key" and 0 < timeout <= 5
        assert (params["granularity"], params["granularitytimezone"], params["point"]) == (5, 0, 0)
        period = (params["validfrom[after]"], params["validfrom[strictly_before]"])
        assert period == (("2026-11-05", "2026-11-20") if params["classification"] == 2
                          else ("2026-11-19", "2026-11-28"))
        stamp = NOW - ned.HOUR if params["classification"] == 2 else NOW
        row = {"validfrom": utc_iso(stamp), "validto": utc_iso(stamp + ned.HOUR),
               "lastupdate": utc_iso(NOW - STEP), "capacity": capacity[params["type"]]}
        if params["page"] == 1:
            outside = NOW if params["classification"] == 2 else NOW + timedelta(days=8)
            return {"hydra:member": [row, {**row, "validfrom": utc_iso(outside),
                    "validto": utc_iso(outside + ned.HOUR), "capacity": 1}],
                    "hydra:view": {"hydra:next": "?page=2"}}
        # A mid-download update may never leak into the saved vintage.
        return {"hydra:member": [{**row, "lastupdate": utc_iso(NOW + STEP), "capacity": 1},
                                 {**row, "lastupdate": "invalid"}]}

    data = ned.fetch_snapshot("test-key", lambda: NOW, request=request)
    assert len(calls) == 16
    assert {(c["type"], c["activity"]) for c in calls} == {(59, 2), (2, 1), (1, 1), (51, 1)}
    assert data["hourly"][utc_iso(NOW)][0] == 7000
    assert utc_iso(NOW + timedelta(days=8)) not in data["hourly"]
    assert data["forecast_from"] == utc_iso(NOW)
    assert "test-key" not in str(data)


def test_ned_collector_saves_success_and_debounces_repeated_checks(tmp_path, monkeypatch):
    app = AppService(store=Store(tmp_path), clock=lambda: NOW)
    app.put_research_settings({"ned_data_enabled": True, "ned_api_key": "test-key"})
    calls = []
    stamp = utc_iso(NOW)
    snapshot = {"observed_at": stamp, "forecast_from": stamp, "hourly": {stamp: [6000, *([stamp]*4)]}}

    def fetch(key, clock):
        calls.append(key)
        return snapshot

    monkeypatch.setattr(ned, "fetch_snapshot", fetch)
    ned.collect(app.store, app.clock)
    ned.collect(app.store, app.clock)
    assert calls == ["test-key"]
    assert app.store.latest_snapshot(ned.SOURCE)["payload"] == snapshot
    state = app.research_settings()
    assert state["sources"][ned.SOURCE]["detail"]["hours"] == 1
    assert "test-key" not in str(state)


def test_connection_checks_four_sources_without_saving(monkeypatch):
    calls = []
    stamp = utc_iso(NOW)
    def request(params, key, timeout):
        calls.append((params["type"], params["activity"], params["classification"]))
        assert key == "test-key" and timeout <= 5
        return {"hydra:member": [{"validfrom": stamp, "validto": utc_iso(NOW+ned.HOUR),
                                  "lastupdate": stamp, "capacity": 120000}]}
    monkeypatch.setattr(ned, "_request", request)
    assert ned.test_connection("test-key", lambda: NOW) == {"ok": True, "hours": 1, "checked_at": stamp}
    assert set(calls) == {(kind, activity, 1) for kind, activity in ned.SERIES}
