import base64
from datetime import datetime, timedelta, timezone
import struct
from types import SimpleNamespace
import zlib

from app.contributions import contribution_rows, report
from app.methods import configured_version
from app.storage import Store


def samples(at):
    stamps = [at + timedelta(minutes=15*i) for i in range(3)]
    raw = struct.pack("<I3q3d", 3, *(int(t.timestamp()) for t in stamps), 2.5, -10., 4.5)
    return {"format": "epex-f64-le-v1", "columns": ["wind"],
            "blocks": [base64.b64encode(zlib.compress(raw)).decode()]}


def test_contribution_report_pairs_only_prepublication_and_live(tmp_path):
    store = Store(tmp_path)
    issue = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)
    start = issue + timedelta(hours=25)
    now = start + timedelta(days=1)
    settings = dict(price_field="tax_included", tariff_unit="EUR/kWh")
    entity = "test.price"
    svc = SimpleNamespace(store=store, clock=lambda: now, get_settings=lambda: settings,
                          _price_identity=lambda _: entity, _archive_entity=lambda e, _: e)
    for pos in range(3):
        begin = start + timedelta(minutes=15*pos)
        store.upsert_quarters([dict(entity_id=entity, start_utc=begin, end_utc=begin+timedelta(minutes=15),
            observed_at=issue+timedelta(hours=-1 if pos == 2 else 4), price=.25, unit="EUR/kWh", source="test")])
    for model, predictions, mode in (("epex", [.25,.1,.25], "live"),
                                      ("timestral", [.1,.25,.1], "live"),
                                      ("timestral", [.25,.25,.25], "historical")):
        store.save_forecast(model+mode, issue, configured_version(model, settings), "voorlopig", [],
            dict(evaluation_mode=mode, method=model, tariff_entity=entity, **settings,
                 **({"epex_evidence": {"training_blocks": [], "target_blocks": [],
                                      "contribution_samples": samples(start)}} if model == "epex" else {})),
            [dict(start_utc=start+timedelta(minutes=15*i), end_utc=start+timedelta(minutes=15*(i+1)), price=v)
             for i, v in enumerate(predictions)])
    result = report(svc)
    assert (result["issues"], result["quarters"], result["wins"], result["losses"]) == (1, 2, 1, 1)
    assert result["groups"][0]["mean_abs_when_epex_wins"] == 2.5
    assert result["groups"][0]["mean_abs_when_epex_loses"] == 10
    broken = {"format": "epex-f64-le-v1", "columns": ["wind"],
              "blocks": [base64.b64encode(zlib.compress(b"\0"*10000)).decode()]}
    assert list(contribution_rows(broken)) == []
