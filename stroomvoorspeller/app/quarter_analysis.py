"""On-demand comparisons on matching live issues, with no price revisions leaked into inputs."""
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import math
from statistics import fmean
from zoneinfo import ZoneInfo

from .ha_client import parse_dt
from .methods import configured_version
from .storage import utc_iso, decode_snapshot_payload
from .price_windows import two_hour_cost

LOCAL = ZoneInfo("Europe/Amsterdam")


def _actuals(db, entity, since, now):
    # A later revision must never turn a known quarter into a forecast target.
    rows = db.execute("""
        SELECT q.start_utc,q.end_utc,q.price,
               min(max(r.observed_at,coalesce(r.published_at,r.observed_at)))
          FROM quarter_prices q JOIN quarter_price_revisions r
            ON r.entity_id=q.entity_id AND r.start_utc=q.start_utc AND r.end_utc=q.end_utc
         WHERE q.entity_id=? AND q.start_utc>=? AND q.observed_at<=?
           AND (q.published_at IS NULL OR q.published_at<=?)
           AND q.quality IN ('valid','published') AND r.quality IN ('valid','published')
         GROUP BY q.start_utc
    """, (entity, since, now, now))
    result = {}
    for key, end, price, first in rows:
        at = parse_dt(key)
        local = at.astimezone(LOCAL)
        result[key] = (end, price, first, at, local.date(), local.strftime('%H:%M'))
    return result


def _runs(db, entity, settings, since, now, method):
    versions = configured_version(method, settings)
    return dict(db.execute("""
        SELECT issued_at,id FROM forecast_runs WHERE model_version=? AND issued_at BETWEEN ? AND ?
          AND json_extract(inputs_json,'$.evaluation_mode')='live'
          AND json_extract(inputs_json,'$.method')=?
          AND json_extract(inputs_json,'$.tariff_entity')=?
          AND json_extract(inputs_json,'$.price_field')=?
          AND json_extract(inputs_json,'$.tariff_unit')=? ORDER BY issued_at,id
    """, (versions, since, now, method, entity, settings['price_field'], settings['tariff_unit'])))


def _points(db, run_id, after, before):
    return {start: (end, price, upper) for start, end, price, upper in db.execute(
        """SELECT start_utc,end_utc,price,upper_price FROM forecast_points
           WHERE run_id=? AND start_utc>=? AND start_utc<? AND price IS NOT NULL""",
        (run_id, after, before))
        if price is not None and math.isfinite(price)}


def _risk_index(db, since, now):
    rows = db.execute("""SELECT issued_at,id FROM input_snapshots
        WHERE source='ned_residual_load' AND issued_at BETWEEN ? AND ? AND error IS NULL
        ORDER BY issued_at,id""", (utc_iso(parse_dt(since)-timedelta(hours=6)), now)).fetchall()
    stamps = [stamp for stamp, _ in rows]
    cached_index = -1
    observed, values = None, {}

    def at_issue(issue, at):
        nonlocal cached_index, observed, values
        index = bisect_right(stamps, issue) - 1
        if index < 0 or stamps[index] < utc_iso(at - timedelta(hours=6)):
            return {}
        if index != cached_index:
            cached_index = index
            observed, values = _read_risk_snapshot(db, rows[index][1])
        return values if observed is not None and timedelta() <= at - observed <= timedelta(hours=6) else {}

    return at_issue


def _read_risk_snapshot(db, row_id):
    raw, = db.execute('SELECT payload_json FROM input_snapshots WHERE id=?', (row_id,)).fetchone()
    try:
        snap = decode_snapshot_payload(raw)
        observed = parse_dt(snap['observed_at'])
        forecast_from = utc_iso(snap['forecast_from'])
        hourly = snap['hourly']
        if observed.tzinfo is None or not isinstance(hourly, dict):
            return None, {}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, {}
    result = {}
    for stamp, values in hourly.items():
        if (stamp < forecast_from or not isinstance(values, list) or len(values) != 5
                or type(values[0]) not in (int, float) or not math.isfinite(values[0])):
            continue
        try:
            if all(parse_dt(t) <= observed for t in values[1:]):
                result[stamp] = values[0]
        except (ValueError, TypeError, AttributeError):
            continue
    return observed, result


def report(service, days=45, lead=0, scope='paired'):
    """One read transaction. No model invocation, external I/O or dashboard work."""
    if (type(days) is not int or not 1 <= days <= 180 or type(lead) is not int or not 0 <= lead <= 7
            or scope not in ('paired', 'timestral', 'epex', 'previous')):
        raise ValueError('Kies 1–180 dagen, een termijn van 0–7 en een geldige methode')
    cfg = service.get_settings()
    entity = service._price_identity(cfg)
    now = service.clock()
    until = utc_iso(now)
    since = utc_iso(now - timedelta(days=days))
    methods = ('timestral','epex') if scope in ('paired','previous') else (scope,)
    result = dict(unit=cfg['tariff_unit'] or 'EUR/kWh', methods=methods, rows=[], issues=0, targets=0, blocks=None,
                  risk=None, days=days, lead=lead)
    if not entity:
        return result
    slots = defaultdict(lambda: defaultdict(lambda: [0, 0., 0., 0]))
    costs = []
    issues, targets = set(), set()
    high = 600 if cfg['tariff_unit']=='EUR/MWh' else .60
    risk = dict(n=0, peaks=0, signals=0, hits=0)
    with closing(service.store._connect()) as db:
        db.row_factory = None
        db.execute('BEGIN')
        truth = _actuals(db, service._archive_entity(entity, cfg), since, until)
        if not truth:
            return result
        last_target = parse_dt(max(truth)) + timedelta(seconds=1)
        if scope == 'previous':
            # Do not silently mix versions. Find the last shared pair for this exact tariff.
            rows = db.execute("""
                SELECT issued_at,id,model_version,json_extract(inputs_json,'$.method') AS m
                  FROM forecast_runs WHERE issued_at BETWEEN ? AND ?
                   AND (model_version LIKE 'timestral-%' OR model_version LIKE 'epex-%')
                   AND json_extract(inputs_json,'$.evaluation_mode')='live'
                   AND json_extract(inputs_json,'$.tariff_entity')=?
                   AND json_extract(inputs_json,'$.price_field')=?
                   AND json_extract(inputs_json,'$.tariff_unit')=?
                   AND json_extract(inputs_json,'$.method') IN ('timestral','epex')
                 ORDER BY issued_at,id""", (since,until,entity,cfg['price_field'],cfg['tariff_unit']))
            groups = defaultdict(dict)
            for stamp, uid, version, method in rows:
                groups[stamp][method] = (uid, version)
            common = [t for t, pair in groups.items() if len(pair)==2]
            if not common:
                return result
            versions = {m: groups[common[-1]][m][1] for m in methods}
            result['versions'] = versions
            runs = [{t: groups[t][m][0] for t in common if groups[t][m][1] == versions[m]} for m in methods]
        else:
            runs = [_runs(db, entity, cfg, since, until, method) for method in methods]
        at_issue = _risk_index(db, since, until) if scope == 'timestral' and cfg.get('ned_data_enabled') else None
        for issue in sorted(set.intersection(*(set(m) for m in runs))):
            start = parse_dt(issue)
            day = start.astimezone(LOCAL).date()
            begin = start + timedelta(seconds=1)
            end = min(start + timedelta(days=7), last_target)
            if lead:
                date = day + timedelta(days=lead)
                midnight = datetime.combine(date, time(), LOCAL).astimezone(timezone.utc)
                next_midnight = datetime.combine(date + timedelta(days=1), time(), LOCAL).astimezone(timezone.utc)
                begin, end = max(midnight, begin), min(next_midnight, end)
            if begin >= end:
                continue
            after, before = utc_iso(begin), utc_iso(end)
            predictions = [_points(db, m[issue], after, before) for m in runs]
            left, right = predictions[0], predictions[-1]
            # Risk is deliberately retrospective, never a trigger or part of the price.
            ned = at_issue(issue, start) if at_issue and left else {}
            buckets = defaultdict(dict)
            for key, (end, a, upper) in left.items():
                actual = truth.get(key)
                other = right.get(key)
                if actual is None or other is None or other[0] != end:
                    continue
                actual_end, y, known, at, date, slot = actual
                if actual_end != end or issue >= known:
                    continue
                b = other[1]
                first, second = abs(a-y), abs(b-y)
                values = slots[slot][date]
                values[0] += 1
                values[1] += first
                values[2] += second
                values[3] += int(second < first)
                buckets[date][at] = (a,b,y)
                targets.add(key)
                load = ned.get(key[:13]+':00:00Z') if ned else None
                if load is not None and upper is not None and math.isfinite(upper):
                    signal = load >= 16000 and upper >= high
                    risk['n'] += 1
                    risk['peaks'] += int(y >= high)
                    risk['signals'] += int(signal)
                    risk['hits'] += int(signal and y >= high)
            if buckets:
                issues.add(issue)
            for date, by_stamp in buckets.items():
                pair = two_hour_cost(date, by_stamp)
                if pair:
                    costs.append((date,*pair))
    for slot, by_day in sorted(slots.items()):
        n, first, second, wins = map(sum, zip(*by_day.values()))
        daily = [(a-b)/count for count,a,b,_ in by_day.values()]
        result['rows'].append(dict(slot=slot, n=n, days=len(daily), first=first/n, second=second/n,
            wins=wins, days_won=sum(x>0 for x in daily), day_difference=fmean(daily)))
    result.update(issues=len(issues), targets=len(targets), risk=risk if risk['n'] else None,
                  first_issue=min(issues, default=None), last_issue=max(issues, default=None))
    if costs:
        result['blocks'] = dict(days=len(costs), unique_days=len({c[0] for c in costs}),
                                first=fmean(c[1] for c in costs), second=fmean(c[2] for c in costs))
    return result
