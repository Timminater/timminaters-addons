"""Timestral configurations and adjustments shared by live and replay callers."""
from datetime import timedelta
from zoneinfo import ZoneInfo

ORIGINAL = "original"
IMPROVED = "improved"
IMPROVED_SUFFIX = ":solar-wind-correction-1"
VARIANTS = frozenset({ORIGINAL, IMPROVED})

LOCAL = ZoneInfo("Europe/Amsterdam")


def effective_configuration(settings):
    improved = (
        settings.get("timestral_variant") == IMPROVED
        and settings.get("timestral_weather", False)
    )
    return {
        **settings,
        "_timestral_improved": improved,
        "timestral_context_days": 28 if improved else settings.get("timestral_context_days", 28),
        "timestral_calendar": improved or settings.get("timestral_calendar", False),
    }


def adjust_prices(values, target, issue, wind_ms, unit):
    """Apply the tested adjustment uniformly to the median and quantiles."""
    local = target.astimezone(LOCAL)
    first_day = issue.astimezone(LOCAL).date() + timedelta(days=2)
    if local.date() < first_day or not 6 <= local.hour < 20:
        return values
    change_ct = max(-2.0, min(2.0, 4.0 - wind_ms))
    if local.weekday() >= 5:
        change_ct -= 3
    factor = 10.0 if unit == "EUR/MWh" else .01
    return tuple(value + change_ct * factor for value in values)
