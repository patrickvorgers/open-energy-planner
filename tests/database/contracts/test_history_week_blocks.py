"""Verify lossless UTC week storage for both historical import namespaces."""

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, FORECAST_BLOCKS
from open_energy_planner.storage.adapters.payloads import encode_payload
from tests.database.contracts.test_document_backends import archive  # noqa: F401


def _snapshot(values):
    """Build original endpoint triples spanning a Sunday, Monday and following Monday."""
    instants = (
        datetime(2026, 3, 29, 23, tzinfo=UTC),
        datetime(2026, 3, 30, tzinfo=UTC),
        datetime(2026, 4, 6, tzinfo=UTC),
    )
    return {
        "entity_id": "sensor.synthetic",
        "year": 2026,
        "hours": [
            [instant.timestamp(), value, index + 10.0]
            for index, (instant, value) in enumerate(zip(instants, values, strict=True))
        ],
    }


def _block_count(engine):
    """Count physical reusable rows without consulting document contents."""
    with engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(FORECAST_BLOCKS))


@pytest.mark.parametrize("namespace", ("solar", "demand"))
def test_history_import_reuses_unchanged_utc_weeks(archive, namespace):  # noqa: F811
    """A changed Monday creates one block and out-of-order and repeated rows round-trip."""
    engine, _ = archive
    documents = SqlDocuments(engine, namespace)
    old, first, corrected, reordered = (
        f"history-import-chunk-{digit * 64}.json" for digit in "abcd"
    )
    original = _snapshot((0.125, -0.0, 0.75))
    updated = _snapshot((0.125, 0.0, 0.75))
    hours = original["hours"]
    unsorted = {**original, "hours": [hours[0], hours[1], hours[0], hours[2]]}

    with engine.begin() as connection:
        connection.execute(
            DOCUMENTS.insert().values(
                id=1, namespace=namespace, name=old, payload=encode_payload(json.dumps(original))
            )
        )
    documents.write(first, original)
    assert _block_count(engine) == 3
    documents.write(corrected, updated)
    assert _block_count(engine) == 4
    documents.write(reordered, unsorted)
    assert _block_count(engine) == 4
    expected = {old: original, first: original, corrected: updated, reordered: unsorted}
    assert json.dumps(documents.read_many(expected), sort_keys=True) == json.dumps(
        expected, sort_keys=True
    )

    documents.delete(first)
    assert documents.read(reordered) == unsorted
    documents.delete(reordered)
    assert _block_count(engine) == 3
    documents.delete(corrected)
    assert _block_count(engine) == 0
    assert documents.read(old) == original


def test_unpartitionable_history_stays_inline(archive):  # noqa: F811
    """An empty or unsupported legacy shape is preserved without allocating blocks."""
    engine, _ = archive
    documents = SqlDocuments(engine, "solar")
    empty, unknown = (f"history-import-chunk-{digit * 64}.json" for digit in "ab")
    expected = {empty: {"hours": []}, unknown: {"hours": [["legacy-time", 0.125, 10.0]]}}
    for name, value in expected.items():
        documents.write(name, value)
    assert documents.read_many(expected) == expected
    assert _block_count(engine) == 0
