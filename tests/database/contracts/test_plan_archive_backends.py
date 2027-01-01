"""Identical immutable plan, reference and transaction contracts on real supported databases."""

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError

from open_energy_planner.home_assistant.plan_api import register_acknowledgement
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATION_CONTEXTS,
    DOCUMENT_LINKS,
    FORECAST_BLOCK_LINKS,
    META,
    PART_FIELDS,
    PLAN_CONTEXTS,
    SCHEMA,
    STATE,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    PARTS,
    PLANS,
    VALUES,
    SqlPlanRepository,
    archive_engine,
)
from open_energy_planner.storage.document_reference import versioned_document
from tests.database.support.backends import BACKENDS
from tests.database.support.plan_identity import plan_key
from tests.database.support.query_evidence import executed_sql
from tests.database.support.reference_links import LINK_ROWS
from tests.ha_contract.support.commands import command_plan


@pytest.fixture(params=BACKENDS, ids=[item[0] for item in BACKENDS])
def archive_location(request, tmp_path):
    """Reset disposable CI database tables before and after each archive test."""
    name, url = request.param
    engine = archive_engine(tmp_path) if name == "sqlite" else create_engine(url)
    try:
        FORECAST_BLOCK_LINKS.drop(engine, checkfirst=True)
        SCHEMA.drop_all(engine)
        yield url, engine, tmp_path
    finally:
        FORECAST_BLOCK_LINKS.drop(engine, checkfirst=True)
        SCHEMA.drop_all(engine)
        engine.dispose()


@pytest.fixture
def archive(archive_location):
    """Open an archive whose engine is owned by the calling test."""
    _url, engine, root = archive_location
    return SqlPlanRepository(root, engine=engine), engine, root


def plan(identity="plan-a", *, minute="00", changed_measurement=False):
    """Independent JSON fixture keeps precision, nulls, modes and forecasts. Only the measured value may differ."""
    return {
        "plan_id": identity,
        "generated_at": f"2026-10-22T10:{minute}:00.123456+02:00",
        "valid_until": "2026-10-22T09:00:00+00:00",
        "strategy": "minimize cost",
        "solution_status": "optimal",
        "steps": [{"battery_power_w": None, "mode": "follow_grid_target"}],
        "input_snapshot": {
            "measurement_evidence": [{"soc": 0.30000000000000004 if changed_measurement else 0.2}],
            "forecast_version": "forecast-unchanged",
            "price_version": "price-unchanged",
            "problem": {
                "intervals": [{"price": -0.12345678912345678, "demand": 0.4}],
                "limit": 5.0,
            },
            "contract": {"label": "Tést", "bonus": None},
        },
    }


def test_reference_policy_and_nonoptimized_service_are_preserved_on_every_backend(archive):
    """The exact versioned reference and its service rows survive ordinary reads and projections."""
    repository, _engine, _root = archive
    document = plan("unoptimized-reference")
    document.update(
        reference_policy="unoptimized-loads-v1",
        reference_forecast={
            "reference_policy": "unoptimized-loads-v1",
            "service_flows": [
                {
                    "ev": [
                        {"session_id": "car", "ac_kwh": 0.2875, "stored_kwh": 0.23, "power_w": 1150}
                    ],
                    "thermal": [
                        {
                            "device_id": "boiler",
                            "ac_kwh": 0.5,
                            "end_c": 40,
                            "shortfall_kwh": 0,
                            "unmet_draw_kwh": 0,
                            "power_w": 2000,
                        }
                    ],
                }
            ],
        },
    )
    repository.state["plan"] = document
    repository.save()
    assert repository.get_plan("unoptimized-reference") == document
    projected = repository.get_plan(
        "unoptimized-reference", fields=("reference_policy", "reference_forecast")
    )
    assert projected["reference_policy"] == "unoptimized-loads-v1"
    assert projected["reference_forecast"] == document["reference_forecast"]


def test_backend_exact_reconstruction_reuse_and_restart(archive):
    """Two plans reuse unchanged input blocks and recover original floats, timestamps and modes after reopen."""
    repository, engine, root = archive
    first = plan()
    repository.state["plan"] = first
    repository.save()
    with engine.connect() as connection:
        before_values = set(connection.scalars(select(VALUES.c.digest)))
    second = plan("plan-b", minute="15", changed_measurement=True)
    repository.state["plan"] = second
    repository.state["enabled"] = False
    repository.save()
    restored = SqlPlanRepository(root, engine=engine)
    assert restored.state["enabled"] is False
    assert restored.state["plan"] == second
    assert restored.get_plan("plan-a") == first
    read = restored.get_plan("plan-a")
    read["input_snapshot"]["problem"]["limit"] = 0
    assert restored.get_plan("plan-a") == first
    with engine.connect() as connection:
        after_values = set(connection.scalars(select(VALUES.c.digest)))
        assert before_values <= after_values
        assert len(after_values - before_values) == 3  # ID, generated time, measured evidence only.
        assert connection.scalar(select(func.count()).select_from(PLANS)) == 2


def test_plan_acknowledgement_updates_only_the_runtime_checkpoint(archive):
    """Record and retry a real receipt without revisiting the immutable plan or its activation."""
    repository, engine, root = archive
    document = command_plan(seconds=300)
    plan_id = document["plan_id"]
    repository.state["plan"] = document
    repository.save()

    async def record_and_retry(statements):
        """Submit the same plan receipt twice and inspect both attempts."""
        app = web.Application()
        register_acknowledgement(app, repository, None, asyncio.Lock())
        async with TestClient(TestServer(app)) as client:
            for expected_writes in (1, 0):
                statements.clear()
                async with client.post("/v1/ack", json={"plan_id": plan_id}) as response:
                    assert response.status == 200
                    assert await response.json() == {"accepted": True}
                assert len(statements) == expected_writes, statements
                assert all(query.startswith("UPDATE oep_archive_state ") for query in statements)

    with executed_sql(engine) as statements:
        asyncio.run(record_and_retry(statements))

    restored = SqlPlanRepository(root, engine=engine)
    assert restored.committed_control_state()["acknowledged_plan"] == plan_id
    assert restored.get_plan(plan_id) == document


def test_failed_plan_acknowledgement_rolls_back_checkpoint_and_can_retry(archive):
    """Keep the old receipt in memory and on disk when the final update fails."""
    repository, engine, root = archive
    original, active = plan(), plan("plan-b", minute="15")
    repository.state.update(plan=original, acknowledged_plan=original["plan_id"])
    repository.save()
    repository.state["plan"] = active
    repository.save()

    def fail_checkpoint(*, statement, **_context):
        """Raise after the write so rollback must undo the checkpoint update."""
        if statement.startswith("UPDATE oep_archive_state "):
            raise IntegrityError("synthetic receipt failure", {}, RuntimeError())

    event.listen(engine, "after_cursor_execute", fail_checkpoint, named=True)
    try:
        with pytest.raises(OSError, match="receipt was not recorded"):
            repository.record_plan_acknowledgement(active["plan_id"])
    finally:
        event.remove(engine, "after_cursor_execute", fail_checkpoint)

    old_receipt = original["plan_id"]
    assert repository.committed_control_state()["acknowledged_plan"] == old_receipt
    assert repository.state["acknowledged_plan"] == old_receipt
    assert SqlPlanRepository(root, engine=engine).state["acknowledged_plan"] == old_receipt
    repository.record_plan_acknowledgement(active["plan_id"])
    assert SqlPlanRepository(root, engine=engine).state["acknowledged_plan"] == active["plan_id"]


@pytest.mark.parametrize(("reference_count", "batches"), [(3, 1), (130, 2)])
def test_plan_publication_batches_reference_queries_and_retains_original_links(
    archive, reference_count, batches
):
    """Publish, supersede and re-save exact plans with bounded writes and isolated ownership."""
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import digest

    repository, engine, _root = archive
    demand = [{"forecast_version": f"{index:064x}"} for index in range(1, reference_count)]
    solar_original = [{"forecast_version": "0" * 64}]
    solar_changed = [{"forecast_version": "f" * 64}]
    first = {**plan(), "demand_evidence": demand, "solar_evidence": solar_original}
    second = {
        **plan("plan-b", minute="15"),
        "demand_evidence": demand,
        "solar_evidence": solar_changed,
    }
    owner = digest(solar_original)
    stale = "a" * 64
    document_namespace = "savings-bonus-counters"
    declared = versioned_document("solar", "forecast", stale)
    SqlDocuments(engine, document_namespace).write(
        owner, {"checksum": stale}, references=(declared,)
    )

    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Measure physical statements against the auxiliary reference index."""
        if statement.lower().startswith(
            ("delete from oep_document_links ", "insert into oep_document_links ")
        ):
            statements.append(statement.split()[0].upper())

    counts = []
    event.listen(engine, "before_cursor_execute", capture)
    try:
        for document in (first, second, second):
            statements.clear()
            repository.state["plan"] = document
            repository.save()
            counts.append((statements.count("DELETE"), statements.count("INSERT")))
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert counts == [(0, batches), (0, 1), (0, 0)]
    assert repository.get_plan("plan-a") == first
    assert repository.get_plan("plan-b") == second
    with engine.connect() as connection:
        links = set(
            connection.execute(
                select(
                    LINK_ROWS.c.owner_kind,
                    LINK_ROWS.c.owner_namespace,
                    LINK_ROWS.c.owner_name,
                    LINK_ROWS.c.owner_digest,
                    LINK_ROWS.c.target_hash,
                )
            ).all()
        )
    expected_links = {
        ("value", "", digest(rows), target.index_key())
        for namespace, rows in (
            ("demand", demand),
            ("solar", solar_original),
            ("solar", solar_changed),
        )
        for target in (
            versioned_document(namespace, "forecast", row["forecast_version"]) for row in rows
        )
    }
    expected_links.add(("document", document_namespace, owner, declared.index_key()))
    assert {
        (kind, ns, name or digest, target) for kind, ns, name, digest, target in links
    } == expected_links


@pytest.mark.parametrize("view", ["projection", "context"])
def test_plan_projection_and_context_use_one_read_snapshot(archive, view):
    """Ordinary reads pin the original input across all statements in the archive transaction."""
    repository, engine, _root = archive
    original = plan()
    original["input_snapshot"]["contract_version"] = "bound contract"
    repository.state["plan"] = original
    repository.save()
    if engine.dialect.name != "sqlite":
        engine.update_execution_options(isolation_level="READ COMMITTED")
        with engine.connect() as connection:
            assert connection.get_isolation_level() == "READ COMMITTED"
    if view == "context":
        # A detached context is optional while the verified original remains available.
        with engine.begin() as writer:
            writer.execute(ACTIVATION_CONTEXTS.delete())
            writer.execute(PLAN_CONTEXTS.delete())

    snapshots = []

    def observe_snapshot(connection, _cursor, statement, _parameters, _context, _many):
        """Observe the transaction bound to the actual SQL reads on the selected backend."""
        if statement.lstrip().startswith("SELECT"):
            if connection.dialect.name == "sqlite":
                assert connection.connection.driver_connection.in_transaction
            elif not snapshots:
                assert connection.get_isolation_level() == "REPEATABLE READ"
            snapshots.append(connection.get_transaction())

    event.listen(engine, "before_cursor_execute", observe_snapshot)
    try:
        if view == "projection":
            found = repository.get_plan(
                original["plan_id"],
                fields=("input_snapshot",),
                snapshot_fields=("contract_version",),
            )
        else:
            found = repository.get_context(original["plan_id"])
    finally:
        event.remove(engine, "before_cursor_execute", observe_snapshot)

    assert len(snapshots) >= 3
    assert snapshots[0] is not None
    assert all(snapshot is snapshots[0] for snapshot in snapshots)
    assert found["input_snapshot"]["contract_version"] == "bound contract"


def test_plan_projection_omits_unselected_payloads_and_rechecks_selected_content(archive):
    """Selected leaves stay exact and detached. Fresh corruption fails despite a previous successful read."""
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import digest

    repository, engine, _root = archive
    original = plan()
    original["solar_evidence"] = [{"forecast_version": "a" * 64, "training": list(range(100))}]
    repository.state["plan"] = original
    repository.save()
    options = {
        "fields": ("plan_id", "input_snapshot"),
        "snapshot_fields": ("problem",),
    }
    expected = {
        "plan_id": "plan-a",
        "input_snapshot": {"problem": original["input_snapshot"]["problem"]},
    }
    assert repository.get_plan("missing", **options) is None
    projected = repository.get_plan("plan-a", **options)
    assert projected == expected
    projected["input_snapshot"]["problem"]["limit"] = 999
    assert repository.get_plan("plan-a", **options) == expected
    with engine.begin() as connection:
        connection.execute(
            VALUES.update()
            .where(VALUES.c.digest == digest(original["solar_evidence"]))
            .values(payload=b"not JSON", encoding=0)
        )
    assert repository.get_plan("plan-a", **options) == expected
    with pytest.raises(ValueError):
        repository.get_plan("plan-a")
    with engine.begin() as connection:
        connection.execute(
            VALUES.update().where(VALUES.c.digest == digest(5.0)).values(payload=b"6.0", encoding=0)
        )
    with pytest.raises(ValueError, match="hash mismatch"):
        repository.get_plan("plan-a", **options)


def test_plan_reads_reject_a_valid_record_bound_to_another_identity(archive):
    """A complete or selective read must belong to the requested publication."""
    repository, engine, _root = archive
    original = plan()
    other = {**plan("plan-b"), "strategy": "minimize consumption"}
    for document in (original, other):
        repository.state["plan"] = document
        repository.save()
    assert repository.get_plan("plan-a", fields=("strategy",)) == {"strategy": "minimize cost"}
    assert repository.get_plan("plan-a", fields=()) == {}
    with engine.begin() as connection:
        reference = connection.scalar(
            select(PLANS.c.record_ref).where(PLANS.c.plan_id == plan_key("plan-b"))
        )
        connection.execute(
            PLANS.update().where(PLANS.c.plan_id == plan_key("plan-a")).values(record_ref=reference)
        )
    for fields in (None, ("plan_id", "strategy"), ("strategy",), ()):
        with pytest.raises(ValueError, match="Archived plan identity mismatch"):
            repository.get_plan("plan-a", fields=fields)
    assert repository.get_plan("plan-b") == other


def test_contract_projection_reads_one_query_and_verifies_only_selected_leaves(archive):
    """One bounded query reads contract identity without loading unrelated forecasts on every backend."""
    repository, engine, _root = archive
    original = plan()
    original["input_snapshot"]["contract_version"] = "contract-a"
    repository.state["plan"] = original
    repository.save()
    repository.state["plan"] = plan("legacy", minute="15")
    repository.save()
    statements = []

    def executed(_connection, _cursor, statement, _parameters, _context, _many):
        """Record actual query count without coupling to a backend's SQL syntax."""
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", executed)
    try:
        assert repository.contract_versions(("plan-a", "legacy")) == {
            "plan-a": "contract-a",
            "legacy": None,
        }
    finally:
        event.remove(engine, "before_cursor_execute", executed)
    assert len(statements) == 1
    with engine.begin() as connection:
        from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import digest

        connection.execute(
            VALUES.update()
            .where(VALUES.c.digest == digest("contract-a"))
            .values(payload=b'"altered"', encoding=0)
        )
    with pytest.raises(ValueError, match="hash mismatch"):
        repository.contract_versions(("plan-a",))
    with pytest.raises(ValueError, match="plan missing"):
        repository.contract_versions(("missing",))


def test_full_plan_read_batches_leaves_and_returns_detached_documents(archive):
    """Three nested records need four reads regardless of leaf count and never share mutable results."""
    repository, engine, _root = archive
    original = plan()
    original["input_snapshot"]["problem"].update(
        {f"source_{index}": {"values": [index, index + 0.25]} for index in range(100)}
    )
    repository.state["plan"] = original
    repository.save()
    statements = []

    def executed(_connection, _cursor, statement, _parameters, _context, _many):
        """Count round trips rather than timing a particular database machine."""
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", executed)
    try:
        restored = repository.get_plan("plan-a")
    finally:
        event.remove(engine, "before_cursor_execute", executed)
    assert restored == original
    assert sum(statement.lstrip().startswith("SELECT") for statement in statements) == 4
    if engine.dialect.name == "sqlite":
        assert statements[0] == "BEGIN"
    restored["input_snapshot"]["problem"]["source_0"]["values"].append(999)
    assert repository.get_plan("plan-a") == original


def test_backend_compression_preserves_original_hash_and_shared_blocks(archive):
    """Large unchanged arrays share their original identity despite compressed physical storage on every backend."""
    from hashlib import sha256

    repository, engine, root = archive
    original = plan()
    intervals = [{"start": "2026-10-22T10:00:00Z", "kwh": 0.30000000000000004}] * 300
    original["input_snapshot"]["problem"]["intervals"] = intervals
    repository.state["plan"] = original
    repository.save()
    serialized = json.dumps(intervals, sort_keys=True, separators=(",", ":"), allow_nan=False)
    expected_digest = sha256(serialized.encode()).hexdigest()
    with engine.connect() as connection:
        encoded, encoding = connection.execute(
            select(VALUES.c.payload, VALUES.c.encoding).where(VALUES.c.digest == expected_digest)
        ).one()
        assert encoding == 1
        assert len(encoded) < len(serialized) / 4
    second = {**original, "plan_id": "compressed-second"}
    repository.state["plan"] = second
    repository.save()
    reopened = SqlPlanRepository(root, engine=engine)
    assert reopened.get_plan(original["plan_id"]) == original
    assert reopened.get_plan(second["plan_id"]) == second
    with engine.connect() as connection:
        assert (
            connection.scalar(
                select(func.count()).select_from(VALUES).where(VALUES.c.digest == expected_digest)
            )
            == 1
        )


def test_backend_control_projection_skips_full_plans_and_reuses_shared_blocks(archive, monkeypatch):
    """One indexed query reads original controls across plans without reconstructing solver inputs."""
    repository, engine, _root = archive
    identities = []
    for plan_index, controls in enumerate([None, [], ["sensor.heat"], ["sensor.heat"]]):
        document = plan(f"controls-{plan_index}")
        if controls is not None:
            document["forecast_quality_controlled"] = controls
        repository.state["plan"] = document
        repository.save()
        identities.append(document["plan_id"])

    def reject_full_read(*args):
        """Protect the query path from reintroducing full historical plan reconstruction."""
        pytest.fail("Control projection must not reconstruct full plans")

    monkeypatch.setattr(repository, "_read_record", reject_full_read)
    statements = []

    def record_statement(_connection, _cursor, statement, _parameters, _context, _many):
        """Count actual SQL reads independently of elapsed machine time."""
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        assert repository.controlled_entities([*identities, identities[-1]]) == ["sensor.heat"]
        assert len(statements) == 1
        assert repository.controlled_entities([]) == []
        assert len(statements) == 1
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
    with pytest.raises(ValueError, match="publication evidence unavailable"):
        repository.controlled_entities([*identities, "missing-plan"])


@pytest.mark.parametrize("controls", [None, "sensor.heat", [42]])
def test_backend_control_projection_rejects_invalid_original_types(archive, controls):
    """A present malformed control list fails instead of granting an accuracy score."""
    repository, _engine, _root = archive
    document = plan()
    document["forecast_quality_controlled"] = controls
    repository.state["plan"] = document
    repository.save()
    with pytest.raises(ValueError, match="control list invalid"):
        repository.controlled_entities([document["plan_id"]])


def test_backend_control_projection_rejects_corrupt_leaf(archive):
    """Modified control bytes cannot silently remove exclusions from daily accuracy."""
    repository, engine, _root = archive
    document = plan()
    document["forecast_quality_controlled"] = ["sensor.heat"]
    repository.state["plan"] = document
    repository.save()
    with engine.begin() as connection:
        reference = connection.scalar(
            select(PARTS.c.value_ref)
            .join(PLANS, PLANS.c.record_ref == PARTS.c.owner)
            .where(
                PLANS.c.plan_id == plan_key(document["plan_id"]),
                PARTS.c.field
                == select(PART_FIELDS.c.id)
                .where(PART_FIELDS.c.identity == "forecast_quality_controlled")
                .scalar_subquery(),
            )
        )
        connection.execute(
            VALUES.update().where(VALUES.c.id == reference).values(payload=b"[]", encoding=0)
        )
    with pytest.raises(ValueError, match="control hash mismatch"):
        repository.controlled_entities([document["plan_id"]])


def test_backend_plan_id_is_immutable_and_failed_save_restores_state(archive):
    """Reusing an ID with different content fails without modifying its original bytes or active pointer."""
    repository, engine, root = archive
    first = plan()
    repository.state["plan"] = first
    repository.save()
    repository.state["plan"] = plan(changed_measurement=True)
    repository.state["enabled"] = False
    with pytest.raises(ValueError, match="immutable"):
        repository.save()
    assert repository.state["plan"] == first and repository.state["enabled"] is True
    assert SqlPlanRepository(root, engine=engine).state == repository.state


def _table_counts(connection, tables):
    """Count every selected table in one aggregate query."""
    query = select(*(select(func.count()).select_from(table).scalar_subquery() for table in tables))
    return list(connection.execute(query).one())


def test_backend_transaction_failure_rolls_back_all_content_and_pointer(archive):
    """An error after writing new blocks but before state commit leaves no partial plan or orphaned evidence."""
    from open_energy_planner.storage.adapters.lifecycle.schema import (
        ACTIVATION_CONTEXTS,
        ACTIVATIONS,
        PLAN_CONTEXTS,
    )

    repository, engine, root = archive
    original = plan()
    repository.state["plan"] = original
    repository.save()
    tables = (VALUES, PARTS, PLANS, DOCUMENT_LINKS, PLAN_CONTEXTS, ACTIVATIONS, ACTIVATION_CONTEXTS)
    with engine.connect() as connection:
        counts = _table_counts(connection, tables)
        assert counts[-3:] == [1, 2, 1]

    def fail_state(_connection, _cursor, statement, _parameters, _context, _many):
        """Inject failure at the final state update, after archive inserts have already executed."""
        if statement.lstrip().upper().startswith("UPDATE OEP_ARCHIVE_STATE"):
            raise OSError("fixture disk/server outage")

    event.listen(engine, "before_cursor_execute", fail_state)
    candidate = plan("plan-b", minute="15", changed_measurement=True)
    candidate["forecast_ref"] = "f" * 64
    repository.state["plan"] = candidate
    try:
        with pytest.raises(OSError):
            repository.save()
    finally:
        event.remove(engine, "before_cursor_execute", fail_state)
    assert repository.state["plan"]["plan_id"] == "plan-a"
    with engine.connect() as connection:
        assert counts == _table_counts(connection, tables)
    reopened = SqlPlanRepository(root, engine=engine)
    assert reopened.get_plan("plan-b") is None
    assert reopened.get_plan("plan-a") == original
    assert reopened.state["plan"] == original


def test_control_projection_checks_retained_context_after_full_plan_removal(archive):
    """Mix full and thinned plan identities. Corrupt retained controls must fail closed."""
    from open_energy_planner.storage.adapters.lifecycle.schema import ACTIVATIONS, PLAN_CONTEXTS

    repository, engine, _root = archive
    repository.state["plan"] = {**plan("thinned"), "forecast_quality_controlled": ["sensor.heat"]}
    repository.save()
    repository.state["plan"] = {**plan("current"), "forecast_quality_controlled": ["sensor.ev"]}
    repository.save()
    with engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.update()
            .where(ACTIVATIONS.c.plan_id == plan_key("thinned"))
            .values(plan_id=None)
        )
        connection.execute(PLANS.delete().where(PLANS.c.plan_id == plan_key("thinned")))
    assert repository.get_plan("thinned") is None
    assert repository.controlled_entities(["thinned", "current"]) == ["sensor.ev", "sensor.heat"]

    with engine.begin() as connection:
        connection.execute(
            PLAN_CONTEXTS.update()
            .where(PLAN_CONTEXTS.c.plan_id == plan_key("thinned"))
            .values(controls=b"[]", controls_encoding=0)
        )
    with pytest.raises(ValueError, match="control hash mismatch"):
        repository.controlled_entities(["thinned", "current"])


def test_backend_hard_invalidation_never_resumes_commands_after_failed_commit(archive):
    """A failed revocation flush keeps commands unavailable in memory while preserving the historical plan."""
    repository, engine, _root = archive
    repository.state["plan"] = plan()
    repository.save()

    def fail(_connection, _cursor, statement, _parameters, _context, _many):
        """Fail the final state update, testing the real adapter's rollback and command revocation."""
        if statement.lstrip().upper().startswith("UPDATE OEP_ARCHIVE_STATE"):
            raise OSError("fixture outage")

    repository.invalidate_plan()
    assert repository.state["plan"] is None and repository.pending_invalidation
    event.listen(engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(OSError):
            repository.save()
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    assert repository.state["plan"] is None and repository.pending_invalidation
    assert repository.get_plan("plan-a") == plan()
    repository.save()
    assert repository.state["plan"] is None and not repository.pending_invalidation


def test_backend_history_pages_equal_timestamps_without_duplicates(archive):
    """Case-sensitive IDs and a stable secondary sort paginate equal times without skipping or repeating plans."""
    repository, _engine, _root = archive
    for identity in ("plan-A", "plan-a", "plan-b"):
        repository.state["plan"] = plan(identity)
        repository.save()
    first = repository.list_plans(limit=2)
    second = repository.list_plans(limit=2, before=first[-1]["plan_id"])
    assert [plan_summary["plan_id"] for plan_summary in first + second] == [
        "plan-b",
        "plan-a",
        "plan-A",
    ]
    assert repository.get_plan("unknown") is None
    with pytest.raises(ValueError):
        repository.list_plans(limit=101)
    with pytest.raises(ValueError):
        repository.list_plans(before="unknown")


def test_backend_large_input_and_corrupt_block_detection(archive):
    """Inputs exceeding MariaDB TEXT's 64KiB limit survive exactly. Later corruption is reported rather than hidden."""
    repository, engine, _root = archive
    expected = plan()
    expected["input_snapshot"]["forecast"] = [0.123456789] * 10000
    repository.state["plan"] = expected
    repository.save()
    assert repository.get_plan("plan-a") == expected
    with engine.begin() as connection:
        ref = connection.scalar(
            select(VALUES.c.digest).where(VALUES.c.payload == b'"forecast-unchanged"')
        )
        connection.execute(
            VALUES.update().where(VALUES.c.digest == ref).values(payload=b'"altered"', encoding=0)
        )
    with pytest.raises(ValueError, match="hash mismatch"):
        repository.get_plan("plan-a")


def test_backend_rejects_unknown_schema_without_clearing_content(archive):
    """A future schema is rejected on reopen without resetting the active state or historical rows."""
    repository, engine, root = archive
    repository.state["plan"] = plan()
    repository.save()
    with engine.begin() as connection:
        connection.execute(META.update().values(version=999))
    with pytest.raises(ValueError, match="schema version"):
        SqlPlanRepository(root, engine=engine)
    assert repository.get_plan("plan-a") == plan()


def test_backend_foreign_keys_protect_referenced_input_blocks(archive):
    """Every backend rejects deletion of a still-referenced value, preserving complete plan reconstruction."""
    repository, engine, _root = archive
    repository.state["plan"] = plan()
    repository.save()
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(VALUES.delete())
    assert repository.get_plan("plan-a") == plan()


def test_sqlite_backend_change_rejected_without_replacing_existing_history(tmp_path):
    """Changing the deployment URL cannot silently create an empty server archive in place of local history."""
    repository = SqlPlanRepository(tmp_path)
    repository.state["plan"] = plan()
    repository.save()
    repository.close()
    with pytest.raises(ValueError, match="backend changed"):
        SqlPlanRepository(
            tmp_path,
            database_url="postgresql+psycopg://user:secret@127.0.0.1:1/other",
        )
    reopened = SqlPlanRepository(tmp_path)
    try:
        assert reopened.get_plan("plan-a") == plan()
        assert "secret" not in (tmp_path / "archive-backend.json").read_text()
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("table", "reason"),
    [(META, "Active archive metadata is missing"), (STATE, "Active archive state is missing")],
    ids=["metadata", "state"],
)
def test_owned_archive_does_not_recreate_missing_current_records(archive_location, table, reason):
    """A recorded backend missing current records retains the old binding and immutable plans."""
    url, engine, root = archive_location
    archive_path = root / "archive-backend.json"
    repository = SqlPlanRepository(root, database_url=url)
    try:
        repository.state["plan"] = plan()
        repository.save()
        recorded = archive_path.read_bytes()
        with repository.engine.begin() as connection:
            connection.execute(table.delete())
    finally:
        repository.close()

    with pytest.raises(OSError, match=reason):
        SqlPlanRepository(root, database_url=url)
    assert archive_path.read_bytes() == recorded
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(PLANS)) == 1
        assert connection.scalar(select(func.count()).select_from(table)) == 0


def test_sqlite_abrupt_process_exit_rolls_back_unpublished_candidate(tmp_path):
    """A process exiting after block inserts but before pointer commit reopens with only the previous valid plan."""
    import subprocess
    import sys

    repository = SqlPlanRepository(tmp_path)
    repository.state["plan"] = plan()
    repository.save()
    repository.close()
    script = """
import os, sys
from sqlalchemy import event
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
repository = SqlPlanRepository(sys.argv[1])
def interrupt(connection, cursor, statement, parameters, context, many):
    if statement.lstrip().upper().startswith("UPDATE OEP_ARCHIVE_STATE"):
        os._exit(23)
event.listen(repository.engine, "before_cursor_execute", interrupt)
repository.state["plan"]["plan_id"] = "uncommitted-plan"
repository.save()
"""
    import os
    from pathlib import Path

    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        check=False,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src")},
    )
    assert result.returncode == 23
    restored = SqlPlanRepository(tmp_path)
    try:
        assert restored.state["plan"] == plan()
        assert restored.get_plan("uncommitted-plan") is None
        with restored.engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
    finally:
        restored.close()


def test_sqlite_durable_settings_without_unreleased_json_import(tmp_path):
    """A fresh archive uses durable settings and ignores unreleased JSON state without deleting development files."""
    legacy = {"instance_id": "retained-app-identity", "enabled": False, "plan": plan()}
    path = tmp_path / "demo-state.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    repository = SqlPlanRepository(tmp_path)
    try:
        assert repository.state["instance_id"] != "retained-app-identity"
        assert repository.state["enabled"] is True and repository.state["plan"] is None
        assert repository.list_plans() == [] and json.loads(path.read_text()) == legacy
        with repository.engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
            assert connection.exec_driver_sql("PRAGMA synchronous").scalar() == 2
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        repository.close()


def test_external_failure_is_sanitized_and_never_creates_local_archive(tmp_path):
    """An unreachable server fails startup without exposing a URL password or creating an empty SQLite fallback."""
    with pytest.raises(OSError) as failure:
        SqlPlanRepository(
            tmp_path,
            database_url="postgresql+psycopg://oep:never-log-this@127.0.0.1:1/oep",
        )
    assert "never-log-this" not in str(failure.value)
    assert not (tmp_path / "archive.sqlite3").exists()
