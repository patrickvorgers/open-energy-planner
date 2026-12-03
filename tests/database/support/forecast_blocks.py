"""Synthetic forecast archives shared by storage and backend-transfer tests."""

from datetime import UTC, datetime, timedelta

DAY = datetime(2026, 1, 1, tzinfo=UTC)
FULL = "forecast-" + "a" * 64 + ".json"
EDGE = "forecast-" + "b" * 64 + ".json"
CHANGED = "forecast-" + "c" * 64 + ".json"


def forecast(start, stop, *, changed=False):
    """Build original quarter-hour values with auditable metadata and one nested array."""
    return {
        "forecast": {
            "issued_at": (DAY + timedelta(minutes=15 * start)).isoformat(),
            "steps": [
                {
                    "start": (DAY + timedelta(minutes=15 * index)).isoformat(),
                    "duration_h": 0.25,
                    "kwh": -0.0 if changed and index == start else index / 16,
                }
                for index in range(start, stop)
            ],
        }
    }
