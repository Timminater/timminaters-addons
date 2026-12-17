import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from app import model_comparisons as comparisons
from app.backend import make_handler
from app.model import ForecastPoint, ForecastRun
from app.model_comparison_scores import report
from app.storage import Store, utc_iso

UTC = timezone.utc
STEP = timedelta(minutes=15)
ISSUE = datetime(2026, 12, 10, 9, tzinfo=UTC)
TARGET = ISSUE+timedelta(days=1)


def points_at(target, actual, model):
    return {"start_utc":utc_iso(target),"end_utc":utc_iso(target+STEP),"price":model,"actual":actual}


def test_scoring_keeps_matched_periods_and_epex_origin_separate():
    issue2 = ISSUE+timedelta(days=1)
    target2=TARGET+timedelta(days=1)
    rows = []
    for issue,target in ((ISSUE,TARGET),(issue2,target2)):
        rows.append(dict(issue=utc_iso(issue),model="28M",state="done",origin="replay",version="v1",
            points=[points_at(target,.2,.26),points_at(target+STEP,.3,.28)],excluded=1,
            usage=dict(elapsed_s=2,cpu_s=3,peak_mib=80)))
        rows.append(dict(issue=utc_iso(issue),model="123M",state="done",origin="replay",version="v1",
            points=[points_at(target,.2,.25)],usage=dict(elapsed_s=4,cpu_s=12,peak_mib=150)))
        origin = "saved" if issue==ISSUE else "reconstruction"
        rows.append(dict(issue=utc_iso(issue),model="epex",state="done",origin=origin,
            points=[points_at(target,.2,.35 if issue==ISSUE else .1)]))
    rows.append(dict(issue=utc_iso(issue2),model="5M",state="skipped",message="missing"))
    job = dict(config=dict(models=["28M","123M","epex","5M"]),unit="EUR/kWh",rows=iter(rows))
    result = report(job,utc_iso(ISSUE))
    groups = {g["kind"]:g for g in result["groups"]}
    comparison = groups["timestral"]
    assert result["skipped"][0]["model"]=="5M"
    assert comparison["issues"]==[utc_iso(ISSUE),utc_iso(issue2)]
    assert comparison["issue"]==utc_iso(ISSUE)
    assert comparison["series"][0]["predictions"]=={"28M":.26,"123M":.25}
    assert comparison["scores"][0]["horizons"][1]==pytest.approx(.06)
    assert comparison["scores"][0]["excluded"]==4
    assert comparison["scores"][1]["memory"]==150
    assert comparison["scores"][1]["cpu"]==12
    assert groups["epex"]["issues"]==[utc_iso(ISSUE)]
    assert groups["archive"]["issues"]==[utc_iso(issue2)]
    assert groups["archive"]["scores"][-1]["model"]=="archive"
    assert groups["archive"]["scores"][-1]["mae"]==pytest.approx(.1)


def test_scoring_epex_only_counts_full_two_hour_planning_windows():
    # 08/00 UTC boundaries should not enter the calculation of a full NL day.
    midnight = ISSUE.replace(hour=23)+timedelta(days=1)
    points = [points_at(midnight+i*STEP,10. if i<8 else 20.,100. if i<8 else 10.) for i in range(96)]
    row = dict(issue=utc_iso(ISSUE),model="epex",state="done",origin="saved",points=points)
    group, = report(dict(config=dict(models=["epex"]),unit="EUR/MWh",rows=[row]))["groups"]
    score, = group["scores"]
    assert group["kind"]=="epex"
    assert score["n"]==96
    assert score["block_count"]==1 and score["block"]==10


def test_http_comparison_round_trip(tmp_path,monkeypatch):
    store = Store(tmp_path)
    options = dict(tariff_unit="EUR/kWh",price_field="tax_included",timestral_weather=False)
    app = SimpleNamespace(store=store, clock=lambda:ISSUE+timedelta(days=2), _stop=threading.Event(),
        get_settings=lambda:options, _price_identity=lambda c:"sensor.price", _archive_entity=lambda entity,cfg:entity)
    entity="sensor.price"
    store.save_forecast("live",ISSUE,"ts-test","voorlopig",[],
        dict(tariff_entity=entity,price_field="tax_included",tariff_unit="EUR/kWh",method="timestral",
             evaluation_mode="live",history=[dict(start_utc=ISSUE-STEP,end_utc=ISSUE,price=.25)]),[])
    start = ISSUE+timedelta(hours=1)
    store.upsert_quarters([dict(entity_id=entity,start_utc=start,end_utc=start+STEP,price=.2,
                               unit="EUR/kWh",source="test",observed_at=ISSUE+timedelta(minutes=30))])
    entered, finish = threading.Event(),threading.Event()
    def replay(_history,issue,settings,**_):
        entered.set()
        while not finish.wait(.01):
            if settings["_cancel"]():
                raise ValueError("gestopt")
        return ForecastRun("test-version",issue,[ForecastPoint(start,start+STEP,.26)],"voorlopig",[])
    monkeypatch.setattr(comparisons,"timestral_status",lambda *_:dict(ready=True,download_bytes=1,downloaded_bytes=1))
    monkeypatch.setattr(comparisons,"timestral_forecast",replay)
    config = dict(models=["123M"],horizon_hours=24,start_date="2026-12-10",end_date="2026-12-10")
    server = ThreadingHTTPServer(("127.0.0.1",0),make_handler(app))
    thread = threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}/api/comparisons"

    def call(suffix="",method="GET",body=None,raw=False):
        data=json.dumps(body).encode() if body is not None else None
        request=Request(base+suffix,data=data,method=method,headers={"Content-Type":"application/json"})
        with urlopen(request,timeout=4) as response:
            return (response.read() if raw else json.load(response),response.status)

    try:
        view,status = call("/preview","POST",config)
        assert status==200 and view["partial_days"]==1 and view["cases"]==1
        with pytest.raises(HTTPError) as err:
            call("/preview","POST",{**config,"models":["invalid"]})
        assert err.value.code==400
        job,status=call("", "POST", config)
        ident="/"+job["id"]
        assert status==202
        assert entered.wait(1)
        assert call(ident+"/pause","POST",{})[0]["state"]=="paused"
        finish.set()
        call(ident+"/resume","POST",{})
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            detail,_=call(ident)
            if detail["state"]!="running" and detail["state"]!="queued":
                break
            time.sleep(.02)
        assert detail["state"]=="completed" and detail["done"]==1
        assert detail["results"]["groups"][0]["scores"][0]["mae"]==pytest.approx(.06)
        assert b"EUR/kWh" in call(ident+"/csv",raw=True)[0]
        assert call(ident+"/json")[0]["rows"][0]["points"][0]["actual"]==.2
        assert call(ident,"DELETE")[0]["state"]=="deleted"
        assert call()[0]["jobs"]==[]
    finally:
        app._stop.set()
        finish.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
