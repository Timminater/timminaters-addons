import asyncio
import base64
import errno
import gzip
import struct
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("lightgbm")
pytest.importorskip("entsoe")

from app import epex_worker
from app.vendor.epexpredictor.priceregion import PriceRegionName
from app.vendor.epexpredictor.pricestore import PriceStore
from app.vendor.epexpredictor.weatherstore import WeatherStore

ISSUE = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)


@pytest.mark.parametrize("broken", [b"", gzip.compress(b""), gzip.compress(b"{}"),
                                   gzip.compress(b'{"price":'), gzip.compress(b'{"price":{}}')[:-7]])
def test_corrupt_working_cache_replaced_only_after_validation(tmp_path, broken):
    async def verify():
        region = PriceRegionName.NL.to_region()
        market = PriceStore(region, tmp_path)
        path = Path(market.get_storage_file())
        path.write_bytes(broken)
        await market.load()
        assert market.cache_state == "corrupt"
        assert path.read_bytes() == broken
        market.data = pd.DataFrame({"price": [4.25]}, index=pd.DatetimeIndex([ISSUE]))
        await market.serialize()
        assert market.cache_state == "recovered"
        second = PriceStore(region, tmp_path)
        await second.load()
        assert second.cache_state == "ready"
        assert second.data.loc[ISSUE, "price"] == 4.25
        second.data = second.data.assign(price=np.inf)
        with pytest.raises(ValueError):
            await second.serialize()
        await market.load()
        assert market.data.loc[ISSUE, "price"] == 4.25
    asyncio.run(verify())


def decode_blocks(blocks, columns):
    for block in blocks:
        raw = zlib.decompress(base64.b64decode(block))
        count = struct.unpack_from("<I", raw)[0]
        stamps = np.frombuffer(raw, dtype="<i8", count=count, offset=4)
        values = np.frombuffer(raw, dtype="<f8", offset=4 + 8 * count).reshape(count, len(columns))
        yield pd.DataFrame(values, index=pd.to_datetime(stamps, unit="s", utc=True), columns=columns)


def test_full_worker_recovery_and_next_cycle(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    payload = {"issued_at": ISSUE.isoformat(), "max_points": 12, "training_days": 30, "threads": 1}
    folder, region = epex_worker.configuration(payload)
    folder.mkdir(parents=True)
    path = Path(PriceStore(region, folder).get_storage_file())
    path.write_bytes(b"")
    fetches = []

    async def market(self, start, end):
        index = pd.date_range(start, end, freq="15min")
        previous = self.data.reindex(index)
        if not previous.empty and "price" in previous and previous.price.notna().all():
            return False
        fetches.append("market")
        self.data = pd.DataFrame({"price": np.arange(len(index)) % 100 / 3}, index=index)
        await self.serialize()
        return True

    def frame(self, start, end):
        index = pd.date_range(start, end, freq="15min")
        return pd.DataFrame({name: np.arange(len(index)) % 100 + i
                             for i, name in enumerate(self.expected_columns()) if name != "observed_timestamp"}, index=index)

    async def training_weather(self, start, end):
        fetches.append("weather_history")
        self.data = frame(self, start, end)
        await self.serialize()
        return True

    async def future_weather(self, start, end):
        fetches.append("weather_future")
        return frame(self, start, end - epex_worker.STEP), ISSUE

    monkeypatch.setattr(PriceStore, "fetch_missing_data", market)
    monkeypatch.setattr(WeatherStore, "fetch_missing_data", training_weather)
    monkeypatch.setattr(WeatherStore, "forecast", future_weather)

    diagnostic = asyncio.run(epex_worker.diagnose(payload))
    assert diagnostic["sources"][0]["state"] == "corrupt"
    first = asyncio.run(epex_worker.infer(payload))
    assert first["epex_status"]["sources"][0]["state"] == "recovered"
    assert first["epex_evidence"]["contribution_summary"]["samples"] == 12
    training = pd.concat(decode_blocks(first["epex_evidence"]["training_blocks"], first["epex_evidence"]["training_columns"]))
    targets = pd.concat(decode_blocks(first["epex_evidence"]["target_blocks"], first["epex_evidence"]["target_columns"]))
    assert len(training) == 30 * 96 and len(targets) == 12
    assert training.index.max() < ISSUE == targets.index.min()
    assert list(training.price.iloc[:4]) == [0, 1/3, 2/3, 1]

    second = asyncio.run(epex_worker.infer({**payload, "issued_at": (ISSUE + timedelta(minutes=15)).isoformat(),
                                          "max_points": 11}))
    assert second["epex_status"]["reused_model"]
    assert len(second["prices"]) == 11
    assert second["epex_status"]["sources"][0]["state"] == "ready"
    assert fetches.count("market") == fetches.count("weather_future") == 1


def test_offline_ablation_scores_same_targets(tmp_path):
    from app.storage import Store, price_archive_key
    from tools.benchmark_epex_ablation import evaluate

    store = Store(tmp_path)
    issue = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=3)
    index = pd.date_range(end=issue - epex_worker.STEP, periods=96, freq="15min")
    training = pd.DataFrame(dict(wind_0=np.arange(96), holiday=np.arange(96) % 2, price=np.arange(96)/2), index=index)
    targets = training.drop(columns="price").tail(2)
    targets.index = pd.date_range(issue + timedelta(days=1), periods=2, freq="15min")
    entity = "test.entity"
    archive = price_archive_key(entity, "tax_included", "EUR/kWh")
    evidence = dict(format="epex-f64-le-v1", training_columns=list(training.columns), target_columns=list(targets.columns),
        training_blocks=epex_worker.input_blocks(training), target_blocks=epex_worker.input_blocks(targets),
        params=dict(num_threads=1, verbosity=-1, seed=0), lightgbm_version=epex_worker.lgb.__version__,
        tariff=dict(price_source="home_assistant", epex_multiplier=1, epex_offset_eur_kwh=0))
    for when in targets.index:
        store.upsert_quarters([dict(entity_id=archive, start_utc=when, end_utc=when + epex_worker.STEP,
            price=.30, unit="EUR/kWh", source="test", observed_at=issue+timedelta(hours=1))])
    store.save_forecast("ablation", issue, "epex-test", "voorlopig", [],
        dict(tariff_entity=entity, tariff_unit="EUR/kWh", price_field="tax_included",
             method="epex", evaluation_mode="live", epex_evidence=evidence),
        [dict(start_utc=when, end_utc=when+epex_worker.STEP, price=.35) for when in targets.index])
    with store._connect() as db:
        result = evaluate(db)
    assert result["issues"] == 1
    assert all(v["pairs"] == 2 for v in result["variants"])
    assert next(v for v in result["variants"] if v["omitted"] == "geen")["delta"] == 0


def test_archived_weather_selects_complete_older_run(monkeypatch):
    region = PriceRegionName.NL.to_region()
    store = WeatherStore(region, reconstructed=True)
    end = ISSUE + timedelta(hours=2)
    first_run = ISSUE - timedelta(hours=18)
    calls = []

    async def request(host, step, **query):
        assert host == "single-runs-api.open-meteo.com"
        assert step == "hourly"
        calls.append(query["run"])
        if len(calls) == 1:
            raise ValueError("archive missing")
        frame = pd.DataFrame({"wind_0": 1.0}, index=pd.date_range(ISSUE, end, freq="15min"))
        return frame, ISSUE + timedelta(days=1)

    monkeypatch.setattr(store, "_request", request)
    target, observed, selected = asyncio.run(store.archived_forecast(ISSUE, end, ISSUE, first_run))
    assert selected == first_run - timedelta(hours=6)
    assert observed > ISSUE
    assert target.index.min() == ISSUE
    assert target.index.max() == end - epex_worker.STEP


def test_full_disk_reports_cache_write_failure_and_keeps_original(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    payload = {"issued_at": ISSUE.isoformat(), "max_points": 12, "training_days": 30, "threads": 1}
    folder, region = epex_worker.configuration(payload)
    folder.mkdir(parents=True)
    path = Path(PriceStore(region, folder).get_storage_file())
    broken = gzip.compress(b"")
    path.write_bytes(broken)

    async def market(self, start, end):
        self.data = pd.DataFrame({"price": [4.25]}, index=pd.DatetimeIndex([end]))
        await self.serialize()

    def full(_self, _path, _frame):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(PriceStore, "fetch_missing_data", market)
    monkeypatch.setattr(PriceStore, "_write_cache", full)
    with pytest.raises(epex_worker.EpexError) as error:
        asyncio.run(epex_worker.infer(payload))
    assert error.value.detail["code"] == "cache_no_space"
    assert path.read_bytes() == broken
