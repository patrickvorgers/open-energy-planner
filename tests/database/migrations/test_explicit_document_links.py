"""Verify the explicit dependency upgrade on each supported database."""

import sqlite3
from copy import deepcopy
from pathlib import Path

import pytest
from sqlalchemy import event, func, inspect, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle import migration, schema_storage
from open_energy_planner.storage.adapters.lifecycle import sqlalchemy as repository_module
from open_energy_planner.storage.adapters.lifecycle.document_references import _replace_links
from open_energy_planner.storage.adapters.lifecycle.document_retention import maintain_documents
from open_energy_planner.storage.adapters.lifecycle.migration import validate_transfer_destination
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENTS,
    FORECAST_BLOCK_LINKS,
    PART_FIELDS,
    PARTS,
    SCHEMA,
)
from open_energy_planner.storage.adapters.lifecycle.schema_progress import (
    SCHEMA_PROGRESS,
    SchemaPhase,
)
from open_energy_planner.storage.adapters.lifecycle.schema_versions import (
    PHASE_ARCHIVE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    read_schema_version,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
)
from open_energy_planner.storage.document_reference import versioned_document
from tests.database.support.backends import BACKENDS
from tests.database.support.document_retention import NOW, archived
from tests.database.support.legacy_forecast_ownership import use_legacy_forecast_ownership


def _legacy_links(engine, namespace, name, hashes):
    """Build the released hash-index state independently of the current writer."""
    with engine.begin() as connection:
        owner = connection.scalar(
            select(DOCUMENTS.c.id).where(
                DOCUMENTS.c.namespace == namespace, DOCUMENTS.c.name == name
            )
        )
        _replace_links(connection, DOCUMENT_LINK_OWNERS.c.document_id, {owner: set(hashes)})
        use_legacy_forecast_ownership(connection, PHASE_ARCHIVE_SCHEMA_VERSION)


def test_upgrade_protects_later_target_and_removes_incidental_hashes(settlement, tmp_path):
    """Rebuild the known pending reference while leaving unrelated forecast data collectible."""
    _runtime, _store, maintenance, engine, _plans = settlement
    demand = SqlDocuments(engine, "demand")
    target, incidental = "a" * 64, "b" * 64
    root = "accuracy-pending-fixture.json"
    body = {"capture": {"forecasts": {"baseline": {"version": target}}}, "checksum": incidental}
    demand.write(root, body)
    _legacy_links(engine, "demand", root, (target, incidental))

    progress = []
    receipt = SCHEMA_PROGRESS.set(lambda *status: progress.append(status))
    try:
        SqlPlanRepository(tmp_path, engine=engine)
    finally:
        SCHEMA_PROGRESS.reset(receipt)
    progress = [status for status in progress if status[0] != SchemaPhase.CONVERTING]
    assert progress[0][0] == SchemaPhase.PREPARING
    assert progress[1][0] == SchemaPhase.INDEXING
    assert progress[2:4] == [
        (SchemaPhase.INDEXING_PLANS, None, None),
        (SchemaPhase.REPLACING_INDEX, None, None),
    ]
    assert progress[4][0] == SchemaPhase.VERIFYING
    completed = [(SchemaPhase.SAVING, None, None)]
    if engine.dialect.name == "sqlite":
        completed.append((SchemaPhase.RELEASING, None, None))
    assert progress[5:] == completed
    assert demand.read(root) == body
    with engine.connect() as connection:
        assert read_schema_version(connection) == SCHEMA_VERSION
        assert connection.scalar(select(func.count()).select_from(DOCUMENT_LINKS)) == 1
    real = archived(demand, "forecast", target, {"forecast": {"version": target}})
    unused = archived(demand, "forecast", incidental, {"forecast": {"version": incidental}})
    assert maintain_documents(maintenance, NOW) == 1
    assert demand.exists(real) and not demand.exists(unused)

    second = "second-owner.json"
    reference = versioned_document("demand", "forecast", target)
    with pytest.raises(RuntimeError, match="abort"), demand.transaction():
        demand.write(second, {}, references=(reference,))
        raise RuntimeError("abort")
    assert not demand.exists(second)
    demand.write(second, {}, references=(reference, reference))
    demand.delete(root)
    assert maintain_documents(maintenance, NOW) == 0
    demand.delete(second)
    assert maintain_documents(maintenance, NOW) == 1
    assert not demand.exists(real)


def test_unknown_format_rolls_back_old_index(settlement, tmp_path):
    """Do not clear the old index when a legacy document may protect a live family."""
    _runtime, _store, _maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    target = "a" * 64
    solar.write("unknown-owner.json", {"attachment": target})
    archived(solar, "forecast", target, {"forecast": {"version": target}})
    _legacy_links(engine, "solar", "unknown-owner.json", (target,))
    links = select(DOCUMENT_LINK_OWNERS.c.document_id, DOCUMENT_LINK_TARGETS.c.target_hash)
    links = links.select_from(DOCUMENT_LINK_OWNERS.join(DOCUMENT_LINKS).join(DOCUMENT_LINK_TARGETS))
    with engine.connect() as connection:
        original_links = set(connection.execute(links))
    assert len(original_links) == 1
    with pytest.raises(ValueError, match="Unrecognized solar archive document dependency format"):
        SqlPlanRepository(tmp_path, engine=engine)
    with engine.connect() as connection:
        assert read_schema_version(connection) == PHASE_ARCHIVE_SCHEMA_VERSION
        assert set(connection.execute(links)) == original_links


def test_upgrade_preserves_legacy_replay_dependencies(settlement, tmp_path):
    """Keep immutable models and original forecasts referred to by historical evidence."""
    _runtime, _store, maintenance, engine, _plans = settlement
    demand = SqlDocuments(engine, "demand")
    solar = SqlDocuments(engine, "solar")
    parameters, fit, original = ("a" * 64, "b" * 64, "c" * 64)
    forecast = archived(
        demand,
        "consumer-forecast",
        "d" * 64,
        {"components": {"model_parameters": {"reference": parameters}}},
    )
    report = archived(
        solar,
        "ml-training",
        "e" * 64,
        {"summary": {"historical_assessment": {"windows": [{"training_reference": fit}]}}},
    )
    day = "source-day-fixture.json"
    solar.write(day, {"baseline_version": original})
    for docs, name, target in (
        (demand, forecast, parameters),
        (solar, report, fit),
        (solar, day, original),
    ):
        _legacy_links(engine, docs.namespace, name, [target])

    SqlPlanRepository(tmp_path, engine=engine)
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(DOCUMENT_LINKS)) == 3
    original_name = archived(solar, "forecast", original, {"forecast": {"version": original}})
    assert maintain_documents(maintenance, NOW) >= 1
    assert solar.exists(original_name)
    solar.delete(day)
    maintain_documents(maintenance, NOW)
    assert not solar.exists(original_name)


def test_upgrade_reconstructs_links_from_shared_plan_evidence(settlement, tmp_path):
    """Rebuild links across namespaces when the same plan value supplies both fields."""
    _runtime, _store, maintenance, engine, source = settlement
    plan = deepcopy(source.state["plan"])
    plan["plan_id"] = "legacy-shared-plan-evidence"
    target = "a" * 64
    for domain in ("demand", "solar"):
        plan["input_snapshot"][f"{domain}_evidence"] = [{"forecast_version": target}]
    source.state["plan"] = plan
    source.save()
    fields = PART_FIELDS.c
    with engine.begin() as connection:
        (value_id,) = connection.scalars(
            select(PARTS.c.value_ref)
            .join(PART_FIELDS, PARTS.c.field == fields.id)
            .where(fields.identity.in_(("demand_evidence", "solar_evidence")))
            .distinct()
        ).all()
        _replace_links(connection, DOCUMENT_LINK_OWNERS.c.value_id, {value_id: {target}})
        use_legacy_forecast_ownership(connection, PHASE_ARCHIVE_SCHEMA_VERSION)

    updated = SqlPlanRepository(tmp_path, engine=engine)
    assert updated.get_plan(plan["plan_id"]) == plan
    for domain in ("demand", "solar"):
        archive = SqlDocuments(engine, domain)
        archived(archive, "forecast", target, {"forecast": {"version": target}})
    assert maintain_documents(maintenance, NOW) == 0
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(DOCUMENT_LINKS)) == 2


@pytest.fixture
def sqlite_archive_engine(tmp_path):
    """Open and close the SQLite file used to exercise compaction."""
    repository = SqlPlanRepository(tmp_path)
    try:
        yield repository.engine
    finally:
        repository.close()


@pytest.mark.parametrize("failure", ("space", "vacuum"))
def test_sqlite_compaction_retries_release_without_rebuilding(
    sqlite_archive_engine, tmp_path, monkeypatch, failure
):
    """Disk pressure leaves the new version and release marker ready to resume."""
    engine = sqlite_archive_engine
    solar = SqlDocuments(engine, "solar")
    root = "training-current-fixture.json"
    target = "d" * 64
    body = {"report": target, "usable": target, "checksum": "e" * 64}
    solar.write(root, body)
    hashes = [f"{legacy_target_index:064x}" for legacy_target_index in range(12000)]
    _legacy_links(engine, "solar", root, hashes)
    path = Path(engine.url.database)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()[0] == 0
    before = path.stat().st_size
    original = schema_storage._check_free_space

    def full_volume(*args, **kwargs):
        raise OSError("Temporary space unavailable")

    def interrupt_vacuum(_connection, _cursor, statement, _parameters, _context, _many):
        if statement == "VACUUM":
            raise OSError("Interrupted vacuum")

    if failure == "space":
        monkeypatch.setattr(schema_storage, "_check_free_space", full_volume)
    else:
        event.listen(engine, "before_cursor_execute", interrupt_vacuum)
    try:
        with pytest.raises(OSError, match="Temporary space unavailable|Interrupted vacuum"):
            SqlPlanRepository(tmp_path, engine=engine)
    finally:
        if failure == "vacuum":
            event.remove(engine, "before_cursor_execute", interrupt_vacuum)
    with engine.connect() as connection:
        assert read_schema_version(connection) == SCHEMA_VERSION
        assert inspect(connection).has_table(schema_storage.PENDING_STORAGE_RELEASE)
        with pytest.raises(OSError, match="Complete the destination archive update"):
            validate_transfer_destination(connection)
    monkeypatch.setattr(schema_storage, "_check_free_space", original)
    SqlPlanRepository(tmp_path, engine=engine)
    assert not inspect(engine).has_table(schema_storage.PENDING_STORAGE_RELEASE)
    assert path.stat().st_size < before
    assert solar.read(root) == body
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize(
    "source_url",
    [pytest.param(url, id=name) for name, url in BACKENDS if url],
)
def test_startup_transfer_resumes_only_verified_sqlite_release(tmp_path, monkeypatch, source_url):
    """Keep the original binding until release and reject a source that changed after copy."""
    original = SqlPlanRepository(tmp_path, database_url=source_url)
    source = SqlDocuments(original.engine, "demand")
    body = {"capture": {"forecasts": {"baseline": {"version": "b" * 64}}}}
    name = "accuracy-pending-transfer.json"
    source.write(name, body)
    _legacy_links(original.engine, "demand", name, ("b" * 64,))
    appliances = SqlDocuments(original.engine, "planning")
    snapshot = {"devices": {"sensor.washer": {"shiftable": True}}, "tasks": {}}
    historical_snapshot = "appliance-state-" + "c" * 64 + ".json"
    appliances.write("appliance-state.json", snapshot)
    appliances.write(historical_snapshot, snapshot)
    binding = tmp_path / "archive-backend.json"
    previous = binding.read_bytes()

    def interrupt(_path, _bytes, *, phase):
        """Interrupt compaction after the transfer and schema upgrade commit."""
        if phase == "storage release":
            raise OSError("Temporary space unavailable")

    def no_recopy(*args, **kwargs):
        pytest.fail("A pending storage release must not rebuild the verified target")

    def interrupt_binding(*args, **kwargs):
        raise OSError("Archive binding write interrupted")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(schema_storage, "_check_free_space", interrupt)
            with pytest.raises(OSError, match="Temporary space unavailable"):
                SqlPlanRepository(tmp_path, migrate_database=True)
        assert binding.read_bytes() == previous
        engine = archive_engine(tmp_path)
        try:
            assert inspect(engine).has_table(schema_storage.PENDING_STORAGE_RELEASE)
        finally:
            engine.dispose()
        monkeypatch.setattr(migration, "migrate_archive", no_recopy)
        appliances.write("appliance-state.json", {"devices": {}, "tasks": {}})
        with pytest.raises(ValueError, match="Migrated appliance snapshot verification failed"):
            SqlPlanRepository(tmp_path, migrate_database=True)
        assert binding.read_bytes() == previous
        appliances.write("appliance-state.json", snapshot)
        source.write(name, {})
        with pytest.raises(ValueError, match="Migrated archive content verification failed"):
            SqlPlanRepository(tmp_path, migrate_database=True)
        assert binding.read_bytes() == previous
        source.write(name, body)
        with monkeypatch.context() as patch:
            patch.setattr(repository_module, "atomic_json", interrupt_binding)
            with pytest.raises(OSError, match="Archive binding write interrupted"):
                SqlPlanRepository(tmp_path, migrate_database=True)
        assert binding.read_bytes() == previous
        reconstructed_groups = []
        decode = migration.unpack_appliance_snapshots

        def observe_decode(connection, payloads):
            """Count archive manifests reconstructed together during pending release."""
            if payloads:
                reconstructed_groups.append(len(payloads))
            return decode(connection, payloads)

        monkeypatch.setattr(migration, "unpack_appliance_snapshots", observe_decode)
        updated = SqlPlanRepository(tmp_path, migrate_database=True)
        try:
            assert reconstructed_groups == [2]
            assert updated.state == original.state
            assert SqlDocuments(updated.engine, "demand").read(name) == body
            assert SqlDocuments(updated.engine, "planning").read("appliance-state.json") == snapshot
            assert not inspect(updated.engine).has_table(schema_storage.PENDING_STORAGE_RELEASE)
            assert binding.read_bytes() != previous
        finally:
            updated.close()
    finally:
        FORECAST_BLOCK_LINKS.drop(original.engine, checkfirst=True)
        SCHEMA.drop_all(original.engine)
        original.close()
