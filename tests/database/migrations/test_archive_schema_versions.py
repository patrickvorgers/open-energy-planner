"""Exercise the shared database version through ordinary repository startup on each backend."""

from dataclasses import replace

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, Text, inspect, select

from open_energy_planner.installation.model import Installation
from open_energy_planner.installation.storage import InstallationStore
from open_energy_planner.solar.calculation.model import SolarInverter
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle import schema_versions
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.migration import migrate_archive
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, META, SAVINGS_CASH_DAYS
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.database.contracts.test_plan_archive_backends import archive_location

__all__ = ["archive_location"]
BASELINE = schema_versions.SCHEMA_VERSION


def version(connection):
    """Read the real singleton row using the documented storage contract."""
    return connection.scalar(select(META.c.version).where(META.c.id == 1))


def test_new_archive_marks_current_version_and_reopens(settlement):
    """A fresh archive records the common SQL version and preserves its full active state."""
    _runtime, _store, _documents, engine, source = settlement
    with engine.connect() as connection:
        assert version(connection) == BASELINE
    assert SqlPlanRepository(".", engine=engine).state == source.state


@pytest.mark.parametrize("unsupported", [0, BASELINE + 1])
def test_unregistered_versions_reject_without_repairing_old_tables(settlement, unsupported):
    """Invalid and future markers leave the archive intact on an incompatible start."""
    _runtime, _store, _documents, engine, source = settlement
    with engine.begin() as connection:
        connection.execute(META.update().where(META.c.id == 1).values(version=unsupported))
        SAVINGS_CASH_DAYS.drop(connection)
    with pytest.raises(ValueError, match="Unsupported archive schema version"):
        SqlPlanRepository(".", engine=engine)
    with engine.connect() as connection:
        assert version(connection) == unsupported
        assert not inspect(connection).has_table(SAVINGS_CASH_DAYS.name)
    assert source.get_plan(source.state["plan"]["plan_id"]) == source.state["plan"]


def test_current_schema_with_missing_table_is_not_recreated(settlement):
    """A current marker cannot silently legitimize a database that lost a table."""
    _runtime, _store, _documents, engine, _source = settlement
    with engine.begin() as connection:
        SAVINGS_CASH_DAYS.drop(connection)
    with pytest.raises(OSError, match="Active archive schema is incomplete"):
        SqlPlanRepository(".", engine=engine)
    assert not inspect(engine).has_table(SAVINGS_CASH_DAYS.name)


def test_lost_version_marker_without_binding_cannot_relabel_live_data(settlement):
    """An injected engine with existing application data also needs its metadata."""
    _runtime, _store, _documents, engine, _source = settlement
    with engine.begin() as connection:
        connection.execute(META.delete())
    with pytest.raises(OSError, match="Active archive metadata is missing"):
        SqlPlanRepository(".", engine=engine)
    with engine.connect() as connection:
        assert version(connection) is None


def _write_conversion_evidence(connection):
    """Write observable synthetic data using only the connection passed to the step."""
    assert version(connection) == BASELINE
    connection.execute(
        DOCUMENTS.insert().values(
            id=next_archive_id(connection, DOCUMENTS),
            namespace="test",
            name="step.json",
            payload=b'{"step":2}',
        )
    )


def test_registered_path_advances_in_order_and_runs_once(settlement, monkeypatch):
    """Each step sees the preceding version and the completed path survives reopening."""
    _runtime, _store, _documents, engine, source = settlement
    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", BASELINE + 2)

    def verify_first_step(connection):
        """Confirm the first step and its marker are visible in the same transaction."""
        assert version(connection) == BASELINE + 1
        assert (
            connection.scalar(select(DOCUMENTS.c.payload).where(DOCUMENTS.c.namespace == "test"))
            == b'{"step":2}'
        )

    monkeypatch.setattr(
        schema_versions,
        "SCHEMA_CONVERSIONS",
        {
            BASELINE: schema_versions.SchemaConversion(_write_conversion_evidence, "First"),
            BASELINE + 1: schema_versions.SchemaConversion(verify_first_step, "Second"),
        },
    )
    for _restart in range(2):
        assert SqlPlanRepository(".", engine=engine).state == source.state
    with engine.connect() as connection:
        assert version(connection) == BASELINE + 2


def test_missing_step_blocks_before_first_conversion(settlement, monkeypatch):
    """A gap is detected before invoking an earlier conversion that cannot reach the target."""
    _runtime, _store, _documents, engine, _source = settlement
    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", BASELINE + 2)

    def unexpected_step(_connection):
        """Fail the test if any step was attempted for an incomplete path."""
        pytest.fail("A partial conversion path was attempted")

    monkeypatch.setattr(
        schema_versions,
        "SCHEMA_CONVERSIONS",
        {BASELINE: schema_versions.SchemaConversion(unexpected_step, "Unexpected")},
    )
    with pytest.raises(ValueError, match="Unsupported archive schema version"):
        SqlPlanRepository(".", engine=engine)
    with engine.connect() as connection:
        assert version(connection) == BASELINE


def test_failed_step_rolls_back_version_and_earlier_writes(settlement, monkeypatch):
    """A later DML failure cannot commit an intermediate version or the first step's writes."""
    _runtime, _store, _documents, engine, _source = settlement
    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", BASELINE + 2)

    def fail_step(connection):
        """Reject the second step after the first staged its changes."""
        assert version(connection) == BASELINE + 1
        raise ValueError("Synthetic conversion failure")

    monkeypatch.setattr(
        schema_versions,
        "SCHEMA_CONVERSIONS",
        {
            BASELINE: schema_versions.SchemaConversion(_write_conversion_evidence, "First"),
            BASELINE + 1: schema_versions.SchemaConversion(fail_step, "Failing"),
        },
    )
    with pytest.raises(ValueError, match="Synthetic conversion failure"):
        SqlPlanRepository(".", engine=engine)
    with engine.connect() as connection:
        assert version(connection) == BASELINE
        assert (
            connection.scalar(select(DOCUMENTS.c.payload).where(DOCUMENTS.c.namespace == "test"))
            is None
        )


def test_old_development_layout_with_the_same_marker_is_rejected_read_only(archive_location):
    """The selected backend rejects a populated incompatible layout before writing."""
    _url, engine, root = archive_location
    documents = Table(
        DOCUMENTS.name,
        MetaData(),
        Column("namespace", String(128), primary_key=True),
        Column("name", String(128), primary_key=True),
        Column("payload", Text(), nullable=False),
    )
    contents = {"namespace": "weather", "name": "old.json", "payload": '{"value":1}'}
    with engine.begin() as writer:
        META.create(writer)
        documents.create(writer)
        writer.execute(META.insert().values(id=1, version=1))
        writer.execute(documents.insert().values(**contents))

    with pytest.raises(OSError, match="Active archive schema is incomplete"):
        SqlPlanRepository(root, engine=engine)
    current = SqlPlanRepository(root / "healthy-transfer")
    try:
        with pytest.raises(OSError, match="Archive tables do not match the active schema"):
            migrate_archive(current.engine, engine, overwrite_target=True)
        with pytest.raises(ValueError, match="Source archive schema is incomplete"):
            migrate_archive(engine, current.engine, overwrite_target=True)
        with engine.connect() as reader:
            assert set(inspect(reader).get_table_names()) == {META.name, DOCUMENTS.name}
            assert dict(reader.execute(select(documents)).mappings().one()) == contents
            assert version(reader) == 1
    finally:
        current.close()


@pytest.mark.parametrize(("import_w", "inferred"), [(9200, 1), (9300, 3)])
def test_phase_configuration_upgrade_preserves_prior_evidence(archive_location, import_w, inferred):
    """Upgrade schema 2 without rewriting immutable definitions and persist typed phase settings."""
    _backend, engine, root = archive_location
    SqlPlanRepository(root, engine=engine)
    documents = SqlDocuments(engine, "installation")
    legacy = Installation("sensor.grid", import_w, 4000, (SolarInverter("battery", 5000),))
    InstallationStore(documents).save(legacy)
    old_body = documents.read(f"{legacy.version}.json")
    with engine.begin() as connection:
        connection.execute(META.update().where(META.c.id == 1).values(version=2))

    SqlPlanRepository(root, engine=engine)
    store = InstallationStore(documents)
    assert store.current.effective_connection_phases == inferred
    assert documents.read(f"{legacy.version}.json") == old_body
    assert store.phase_settings_notifications()[0].code == "grid_phase_settings"
    inverter = replace(legacy.inverters[0], phase="L1")
    changed = replace(
        legacy, connection_phases=inferred, fuse_a=25, phase_voltage_v=230, inverters=(inverter,)
    )
    store.save(changed)
    restarted = InstallationStore(documents)
    assert restarted.current == changed
    assert restarted.phase_settings_notifications()[0].code == "grid_phase_settings"
    restarted.acknowledge_phase_settings()
    acknowledged = InstallationStore(documents)
    assert acknowledged.phase_settings_notifications() == ()
    assert acknowledged.current.version == changed.version
    assert documents.read(f"{legacy.version}.json") == old_body
    with engine.connect() as connection:
        assert version(connection) == BASELINE


def test_interrupted_schema_two_transfer_upgrades_only_the_consented_copy(archive_location):
    """Keep both copies until consent, then advance only the verified destination."""
    _backend, engine, root = archive_location
    SqlPlanRepository(root, engine=engine)
    documents = SqlDocuments(engine, "installation")
    legacy = Installation("sensor.grid", 9300, 4000)
    InstallationStore(documents).save(legacy)
    target = SqlPlanRepository(root / "retained-copy")
    try:
        migrate_archive(engine, target.engine, overwrite_target=True)
        for archive in (engine, target.engine):
            with archive.begin() as writer:
                writer.execute(META.update().where(META.c.id == 1).values(version=2))
        with pytest.raises(ValueError, match="explicit target-overwrite permission"):
            migrate_archive(engine, target.engine)
        for archive in (engine, target.engine):
            with archive.connect() as reader:
                assert version(reader) == 2
        migrate_archive(engine, target.engine, overwrite_target=True)
        with engine.connect() as reader:
            assert version(reader) == 2
        reopened = InstallationStore(SqlDocuments(target.engine, "installation"))
        assert reopened.current == legacy
        assert reopened.phase_settings_notifications()[0].code == "grid_phase_settings"
        with target.engine.connect() as reader:
            assert version(reader) == BASELINE
    finally:
        target.close()


def test_transfer_refuses_a_destination_with_unfinished_schema_cleanup(archive_location):
    """Reject an incomplete destination before replacing its tables or modifying the source."""
    _backend, target, root = archive_location
    SqlPlanRepository(root, engine=target)
    with target.begin() as writer:
        marker = Table("oep_v2_conversion", MetaData(), Column("id", Integer, primary_key=True))
        marker.create(writer)
        writer.execute(marker.insert().values(id=1))
    original = SqlPlanRepository(root / "source")
    try:
        with original.engine.begin() as writer:
            writer.execute(META.update().where(META.c.id == 1).values(version=2))
        with pytest.raises(OSError, match="Complete the destination archive update"):
            migrate_archive(original.engine, target, overwrite_target=True)
        with target.connect() as reader:
            assert reader.scalar(select(marker.c.id)) == 1
            assert version(reader) == BASELINE
        with original.engine.connect() as reader:
            assert version(reader) == 2
    finally:
        original.close()
        marker.drop(target)


def test_failed_transfer_upgrade_does_not_commit_the_candidate(archive_location, monkeypatch):
    """Retain the schema 2 source and roll back the target rows when promotion fails."""
    _backend, engine, root = archive_location
    SqlPlanRepository(root, engine=engine)
    documents = SqlDocuments(engine, "installation")
    settings = Installation("sensor.grid", 9300, 4000)
    InstallationStore(documents).save(settings)
    with engine.begin() as writer:
        writer.execute(META.update().where(META.c.id == 1).values(version=2))

    def fail_upgrade(connection):
        """Interrupt promotion after the completely copied version becomes visible."""
        assert version(connection) == 2
        raise ValueError("Synthetic copy upgrade failure")

    monkeypatch.setitem(
        schema_versions.SCHEMA_CONVERSIONS,
        2,
        schema_versions.SchemaConversion(fail_upgrade, "Failing"),
    )
    target = SqlPlanRepository(root / "failed-copy")
    try:
        with pytest.raises(ValueError, match="Synthetic copy upgrade failure"):
            migrate_archive(engine, target.engine, overwrite_target=True)
        with target.engine.connect() as reader:
            assert version(reader) is None
        with engine.connect() as reader:
            assert version(reader) == 2
        assert InstallationStore(documents).current == settings
    finally:
        target.close()


@pytest.mark.parametrize("configured", [False, True])
def test_unreadable_phase_acknowledgement_keeps_installation_usable(
    archive_location, monkeypatch, configured
):
    """A failed informational read cannot hide settings or acknowledge a migration."""
    _backend, engine, root = archive_location
    SqlPlanRepository(root, engine=engine)
    documents = SqlDocuments(engine, "installation")
    legacy = Installation("sensor.grid", 9300, 4000)
    InstallationStore(documents).save(legacy)
    key = "grid-phase-settings-seen.json"
    settings = replace(legacy, connection_phases=3) if configured else legacy
    if configured:
        InstallationStore(documents).save(settings)
        assert documents.read(key) is False
    else:
        documents.write(key, False)
    real_read = documents.read

    def read(name):
        """Simulate a decode failure isolated to the notice record."""
        if name == key:
            raise OSError("Unreadable phase acknowledgement")
        return real_read(name)

    monkeypatch.setattr(documents, "read", read)
    reopened = InstallationStore(documents)
    assert reopened.current == settings
    assert reopened.phase_settings_notifications()[0].code == "grid_phase_settings"
