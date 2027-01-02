"""Reusable typed Dutch day-ahead prices and synthetic forecasts."""

from datetime import UTC, datetime, timedelta

from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.policy import PublicationSchedule

NOW = datetime(2026, 10, 20, 0, tzinfo=UTC)


def published(day, now, *, value=0.2):
    """Build a full final delivery day with real 23/24/25-hour bounds and quarter-hour prices."""
    start, end = PublicationSchedule().bounds(day)
    points = tuple(
        PricePoint(
            start + timedelta(minutes=15 * index),
            start + timedelta(minutes=15 * (index + 1)),
            value,
            PriceKind.PUBLISHED,
            15,
        )
        for index in range(int((end - start).total_seconds() / 900))
    )
    return PriceSeries("market_test", "NL", "EUR", now, now, None, points)


def forecast(now=NOW):
    """Provide 48 independent hourly price estimates, usable for six hours after issue."""
    return PriceSeries(
        "forecast_test",
        "NL",
        "EUR",
        now,
        now,
        now + timedelta(hours=6),
        tuple(
            PricePoint(
                now + timedelta(hours=index),
                now + timedelta(hours=index + 1),
                0.4,
                PriceKind.FORECAST,
                60,
            )
            for index in range(48)
        ),
    )
