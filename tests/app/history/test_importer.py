"""Verify the shared Recorder import's activation boundary for demand and solar."""

from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.demand.storage import DemandStore
from open_energy_planner.history.importer import HistoryImport, parse_report
from open_energy_planner.history.storage import HistoryArchive
from open_energy_planner.solar.storage import SolarStore
from open_energy_planner.solar.storage.history import SolarHistoryImport
from open_energy_planner.solar.storage.history import parse_report as parse_solar_report
from tests.database.support.archive import make_store


@pytest.mark.parametrize("owner", ["demand", "solar"])
def test_failed_recorder_activation_preserves_checkpoint_and_retries_same_chunk(
    tmp_path, monkeypatch, owner
):
    """Roll back source state at pointer publication and retry the same original evidence."""

    store = make_store(tmp_path, DemandStore if owner == "demand" else SolarStore)

    def create_importer():
        """Create the same import owner over the shared durable namespace."""
        if owner == "demand":
            return HistoryImport(HistoryArchive(store.documents))
        return SolarHistoryImport(store)

    parse = parse_report if owner == "demand" else parse_solar_report
    importer = create_importer()
    entity = "sensor.synthetic_energy"
    now = datetime(2026, 6, 1, tzinfo=UTC)
    first = datetime(2026, 5, 1, tzinfo=UTC)
    identity = {"metadata_id": 1, "source": "recorder", "unit": "kWh"}
    pending = importer.request(entity, "source-definition", now)
    discovery = parse(
        {
            "request_version": pending["version"],
            "basis": pending["basis"],
            "entity_id": entity,
            "statistics_identity": identity,
            "available_start": first.isoformat(),
        }
    )
    with importer.transaction():
        assert importer.receive(pending, discovery, now) is None
    checkpoint = importer.checkpoint((entity,))
    chunk = importer.request(entity, "source-definition", now)
    start = first.timestamp()
    incoming = parse(
        {
            "request_version": chunk["version"],
            "basis": chunk["basis"],
            "entity_id": entity,
            "statistics_identity": identity,
            "unit": "kWh",
            "hours": [
                [start + 9, 100, 80],
                [start + 3600, 101, 81],
                [start + 3600, 102, 81],
                [start + 7200, 103, 82],
            ],
        }
    )
    write = store.documents.write

    def fail_after_write(filename, value):
        """Interrupt the shared transaction after its active pointer update."""
        write(filename, value)
        if filename.startswith("history-import-current-"):
            raise OSError("Synthetic activation failure")

    with monkeypatch.context() as fault:
        fault.setattr(store.documents, "write", fail_after_write)
        with pytest.raises(OSError, match="Synthetic activation failure"), importer.transaction():
            importer.receive(chunk, incoming, now)

    assert importer.checkpoint((entity,)) == checkpoint
    reopened = create_importer()
    assert reopened.restore((entity,)) == {}
    assert reopened.checkpoint((entity,)) == checkpoint
    assert reopened.request(entity, "source-definition", now) == chunk

    with reopened.transaction():
        accepted = reopened.receive(chunk, incoming, now)
    assert [(row.start, row.total_kwh) for row in accepted.hours] == [
        (first, 100),
        (first + timedelta(hours=2), 103),
    ]
    assert reopened.request(entity, "source-definition", now) is None
    assert create_importer().restore((entity,)) == {entity: accepted}
