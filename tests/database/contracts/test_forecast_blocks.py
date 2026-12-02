"""Exercise exact block sharing and retention through every archive backend."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import FORECAST_BLOCKS
from tests.database.contracts.test_document_backends import archive  # noqa: F401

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


def _block_count(engine):
    """Count retained physical block rows independently of the document reader."""
    with engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(FORECAST_BLOCKS))


def test_forecast_slices_reuse_exact_blocks(archive):  # noqa: F811
    """A rolling issue reuses both edges only when the relevant interval values match."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    full, edge, changed = forecast(0, 48), forecast(12, 36), forecast(12, 36, changed=True)
    documents.write(FULL, full)
    documents.write(EDGE, edge)
    assert _block_count(engine) == 2
    documents.write(CHANGED, changed)
    assert _block_count(engine) == 3
    assert documents.read_many([FULL, EDGE, CHANGED]) == {FULL: full, EDGE: edge, CHANGED: changed}
    assert json.dumps(documents.read(CHANGED), sort_keys=True) == json.dumps(
        changed, sort_keys=True
    )
    documents.delete(FULL)
    assert documents.read(EDGE) == edge
    assert _block_count(engine) == 3
    documents.delete(CHANGED)
    assert _block_count(engine) == 2
    documents.delete(EDGE)
    assert _block_count(engine) == 0


def test_forecast_writes_roll_back_and_do_not_repack_unchanged(archive):  # noqa: F811
    """The document and its ownership commit together and a failed replacement leaves no blocks."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    original = forecast(0, 24)
    documents.write(FULL, original)
    with pytest.raises(RuntimeError, match="abort"), documents.transaction():
        documents.write(FULL, forecast(12, 36, changed=True))
        raise RuntimeError("abort")
    assert _block_count(engine) == 1
    assert SqlDocuments(engine, "demand").read(FULL) == original
    documents.ensure_unchanged({FULL: original})
    assert _block_count(engine) == 1
    assert list(documents.iter_prefix("forecast-")) == [original]
    assert documents.first_before("forecast-", "forecast-z") == (FULL, original)
