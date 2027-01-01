"""Freshness of complete forecasts admitted to installation planning."""

from datetime import timedelta

from ..planning_policy import FINE_INTERVAL_MINUTES

FORECAST_MAX_AGE_MINUTES = 30
HOUSEHOLD_DEMAND_EXPIRY_SOURCE = "Household demand forecast"
DEMAND_REFRESH_MARGIN_MINUTES = 10


def forecast_refresh_due(forecast, now):
    """Give the local demand refresh time to finish before its own freshness expires."""
    return forecast is not None and now >= forecast.freshness_at + timedelta(
        minutes=FORECAST_MAX_AGE_MINUTES - DEMAND_REFRESH_MARGIN_MINUTES
    )


def next_update(now, retry_after=None):
    """Forecast workers reconsider changed quarter keys even before an older failed key's retry."""
    boundary = now.replace(
        minute=now.minute // FINE_INTERVAL_MINUTES * FINE_INTERVAL_MINUTES, second=0, microsecond=0
    ) + timedelta(minutes=FINE_INTERVAL_MINUTES)
    return min(boundary, retry_after) if retry_after and retry_after > now else boundary
