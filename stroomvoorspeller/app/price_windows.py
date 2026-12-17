"""Cost of choosing a contiguous two-hour window from quarterly forecasts."""
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from math import fsum
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo("Europe/Amsterdam")
QUARTER = timedelta(minutes=15)
WINDOW = 8


def _lowest_window(prices):
    return min(range(len(prices) - WINDOW + 1), key=lambda i: fsum(prices[i:i+WINDOW]))


@lru_cache(maxsize=128)
def _actual_window_costs(prices):
    windows = tuple(fsum(prices[i:i+WINDOW]) for i in range(len(prices) - WINDOW + 1))
    return windows, min(windows)


def two_hour_cost(day, by_stamp):
    """Compare the real costs of two predicted two-hour windows, on a complete local day."""
    start = datetime.combine(day, time(), LOCAL).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time(), LOCAL).astimezone(timezone.utc)
    size = int((end - start) / QUARTER)
    if len(by_stamp) != size:
        return None
    prices = [by_stamp.get(start + j * QUARTER) for j in range(size)]
    if any(row is None for row in prices):
        return None
    baseline, candidate, actual = zip(*prices)
    real_costs, cheapest = _actual_window_costs(actual)
    first = _lowest_window(baseline)
    second = first if baseline == candidate else _lowest_window(candidate)
    return ((real_costs[first] - cheapest) / WINDOW, (real_costs[second] - cheapest) / WINDOW)
