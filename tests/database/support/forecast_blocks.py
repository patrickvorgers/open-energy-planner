"""Synthetic forecast archives shared by storage and backend-transfer tests."""

import json
import zlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from open_energy_planner.storage.adapters.lifecycle.schema import FORECAST_BLOCKS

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


def change_stored_value(connection, block_id, field):
    """Simulate a valid JSON change without replacing the original block identity."""
    key = FORECAST_BLOCKS.c.id == block_id
    payload, encoding = connection.execute(
        select(FORECAST_BLOCKS.c.payload, FORECAST_BLOCKS.c.encoding).where(key)
    ).one()
    compressed = encoding == 1
    rows = json.loads(zlib.decompress(payload) if compressed else payload)
    rows[0][field] += 1
    changed = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    connection.execute(
        FORECAST_BLOCKS.update()
        .where(key)
        .values(payload=zlib.compress(changed) if compressed else changed)
    )
    return compressed
