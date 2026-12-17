from datetime import datetime, timedelta, timezone
import threading
import time
from types import SimpleNamespace

import pytest

from app import model_comparisons as comparisons
from app.model import ForecastPoint, ForecastRun
from app.storage import Store

UTC = timezone.utc
ISSUE = datetime(2026, 12, 10, 9, tzinfo=UTC)
NOW = ISSUE + timedelta(days=8)
FIRST = ISSUE + timedelta(hours=5)
STEP = timedelta(minutes=15)
MODELS = ["28M", "123M", "epex"]


@pytest.fixture
def service(tmp_path, monkeypatch):
    settings = dict(tariff_unit="EUR/kWh", price_field="tax_included", timestral_weather=False,
                    timestral_context_days=28, ml_threads=1)
    store = Store(tmp_path)
    svc = SimpleNamespace(store=store, clock=lambda: NOW, _stop=threading.Event(),
        get_settings=lambda:settings, _price_identity=lambda cfg:"sensor.prices",
        _archive_entity=lambda entity,cfg:entity)
    inputs = dict(tariff_entity="sensor.prices", price_field="tax_included", tariff_unit="EUR/kWh",
                  history=[dict(start_utc=ISSUE-STEP, end_utc=ISSUE, price=.20)], evaluation_mode="live")
    points = [dict(start_utc=FIRST+i*STEP,end_utc=FIRST+(i+1)*STEP,price=.31+i/100.) for i in range(3)]
    store.save_forecast("baseline",ISSUE,"timestral-live","voorlopig",[],{**inputs,"method":"timestral"},points)
    store.save_forecast("ep",ISSUE,"epex-live","voorlopig",[],{**inputs,"method":"epex","usage":{"cpu_s":3}},points)
    # A later morning run has no Epex counterpart and should not be used by a paired job.
    store.save_forecast("later",ISSUE+STEP,"timestral-live","voorlopig",[],{**inputs,"method":"timestral"},points)
    store.upsert_quarters([dict(**{**p,"price":.28},entity_id="sensor.prices",source="test",unit="EUR/kWh",
                               observed_at=ISSUE+timedelta(hours=-1 if i==0 else 1))
                          for i,p in enumerate(points)])
    # A later revision must never remove the record that a target was known earlier.
    store.upsert_quarters([dict(**{**points[0],"price":.29},entity_id="sensor.prices",source="test",unit="EUR/kWh",
                               observed_at=ISSUE+timedelta(hours=1))])
    target_stamps = {p["start_utc"] for p in points}
    store.upsert_quarters([dict(start_utc=ISSUE+j*STEP,end_utc=ISSUE+(j+1)*STEP,price=.31,
                               entity_id="sensor.prices",source="test",unit="EUR/kWh",
                               observed_at=ISSUE-timedelta(hours=1))
                          for j in range(96) if ISSUE+j*STEP not in target_stamps])
    store.upsert_quarters([dict(start_utc=NOW-STEP,end_utc=NOW,price=.32,entity_id="sensor.prices",
                               source="test",unit="EUR/kWh",observed_at=NOW-STEP)])
    monkeypatch.setattr(comparisons,"timestral_status",lambda d, m: {
        "ready":True,"download_bytes":10,"downloaded_bytes":10})
    yield svc
    svc._stop.set()
    worker = comparisons._WORKERS.get(comparisons._path(svc).resolve())
    if worker:
        worker.join(timeout=3)


def wait(service, job_id, states=comparisons.TERMINAL):
    deadline = time.monotonic()+5
    while time.monotonic()<deadline:
        state = comparisons.status(service,job_id,include_rows=False)
        if state["state"] in states:
            return comparisons.status(service,job_id)
        time.sleep(.01)
    pytest.fail(f"{job_id} did not reach {states} in time")


def test_preview_replay_reuse_export_and_delete(service,monkeypatch):
    calls = []

    def replay(history, issue, settings, *, max_points):
        assert history[0]["price"] == .2
        assert settings["_priority"]=="history"
        assert max_points==96
        settings["_usage"].update(cpu_s=2,peak_mib=30,elapsed_s=1.)
        calls.append(settings["timestral_model"])
        return ForecastRun("same",issue,[ForecastPoint(FIRST+i*STEP,FIRST+(i+1)*STEP,.27)
                                          for i in range(3)],"voorlopig",[])
    monkeypatch.setattr(comparisons,"timestral_forecast",replay)
    config = dict(models=MODELS,days=7,horizon_hours=24)
    preview = comparisons.preview(service,config)
    assert preview["cases"]==1 and preview["dates"][0]["issue"]==comparisons.utc_iso(ISSUE)
    assert not preview["needs_confirmation"]
    opening = comparisons.start(service,config)
    result = wait(service,opening["id"])
    assert result["total"]==result["done"]==3
    assert len(result["rows"])==3
    assert len(result["rows"][0]["points"])==2 and result["rows"][0]["excluded"]==1
    assert {row["origin"] for row in result["rows"]} == {"saved","replay"}
    assert {row["usage"]["cpu_s"] for row in result["rows"]} == {2,3}
    another = comparisons.start(service,config)
    result2 = wait(service,another["id"])
    assert all(row["cached"] for row in result2["rows"])
    assert calls==["28M","123M"]
    assert comparisons.storage_summary(service)["results"]==6
    assert b"ondergrens" in comparisons.export_report(service,result2["id"])
    comparisons.action(service,result2["id"],"delete")
    assert comparisons.storage_summary(service)["jobs"]==1
    assert comparisons.clear_results(service)==dict(jobs=1,results=3)


def test_download_has_explicit_consent_and_runs_first(service,monkeypatch):
    ready = {}
    events = []
    def state(_path, model):
        return dict(ready=ready.get(model,False),download_bytes=50,downloaded_bytes=0)
    def download(op,_payload,settings,**_):
        assert op=="timestral_download" and settings["_priority"]=="history"
        m=settings["timestral_model"]
        events.append("download "+m)
        ready[m]=True
    def replay(_history,issue,settings,**_):
        events.append("replay "+settings["timestral_model"])
        return ForecastRun("test",issue,[ForecastPoint(FIRST+STEP,FIRST+2*STEP,.27)],"voorlopig",[])
    monkeypatch.setattr(comparisons,"timestral_status",state)
    monkeypatch.setattr(comparisons,"run_local",download)
    monkeypatch.setattr(comparisons,"timestral_forecast",replay)
    config = dict(models=["123M","28M"],horizon_hours=24)
    assert comparisons.preview(service,config)["download_bytes"]==100
    with pytest.raises(ValueError,match="Bevestig"):
        comparisons.start(service,config)
    task = comparisons.start(service,config,confirmed=True)
    assert wait(service,task["id"])["state"]=="completed"
    assert events==["download 123M","download 28M","replay 123M","replay 28M"]


def test_pause_resume_cancel_and_restart(service,monkeypatch):
    entered, leave = threading.Event(),threading.Event()
    def replay(_history,issue,settings,**_):
        entered.set()
        while not leave.wait(.01):
            if settings["_cancel"]():
                raise ValueError("paused")
        return ForecastRun("test",issue,[ForecastPoint(FIRST+STEP,FIRST+2*STEP,.27)],"voorlopig",[])
    monkeypatch.setattr(comparisons,"timestral_forecast",replay)
    task = comparisons.start(service,dict(models=["5M"],horizon_hours=24))
    assert entered.wait(1)
    with pytest.raises(ValueError,match="Pauzeer"):
        comparisons.clear_results(service)
    comparisons.action(service,task["id"],"pause")
    assert comparisons.protected_models(service)=={"5M"}
    assert wait(service,task["id"],("paused",))["done"]==0
    comparisons.action(service,task["id"],"resume")
    comparisons.action(service,task["id"],"cancel")
    assert wait(service,task["id"])["state"]=="cancelled"
    leave.set()
    comparisons.action(service,task["id"],"restart")
    assert wait(service,task["id"])["done"]==1


def test_interrupted_job_is_paused_on_start(service,monkeypatch):
    monkeypatch.setattr(comparisons,"_launch",lambda _:None)
    task = comparisons.start(service,dict(models=["28M"],horizon_hours=24))
    comparisons.resume_pending(service)
    assert comparisons.status(service,task["id"])["state"]=="paused"
    assert comparisons.protected_models(service)=={"28M"}
    assert comparisons.status(service)["current"] is None


def test_epex_reconstruction_labelled_separately(service,monkeypatch):
    def replay(_history,issue,settings,**_):
        assert settings["_priority"]=="history"
        return ForecastRun("test",issue,[ForecastPoint(FIRST+STEP,FIRST+2*STEP,.27)],"voorlopig",[])
    monkeypatch.setattr(comparisons,"epex_forecast",replay)
    monkeypatch.setattr(comparisons,"timestral_forecast",replay)
    with service.store._connect() as db:
        db.execute("DELETE FROM forecast_runs WHERE id='ep'")
    task = comparisons.start(service,dict(models=["5M","epex"],horizon_hours=24,include_epex_reconstruction=True))
    assert {r["origin"] for r in wait(service,task["id"])["rows"]}=={"replay","reconstruction"}


def test_comparison_worker_yields_to_pending_live_model(monkeypatch):
    from app import local_runtime as runtime
    begun = threading.Event()
    events = []

    def child(method, payload, settings, timeout):
        if settings["_priority"]=="live":
            events.append("live")
        elif not begun.is_set():
            begun.set()
            events.append("comparison")
            assert runtime.LIVE_PENDING.wait(2)
            raise runtime._YieldToLive()
        else:
            events.append("comparison resumed")
        return {}

    monkeypatch.setattr(runtime,"_run_child",child)
    thread = threading.Thread(target=lambda:runtime.run_local(
        "timestral_download",{},{"_priority":"history"}))
    thread.start()
    assert begun.wait(2)
    runtime.run_local("timestral",{},{"_priority":"live"})
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert events==["comparison","live","comparison resumed"]
