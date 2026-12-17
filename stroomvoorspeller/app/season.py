"""Opt-in long-term retention of daily model scores in ct/kWh."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
import math
from zoneinfo import ZoneInfo

from .ha_client import parse_dt
from .storage import utc_iso

RETENTION_DAYS = 400
LOCAL = ZoneInfo("Europe/Amsterdam")
_STATUS = "research:season"
_METHODS = frozenset({"epex", "timestral"})
_UNITS = {"EUR/kWh": 100.0, "EUR/MWh": 0.1}


def _cutoff(day: date) -> str:
    return (day - timedelta(days=RETENTION_DAYS)).isoformat()


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, LOCAL)


def clear(service) -> None:
    with service.store._lock, closing(service.store._connect()) as db, db:
        if db.execute("""SELECT 1 FROM season_daily
                         UNION ALL SELECT 1 FROM source_status WHERE source=? LIMIT 1""", (_STATUS,)).fetchone() is None:
            return
        db.execute("DELETE FROM season_daily")
        db.execute("DELETE FROM source_status WHERE source=?", (_STATUS,))


def _daily_issues(db, day, entity, price_field, unit):
    """Keep the last morning issue per method and local calendar day."""
    starts = _midnight(day - timedelta(days=7))
    runs_by_day = defaultdict(lambda: defaultdict(dict))
    for run in db.execute("""
        SELECT id,issued_at,model_version,json_extract(inputs_json,'$.method') AS method
        FROM forecast_runs WHERE issued_at>=? AND issued_at<?
        AND json_extract(inputs_json,'$.tariff_entity')=?
        AND COALESCE(json_extract(inputs_json,'$.price_field'),'tax_included')=?
        AND json_extract(inputs_json,'$.tariff_unit')=?
        AND COALESCE(json_extract(inputs_json,'$.evaluation_mode'),'live')='live'
        ORDER BY issued_at,id
    """, (utc_iso(starts), utc_iso(_midnight(day)), entity, price_field, unit)):
        if run["method"] in _METHODS:
            issued = parse_dt(run["issued_at"]).astimezone(LOCAL)
            if issued.hour < 12:
                runs_by_day[issued.date()][run["method"]][run["issued_at"]] = run
    for issue_day, methods in runs_by_day.items():
        common = set.intersection(*(set(issues) for issues in methods.values()))
        # A shared issue makes the paired day scores easier to compare.
        pair = max(common, default=None)
        for issues in methods.values():
            yield (day - issue_day).days, issues[pair or max(issues)]


def _errors(db, run, start, end, now, archive, factor):
    rows = db.execute("""
        SELECT p.price AS forecast,q.price AS actual
        FROM forecast_points p JOIN quarter_prices q
          ON p.start_utc=q.start_utc AND p.end_utc=q.end_utc
        WHERE p.run_id=? AND p.start_utc>=? AND p.end_utc<=? AND p.price IS NOT NULL
          AND q.entity_id=? AND q.quality IN ('valid','published')
          AND q.observed_at<=? AND (q.published_at IS NULL OR q.published_at<=?)
          AND NOT EXISTS (
              SELECT 1 FROM quarter_price_revisions known
              WHERE known.entity_id=q.entity_id AND known.start_utc=q.start_utc
                AND known.quality IN ('valid','published')
                AND known.observed_at<=? AND (known.published_at IS NULL OR known.published_at<=?)
          )
          AND (q.observed_at>? OR q.published_at>?)
    """, (run["id"], start, end, archive, now, now, *([run["issued_at"]] * 4)))
    return [(forecast - actual) * factor for forecast, actual in rows
            if math.isfinite(forecast) and math.isfinite(actual)]


def collect(service) -> None:
    """Summarize yesterday after delivery without generating forecasts or fetching data."""
    with service.store._lock:
        settings = service.get_settings()
        if not settings.get("season_enabled"):
            clear(service)
            return
        now = service.clock()
        today = now.astimezone(LOCAL).date()
        day = today - timedelta(days=1)
        entity = service._price_identity(settings)
        unit = settings.get("tariff_unit")
        scale = _UNITS.get(unit or ("EUR/kWh" if settings.get("price_source") == "energy_charts_nl" else None))
        if not entity or scale is None:
            return
        with closing(service.store._connect()) as db, db:
            last = db.execute("SELECT last_attempt FROM source_status WHERE source=?", (_STATUS,)).fetchone()
            if last and parse_dt(last[0]).astimezone(LOCAL).date() == today:
                return
            db.execute("BEGIN IMMEDIATE")
            start = utc_iso(_midnight(day))
            end = utc_iso(_midnight(today))
            archive = service._archive_entity(entity, settings)
            batch = []
            for lead_days, run in _daily_issues(db, day, entity, settings.get("price_field", "tax_included"), unit):
                errors = _errors(db, run, start, end, utc_iso(now), archive, scale)
                if errors:
                    batch.append((day.isoformat(), run["method"], run["model_version"], lead_days,
                                  len(errors), sum(map(abs, errors)), sum(errors)))
            db.executemany("INSERT OR REPLACE INTO season_daily VALUES(?,?,?,?,?,?,?)", batch)
            db.execute("DELETE FROM season_daily WHERE day<?", (_cutoff(today),))
            # The collection timestamp is only used to bound evaluation to one job per day.
            db.execute("INSERT OR REPLACE INTO source_status(source,last_attempt) VALUES(?,?)", (_STATUS, utc_iso(now)))


def _season(day: date) -> str:
    if day.month == 12:
        return f"{day.year + 1}-winter"
    return f"{day.year}-{('winter', 'lente', 'zomer', 'herfst')[(day.month % 12) // 3]}"


def report(service) -> dict:
    enabled = bool(service.get_settings().get("season_enabled"))
    result = {"enabled": enabled, "retention_days": RETENTION_DAYS, "unit": "ct/kWh", "days": [], "seasons": []}
    if not enabled:
        return result
    today = service.clock().astimezone(LOCAL).date()
    aggregates = defaultdict(lambda: [0, 0, 0.0, 0.0])
    with closing(service.store._connect()) as db:
        rows = db.execute("""SELECT day,method,model_version,lead_days,n,total_error,total_bias
                             FROM season_daily WHERE day>=? ORDER BY day DESC,method,model_version,lead_days""", (_cutoff(today),))
        for day, method, model_version, lead_days, n, absolute, bias in rows:
            result["days"].append({"day": day, "method": method, "model_version": model_version,
                                   "lead_days": lead_days, "n": n, "mae": absolute/n, "bias": bias/n})
            acc = aggregates[_season(date.fromisoformat(day)), method, model_version, lead_days]
            acc[0] += 1
            acc[1] += n
            acc[2] += absolute
            acc[3] += bias
    for (season, method, model_version, lead_days), (days, n, absolute, bias) in sorted(aggregates.items(), reverse=True):
        result["seasons"].append({"season": season, "method": method, "model_version": model_version,
                                  "lead_days": lead_days, "days": days, "n": n, "mae": absolute/n, "bias": bias/n})
    return result
