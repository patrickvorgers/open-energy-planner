"""Upgrade the exact released archive graph through normal application startup."""

import base64
import gzip
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, inspect, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle import schema_storage
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTUALS,
    FORECAST_BLOCKS,
    PAIRS,
    PRICE_VERSIONS,
)
from open_energy_planner.storage.adapters.lifecycle.schema_progress import (
    SCHEMA_CONVERSION,
    SCHEMA_PROGRESS,
    SchemaPhase,
)
from open_energy_planner.storage.adapters.lifecycle.schema_v2 import _legacy_text
from open_energy_planner.storage.adapters.lifecycle.schema_versions import (
    SCHEMA_VERSION,
    read_schema_version,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
    canonical,
    digest,
)
from open_energy_planner.storage.adapters.payloads import (
    PayloadEncoding,
    unpack_binary_payload,
)
from tests.database.contracts.test_plan_archive_backends import archive_location
from tests.database.support.archive_schema_v1 import SCHEMA as LEGACY

__all__ = ["archive_location"]

BLOCKS = [(18, b"[0]"), (27, b'["' + b"x" * 2048 + b'"]')]
DOCUMENT = {"name": "café " * 2048}
TIMES = ("2026-10-25T02:45:00+02:00", "2026-10-25T02:45:00+01:00")
VERSIONS = ("a" * 64, "version-" + "é" * 11 + "x")
APPLIANCE = {"devices": {"sensor.washer": {"shiftable": False}}, "tasks": {}}
PLAN = {"plan_id": "original-plan", "generated_at": TIMES[0], "input_snapshot": {"mode": "legacy"}}


def _legacy_document():
    """Build the released gzip envelope independently of the converter."""
    compressed = gzip.compress(canonical(DOCUMENT).encode(), compresslevel=1, mtime=0)
    return "oep:gzip:1:" + base64.b64encode(compressed).decode("ascii")


def _insert(connection, table, **row):
    """Populate the released physical schema without invoking newer adapters."""
    connection.execute(LEGACY.tables[f"oep_{table}"].insert().values(**row))


def _seed(connection):
    """Retain a nested plan, legacy compressed JSON, and both local winter-time quarters."""
    LEGACY.create_all(connection)
    _insert(connection, "archive_meta", id=1, version=1)
    _insert(
        connection,
        "documents",
        id=1,
        namespace="demand",
        name="original.json",
        payload=_legacy_document(),
    )
    _insert(
        connection,
        "documents",
        id=2,
        namespace="planning",
        name="appliance-state.json",
        payload=canonical(APPLIANCE),
    )
    for identifier, original in BLOCKS:
        payload = original if identifier == 18 else gzip.compress(original)
        _insert(
            connection,
            "forecast_blocks",
            id=identifier,
            digest=sha256(original).hexdigest(),
            payload=payload,
        )
    _insert(connection, "archive_records", id=1, digest=digest(PLAN))
    _insert(connection, "archive_records", id=2, digest=digest(PLAN["input_snapshot"]))
    for identifier, (owner, key, value) in enumerate(
        (
            (1, "plan_id", PLAN["plan_id"]),
            (1, "generated_at", PLAN["generated_at"]),
            (2, "mode", "legacy"),
        ),
        start=1,
    ):
        _insert(
            connection,
            "archive_values",
            id=identifier,
            digest=digest(value),
            payload=canonical(value),
        )
        _insert(connection, "archive_parts", owner=owner, field=key, value_ref=identifier)
    _insert(connection, "archive_parts", owner=1, field="input_snapshot", record_ref=2)
    _insert(connection, "plan_identities", id=1, plan_id=PLAN["plan_id"])
    _insert(
        connection,
        "archive_plans",
        plan_id=1,
        record_ref=1,
        generated_at=TIMES[0],
        strategy="test",
        solution_status="optimal",
    )
    for instant, version in zip(TIMES, VERSIONS, strict=True):
        _insert(connection, "price_actuals", area="NL", target=instant, price=0.25, version=version)
        _insert(
            connection,
            "price_pairs",
            area="NL",
            bucket=1,
            target=instant,
            cohort=instant,
            primary_price=0.12345678912345678,
            alternative_price=0.30,
            primary_version=version,
            alternative_version=VERSIONS[0],
        )

    older = datetime(2026, 9, 1, tzinfo=UTC)
    connection.execute(
        LEGACY.tables["oep_price_pairs"].insert(),
        [
            {
                "area": "NL",
                "bucket": 1,
                "target": (older + timedelta(hours=index)).isoformat(),
                "cohort": older.isoformat(),
                "primary_price": 0.12345678912345678,
                "alternative_price": 0.3,
                "primary_version": VERSIONS[0],
                "alternative_version": VERSIONS[1],
            }
            for index in range(129)
        ],
    )


@pytest.mark.parametrize("interrupt", [None, SchemaPhase.VERIFYING, SchemaPhase.INDEXING])
def test_forecast_schema_upgrade_adds_encoding_and_retains_block_bytes(archive_location, interrupt):
    """Verify physical compaction, exact logical data and safe retry on all four backends."""
    _, engine, root = archive_location
    with engine.begin() as connection:
        _seed(connection)

    if interrupt:

        def stop_conversion(phase, done, _total):
            """Interrupt before replacing the old archive, after some rows have been verified."""
            if phase == interrupt and (done or phase == SchemaPhase.INDEXING):
                raise RuntimeError("interrupted conversion")

        token = SCHEMA_PROGRESS.set(stop_conversion)
        try:
            with pytest.raises(RuntimeError, match="interrupted conversion"):
                SqlPlanRepository(root, engine=engine)
        finally:
            SCHEMA_PROGRESS.reset(token)
        with engine.connect() as connection:
            switched = interrupt == SchemaPhase.INDEXING and connection.dialect.name in {
                "mysql",
                "mariadb",
            }
            assert read_schema_version(connection) == (2 if switched else 1)
            if not switched:
                legacy_documents = LEGACY.tables["oep_documents"]
                assert (
                    connection.scalar(
                        select(legacy_documents.c.payload).where(legacy_documents.c.id == 1)
                    )
                    == _legacy_document()
                )

    steps = set()

    def record_step(*_):
        """Capture the ordered steps announced by the real upgrade."""
        if conversion := SCHEMA_CONVERSION.get():
            steps.add((conversion.step, conversion.total))

    token = SCHEMA_PROGRESS.set(record_step)
    try:
        with closing(SqlPlanRepository(root, engine=engine)):
            pass
    finally:
        SCHEMA_PROGRESS.reset(token)
    already_switched = interrupt == SchemaPhase.INDEXING and engine.dialect.name in {
        "mariadb",
        "mysql",
    }
    assert steps == (
        {(1, 3), (2, 3), (3, 3)} if already_switched else {(1, 4), (2, 4), (3, 4), (4, 4)}
    )
    for _ in range(2):
        with closing(SqlPlanRepository(root, engine=engine)) as repository:
            assert repository.get_plan(PLAN["plan_id"]) == PLAN
            assert repository.get_plan(PLAN["plan_id"], fields=("plan_id",)) == {
                "plan_id": PLAN["plan_id"]
            }
            assert SqlDocuments(engine, "demand").read("original.json") == DOCUMENT
            assert SqlDocuments(engine, "planning").read("appliance-state.json") == APPLIANCE

        with engine.connect() as connection:
            assert read_schema_version(connection) == SCHEMA_VERSION
            assert all(
                not name.startswith("oep_v2_") for name in inspect(connection).get_table_names()
            )
            rows = connection.execute(select(FORECAST_BLOCKS).order_by(FORECAST_BLOCKS.c.id)).all()
            assert [
                (row.id, unpack_binary_payload(row.encoding, row.payload)) for row in rows
            ] == BLOCKS
            assert [row.encoding for row in rows] == [PayloadEncoding.RAW, PayloadEncoding.ZLIB]
            assert connection.execute(
                select(ACTUALS.c.target, PRICE_VERSIONS.c.identity)
                .select_from(ACTUALS.join(PRICE_VERSIONS))
                .order_by(ACTUALS.c.target)
            ).all() == [
                ("2026-10-25T00:45:00+00:00", VERSIONS[0]),
                ("2026-10-25T01:45:00+00:00", VERSIONS[1]),
            ]
            assert connection.scalar(select(func.count()).select_from(PAIRS)) == 131
            assert connection.scalar(select(func.min(PAIRS.c.primary_price))) == 0.12345678912345678
            if connection.dialect.name == "sqlite":
                assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []


@pytest.mark.parametrize("failure", ["conversion-space", "release-space", "vacuum"])
def test_sqlite_storage_release_resumes_after_interruption(tmp_path, monkeypatch, failure):
    """Retry only the outstanding upgrade work and make physical file space available."""
    engine = archive_engine(tmp_path)
    path = tmp_path / "archive.sqlite3"

    try:
        with engine.begin() as connection:
            _seed(connection)
            _insert(
                connection,
                "documents",
                id=3,
                namespace="demand",
                name="large.json",
                payload=canonical("a" * 800_000),
            )
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()
        phases = []
        interrupted = {"value": True}
        space_failure_phase = {
            "conversion-space": SchemaPhase.PREPARING,
            "release-space": SchemaPhase.RELEASING,
        }.get(failure)
        token = SCHEMA_PROGRESS.set(lambda phase, *_counts: phases.append(phase))

        def free_space(_path):
            if interrupted["value"] and space_failure_phase in phases:
                return SimpleNamespace(free=0)
            return SimpleNamespace(free=10**12)

        def stop_vacuum(_connection, _cursor, statement, *_args):
            if interrupted["value"] and failure == "vacuum" and statement == "VACUUM":
                raise OSError("Interrupted VACUUM")

        monkeypatch.setattr(schema_storage, "disk_usage", free_space)
        event.listen(engine, "before_cursor_execute", stop_vacuum)
        try:
            with pytest.raises(OSError, match="Insufficient free space|Interrupted VACUUM"):
                SqlPlanRepository(tmp_path, engine=engine)
            with engine.connect() as connection:
                switched = failure != "conversion-space"
                assert read_schema_version(connection) == (SCHEMA_VERSION if switched else 1)
                assert inspect(connection).has_table("oep_schema_storage_release") == switched
                assert connection.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"

            interrupted["value"] = False
            before = path.stat().st_size
            phases.clear()
            with closing(SqlPlanRepository(tmp_path, engine=engine)):
                assert SqlDocuments(engine, "demand").read("large.json") == "a" * 800_000
            assert path.stat().st_size < before
            assert (SchemaPhase.CONVERTING in phases) == (not switched)
            assert phases[-1] == SchemaPhase.RELEASING
            phases.clear()
            with closing(SqlPlanRepository(tmp_path, engine=engine)):
                assert phases == []
            with engine.connect() as connection:
                assert not inspect(connection).has_table("oep_schema_storage_release")
                assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        finally:
            SCHEMA_PROGRESS.reset(token)
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind", ["base64", "version", "truncated", "checksum", "trailing"])
def test_legacy_envelope_rejects_corruption_without_showing_content(kind):
    """The one-way converter still validates historical gzip envelopes before data moves."""
    compressed = gzip.compress(b'{"private-marker":"private-retained-value"}')
    if kind == "truncated":
        compressed = compressed[:-3]
    elif kind == "checksum":
        compressed = compressed[:-8] + b"badcrc!!"
    elif kind == "trailing":
        compressed += gzip.compress(b"second member")
    encoded = "oep:gzip:1:" + base64.b64encode(compressed).decode("ascii")
    if kind == "base64":
        encoded += "private-retained-value!"
    elif kind == "version":
        encoded = encoded.replace("gzip:1:", "gzip:2:")
    with pytest.raises(
        ValueError, match="^Invalid compressed schema-1 archive document$"
    ) as caught:
        _legacy_text(encoded)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
