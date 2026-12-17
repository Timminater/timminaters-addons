from datetime import datetime, timedelta, timezone

import pytest

from app.backend import AppService
from app.methods import configured_version
from app.quarter_analysis import report
from app.storage import Store, utc_iso

STEP = timedelta(minutes=15)
ISSUE = datetime(2026, 12, 4, 9, tzinfo=timezone.utc)
DAY = datetime(2026, 12, 4, 23, tzinfo=timezone.utc)  # Midnight in the Netherlands.


@pytest.fixture
def forecast_data(tmp_path):
    app = AppService(store=Store(tmp_path), clock=lambda: DAY + timedelta(days=2))
    app.store.set_settings({"tariff_entity": "sensor.price", "tariff_unit": "EUR/kWh",
                            "timestral_model": "123M", "weather_enabled": True, "timestral_weather": True,
                            "forecast_methods": {"timestral": True, "epex": True}, "ned_data_enabled": True})
    settings = app.get_settings()
    entity = "sensor.price"
    archive = app._archive_entity(entity, settings)

    def save(name, method, issue, points, *, version=None, mode='live', price_field=None):
        app.store.save_forecast(name, issue, version or configured_version(method, settings), "voorlopig", [], {
            "evaluation_mode": mode, "method": method, "tariff_entity": entity, "tariff_unit": "EUR/kWh",
            "price_field": price_field or settings["price_field"],
        }, [{"start_utc": target, "end_utc": target + STEP, "price": price, "upper": high}
            for target, price, high in points])

    def truth(stamp, price, observed, published=None):
        app.store.upsert_quarters([{"entity_id": archive, "start_utc": stamp, "end_utc": stamp+STEP,
                                   "price": price, "observed_at": observed, "published_at": published}])

    return app, save, truth


def test_pairs_share_issue_version_and_first_available_price(forecast_data):
    app, save, truth = forecast_data
    valid = DAY
    known = DAY + STEP
    late_observation = ISSUE + STEP
    truth(valid, .25, ISSUE - STEP, late_observation)
    truth(known, .25, ISSUE - STEP)
    truth(known, .26, late_observation)
    points = [(valid, .3, .7), (known, .3, .7)]
    save('timestral', 'timestral', ISSUE, points)
    save('epex', 'epex', ISSUE, [(target, .25, .6) for target, *_ in points])
    save('later-only', 'timestral', ISSUE+STEP, points)
    save('shadow', 'timestral', ISSUE, [(valid, .99, 1.)], mode='timestral_variant_ab')
    save('other-tariff', 'epex', ISSUE, [(valid, .99, 1.)], price_field='tax_excluded')

    result = report(app, lead=1)
    assert result['issues'] == result['targets'] == 1
    assert result['rows'] == [{
        'slot': '00:00', 'n': 1, 'days': 1, 'first': pytest.approx(.05), 'second': 0.,
        'wins': 1, 'days_won': 1, 'day_difference': pytest.approx(.05),
    }]
    assert not report(app, lead=2)['rows']


def test_previous_selects_latest_shared_versions_and_complete_two_hour_day(forecast_data):
    app, save, truth = forecast_data
    first, second = "timestral-example-version", "epex-example-version"
    for i in range(96):
        truth(DAY+i*STEP, .1 if i < 8 else .4, ISSUE+STEP)
    save('old-t', 'timestral', ISSUE, [(DAY+i*STEP, .1 if i >= 88 else .3, .5) for i in range(96)],
         version=first)
    save('old-e', 'epex', ISSUE, [(DAY+i*STEP, .1 if i < 8 else .3, .5) for i in range(96)],
         version=second)
    save('incompatible-t', 'timestral', ISSUE-STEP, [(DAY, 0, .2)])
    save('incompatible-e', 'epex', ISSUE-STEP, [(DAY, 0, .2)])

    result = report(app, lead=1, scope='previous')
    assert result['versions'] == {'timestral': first, 'epex': second}
    assert result['issues'] == 1 and result['targets'] == 96
    assert result['blocks'] == {'days': 1, 'unique_days': 1, 'first': pytest.approx(.3), 'second': 0.}


def test_risk_uses_only_complete_vintage_available_at_issue(forecast_data):
    app, save, truth = forecast_data
    early, late = DAY, DAY + 4*STEP
    for stamp in (early, late):
        truth(stamp, .8, ISSUE+STEP)
    observed = utc_iso(ISSUE-STEP)
    controls = {"observed_at": observed, "forecast_from": utc_iso(early),
                "hourly": {utc_iso(early): [16_000, *([observed]*4)],
                           utc_iso(late): [20_000, *([observed]*3), utc_iso(ISSUE)]}}
    app.store.save_snapshot(ISSUE-STEP, 'ned_residual_load', controls)
    app.store.save_snapshot(ISSUE+STEP, 'ned_residual_load', {**controls, 'observed_at': utc_iso(ISSUE+STEP)})
    save('t', 'timestral', ISSUE, [(early, .3, .6), (late, .3, .8)])

    result = report(app, scope='timestral')
    assert result['targets'] == 2
    assert result['risk'] == {'n': 1, 'peaks': 1, 'signals': 1, 'hits': 1}
    app.store.save_snapshot(ISSUE, 'ned_residual_load', {'hourly': {}})
    assert report(app, scope='timestral')['risk'] is None


@pytest.mark.parametrize(("days", "lead", "scope"), [
    (0, 0, "paired"), (181, 0, "paired"), (45, -1, "paired"),
    (45, 8, "paired"), (45, 0, "historical"), (True, 0, "paired"),
])
def test_invalid_filters(forecast_data, days, lead, scope):
    with pytest.raises(ValueError):
        report(forecast_data[0], days, lead, scope)
