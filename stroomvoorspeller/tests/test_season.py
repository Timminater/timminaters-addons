from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import season
from app.storage import Store, price_archive_key

UTC = timezone.utc


def fixture(tmp_path):
    settings = {'season_enabled': True, 'tariff_unit': 'EUR/kWh', 'price_field': 'tax_included'}
    return SimpleNamespace(
        settings=settings, store=Store(tmp_path),
        clock=lambda: datetime(2026, 3, 30, 2, tzinfo=UTC),
        get_settings=lambda: settings, _price_identity=lambda _: 'sensor.private',
        _archive_entity=lambda entity, cfg: price_archive_key(entity, cfg['price_field'], cfg['tariff_unit'])
    )


def test_season_summarizes_matching_morning_runs_and_unpublished_quarters(tmp_path):
    service = fixture(tmp_path)
    store = service.store
    predicted_at = datetime(2026, 3, 28, 8, tzinfo=UTC)
    start = datetime(2026, 3, 28, 23, tzinfo=UTC)
    next_day = datetime(2026, 3, 29, 22, tzinfo=UTC)
    states = [(start, 0.30), (start + timedelta(minutes=15), 0.12), (next_day, 0.24)]
    for k, (t, price) in enumerate(states):
        publication = predicted_at + timedelta(hours=2 if k != 1 else -2)
        store.upsert_quarters([{
            'entity_id': service._archive_entity('sensor.private', service.settings),
            'start_utc': t, 'end_utc': t + timedelta(minutes=15), 'price': price,
            'unit': 'EUR/kWh', 'source': 'provider', 'observed_at': publication, 'published_at': publication,
        }])
    for method, model_version, forecast, delay in [
        ('timestral', 'T', 0.2, 0), ('timestral', 'T-later', 0.7, 1),
        ('epex', 'E', 0.4, 0), ('timestral', 'T-backtest', 0.6, 0),
    ]:
        store.save_forecast(model_version, predicted_at + timedelta(hours=delay), model_version, 'ok', [], {
            'tariff_entity': 'sensor.private', 'tariff_unit': 'EUR/kWh', 'method': method,
            'evaluation_mode': 'historical' if model_version == 'T-backtest' else 'live',
        }, [{'start_utc': t, 'end_utc': t + timedelta(minutes=15), 'price': forecast} for t, _ in states])
    season.collect(service)
    season.collect(service)
    result = season.report(service)
    assert result['unit'] == 'ct/kWh'
    assert [(r['day'], r['method'], r['model_version'], r['lead_days'], r['n']) for r in result['days']] == [
        ('2026-03-29', 'epex', 'E', 1, 1), ('2026-03-29', 'timestral', 'T', 1, 1),
    ]
    assert [r['bias'] for r in result['days']] == pytest.approx([10, -10])
    assert [r['mae'] for r in result['days']] == pytest.approx([10, 10])
    assert result['seasons'][0]['season'] == '2026-lente'
    assert "private" not in repr(result)


def test_season_expiry_and_opt_out_delete_stored_summaries(tmp_path):
    service = fixture(tmp_path)
    with closing(service.store._connect()) as db, db:
        db.executemany("INSERT INTO season_daily VALUES(?,?,?,?,?,?,?)", [
            ('2025-01-01', 'timestral', 'T', 1, 96, 200, 30),
            ('2025-12-31', 'timestral', 'T', 2, 96, 230, -25),
            ('2026-01-01', 'timestral', 'T', 2, 24, 10, 1),
        ])
    season.collect(service)
    result = season.report(service)
    assert len(result['days']) == 2
    row, = result['seasons']
    assert row['season'] == '2026-winter'
    assert row['days'] == 2 and row['n'] == 120
    assert row['mae'] == 2 and row['bias'] == -.2
    service.settings['season_enabled'] = False
    season.collect(service)
    with closing(service.store._connect()) as db:
        assert not db.execute("SELECT 1 FROM season_daily").fetchone()
        assert not db.execute("SELECT 1 FROM source_status WHERE source='research:season'").fetchone()
    assert season.report(service)['days'] == []
