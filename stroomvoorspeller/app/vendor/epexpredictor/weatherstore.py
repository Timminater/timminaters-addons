import asyncio
from datetime import datetime, timedelta, timezone
import os
from urllib.parse import urlencode

import numpy as np
import pandas as pd

from .datastore import DataStore

FEATURES = {
    "wind": ("wind_speed_80m", "km/h"), "temp": ("temperature_2m", "°C"),
    "irradiance": ("global_tilted_irradiance", "W/m²"), "pressure": ("pressure_msl", "hPa"),
    "humidity": ("relative_humidity_2m", "%"),
}


class WeatherStore(DataStore):
    def __init__(self, region, storage_dir=None, *, reconstructed=False):
        super().__init__(region, storage_dir, "weather_v2")
        self.reconstructed = reconstructed

    def expected_columns(self):
        return [f"{key}_{i}" for i in range(len(self.region.latitudes)) for key in FEATURES]

    def get_next_horizon_revalidation_time(self):
        return self.last_updated + timedelta(hours=6)

    async def _request(self, host, step, **query):
        from ...weather_cache import cached_json
        variables = {key: ("shortwave_radiation" if self.reconstructed and key == "irradiance" else field)
                     for key, (field, _) in FEATURES.items()}
        query.update(latitude=",".join(map(str, self.region.latitudes)),
                     longitude=",".join(map(str, self.region.longitudes)), timezone="UTC",
                     wind_speed_unit="kmh")
        query[step] = ",".join(variables.values())
        url = f"https://{host}/v1/forecast?" + urlencode(query)
        data, observed = await asyncio.to_thread(cached_json, url, os.environ.get("DATA_DIR", "/data"))
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list) or len(data) != len(self.region.latitudes):
            raise ValueError("Epex-weerbron mist locaties")
        frames = []
        for i, block in enumerate(data):
            try:
                raw, units = block[step], block[step + "_units"]
                if any(units[variables[key]] != unit for key, (_, unit) in FEATURES.items()):
                    raise ValueError("Epex-weerbron heeft andere eenheden")
                index = pd.to_datetime(raw["time"], utc=True)
                grid = "1h" if step == "hourly" else "15min"
                if index.hasnans or not index.is_unique or not index.is_monotonic_increasing or not (index.floor(grid) == index).all():
                    raise ValueError("Epex-weerbron heeft ongeldige kwartiertijden")
                frame = pd.DataFrame({f"{key}_{i}": raw[field] for key, field in variables.items()},
                                     index=index, dtype=float)
            except (TypeError, KeyError) as exc:
                raise ValueError("Epex-weerbron mist weerwaarden") from exc
            frames.append(frame)
        result = pd.concat(frames, axis=1)
        if result.empty:
            raise ValueError("Epex-weerbron leverde geen tijdstippen")
        if step == "hourly":
            # Use the hour containing each quarter. Do not extrapolate past its end.
            index = pd.date_range(result.index[0], result.index[-1] + timedelta(minutes=45), freq="15min")
            result = result.reindex(index, method="ffill", tolerance=timedelta(minutes=45))
        result = result.replace([np.inf, -np.inf], np.nan).dropna()
        if result.empty:
            raise ValueError("Epex-weerbron leverde geen volledig gevuld tijdstip")
        return result, datetime.fromtimestamp(observed, timezone.utc)

    async def forecast(self, start, end):
        # The live endpoint has a shared TTL and uses one timed fetch for the
        # whole grid. Old archive requests never update the live observation time.
        frame, observed = await self._request("api.open-meteo.com", "minutely_15",
            azimuth=0, tilt=0, past_days=3, forecast_days=8)
        frame = frame[(frame.index >= start) & (frame.index < end)]
        if frame.empty:
            raise ValueError("Epex-weerbron heeft nog geen toekomstige kwartieren")
        return frame, observed

    async def archived_forecast(self, start, end, issue, first_run):
        # Older runs are tried if the preferred run is absent or partial.
        highest = None
        failure = None
        for offset in (0, 6, 12, 24):
            run = first_run - timedelta(hours=offset)
            if run > issue - timedelta(hours=12):
                raise ValueError("Epex-reconstructie vereist een eerder weerbericht")
            try:
                frame, observed = await self._request("single-runs-api.open-meteo.com", "hourly",
                    models="gfs_global", run=run.strftime("%Y-%m-%dT%H:%M"), forecast_days=10)
                frame = frame[(frame.index >= start) & (frame.index < end)]
                if highest is None or len(frame) > len(highest[0]):
                    highest = frame, observed, run
                if len(frame) == int((end-start)/timedelta(minutes=15)):
                    return highest
            except (ValueError, OSError) as exc:
                failure = exc
        if highest is not None and not highest[0].empty:
            return highest
        raise ValueError("Geen tijdig GFS-weerbericht met Epex-doelkwartieren") from failure

    async def fetch_missing_data(self, start, end):
        missing = list(super().gen_missing_date_ranges(start, end))
        if not missing:
            return False
        # A stable monthly archive key can be reused by multiple issue dates.
        days = {stamp for first, last in missing for stamp in pd.date_range(
            first.normalize(), last.normalize(), freq="d")}
        boundary = pd.Timestamp.now(tz="UTC").normalize() - timedelta(days=1)
        old = sorted({day.replace(day=1) for day in days if self.reconstructed or day < boundary})
        updated = False
        for month in old:
            last = month + pd.offsets.MonthEnd()
            # Use month keys across issue dates. Historical training is sliced
            # at the simulation cutoff before any of these values can be used.
            limit = boundary if self.reconstructed else boundary - timedelta(days=1)
            last = min(last, limit)
            if last < month:
                continue
            query = dict(start_date=month.date().isoformat(), end_date=last.date().isoformat())
            if self.reconstructed:
                query["models"] = "gfs_global"
            else:
                query.update(tilt=0, azimuth=0)
            frame, observed = await self._request("historical-forecast-api.open-meteo.com",
                "hourly" if self.reconstructed else "minutely_15", **query)
            updated = True
            self.data = pd.concat([self.data, frame.loc[:end] if self.reconstructed else frame])
            self.data = self.data.loc[~self.data.index.duplicated(keep="last")].sort_index()
            if self.storage_dir:
                # A subsequent budget failure can resume from earlier batches.
                await self.serialize()
        if not self.reconstructed and any(day >= boundary for day in days):
            frame, observed = await self._request("api.open-meteo.com", "minutely_15",
                azimuth=0, tilt=0, past_days=3, forecast_days=8)
            updated = True
            if self._update_data(frame):
                self.data.sort_index(inplace=True)
                await self.serialize()
        return updated

    async def refresh_range(self, start, end):
        frame, _ = await self.forecast(start, end)
        updated = self._update_data(frame)
        if updated:
            self.data.sort_index(inplace=True)
            await self.serialize()
        return updated
