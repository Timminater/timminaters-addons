#!/usr/bin/env python3
"""Replay held-out Epex targets from a local database without one feature group."""
from __future__ import annotations

import argparse
import base64
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from statistics import mean
import sys

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.contributions import GROUPS, decode_block
from app.ha_client import parse_dt
from app.methods import _market_to_tariff
from app.quarter_analysis import _actuals, _points
from app.storage import price_archive_key, utc_iso


def read_frame(db, run_id, columns, kind):
    matrices = []
    for digest, blob in db.execute("""SELECT b.digest,b.payload FROM epex_evidence_refs r
            JOIN epex_evidence_blocks b ON b.id=r.block_id
           WHERE r.run_id=? AND r.kind=? ORDER BY r.position""", (run_id, kind)):
        if hashlib.sha256(blob).digest() != digest:
            raise ValueError(f"Ongeldige opgeslagen invoer voor {run_id}")
        stamps, rows = decode_block(base64.b64encode(blob).decode("ascii"), len(columns))
        matrices.append(pd.DataFrame(rows, index=pd.to_datetime(stamps, unit="s", utc=True), columns=columns))
    if not matrices:
        raise ValueError(f"Epex-invoer ontbreekt voor {run_id}")
    frame = pd.concat(matrices)
    if not frame.index.is_unique or not frame.index.is_monotonic_increasing or not np.isfinite(frame.to_numpy()).all():
        raise ValueError(f"Epex-invoer is niet volledig of bevat dubbele kwartieren voor {run_id}")
    return frame


def alternatives(training, targets, params):
    """Train once per variant on identical rows, with published labels."""
    groups = {name: name.split("_", 1)[0] if name.split("_", 1)[0] in GROUPS[:-1] else "kalender"
              for name in targets.columns}
    for omit in ("geen", *GROUPS):
        if omit != "geen" and omit not in groups.values():
            continue
        chosen = [name for name, group in groups.items() if group != omit]
        if chosen:
            fitted = lgb.train(params, lgb.Dataset(training.loc[:, chosen], label=training["price"]))
            yield omit, fitted.predict(targets.loc[:, chosen])


def evaluate(db, limit=12, days=180):
    now = datetime.now(timezone.utc)
    since = utc_iso(now - timedelta(days=days))
    rows = db.execute("""SELECT id,issued_at,inputs_json FROM forecast_runs
         WHERE issued_at>=? AND json_extract(inputs_json,'$.method')='epex'
           AND json_extract(inputs_json,'$.evaluation_mode')='live'
           AND json_extract(inputs_json,'$.epex_evidence.format')='epex-f64-le-v1'
           ORDER BY issued_at,id""", (since,)).fetchall()
    errors = defaultdict(list)
    days_ok, issue_count = set(), 0
    version_note = set()
    for identifier, issued, raw in reversed(rows):
        if issue_count >= limit:
            break
        issue_day = parse_dt(issued).date()
        if issue_day in days_ok:
            continue
        inputs = json.loads(raw)
        evidence = inputs["epex_evidence"]
        series = price_archive_key(inputs["tariff_entity"], inputs["price_field"], inputs["tariff_unit"])
        truth = _actuals(db, series, issued, utc_iso(now))
        if not truth:
            continue
        end = utc_iso(parse_dt(max(truth)) + timedelta(seconds=1))
        actual_run = _points(db, identifier, issued, end)
        usable = {key: truth[key][1] for key, quote in actual_run.items()
                  if key in truth and issued < truth[key][2] and quote[0] == truth[key][0]}
        if not usable:
            continue
        training = read_frame(db, identifier, evidence["training_columns"], "training_blocks")
        targets = read_frame(db, identifier, evidence["target_columns"], "target_blocks")
        if training.index[-1] >= parse_dt(issued):
            raise ValueError(f"Training bevat doelinformatie voor {identifier}")
        picks = [t for t in targets.index if utc_iso(t) in usable]
        if not picks:
            continue
        tariff = {**evidence["tariff"], "tariff_unit": inputs["tariff_unit"], "epex_tariff_confirmed": True}
        unit_scale = .1 if inputs["tariff_unit"] == "EUR/MWh" else 100
        params = dict(evidence["params"])
        params["num_threads"] = min(4, max(1, int(params["num_threads"])))
        for variant, predictions in alternatives(training, targets.loc[picks], params):
            errors[variant].extend(
                abs(_market_to_tariff(float(v)*10, tariff, t) - usable[utc_iso(t)]) * unit_scale
                for t, v in zip(picks, predictions, strict=True))
        version_note.add(evidence["lightgbm_version"])
        days_ok.add(issue_day)
        issue_count += 1
    baseline = mean(errors["geen"]) if errors["geen"] else None
    return {"issues": issue_count, "lightgbm": lgb.__version__, "saved_versions": sorted(version_note),
            "unit": "ct/kWh", "variants": [{"omitted": key, "pairs": len(values),
                "mae": mean(values), "delta": mean(values)-baseline} for key, values in errors.items() if values]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--days", type=int, default=180)
    args = parser.parse_args()
    if not 1 <= args.limit <= 180 or not 1 <= args.days <= 180:
        parser.error("Kies 1 t/m 180 dagen en uitgiftes")
    filename = args.database.resolve(strict=True).as_uri()
    with sqlite3.connect(filename + "?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='epex_evidence_refs'").fetchone():
            print("Deze database bevat nog geen opgeslagen Epex-modelinvoer.")
            return
        print(json.dumps(evaluate(db, args.limit, args.days), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
