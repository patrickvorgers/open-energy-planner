"""Synthetic contract for HTTP tests that require completed annual export statistics."""

from datetime import timedelta

from tests.app.contract.support.settings import settings


def annual_bonus_settings(now, *, cap_kwh=100000):
    """Choose a completed annual opening with enough history for the large HTTP fixture."""
    opening = (now - timedelta(days=240)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    document = settings()
    document["periods"][0]["effective_from"] = opening.isoformat()
    document["bonuses"] = [
        {
            "rule_id": "solar",
            "effective_from": opening.isoformat(),
            "rate_formula": "0.04",
            "cap_kwh": cap_kwh,
            "timezone": "UTC",
            "reset_month": opening.month,
            "reset_day": opening.day,
        }
    ]
    return document
