from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.backend import AppService
from app.forecast_review import day_detail, report
from app.methods import configured_version
from app.price_windows import LOCAL, QUARTER
from app.storage import Store, utc_iso

DELIVERY = date(2026, 12, 5)
MORNING = datetime(2026, 12, 4, 10, tzinfo=LOCAL)


def _service(tmp_path, day=DELIVERY, method='timestral'):
    app = AppService(store=Store(tmp_path), clock=lambda: datetime.combine(day + timedelta(days=1), time(12), LOCAL))
    app.put_settings({
        'tariff_entity': 'sensor.review_prices', 'tariff_unit': 'EUR/kWh', 'active_method': method,
        'forecast_methods': {'timestral': True, 'epex': True}, 'weather_enabled': True,
    })
    return app


def _fixture(app, method=None):
    settings = app.get_settings()
    entity = app._price_identity(settings)
    archive = app._archive_entity(entity, settings)
    method = method or settings['active_method']
    version = configured_version(method, settings)

    def save(name, issue, values, *, model=version, mode='live', different_source=False):
        app.store.save_forecast(name, issue, model, 'voorlopig', [], {
            'method': method, 'tariff_entity': entity if not different_source else 'sensor.other',
            'tariff_unit': settings['tariff_unit'], 'price_field': settings['price_field'],
            'evaluation_mode': mode,
        }, [{'start_utc': target, 'end_utc': target+QUARTER, 'price': prediction}
            for target, prediction in values.items()])

    def actuals(values, seen):
        app.store.upsert_quarters([{'entity_id': archive, 'start_utc': target, 'end_utc': target+QUARTER,
                                   'price': price, 'unit': 'EUR/kWh', 'observed_at': seen}
                                  for target, price in values.items()])

    return save, actuals


def test_review_uses_latest_morning_issue_and_filters_initially_known_targets(tmp_path):
    app = _service(tmp_path)
    save, actuals = _fixture(app)
    epex, _ = _fixture(app, 'epex')
    early = datetime.combine(DELIVERY, time(0), LOCAL)
    later = early + 12*timedelta(hours=1)
    actuals({early: .1, later: .3}, MORNING+QUARTER)
    previously_known = early+QUARTER
    actuals({previously_known: .4}, MORNING-QUARTER)
    actuals({previously_known: .5}, MORNING+QUARTER)
    save('look-two-days', MORNING-timedelta(days=1), {early: .15, later: .1})
    save('old-morning', MORNING-timedelta(hours=1), {early: 4, later: 5})
    save('last-morning', MORNING, {early: .2, later: .4, previously_known: 12})
    save('noon', MORNING+timedelta(hours=2), {early: 7})
    save('reconstruction', MORNING+QUARTER, {early: 8}, mode='historical')
    save('retired-test', MORNING+QUARTER, {early: 10}, mode='timestral_variant_ab')
    save('other-tariff', MORNING+QUARTER, {early: 9}, different_source=True)
    epex('independent-model', MORNING+QUARTER, {early: 100})

    result = report(app, days=7, hours=3)
    assert result['method'] == 'timestral'
    assert result['summary'] == {'mae': pytest.approx(.1125), 'mae_24h': pytest.approx(.1),
                                 'issues': 2, 'targets': 2, 'pairs': 4}
    expected_gaps = [{'date': (DELIVERY+timedelta(days=i)).isoformat(), 'mae': None, 'targets': 0, 'pairs': 0}
                     for i in (-5, -4, -3, -2, -1, 1)]
    assert [row for row in result['daily'] if not row['pairs']] == expected_gaps
    assert result['horizons'][0]['pairs'] == 1
    assert result['horizons'][1]['pairs'] == 2
    assert result['horizons'][2]['pairs'] == 1
    assert result['blocks']['days'] == 0
    detail = day_detail(app, DELIVERY, days=7)['quarters']
    assert len(detail) == 96
    assert detail[0] == {'start': utc_iso(early), 'end': utc_iso(early+QUARTER), 'actual': .1,
                         'prediction': .2, 'issued_at': utc_iso(MORNING)}
    assert detail[1]['prediction'] is None and detail[1]['actual'] == .5
    assert detail[2]['prediction'] is None and detail[2]['actual'] is None


@pytest.mark.parametrize(("day", "quarters", "hours"), [
    (date(2026, 3, 29), 92, 1), (date(2026, 10, 25), 100, 2),
    (DELIVERY, 96, 3), (DELIVERY, 96, 5),
])
def test_cheapest_block_requires_one_complete_run_and_checks_dst(tmp_path, day, quarters, hours):
    app = _service(tmp_path, day)
    save, actuals = _fixture(app)
    start = datetime.combine(day, time(), LOCAL).astimezone(timezone.utc)
    issue = datetime.combine(day-timedelta(days=1), time(10), LOCAL)
    target = [start+i*QUARTER for i in range(quarters)]
    window = hours*4
    actuals({stamp: .1 if i < window else .4 for i, stamp in enumerate(target)}, issue+QUARTER)
    save('old-complete', issue-timedelta(days=1), {stamp: .1 if i >= quarters-window else .4
                                                  for i, stamp in enumerate(target)})
    save('new-incomplete', issue, {stamp: .1 for stamp in target[1:]})
    result = report(app, hours=hours)
    assert result['blocks'] == {'hours': hours, 'days': 1, 'extra_cost': pytest.approx(.3)}
    assert len(day_detail(app, day)['quarters']) == quarters


def test_failed_active_epex_keeps_latest_valid_live_version_visible(tmp_path):
    app = _service(tmp_path, method='epex')
    save, actuals = _fixture(app)
    target = datetime.combine(DELIVERY, time(), LOCAL)
    actuals({target: .4}, MORNING+QUARTER)
    save('old', MORNING, {target: .35}, model='epex-old')
    save('offline', MORNING+QUARTER, {target: .38}, mode='historical')
    app.store.set_source_status('method:epex', success=True, attempted_at=MORNING)
    app.store.set_source_status('method:epex', success=False, attempted_at=MORNING+QUARTER, error='bron offline')
    result = report(app)
    assert result['model_version'] == 'epex-old'
    assert result['configured_model_version'] != 'epex-old'
    assert result['summary']['mae'] == pytest.approx(.05)
    assert result['status']['last_success'] == utc_iso(MORNING) and result['status']['error'] == 'bron offline'


def test_empty_review_and_invalid_inputs(tmp_path):
    app = _service(tmp_path)
    result = report(app)
    assert result['period_days'] == len(result['daily']) == 14
    assert result['summary'] == {'mae': None, 'mae_24h': None, 'targets': 0, 'pairs': 0, 'issues': 0}
    with pytest.raises(ValueError):
        report(app, days=8)
    with pytest.raises(ValueError):
        report(app, hours=4)
    with pytest.raises(ValueError):
        day_detail(app, DELIVERY-timedelta(days=14))
