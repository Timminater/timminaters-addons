"""Persistent, opt-in benchmarks kept outside the production forecast history."""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from contextlib import closing, contextmanager
import csv
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import sqlite3
import threading
import time as timer
import uuid
from zoneinfo import ZoneInfo
import zlib

from .ha_client import parse_dt
from .local_runtime import run_local, timestral_status
from .methods import epex_forecast, epex_version, timestral_forecast, timestral_version
from .storage import Store, utc_iso

LOCAL = ZoneInfo("Europe/Amsterdam")
UTC = timezone.utc
MODELS = ("5M", "28M", "123M", "209M", "epex")
WORKING = ("queued", "running")
TERMINAL = ("completed", "completed_with_errors", "cancelled")
ESTIMATED_SECONDS = {"5M": 4, "28M": 8, "123M": 22, "209M": 40, "epex": 35}
DATABASE = "model_comparisons.sqlite3"
CACHE_ALGORITHM = 1
_SCHEMA_LOCK = threading.RLock()
_WORKERS = {}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, state TEXT NOT NULL,
 config TEXT NOT NULL, settings TEXT NOT NULL, cases TEXT NOT NULL,
 archive TEXT NOT NULL, unit TEXT NOT NULL, confirmed INTEGER NOT NULL,
 version INTEGER NOT NULL DEFAULT 0, stage TEXT, message TEXT
);
CREATE TABLE IF NOT EXISTS results (
 job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
 issue TEXT NOT NULL, model TEXT NOT NULL, state TEXT NOT NULL, metadata TEXT NOT NULL, payload BLOB,
 PRIMARY KEY (job_id,issue,model)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS predictions (
 key TEXT PRIMARY KEY, used_at TEXT NOT NULL, metadata TEXT NOT NULL, payload BLOB NOT NULL
);
"""


def _path(service):
    return Path(service.store.data_dir) / DATABASE


@contextmanager
def _db(service, *, create=True):
    path = _path(service)
    if not create and not path.is_file():
        yield None
        return
    with _SCHEMA_LOCK:
        missing = not path.is_file()
        if missing:
            path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if missing:
            conn.execute("PRAGMA auto_vacuum=FULL")
            conn.executescript(_SCHEMA)
    with closing(conn), conn:
        yield conn


def _json(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _pack(obj):
    return zlib.compress(_json(obj).encode())


def _unpack(data):
    return json.loads(zlib.decompress(data)) if data else []


def _configuration(config, now):
    if not isinstance(config, dict):
        raise ValueError("Kies modelgroottes en een terugblik")
    models = config.get("models", ["123M"])
    if (not isinstance(models, list) or not models or not all(isinstance(m, str) and m in MODELS for m in models)
            or len(set(models)) != len(models)):
        raise ValueError("Kies een of meer geldige modellen")
    days = config.get("days", 7)
    horizon = config.get("horizon_hours", 168)
    reconstruct = config.get("include_epex_reconstruction", False)
    if type(days) is not int or not 1 <= days <= 180:
        raise ValueError("Kies 1 t/m 180 dagen")
    if type(horizon) is not int or horizon not in (24, 48, 72, 168):
        raise ValueError("Kies een termijn van 24, 48, 72 of 168 uur")
    if type(reconstruct) is not bool or config.get("pace", "daily") != "daily":
        raise ValueError("Ongeldige instellingen voor de modelvergelijking")
    range_start, range_end = config.get("start_date") or None, config.get("end_date") or None
    if range_start or range_end:
        try:
            a, b = date.fromisoformat(range_start), date.fromisoformat(range_end)
            today = now.astimezone(LOCAL).date()
            if b < a or b > today or (b-a).days >= 180 or a < today-timedelta(days=180):
                raise ValueError()
        except (ValueError,TypeError):
            raise ValueError("Kies een geldig datumbereik binnen de afgelopen 180 dagen") from None
        range_start, range_end = a.isoformat(), b.isoformat()
    return dict(models=models, days=days, horizon_hours=horizon, start_date=range_start, end_date=range_end,
                include_epex_reconstruction=reconstruct, pace="daily")


def _safe_settings(config):
    # Frozen recipe, no credentials or other integration settings are persisted.
    allowed = ("tariff_unit", "price_field", "timestral_context_days", "timestral_variant",
               "timestral_calendar", "timestral_weather", "weather_source", "weather_region", "latitude", "longitude",
               "epex_training_days", "epex_tariff_confirmed", "epex_tariff_profile", "epex_multiplier", "epex_offset_eur_kwh",
               "price_source", "price_choice", "tariff_valid_from", "tariff_valid_to", "energy_tax_eur_kwh",
               "vat_percent", "supplier_fee_eur_kwh_incl_vat", "ml_threads")
    return {key: config[key] for key in allowed if key in config}


def _select_cases(service, config, settings, now):
    entity = service._price_identity(settings)
    if not entity:
        return [], None
    archive = service._archive_entity(entity, settings)
    today = now.astimezone(LOCAL).date()
    first_date = date.fromisoformat(config["start_date"]) if config["start_date"] else today - timedelta(days=180)
    last_date = date.fromisoformat(config["end_date"]) if config["end_date"] else today
    since = utc_iso(datetime.combine(first_date, time(), LOCAL))
    until = utc_iso(datetime.combine(last_date+timedelta(days=1), time(), LOCAL))
    with closing(service.store._connect()) as db, db:
        db.execute("BEGIN")
        available = [int(parse_dt(stamp).timestamp()) for (stamp,) in db.execute(
            """SELECT start_utc FROM quarter_prices WHERE entity_id=? AND start_utc>=? AND end_utc<=?
            AND quality IN ('valid','published') AND observed_at<=?
            AND (published_at IS NULL OR published_at<=?) ORDER BY start_utc""",
            (archive,since,utc_iso(now),utc_iso(now),utc_iso(now)))]
        rows = db.execute("""SELECT id,issued_at,model_version,
            json_extract(inputs_json,'$.method') AS method,
            (json_extract(inputs_json,'$.history_chunked') OR json_type(inputs_json,'$.history')='array'
              OR json_extract(inputs_json,'$.history_zlib_b64') IS NOT NULL),
            (json_extract(inputs_json,'$.weather_shared') OR json_type(inputs_json,'$.weather_snapshot')='object')
            FROM forecast_runs WHERE issued_at>=? AND issued_at<? AND issued_at<=?
             AND json_extract(inputs_json,'$.evaluation_mode')='live'
             AND json_extract(inputs_json,'$.tariff_entity')=?
             AND coalesce(json_extract(inputs_json,'$.price_field'),'tax_included')=?
             AND json_extract(inputs_json,'$.tariff_unit')=?
             AND json_extract(inputs_json,'$.method') IN ('timestral','epex')
             ORDER BY issued_at,id""", (since,until,utc_iso(now),entity,settings.get("price_field","tax_included"),
                                        settings.get("tariff_unit","EUR/kWh"))).fetchall()
    epex = {row[1]: (row[0], row[2]) for row in rows if row[3]=="epex"}
    by_day = defaultdict(list)
    need_ts = any(model != "epex" for model in config["models"])
    length = 3600*config["horizon_hours"]
    for run_id, stamp, version, method, history, weather in rows:
        issue = parse_dt(stamp)
        at = issue.astimezone(LOCAL)
        if at.hour >= 12 or (need_ts and (method != "timestral" or not history
                                         or (settings.get("timestral_weather") and not weather))):
            continue
        if not need_ts and method == "timestral" and not config["include_epex_reconstruction"]:
            continue
        issue_seconds = int(issue.timestamp())
        first = ((issue_seconds+899)//900)*900
        end = (issue_seconds//900)*900+length
        full = end <= now.timestamp() and (
            bisect_left(available,end)-bisect_left(available,first)==(end-first)//900
        )
        if not full and not config["start_date"]:
            continue
        epex_id, epex_model = epex.get(stamp, (None, None))
        case = dict(issue=stamp, date=at.date().isoformat(), source=run_id, source_version=version,
                    epex_id=epex_id, epex_version=epex_model, partial=not full)
        by_day[case["date"]].append(case)
    options = []
    prefer_epex = "epex" in config["models"]
    for day in sorted(by_day):
        cases = by_day[day]
        options.append(max(cases, key=lambda row: (bool(prefer_epex and row["epex_id"]), row["issue"])))
    if not config["start_date"]:
        options = options[-config["days"]:]
    return options, archive


def _preview(service, config, settings, now):
    cases, archive = _select_cases(service, config, settings, now)
    models = []
    for model in config["models"]:
        if model == "epex":
            models.append(dict(id=model, ready=True, bytes=0, size=0, downloaded_bytes=0,
                               saved_cases=sum(c["epex_id"] is not None for c in cases)))
            continue
        state = timestral_status(service.store.data_dir,model)
        models.append(dict(id=model, ready=state["ready"], bytes=0 if state["ready"] else
            max(0,state["download_bytes"]-state["downloaded_bytes"]),
            size=state["download_bytes"], downloaded_bytes=state["downloaded_bytes"]))
    missing = sum(item["bytes"] for item in models)
    # urllib/Hub may stage another copy before publication. Report available disk as observed.
    path = _path(service).parent
    free = shutil.disk_usage(path if path.is_dir() else path.parent).free
    estimated = sum(ESTIMATED_SECONDS[model] * (len(cases) if model != "epex" else sum(
        c["epex_id"] is None and config["include_epex_reconstruction"] for c in cases)) for model in config["models"])
    needs_confirmation = any(not item["ready"] for item in models)
    public = dict(config=config,cases=len(cases), usable_days=len(cases),
        full_days=sum(not c["partial"] for c in cases), partial_days=sum(c["partial"] for c in cases),
        dates=[{k:c[k] for k in ("date","issue","partial")} for c in cases],
        models=models, download_bytes=missing, needs_confirmation=needs_confirmation,
        estimated_seconds=estimated, free_bytes=free, enough_space=free >= missing,
        ram_warning="De modellen rekenen één voor één. Vooral Timestral 209M kan veel werkgeheugen gebruiken. "
                    "De gemeten waarden hangen af van je apparaat en de invoer.")
    return public, cases, archive


def preview(service, config):
    now = service.clock()
    normalized = _configuration(config,now)
    return _preview(service, normalized, service.get_settings(), now)[0]


def start(service, config, confirmed=False):
    now = service.clock()
    settings = service.get_settings()
    normalized = _configuration(config, now)
    public, cases, archive = _preview(service, normalized, settings, now)
    if not cases:
        raise ValueError("Geen bewaarde uitgiftes met passende invoer in deze periode")
    if public["needs_confirmation"] and confirmed is not True:
        raise ValueError("Bevestig het downloaden en de licentie van de ontbrekende Timestral-modellen")
    if not public["enough_space"]:
        raise ValueError("Onvoldoende schijfruimte voor de ontbrekende Timestral-modellen")
    job = uuid.uuid4().hex
    with _db(service) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running')").fetchone():
            raise ValueError("Er loopt al een modelvergelijking")
        db.execute("""INSERT INTO jobs(id,created_at,updated_at,state,config,settings,cases,archive,unit,confirmed)
                    VALUES(?,?,?,'queued',?,?,?,?,?,?)""",
            (job,utc_iso(now),utc_iso(now),_json(normalized),_json(_safe_settings(settings)),_json(cases),
             archive,settings.get("tariff_unit","EUR/kWh"),int(confirmed is True)))
    _launch(service)
    return status(service,job,include_rows=False)

def _job(db, job_id):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise ValueError("Deze modelvergelijking bestaat niet")
    return dict(row)


def _public(db, job, *, include_rows=False):
    config, cases = json.loads(job["config"]),json.loads(job["cases"])
    counts = dict(db.execute("SELECT state,count(*) FROM results WHERE job_id=? GROUP BY state", (job["id"],)))
    result = {k:job[k] for k in ("id","state","created_at","updated_at","unit","stage","message")}
    result.update(config=config, cases=len(cases), total=len(cases)*len(config["models"]), done=sum(counts.values()),
                  errors=counts.get("error",0), skipped=counts.get("skipped",0),
                  summary=dict(ok=counts.get("done",0), partial=sum(c["partial"] for c in cases)))
    if include_rows:
        result["rows"] = [
            {**json.loads(metadata),"issue":issue, "model":model, "state":state,
             "points":_unpack(payload)}
            for issue,model,state,metadata,payload in db.execute(
                "SELECT issue,model,state,metadata,payload FROM results WHERE job_id=? ORDER BY issue,model",(job["id"],))]
    return result


def status(service, job_id=None, *, include_rows=True):
    with _db(service,create=False) as db:
        if job_id is not None:
            if db is None:
                raise ValueError("Deze modelvergelijking bestaat niet")
            return _public(db,_job(db,job_id),include_rows=include_rows)
        all_jobs = [] if db is None else [
            _public(db,row) for row in db.execute("SELECT * FROM jobs ORDER BY created_at DESC,rowid DESC")]
    current = next((row for row in all_jobs if row["state"] in WORKING),None)
    return dict(jobs=all_jobs,current=current)


def report_rows(service, job_id):
    """Stream decompressed rows into the score calculation, one issue at a time."""
    with _db(service,create=False) as db:
        if db is None:
            return
        for issue,model,state,metadata,payload in db.execute(
                "SELECT issue,model,state,metadata,payload FROM results WHERE job_id=? ORDER BY issue,model",(job_id,)):
            yield {**json.loads(metadata),"issue":issue,"model":model,"state":state,"points":_unpack(payload)}


def resume_pending(service):
    """Convert interrupted tasks to paused. Starting work again is explicit."""
    with _db(service,create=False) as db:
        if db is not None:
            db.execute("""UPDATE jobs SET state='paused',version=version+1,updated_at=?,
                stage=NULL,message='Onderbroken bij het afsluiten. Kies Hervatten om verder te gaan.'
                WHERE state IN ('queued','running')""", (utc_iso(service.clock()),))


def action(service, job_id, command, *, confirmed=False):
    commands = {"pause":"paused","resume":"queued","cancel":"cancelled","restart":"queued"}
    allowed = {"pause":WORKING,"resume":("paused",),"cancel":(*WORKING,"paused"),
               "restart":(*TERMINAL,"paused"),"delete":(*TERMINAL,"paused")}
    if command not in allowed:
        raise ValueError("Onbekende actie voor modelvergelijking")
    with _db(service,create=False) as db:
        if db is None:
            raise ValueError("Deze modelvergelijking bestaat niet")
        db.execute("BEGIN IMMEDIATE")
        row = _job(db,job_id)
        if row["state"] not in allowed[command]:
            raise ValueError("Deze actie past niet bij de huidige status")
        if command in ("restart","resume") and db.execute(
            "SELECT 1 FROM jobs WHERE id!=? AND state IN ('queued','running')",(job_id,)).fetchone():
            raise ValueError("Er loopt al een modelvergelijking")
        if command == "delete":
            db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            return dict(id=job_id,state="deleted")
        if command == "restart":
            db.execute("DELETE FROM results WHERE job_id=?", (job_id,))
        db.execute("""UPDATE jobs SET state=?,version=version+1,updated_at=?,stage=NULL,message=NULL,
            confirmed=max(confirmed,?) WHERE id=?""",
            (commands[command],utc_iso(service.clock()),int(confirmed is True),job_id))
    if command in ("resume","restart"):
        _launch(service)
    return status(service,job_id,include_rows=False)


def _launch(service):
    with _SCHEMA_LOCK:
        path = _path(service).resolve()
        worker = _WORKERS.get(path)
        if worker and worker.is_alive():
            return
        worker = threading.Thread(target=_worker, args=(service,path),name="model-comparisons",daemon=True)
        _WORKERS[path] = worker
        worker.start()


def _worker(service,path):
    while True:
        # Claiming and relinquishing ownership is synchronized with _launch so a
        # resume cannot be missed while a previous worker is just finishing.
        with _SCHEMA_LOCK, _db(service) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY created_at,id LIMIT 1").fetchone()
            if row is None or service._stop.is_set():
                _WORKERS.pop(path,None)
                return
            job = dict(row)
            db.execute("UPDATE jobs SET state='running',updated_at=? WHERE id=?",
                       (utc_iso(service.clock()),job["id"]))
        def current():
            if service._stop.is_set():
                return False
            with _db(service,create=False) as db:
                row = db.execute("SELECT state,version FROM jobs WHERE id=?",(job["id"],)).fetchone() if db else None
                return row is not None and row["state"]=="running" and row["version"]==job["version"]
        try:
            _run_job(service,job,current)
        except Exception as exc:
            if current():
                _set_state(service,job,"completed_with_errors",_message(exc))


def _message(exc):
    if isinstance(exc, ValueError):
        return str(exc)[:280]
    return "Een bron of lokaal bestand was niet beschikbaar tijdens deze berekening."


def _set_state(service, job, state, message=None):
    with _db(service) as db:
        db.execute("""UPDATE jobs SET state=?,stage=NULL,message=?,updated_at=?
                    WHERE id=? AND version=? AND state='running'""",
            (state,message,utc_iso(service.clock()),job["id"],job["version"]))


def _stage(service, job, message):
    with _db(service) as db:
        db.execute("""UPDATE jobs SET stage=?,updated_at=? WHERE id=? AND version=? AND state='running'""",
            (message,utc_iso(service.clock()),job["id"],job["version"]))


def _result(service, job, case, model, state, metadata, points=None):
    # Guard the write in the same transaction so Cancel/Delete or Pause can
    # win the race with a model that just finished.
    with _db(service) as db:
        db.execute("BEGIN IMMEDIATE")
        row = _job(db,job["id"]) if db.execute("SELECT 1 FROM jobs WHERE id=?",(job["id"],)).fetchone() else None
        if not row or row["version"]!=job["version"] or row["state"]!="running":
            return
        db.execute("INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?)",
            (job["id"],case["issue"],model,state,_json(metadata),_pack(points) if points else None))
        db.execute("UPDATE jobs SET updated_at=? WHERE id=?",(utc_iso(service.clock()),job["id"]))


def _get_prediction(service,key):
    with _db(service) as db:
        value = db.execute("SELECT metadata,payload FROM predictions WHERE key=?",(key,)).fetchone()
        if value is not None:
            db.execute("UPDATE predictions SET used_at=? WHERE key=?",(utc_iso(service.clock()),key))
            return json.loads(value[0]), _unpack(value[1])
    return None


def _save_prediction(service,key,metadata,points,job):
    with _db(service) as db:
        db.execute("BEGIN IMMEDIATE")
        state = db.execute("SELECT state,version FROM jobs WHERE id=?",(job["id"],)).fetchone()
        if state is None or state[0]!="running" or state[1]!=job["version"]:
            return
        db.execute("INSERT OR REPLACE INTO predictions VALUES(?,?,?,?)",
                   (key,utc_iso(service.clock()),_json(metadata),_pack(points)))


def _trim_predictions(service):
    with _db(service) as db:
        db.execute("DELETE FROM predictions WHERE used_at<?", (utc_iso(service.clock()-timedelta(days=180)),))
        items = db.execute("SELECT key,length(payload) FROM predictions ORDER BY used_at DESC,key").fetchall()
        total = 0
        stale = []
        for key,length in items:
            total += length
            if total > 128*1024*1024:
                stale.append((key,))
        db.executemany("DELETE FROM predictions WHERE key=?",stale)


def _truth(service, archive, issue, end, as_of):
    query = """SELECT r.start_utc,r.end_utc,r.price,known.first_seen FROM quarter_price_revisions r
      JOIN (SELECT start_utc,max(observed_at) last_seen,min(max(observed_at,coalesce(published_at,observed_at))) first_seen
       FROM quarter_price_revisions WHERE entity_id=? AND start_utc>=? AND start_utc<?
        AND end_utc<=? AND observed_at<=? AND (published_at IS NULL OR published_at<=?) AND quality IN('valid','published')
       GROUP BY start_utc) known ON r.start_utc=known.start_utc AND r.observed_at=known.last_seen
      WHERE r.entity_id=? AND r.quality IN('valid','published') AND known.first_seen>?
      ORDER BY r.start_utc"""
    with closing(service.store._connect()) as db:
        return {start:(stop,price) for start,stop,price,_ in db.execute(
            query,(archive,issue,end,as_of,as_of,as_of,archive,issue)) if math.isfinite(price)}


def _inputs(service, run_id):
    with closing(service.store._connect()) as db,db:
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM forecast_runs WHERE id=?",(run_id,)).fetchone()
        if row is None:
            raise ValueError("Deze bronuitgifte is niet meer in het bewaarde archief")
        data = json.loads(row["inputs_json"])
        Store._decode_forecast_history(db,run_id,data,include_history=True)
        return data


def _stored_epex(service, run_id, after, before):
    with closing(service.store._connect()) as db,db:
        row = db.execute("SELECT inputs_json FROM forecast_runs WHERE id=?",(run_id,)).fetchone()
        if row is None:
            raise ValueError("De gekoppelde Epex-uitgifte is niet meer beschikbaar")
        settings = json.loads(row[0])
        usage = settings.get("usage") or settings.get("compute_usage") or {}
        points = [dict(p) for p in db.execute("""SELECT start_utc,end_utc,price,lower_price,upper_price
                 FROM forecast_points WHERE run_id=? AND start_utc>=? AND start_utc<? AND price IS NOT NULL""",
            (run_id,after,before))]
    return points,usage


def _raw_points(run):
    return [dict(start_utc=utc_iso(p.start_utc),end_utc=utc_iso(p.end_utc),price=p.price,
                 lower_price=p.lower,upper_price=p.upper) for p in run.points]


def _predict(service, config, settings, case, model, current, job, end):
    usage = {}
    stamp = case["issue"]
    hours = config["horizon_hours"]
    issue = parse_dt(stamp)
    args = {**settings, "_data_dir":str(service.store.data_dir),"_priority":"history",
            "_cancel":lambda: not current(), "_usage":usage}
    if model=="epex" and case["epex_id"]:
        origin, version = "saved", case["epex_version"]
    elif model=="epex":
        origin, version = "reconstruction",epex_version(args)
    else:
        origin = "replay"
        args["timestral_model"] = model
        version = timestral_version(args)
    key = hashlib.sha256(_json([CACHE_ALGORITHM,case["source"],case["epex_id"] if model=="epex" else None,
                                 stamp,model,origin,version,hours,settings]).encode()).hexdigest()
    found = _get_prediction(service,key)
    if found is not None:
        result,points = found
        return {**result,"cached":True},points
    at = timer.monotonic()
    if origin=="saved":
        points,usage = _stored_epex(service,case["epex_id"],stamp,end)
    else:
        source = _inputs(service,case["source"])
        history = source.get("history",[])
        if model=="epex":
            run = epex_forecast(history,issue,args,max_points=hours*4)
        else:
            weather = source.get("weather_snapshot")
            if weather:
                if weather.get("reconstruction"):
                    raise ValueError("Deze uitgifte heeft geen echte opgeslagen weersverwachting")
                args.update(_weather=weather,weather_region=weather.get("profile",args.get("weather_region")),
                            weather_source="open_meteo")
                if weather.get("profile")=="local":
                    args.update(weather.get("location") or {})
            run = timestral_forecast(history,issue,args,max_points=hours*4)
        points = _raw_points(run)
        usage.setdefault("elapsed_s",round(timer.monotonic()-at,3))
        version = run.model_version
    result = dict(origin=origin,version=version,usage=usage,message=None,cached=False)
    _save_prediction(service,key,result,points,job)
    return result,points

def _download_models(service,job,config,settings,current):
    for model in config["models"]:
        if model=="epex" or not current():
            continue
        model_state = timestral_status(service.store.data_dir,model)
        if model_state["ready"]:
            continue
        if not job["confirmed"]:
            _set_state(service,job,"paused","Toestemming nodig om een ontbrekend model te downloaden.")
            return False
        path = _path(service).parent
        if shutil.disk_usage(path).free < model_state["download_bytes"]-model_state["downloaded_bytes"]:
            _set_state(service,job,"paused",f"Onvoldoende vrije schijfruimte voor Timestral {model}.")
            return False
        _stage(service,job,f"Timestral {model} downloaden")
        try:
            run_local("timestral_download",{},{"_data_dir":str(service.store.data_dir),"_priority":"history",
                "timestral_model":model,"ml_threads":settings.get("ml_threads",2),"_cancel":lambda:not current()},
                timeout=1800)
            if not timestral_status(service.store.data_dir,model)["ready"]:
                raise ValueError(f"Timestral {model} is nog niet lokaal geverifieerd")
        except Exception as exc:
            if current():
                _set_state(service,job,"paused",_message(exc))
            return False
    return current()


def _run_job(service,job,current):
    config,settings,cases = (json.loads(job[k]) for k in ("config","settings","cases"))
    if not _download_models(service,job,config,settings,current):
        return
    with _db(service) as db:
        completed = {(row[0],row[1]) for row in db.execute(
            "SELECT issue,model FROM results WHERE job_id=?",(job["id"],))}
    for case in cases:
        if not current():
            return
        stamp = case["issue"]
        if all((stamp,model) in completed for model in config["models"]):
            continue
        through = utc_iso(parse_dt(stamp)+timedelta(hours=config["horizon_hours"]))
        truth = _truth(service,job["archive"],stamp,through,job["created_at"])
        for model in config["models"]:
            if (stamp,model) in completed:
                continue
            if not current():
                return
            _stage(service,job,f"{model} · {case['date']}")
            if not truth:
                _result(service,job,case,model,"skipped",
                        dict(message="Nog geen bruikbare werkelijke prijzen binnen deze uitgifte",partial=case["partial"]))
                continue
            if model=="epex" and not case["epex_id"] and not config["include_epex_reconstruction"]:
                _result(service,job,case,model,"skipped",
                        dict(message="Geen gelijktijdige opgeslagen Epex-uitgifte",partial=case["partial"]))
                continue
            try:
                meta, points = _predict(service,config,settings,case,model,current,job,through)
                rows = [{**p,"actual":truth[p["start_utc"]][1]} for p in points
                        if p["start_utc"] in truth and p["end_utc"]==truth[p["start_utc"]][0]
                        and p["price"] is not None and math.isfinite(p["price"])]
                _result(service,job,case,model,"done" if rows else "skipped",{**meta,"partial":case["partial"],
                        "excluded":len(points)-len(rows), "message":None if rows else
                        "Bij deze uitgifte zijn geen voorspelde kwartieren met bruikbare prijzen"},rows)
            except Exception as exc:
                if not current():
                    return
                _result(service,job,case,model,"error",dict(message=_message(exc),partial=case["partial"]))
    if current():
        _trim_predictions(service)
        with _db(service) as db:
            failed, = db.execute("SELECT count(*) FROM results WHERE job_id=? AND state='error'",(job["id"],)).fetchone()
        _set_state(service,job,"completed_with_errors" if failed else "completed")


def protected_models(service):
    with _db(service,create=False) as db:
        if db is None:
            return set()
        return {model for (config,) in db.execute("SELECT config FROM jobs WHERE state IN ('queued','running','paused')")
                for model in json.loads(config)["models"] if model!="epex"}


def storage_summary(service):
    with _db(service,create=False) as db:
        if db is None:
            return dict(bytes=0,jobs=0,results=0,active=False)
        jobs,active = db.execute("SELECT count(*),sum(state IN ('queued','running')) FROM jobs").fetchone()
        results, = db.execute("SELECT count(*) FROM results").fetchone()
    path = _path(service)
    size = path.stat().st_size
    return dict(bytes=size,jobs=jobs,results=results,active=bool(active))


def clear_results(service):
    with _db(service,create=False) as db:
        if db is None:
            return dict(jobs=0,results=0)
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running')").fetchone():
            raise ValueError("Pauzeer de lopende modelvergelijking voor je resultaten verwijdert")
        jobs,=db.execute("SELECT count(*) FROM jobs").fetchone()
        results,=db.execute("SELECT count(*) FROM results").fetchone()
        db.execute("DELETE FROM jobs")
        db.execute("DELETE FROM predictions")
    return dict(jobs=jobs,results=results)


def export_report(service, job_id, format="csv"):
    job = status(service,job_id,include_rows=False)
    if format=="json":
        stream = io.StringIO()
        stream.write(_json(job)[:-1])
        stream.write(',"rows":[')
        for i,row in enumerate(report_rows(service,job_id)):
            if i:
                stream.write(",")
            stream.write(_json(row))
        stream.write("]}")
        return stream.getvalue().encode("utf-8")
    if format!="csv":
        raise ValueError("Kies csv of json voor de export")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream,delimiter=";")
    writer.writerow(("uitgifte","model","versie","herkomst","status","doelkwartier","tarief_eenheid","werkelijk",
                     "verwacht","ondergrens","bovengrens","cpu_s","seconden","piekgeheugen_mib","toelichting"))
    for row in report_rows(service,job_id):
        usage=row.get("usage") or {}
        for point in row["points"] or [{}]:
            writer.writerow((row["issue"],row["model"],row.get("version"),row.get("origin"),row["state"],
                point.get("start_utc"),job["unit"],point.get("actual"),point.get("price"),point.get("lower_price"),
                point.get("upper_price"),usage.get("cpu_s"),usage.get("elapsed_s"),usage.get("peak_mib"),row.get("message")))
    return stream.getvalue().encode("utf-8-sig")
