"""Review the active forecast against prices published after its morning issue."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from math import fsum, isfinite

from .ha_client import parse_dt
from .methods import configured_version
from .price_windows import LOCAL, QUARTER
from .storage import utc_iso

PERIODS = (7, 14, 30, 45, 90, 180)
WINDOW_HOURS = (1, 2, 3, 5)
HORIZONS = tuple(f"{hours}-{hours + 24}u" for hours in range(0, 168, 24))


def _midnight(day):
    return datetime.combine(day, time(), LOCAL).astimezone(timezone.utc)


def _day_bounds(day):
    return _midnight(day), _midnight(day + timedelta(days=1))


@dataclass(slots=True)
class _Score:
    abs_error: float = 0.
    pairs: int = 0
    targets: set = field(default_factory=set)

    def add(self, target, prediction, actual):
        self.abs_error += abs(prediction - actual)
        self.pairs += 1
        self.targets.add(target)

    def summary(self):
        return {"mae": self.abs_error / self.pairs if self.pairs else None,
                "targets": len(self.targets), "pairs": self.pairs}


@dataclass(frozen=True, slots=True)
class _Price:
    value: float
    end: str
    known_at: str | None
    unit: str


def _prices(db, archive, after, before, now):
    rows = db.execute("""
        SELECT q.start_utc,q.end_utc,q.price,q.unit,
               min(max(r.observed_at,coalesce(r.published_at,r.observed_at)))
          FROM quarter_prices q
          LEFT JOIN quarter_price_revisions r
            ON r.entity_id=q.entity_id AND r.start_utc=q.start_utc AND r.end_utc=q.end_utc
           AND r.quality IN ('valid','published')
         WHERE q.entity_id=? AND q.start_utc>=? AND q.start_utc<?
           AND q.observed_at<=? AND (q.published_at IS NULL OR q.published_at<=?)
           AND q.quality IN ('valid','published')
         GROUP BY q.start_utc
    """, (archive, after, before, now, now))
    return {start: _Price(price, end, known, unit) for start, end, price, unit, known in rows
            if price is not None and isfinite(price)}


def _selected_issues(db, settings, entity, method, version, since, until):
    rows = db.execute("""
        SELECT issued_at,id,model_version FROM forecast_runs
         WHERE issued_at BETWEEN ? AND ?
           AND model_version LIKE ?
           AND json_extract(inputs_json,'$.method')=?
           AND json_extract(inputs_json,'$.evaluation_mode')='live'
           AND json_extract(inputs_json,'$.tariff_entity')=?
           AND coalesce(json_extract(inputs_json,'$.price_field'),'tax_included')=?
           AND json_extract(inputs_json,'$.tariff_unit')=?
         ORDER BY issued_at,id
    """, (since, until, method + "-%", method, entity, settings["price_field"], settings["tariff_unit"]))
    by_version = defaultdict(dict)
    latest = None
    for issue, run_id, run_version in rows:
        at = parse_dt(issue)
        local = at.astimezone(LOCAL)
        if local.hour < 12:
            by_version[run_version][local.date()] = (issue, at, run_id)
            latest = run_version
    active = version if version in by_version else latest
    return active, list(by_version[active].values()) if active is not None else []


def _points(db, run_id, after, before):
    yield from db.execute("""
        SELECT start_utc,end_utc,price FROM forecast_points
         WHERE run_id=? AND start_utc>=? AND start_utc<? AND price IS NOT NULL
         ORDER BY start_utc
    """, (run_id, after, before))


def _extra_cost(day, values, hours):
    begin, stop = _day_bounds(day)
    quarters = int((stop - begin) / QUARTER)
    window = hours * 4
    if len(values) != quarters:
        return None
    ordered = [values.get(utc_iso(begin + i*QUARTER)) for i in range(quarters)]
    if any(point is None for point in ordered):
        return None
    forecast, actual = zip(*ordered)
    starts = range(quarters - window + 1)
    chosen = min(starts, key=lambda i: fsum(forecast[i:i+window]))
    optimum = min(fsum(actual[i:i+window]) for i in starts)
    return (fsum(actual[chosen:chosen+window]) - optimum) / window


def _matched(db, issue, at, run_id, begin, end, actuals, *, allow_missing=False):
    after = max(begin, at + timedelta(seconds=1))
    before = min(end, at + timedelta(days=7))
    if after >= before:
        return
    for key, stop, prediction in _points(db, run_id, utc_iso(after), utc_iso(before)):
        if not isfinite(prediction):
            continue
        truth = actuals.get(key)
        if truth is None:
            if allow_missing:
                yield key, prediction, None
            continue
        if truth.end == stop and truth.known_at is not None and issue < truth.known_at:
            yield key, prediction, truth.value


def _config(service, days):
    if type(days) is not int or days not in PERIODS:
        raise ValueError("Kies 7, 14, 30, 45, 90 of 180 dagen")
    settings = service.get_settings()
    now = service.clock()
    today = now.astimezone(LOCAL).date()
    first = today - timedelta(days=days - 1)
    return settings, now, first, today


def _load(service, db, settings, now, first, begin, stop):
    method = settings["active_method"]
    entity = service._price_identity(settings)
    stored_unit = settings["tariff_unit"]
    desired = configured_version(method, settings)
    until = utc_iso(now)
    model, issues, actuals = None, [], {}
    if entity:
        actuals = _prices(db, service._archive_entity(entity, settings), utc_iso(begin), utc_iso(stop), until)
        # Older issues can predict the first days of the requested delivery period.
        since = utc_iso(_midnight(first) - timedelta(days=7))
        model, issues = _selected_issues(db, settings, entity, method, desired, since, until)
    status = service.store.source_statuses().get("method:" + method, {})
    unit = stored_unit or next((price.unit for price in actuals.values() if price.unit), "EUR/kWh")
    meta = {"method": method, "unit": unit, "timezone": LOCAL.key, "model_version": model,
            "configured_model_version": desired,
            "status": {key: status.get(key) for key in ("last_success", "last_attempt", "error")}}
    return meta, issues, actuals


def report(service, days=14, hours=2):
    """Score paired quarter prices and the lowest-cost block for each complete day."""
    if type(hours) is not int or hours not in WINDOW_HOURS:
        raise ValueError("Kies een blok van 1, 2, 3 of 5 uur")
    settings, now, first, today = _config(service, days)
    begin, stop = _midnight(first), _day_bounds(today)[1]
    with closing(service.store._connect()) as db:
        db.row_factory = None
        db.execute("BEGIN")
        meta, issues, actuals = _load(service, db, settings, now, first, begin, stop)
        per_day = {first + timedelta(days=i): _Score() for i in range(days)}
        combined = _Score()
        horizons = [_Score() for _ in HORIZONS]
        costs = {}
        evaluated = set()
        for issue, at, run_id in issues:
            days_in_run = defaultdict(dict)
            for key, prediction, actual in _matched(db, issue, at, run_id, begin, stop, actuals):
                target = parse_dt(key)
                day = target.astimezone(LOCAL).date()
                lead = (target - at).days
                combined.add(key, prediction, actual)
                per_day[day].add(key, prediction, actual)
                horizons[lead].add(key, prediction, actual)
                days_in_run[day][key] = (prediction, actual)
                evaluated.add(issue)
            for day, values in days_in_run.items():
                extra = _extra_cost(day, values, hours)
                if extra is not None:
                    costs[day] = extra
    return {
        **meta, "period_days": days, "window_hours": hours,
        "summary": {**combined.summary(), "mae_24h": horizons[0].summary()["mae"], "issues": len(evaluated)},
        "daily": [{"date": day.isoformat(), **score.summary()} for day, score in per_day.items()],
        "horizons": [{"horizon": label, **score.summary()} for label, score in zip(HORIZONS, horizons)],
        "blocks": {"hours": hours, "days": len(costs), "extra_cost": fsum(costs.values()) / len(costs) if costs else None},
    }


def day_detail(service, day: date, days=14):
    """Select the latest eligible saved morning prediction per delivery quarter."""
    settings, now, first, today = _config(service, days)
    if not first <= day <= today:
        raise ValueError("De gekozen datum valt buiten de periode")
    begin, stop = _day_bounds(day)
    with closing(service.store._connect()) as db:
        db.row_factory = None
        db.execute("BEGIN")
        meta, issues, actuals = _load(service, db, settings, now, first, begin, stop)
        predicted = {}
        for issue, at, run_id in issues:
            for key, prediction, _ in _matched(db, issue, at, run_id, begin, stop, actuals, allow_missing=True):
                predicted[key] = (prediction, issue)
    quarters = []
    for i in range(int((stop - begin) / QUARTER)):
        start = begin + i*QUARTER
        key = utc_iso(start)
        actual = actuals.get(key)
        forecast, issue = predicted.get(key, (None, None))
        quarters.append({"start": key, "end": utc_iso(start + QUARTER), "prediction": forecast,
                         "actual": actual.value if actual is not None else None, "issued_at": issue})
    return {**meta, "date": day.isoformat(), "quarters": quarters}
