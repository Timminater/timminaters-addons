"""Epex local inference, recoverable source caches and replay evidence."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import struct
from tempfile import NamedTemporaryFile
import zlib

import lightgbm as lgb
import numpy as np
import pandas as pd

from .vendor.epexpredictor.pricepredictor import PricePredictor
from .vendor.epexpredictor.priceregion import PriceRegionName
from .vendor.epexpredictor.weatherstore import FEATURES, WeatherStore

log = logging.getLogger(__name__)
STEP = timedelta(minutes=15)
UTC = timezone.utc
ARCHIVED_WEATHER = "gfs-global-single-run-v1"
STAGE = "NL single-stage"


class EpexError(ValueError):
    def __init__(self, message, detail):
        super().__init__(message)
        self.detail = detail


def configuration(payload):
    folder = Path(os.environ["DATA_DIR"]) / "models" / "epex"
    region = PriceRegionName.NL.to_region()
    if payload.get("weather_region"):
        from .weather_regions import locations, signature
        points = locations(payload["weather_region"], payload.get("latitude"), payload.get("longitude"))
        region = replace(region, latitudes=[p[1] for p in points], longitudes=[p[2] for p in points])
        folder = folder / ("regional-1-" + signature(payload))
    return folder, region


def summarize_store(source, store):
    detail = {"source": source, "state": store.cache_state}
    if store.cache_fault:
        detail["fault"] = store.cache_fault
    path = store.get_storage_file()
    if path:
        try:
            stat = Path(path).stat()
            detail.update(bytes=stat.st_size, updated_at=datetime.fromtimestamp(stat.st_mtime, UTC).isoformat())
        except FileNotFoundError:
            pass
        except OSError:
            detail.update(state="unavailable", fault="cache_io")
    if not store.data.empty:
        detail.update(rows=len(store.data), first=store.data.index[0].isoformat(), last=store.data.index[-1].isoformat())
    return detail


class FutureWeather(WeatherStore):
    def __init__(self, region, folder):
        super().__init__(region, folder)
        self.storage_fn_prefix = "future_weather_v1"

    def expected_columns(self):
        return super().expected_columns() + ["observed_timestamp"]

    async def current(self, start, end, issue, recheck):
        existing = self.data.loc[start:end - STEP]
        if not existing.empty:
            observed = datetime.fromtimestamp(existing["observed_timestamp"].iloc[0], UTC)
            if not 0 <= (issue - observed).total_seconds() <= 6 * 3600:
                existing = existing.iloc[:0]
            elif (not recheck and (issue - observed) < timedelta(hours=1)
                  and len(existing) == int((end-start)/STEP)):
                return existing.drop(columns=["observed_timestamp"]), observed, True
        try:
            frame, observed = await self.forecast(start, end)
        except (OSError, ValueError):
            if existing.empty:
                raise
            return existing.drop(columns=["observed_timestamp"]), observed, True
        self.data = frame.assign(observed_timestamp=observed.timestamp())
        await self.serialize()
        return frame, observed, False


async def diagnose(payload):
    folder, region = configuration(payload)
    predictor = PricePredictor(region, str(folder))
    future = FutureWeather(region, str(folder))
    out = []
    for name, store in (("markt", predictor.pricestore), ("weer", predictor.weatherstore), ("weerprognose", future)):
        try:
            await store.load()
            out.append(summarize_store(name, store))
        except OSError:
            out.append({"source": name, "state": "unavailable", "fault": "cache_io"})
    return {"sources": out}


def input_blocks(frame):
    """An ISO-day partition with exact numerical model input and no pickle."""
    blocks = []
    for _, rows in frame.groupby(frame.index.normalize(), sort=True):
        index = (rows.index.as_unit("s").asi8).astype("<i8")
        values = rows.to_numpy(dtype="<f8")
        raw = struct.pack("<I", len(rows)) + index.tobytes() + values.tobytes()
        blocks.append(base64.b64encode(zlib.compress(raw)).decode("ascii"))
    return blocks


def group_contributions(booster, features):
    if features.empty:
        return {}
    contributions = booster.predict(features, pred_contrib=True)
    by_group = {}
    for i, name in enumerate(features.columns):
        prefix = name.split("_", 1)[0]
        group = prefix if prefix in FEATURES else "kalender"
        by_group[group] = by_group.get(group, 0) + contributions[:, i]
    sampled = pd.DataFrame(by_group, index=features.index)
    return {
        "contribution_summary": {"unit": "ct/kWh", "samples": len(sampled),
                                 "mean_absolute": {key: float(np.abs(values).mean()) for key, values in by_group.items()}},
        "contribution_samples": {"format": "epex-f64-le-v1", "columns": list(sampled.columns),
                                 "blocks": input_blocks(sampled)},
    }


def atomic_file(path, writer):
    with NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        writer(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


async def infer(payload):
    issue = datetime.fromisoformat(payload["issued_at"].replace("Z", "+00:00"))
    days, count = payload.get("training_days", 180), payload.get("max_points", 672)
    if (issue.tzinfo is None or type(days) is not int or not 30 <= days <= 180
            or type(count) is not int or not 1 <= count <= 672):
        raise ValueError("Ongeldige Epex-trainingsperiode of horizon")
    historical = payload.get("historical", False)
    issue = issue.astimezone(UTC)
    start = issue.replace(minute=issue.minute // 15 * 15, second=0, microsecond=0)
    end = start + count * STEP
    folder, region = configuration(payload)
    if not historical:
        folder.mkdir(parents=True, exist_ok=True)
        for temporary in folder.glob("*.tmp"):
            # A previously killed worker can leave its private temporary file.
            if temporary.stat().st_mtime < datetime.now(UTC).timestamp() - 86400:
                temporary.unlink(missing_ok=True)
    predictor = PricePredictor(region, None if historical else str(folder))
    if historical:
        # Settled market prices may be shared across backtests. The worker
        # always slices them at the historical training cutoff. Weather for
        # historical targets is fetched separately from a named earlier run.
        predictor.pricestore.storage_dir = str(folder / "archive-market-v1")
    wx, market = predictor.weatherstore, predictor.pricestore
    wx.reconstructed = historical
    future = wx if historical else FutureWeather(region, str(folder))
    sources = [("markt", market), ("weer", wx)] + ([] if historical else [("weerprognose", future)])
    detail = {}
    source = "cache"
    try:
        await predictor.load_from_persistence()
        if not historical:
            await future.load()

        # Stable completed-day training limits retraining and keeps future prices out.
        train_end = start.replace(hour=0, minute=0)
        weather_run = None
        if historical:
            first_run = issue - timedelta(hours=12)
            first_run = first_run.replace(hour=first_run.hour // 6 * 6, minute=0, second=0, microsecond=0)
            source = "historisch doelweer"
            target_weather, observed, weather_run = await future.archived_forecast(start, end, issue, first_run)
            train_end = min(train_end, weather_run)
            cached = False
        train_start = train_end - timedelta(days=days)
        last_train = train_end - STEP
        market.horizon_cutoff = last_train
        source = "markt"
        labels = await market.get_data(train_start, last_train)
        if "price" not in labels or len(labels) < 14 * 96 or labels.index[-1] < last_train - timedelta(days=1):
            raise ValueError("Epex heeft onvoldoende recente marktprijzen voor training")
        source = "historisch weer"
        weather_history = await wx.get_data(train_start, last_train)
        if not historical:
            source = "doelweer"
            target_weather, observed, cached = await future.current(start, end, issue, payload.get("recheck") is True)

        source = "kalender"
        calendar = await predictor.auxstore.get_data(train_start, end - STEP)
        weather_columns = wx.expected_columns()
        features = [*weather_columns, *calendar.columns]
        training = weather_history.reindex(columns=weather_columns).join(calendar).join(labels).dropna()
        training = training.loc[train_start:last_train, [*features, "price"]].astype("float64")
        if len(training) < 14 * 96 or training.index[-1] < last_train - timedelta(days=1):
            raise ValueError("Epex heeft minstens 14 dagen en recent volledig markt- en trainingsweer nodig")
        targets = target_weather.join(calendar).dropna().loc[:, features].astype("float64")
        if targets.empty:
            raise ValueError("Geen lokale Epex-prognose beschikbaar")
        source = "model"
        params = {"force_col_wise": True, "verbosity": -1, "num_threads": payload["threads"], "seed": 0}
        training_blocks = input_blocks(training)
        target_blocks = input_blocks(targets)
        model_key = hashlib.sha256(json.dumps([params, lgb.__version__, list(training.columns), training_blocks],
                                              separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        model_file = folder / ("trained-" + model_key + ".txt")
        booster = None
        if not historical and model_file.is_file():
            try:
                booster = lgb.Booster(model_file=str(model_file))
            except lgb.basic.LightGBMError:
                pass
        model_cached = booster is not None
        if booster is None:
            booster = lgb.train(params, lgb.Dataset(training.drop(columns=["price"]), label=training["price"]))
            if not historical:
                atomic_file(model_file, lambda temporary: booster.save_model(str(temporary)))
                for stale in folder.glob("trained-*.txt"):
                    if stale != model_file:
                        stale.unlink(missing_ok=True)
        market_prices = booster.predict(targets)
        if not np.isfinite(market_prices).all():
            raise ValueError("Epex levert een niet-eindige prijs")
        rows = [{"startsAt": at.isoformat(), "total": float(value)*10}
                for at, value in zip(targets.index, market_prices, strict=True)]
        detail.update(sources=[summarize_store(name, store) for name, store in sources] if not historical else [],
                      reused_model=model_cached, weather_cached=cached, weather_observed=observed.isoformat(),
                      training_rows=len(training), target_rows=len(targets))
        evidence = {"format": "epex-f64-le-v1", "training_columns": list(training.columns),
                    "target_columns": list(targets.columns), "lightgbm_version": lgb.__version__, "params": params,
                    "training_from": train_start.isoformat(), "training_to": last_train.isoformat(),
                    "training_blocks": training_blocks, "target_blocks": target_blocks,
                    "feature_checksum": model_key, "weather_observed": observed.isoformat(),
                    "weather_run": weather_run.isoformat() if weather_run else None,
                    "locations": [list(point) for point in zip(region.latitudes, region.longitudes, strict=True)],
                    "source": {"market": "EPEX NL day-ahead",
                               "weather": ARCHIVED_WEATHER if historical else "Open-Meteo kwartierweer",
                               "training_weather": "Open-Meteo prognosearchief (historische correcties mogelijk)"},
                    "units": {**{key: unit for key, (_, unit) in FEATURES.items()}, "price": "ct/kWh"}}
        if not historical and 8 <= issue.hour < 10:
            evidence.update(group_contributions(booster, targets))
        return {"prices": rows, "training_rows": len(training), "stage": STAGE,
                "trained_at": issue.isoformat(), "weather_cached": cached, "epex_status": detail, "epex_evidence": evidence}
    except (ValueError, KeyError, TypeError, OSError, lgb.basic.LightGBMError) as exc:
        # Keep raw provider errors and input data out of the web status and stdout.
        detail.update(code={"cache": "cache_io", "markt": "market_unavailable", "historisch weer": "training_weather_unavailable",
                            "historisch doelweer": "archive_unavailable", "doelweer": "forecast_weather_unavailable",
                            "kalender": "incomplete_training", "model": "model_unavailable"}[source],
                      sources=[summarize_store(name, store) for name, store in sources] if not historical else [])
        if isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", None), errno.EROFS, errno.EACCES}:
            detail["code"] = ("cache_no_space" if exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", None)}
                              else "cache_not_writable")
            message = ("Onvoldoende schijfruimte voor de Epex-cache."
                       if detail["code"] == "cache_no_space" else "De Epex-cache is niet schrijfbaar.")
            raise EpexError(message, detail) from exc
        log.warning("Epex stage %s failed (%s)", source, type(exc).__name__)
        raise EpexError(f"Epex kon {source} niet verwerken. Controleer de bronstatus en probeer opnieuw.", detail) from exc
