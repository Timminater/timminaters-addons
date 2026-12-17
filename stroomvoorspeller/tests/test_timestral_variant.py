from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.local_worker import validate_timestral
from app.methods import timestral_forecast, timestral_version
from app.storage import utc_iso
from app.price_windows import two_hour_cost
from app.timestral_models import model_spec
from app.timestral_presets import IMPROVED, ORIGINAL, adjust_prices, effective_configuration

LOCAL = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 12, 4, 9, tzinfo=timezone.utc)  # Friday
STEP = timedelta(minutes=15)
SETTINGS = {
    "timestral_model": "123M", "timestral_weather": True, "timestral_calendar": True,
    "timestral_context_days": 90, "timestral_variant": IMPROVED,
}


def _input():
    begin = NOW - timedelta(days=32)
    history = [{"start_utc": utc_iso(begin + i * STEP), "price": .2} for i in range(32 * 96)]
    return history, {"source": "open_meteo", "profile": "nl", "observed_at": utc_iso(NOW),
                     "hourly": {utc_iso(begin + timedelta(hours=i)): {"solar_wm2": 1, "wind_ms": 5, "temp_c": 6}
                                for i in range(39 * 24)}}


def _runner(_operation, request, settings, **kwargs):
    context, horizon = validate_timestral(request)
    improved = settings["_timestral_improved"]
    assert len(context) == (28 if improved else 32) * 96
    assert request["calendar"] and len(request["weather"]) == (2 if improved else 3)
    spec = model_spec("123M")
    return {"model": spec["repo"], "revision": spec["revision"], "calendar": True, "weather": True,
            "weather_layout": request.get("weather_layout"), "median": [.3] * horizon,
            "lower": [.2] * horizon, "upper": [.4] * horizon}


def test_improved_keeps_original_version_available_and_adjusts_prediction_bounds():
    history, weather = _input()
    settings = {**SETTINGS, "_weather": weather}
    old = {**settings, "timestral_variant": ORIGINAL}
    assert timestral_version(settings) != timestral_version(old)
    assert timestral_version(old) == timestral_version({k: v for k, v in old.items() if k != "timestral_variant"})
    forecast = timestral_forecast(history, NOW, settings, runner=_runner)
    targets = {point.start_utc.astimezone(LOCAL): point for point in forecast.points}
    for day, hour, minute, price in [(5, 6, 0, .30), (6, 5, 45, .30), (6, 6, 0, .26),
                                      (6, 19, 45, .26), (6, 20, 0, .30), (7, 6, 0, .29)]:
        point = targets[datetime(2026, 12, day, hour, minute, tzinfo=LOCAL)]
        assert (point.price, point.lower, point.upper) == pytest.approx((price, price - .1, price + .1))


def test_corrects_both_three_decimal_euros_and_euros_per_megawatt_hour():
    target = datetime(2026, 12, 6, 6, tzinfo=LOCAL)
    assert adjust_prices((.3, .2, .4), target, NOW, 20, "EUR/kWh") == pytest.approx((.25, .15, .35))
    assert adjust_prices((300, 200, 400), target, NOW, 20, "EUR/MWh") == (250, 150, 350)


@pytest.mark.parametrize(("day", "quarters"), [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100)])
def test_two_hour_cost_checks_full_days_including_clock_changes(day, quarters):
    first = datetime.combine(day, time(), LOCAL).astimezone(timezone.utc)
    by_stamp = {first + i * STEP: (0 if i < 8 else 1, 0 if i >= quarters - 8 else 1, 10 if i < 8 else 1)
                for i in range(quarters)}
    assert two_hour_cost(day, by_stamp) == (9, 0)
    by_stamp.pop(first + STEP)
    assert two_hour_cost(day, by_stamp) is None


@pytest.mark.parametrize("size", ["5M", "28M", "123M", "209M"])
def test_improved_operates_with_each_supported_size(size):
    improved = {**SETTINGS, "timestral_model": size}
    assert effective_configuration(improved)["timestral_context_days"] == 28
    assert timestral_version(improved).endswith(":solar-wind-correction-1")
    assert not timestral_version({**improved, "timestral_variant": ORIGINAL}).endswith(":solar-wind-correction-1")
    assert not timestral_version({**improved, "timestral_weather": False}).endswith(":solar-wind-correction-1")
