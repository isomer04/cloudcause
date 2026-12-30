"""Metric evidence says "per day", so an hourly series has to be read by the day."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from cloudcause_contracts import MetricPoint, MetricSeries

DAY = date(2026, 7, 13)
NEXT = date(2026, 7, 14)


def _series(statistic: str, *points: tuple[int, int, float]) -> MetricSeries:
    return MetricSeries(
        provider="aws",
        resource_id="nat-1",
        metric_name="BytesOutToDestination",
        statistic=statistic,
        points=[
            MetricPoint(timestamp=datetime(2026, 7, day, hour, tzinfo=UTC), value=value)
            for day, hour, value in points
        ],
    )


@pytest.mark.parametrize("statistic", ["Sum", "Total"])
def test_hourly_sums_become_daily_totals(statistic: str) -> None:
    hourly = [(13, hour, 1.0) for hour in range(24)] + [(14, hour, 3.0) for hour in range(24)]
    series = _series(statistic, *hourly)
    assert series.window_average(DAY, NEXT) == pytest.approx(48.0)
    assert series.window_max(DAY, NEXT) == pytest.approx(72.0)


def test_an_average_stays_an_average() -> None:
    series = _series("Average", (13, 0, 10.0), (13, 12, 30.0), (14, 0, 50.0))
    assert series.window_average(DAY, NEXT) == pytest.approx(30.0)
    assert series.window_max(DAY, NEXT) == pytest.approx(50.0)


def test_daily_points_and_empty_windows_read_as_before() -> None:
    series = _series("Sum", (13, 12, 5.0), (14, 12, 7.0))
    assert series.window_average(DAY, NEXT) == pytest.approx(6.0)
    assert series.window_max(DAY, NEXT) == pytest.approx(7.0)
    assert series.window_average(date(2026, 8, 1), date(2026, 8, 2)) == 0.0
    assert series.window_max(date(2026, 8, 1), date(2026, 8, 2)) == 0.0
