"""Paired replay metrics. Never pool reconstructed Epex with observed Epex."""
from collections import defaultdict
from datetime import timedelta
import math
from statistics import fmean

from .ha_client import parse_dt
from .price_windows import LOCAL, two_hour_cost


def _mean(values):
    return fmean(values) if values else None


def _usable(value):
    return type(value) in (float, int) and math.isfinite(value)


def report(job, selected_issue=None):
    """Keep the response small. Only transmit point series for the requested issue."""
    sizes = [m for m in job["config"]["models"] if m != "epex"]
    index = defaultdict(dict)
    notes = []
    for row in job.get("rows", []):
        model = row["model"]
        if model == "epex" and row.get("origin") == "reconstruction":
            model = "archive"
        issue = row["issue"]
        if row.get("state") != "done":
            notes.append({"issue": issue, "model": model, "message": row.get("message") or "Geen bruikbare invoer"})
            continue
        points = {p["start_utc"]: (p["actual"], p["price"]) for p in row["points"]
                  if _usable(p.get("actual")) and _usable(p.get("price"))}
        if points:
            index[model][issue] = (points, {k: v for k, v in row.items() if k != "points"})
    sizes = [m for m in sizes if index.get(m)]
    groups = []
    # Keep one full Timestral comparison even when Epex covers only some days.
    for extra in (None, "epex", "archive"):
        if extra and not index.get(extra):
            continue
        models = [*sizes, extra] if extra else sizes
        if not models:
            continue
        rows = _paired(index, models, selected_issue)
        if rows:
            groups.append({"kind": extra or "timestral", **rows})
    return {"groups": groups, "skipped": notes, "unit": job.get("unit") or "EUR/kWh"}


def _paired(index, models, selected_issue):
    issues = sorted(set.intersection(*(set(index[m]) for m in models)))
    errors = {m: [] for m in models}
    bins = {m: [[] for _ in range(7)] for m in models}
    costs = defaultdict(list)
    used = defaultdict(list)
    daily = defaultdict(lambda: defaultdict(list))
    covered = []
    targets = set()
    chart = []
    chart_issue = None
    for issue in issues:
        stamp = parse_dt(issue)
        datasets = {m: index[m][issue][0] for m in models}
        common = set.intersection(*(set(points) for points in datasets.values()))
        by_day = defaultdict(dict)
        series = []
        for key in sorted(common):
            at = parse_dt(key)
            lead = at - stamp
            if not timedelta() <= lead < timedelta(days=7):
                continue
            actual = datasets[models[0]][key][0]
            if any(datasets[m][key][0] != actual for m in models):
                continue
            day = at.astimezone(LOCAL).date()
            predictions = {m: datasets[m][key][1] for m in models}
            for m, value in predictions.items():
                err = abs(value - actual)
                errors[m].append(err)
                bins[m][lead.days].append(err)
                daily[day][m].append(err)
            by_day[day][at] = (predictions, actual)
            targets.add(key)
            series.append(dict(start=key, actual=actual, predictions=predictions))
        if not series:
            continue
        covered.append(issue)
        if chart_issue != selected_issue or chart_issue is None:
            chart_issue, chart = issue, series
        for m in models:
            used[m].append(index[m][issue][1])
            for day, samples in by_day.items():
                cost = two_hour_cost(day, {t: (p[m], p[m], y) for t, (p, y) in samples.items()})
                if cost is not None:
                    costs[m].append(cost[0])
    if not covered:
        return None
    scores = []
    for m in models:
        usage = [r.get("usage") or {} for r in used[m]]
        def readings(key):
            return [u[key] for u in usage if _usable(u.get(key))]
        scores.append(dict(model=m, mae=_mean(errors[m]), horizons=[_mean(b) for b in bins[m]],
                           n=len(errors[m]), excluded=sum(len(p)+(row.get("excluded") or 0)
                                                         for p,row in index[m].values())-len(errors[m]),
                           block=_mean(costs[m]), block_count=len(costs[m]),
                           versions=sorted({r.get("version") or "onbekend" for r in used[m]}),
                           origins=sorted({r.get("origin") or "onbekend" for r in used[m]}),
                           measured=len(readings("elapsed_s")), seconds=_mean(readings("elapsed_s")),
                           cpu=_mean(readings("cpu_s")), memory=max(readings("peak_mib"), default=None)))
    return dict(models=models, scores=scores, issues=covered, targets=len(targets),
                series=chart, issue=chart_issue,
                daily=[dict(date=day.isoformat(), predictions={m: _mean(vals[m]) for m in models})
                       for day, vals in sorted(daily.items())])
