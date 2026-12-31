"""Offline, explicitly destructive target rebuild using portable SQLAlchemy operations."""

import json
from itertools import batched
from uuid import uuid4

from sqlalchemy import func, inspect, select, tuple_
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.storage.adapters.appliance_snapshots import (
    NAMESPACE,
    SNAPSHOT_KINDS,
    is_appliance_snapshot,
    snapshot_json,
    unpack_appliance_snapshots,
)
from open_energy_planner.storage.adapters.payloads import unpack_binary_payload

from .schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENT_METADATA,
    DOCUMENTS,
    FORECAST_BLOCK_LINKS,
    FORECAST_BLOCK_SET_TABLES,
    META,
    PLAN_IDENTITIES,
    PLANS,
    SCHEMA,
    STATE,
)
from .schema_progress import SchemaPhase, report_schema_progress
from .schema_storage import PENDING_STORAGE_RELEASE
from .schema_v2 import MARKER, has_v1_archive_tables
from .schema_v2 import TABLES as LEGACY_ARCHIVE_TABLES
from .schema_v6 import finish_forecast_set_upgrade, verify_forecast_sets
from .schema_versions import (
    APPLIANCE_SNAPSHOT_SCHEMA_VERSION,
    DOCUMENT_LINK_SCHEMA_VERSION,
    ENCODED_ARCHIVE_SCHEMA_VERSION,
    PHASE_ARCHIVE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    prepare_archive_schema,
    read_schema_version,
    validate_archive_columns,
)
from .sqlalchemy import STATE_KEY, SqlPlanRepository

MIGRATION_BATCH_ROWS = 250
SNAPSHOT_VERIFY_BATCH_ROWS = 32
PROBE_ID_LIMIT = 2**31 - 1
TRANSFER_VERSIONS = (
    ENCODED_ARCHIVE_SCHEMA_VERSION,
    PHASE_ARCHIVE_SCHEMA_VERSION,
    DOCUMENT_LINK_SCHEMA_VERSION,
    APPLIANCE_SNAPSHOT_SCHEMA_VERSION,
    SCHEMA_VERSION,
)


def _distinct_databases(source, target):
    """Refuse aliases to the source before deleting target data, including different hosts/users for one database."""
    if source.url.set(password=None) == target.url.set(password=None):
        raise ValueError("Source and target archive are the same database")
    if not inspect(target).has_table(META.name):
        return
    probe = -(uuid4().int % PROBE_ID_LIMIT + 1)
    with target.begin() as connection:
        connection.execute(META.insert().values(id=probe, version=SCHEMA_VERSION))
    try:
        with source.connect() as connection:
            same = connection.scalar(select(META.c.id).where(META.c.id == probe)) is not None
    finally:
        with target.begin() as connection:
            connection.execute(META.delete().where(META.c.id == probe))
    if same:
        raise ValueError("Source and target archive resolve to the same database")


def _batches(connection, table, *, statement=None):
    """Read stable primary-key ordered batches without holding an entire archive in memory."""
    query = select(table) if statement is None else statement
    result = connection.execute(
        query.order_by(*table.primary_key.columns).execution_options(yield_per=MIGRATION_BATCH_ROWS)
    ).mappings()
    try:
        while rows := result.fetchmany(MIGRATION_BATCH_ROWS):
            yield [dict(row) for row in rows]
    finally:
        result.close()


def _copy_tables(original, destination, tables, report):
    """Copy each table in source batches and report the real inserted row count."""
    counts = {}
    copied = 0
    report("copying", 0)
    for table in tables:
        count = 0
        for batch in _batches(original, table):
            destination.execute(table.insert(), batch)
            count += len(batch)
            copied += len(batch)
            report("copying", copied)
        counts[table] = count
    return counts


def _verify_copied_tables(original, destination, counts, report):
    """Check each copied primary key and count independently of database sort order."""
    checked = 0
    report("verifying", 0)
    for table, copied in counts.items():
        keys = tuple(table.primary_key.columns)
        verified = 0
        batches = _batches(original, table)
        try:
            for batch in batches:
                expected = {tuple(row[key.name] for key in keys): row for row in batch}
                rows = destination.execute(
                    select(table).where(tuple_(*keys).in_(expected))
                ).mappings()
                actual = {tuple(row[key.name] for key in keys): dict(row) for row in rows}
                if expected != actual:
                    raise ValueError("Migrated archive content verification failed")
                verified += len(batch)
                checked += len(batch)
                report("verifying", checked)
        finally:
            batches.close()
        if (
            verified != copied
            or destination.scalar(select(func.count()).select_from(table)) != verified
        ):
            raise ValueError("Migrated archive row count verification failed")


def _total_rows(connection, tables):
    """Count every table in one query for streaming progress totals."""
    if not tables:
        return 0
    probes = [select(func.count()).select_from(table).scalar_subquery() for table in tables]
    return sum(connection.execute(select(*probes)).one())


def _copy_and_verify(original, destination, tables, progress=None):
    """Copy and verify the same table set inside the existing destination transaction."""
    total = _total_rows(original, tables) if progress else 0

    def report(phase, done):
        """Publish the tracked row count only when a caller wants progress."""
        if progress:
            progress(phase, done, total)

    counts = _copy_tables(original, destination, tables, report)
    _verify_copied_tables(original, destination, counts, report)
    return {table.name: count for table, count in counts.items()}


def _verify_original_plans(source):
    """Verify each original record from its catalogue reference without initializing the source."""
    statement = select(PLAN_IDENTITIES.c.plan_id, PLANS.c.record_ref).select_from(
        PLANS.outerjoin(PLAN_IDENTITIES)
    )
    # The MySQL and MariaDB streaming catalogue cursor owns its connection until exhausted.
    with source.connect() as catalogue, source.connect() as records:
        for batch in _batches(catalogue, PLANS, statement=statement):
            for row in batch:
                if row["plan_id"] is None:
                    raise ValueError("Archived plan identity missing")
                try:
                    SqlPlanRepository._read_referenced_plan(
                        records, row["plan_id"], row["record_ref"]
                    )
                except SQLAlchemyError:
                    raise OSError("Archive read failed") from None


class SourceArchiveNeedsUpgrade(ValueError):
    """The retained source must be restored and upgraded before another transfer."""


def validate_transfer_destination(connection):
    """Refuse an incompatible archive before confirming or performing replacement."""
    tables = set(inspect(connection).get_table_names())
    if tables & {MARKER, PENDING_STORAGE_RELEASE}:
        raise OSError("Complete the destination archive update before replacing it")
    version = read_schema_version(connection) if META.name in tables else None
    validate_archive_columns(connection, tables)
    if version is not None and version not in TRANSFER_VERSIONS:
        raise ValueError("Unsupported destination archive schema")
    return bool(tables & SCHEMA.tables.keys())


def _validate_transfer_source(connection, tables):
    """Identify a released older schema before checking the current table inventory."""
    version = read_schema_version(connection) if META.name in tables else None
    if version == 1 and has_v1_archive_tables(tables):
        raise SourceArchiveNeedsUpgrade("Restore the previous database so OEP can upgrade it")
    inventory = (
        LEGACY_ARCHIVE_TABLES
        if version in TRANSFER_VERSIONS and version != SCHEMA_VERSION
        else SCHEMA.sorted_tables
    )
    if not {table.name for table in inventory} <= tables:
        raise ValueError("Source archive schema is incomplete")
    if version not in TRANSFER_VERSIONS:
        raise ValueError("Unsupported source archive schema")
    validate_archive_columns(connection, tables)
    return version


def _transferred_version_rows():
    """Identify extra rows created only by the appliance conversion."""
    prefix = DOCUMENTS.c.name.startswith
    kinds = tuple(SNAPSHOT_KINDS.values())
    return (DOCUMENTS.c.namespace == NAMESPACE) & (prefix(kinds[0] + "-") | prefix(kinds[1] + "-"))


def _read_transferred_rows(destination, table, batch):
    """Match the original primary keys without counting converted version rows."""
    key = next(iter(table.primary_key.columns))
    identities = [row[key.name] for row in batch]
    return {
        row[key.name]: dict(row)
        for row in destination.execute(select(table).where(key.in_(identities))).mappings()
    }


def _decode_transferred_snapshots(destination, batch, actual):
    """Decode each referenced version once per bounded reconstruction batch."""
    payloads = {}
    for row in batch:
        if is_appliance_snapshot(row["namespace"], row["name"]) and row["id"] in actual:
            restored = actual[row["id"]]
            payloads[row["id"]] = unpack_binary_payload(restored["encoding"], restored["payload"])
    return unpack_appliance_snapshots(destination, payloads)


def _verify_transferred_row(original, restored, snapshot):
    """Compare a transferred row after decoding any converted snapshot."""
    if restored is None:
        raise ValueError("Migrated archive content verification failed")
    if snapshot is not None:
        source = json.loads(unpack_binary_payload(original["encoding"], original["payload"]))
        if snapshot_json(snapshot) != snapshot_json(source):
            raise ValueError("Migrated appliance snapshot verification failed")
        restored.update(encoding=original["encoding"], payload=original["payload"])
    if original != restored:
        raise ValueError("Migrated archive content verification failed")


def _verify_transferred_page(destination, table, batch):
    """Verify a source page without expanding every snapshot at once."""
    key = next(iter(table.primary_key.columns)).name
    actual = _read_transferred_rows(destination, table, batch)
    for group in batched(batch, SNAPSHOT_VERIFY_BATCH_ROWS):
        snapshots = (
            _decode_transferred_snapshots(destination, group, actual) if table is DOCUMENTS else {}
        )
        for row in group:
            identity = row[key]
            _verify_transferred_row(row, actual.get(identity), snapshots.get(identity))


def _verify_transferred_documents(original, destination):
    """Verify unchanged rows and reconstruct converted appliance snapshots for recovery."""
    versions = select(DOCUMENTS.c.id).where(_transferred_version_rows())
    for table in (DOCUMENTS, DOCUMENT_METADATA):
        for batch in _batches(original, table):
            _verify_transferred_page(destination, table, batch)
        column = next(iter(table.primary_key.columns))
        copied = destination.scalar(
            select(func.count()).select_from(table).where(column.not_in(versions))
        )
        if copied != original.scalar(select(func.count()).select_from(table)):
            raise ValueError("Migrated archive row count verification failed")


def resume_pending_transfer(source, target):
    """Prove a pending SQLite destination still matches the retained transfer source."""
    if target.dialect.name != "sqlite":
        return False
    with target.begin() as destination:
        if not inspect(destination).has_table(PENDING_STORAGE_RELEASE):
            return False
        with source.connect() as original:
            version = _validate_transfer_source(original, set(inspect(original).get_table_names()))
            destination_version = read_schema_version(destination)
            if version > APPLIANCE_SNAPSHOT_SCHEMA_VERSION or destination_version not in {
                APPLIANCE_SNAPSHOT_SCHEMA_VERSION,
                SCHEMA_VERSION,
            }:
                raise OSError("Complete the destination archive update before replacing it")
            if destination_version == APPLIANCE_SNAPSHOT_SCHEMA_VERSION:
                prepare_archive_schema(destination, required=True)
            _verify_pending_transfer(original, destination, version)
    return True


def _verify_pending_transfer(original, destination, version):
    """Compare the original rows and reconstruct the relationships changed by conversion."""
    report_schema_progress(SchemaPhase.VERIFYING)
    converted = {META, *FORECAST_BLOCK_SET_TABLES}
    has_legacy_snapshots = version < APPLIANCE_SNAPSHOT_SCHEMA_VERSION
    if has_legacy_snapshots:
        converted.update(
            (
                DOCUMENT_LINKS,
                DOCUMENT_LINK_OWNERS,
                DOCUMENT_LINK_TARGETS,
                DOCUMENTS,
                DOCUMENT_METADATA,
            )
        )
    counts = {
        table: original.scalar(select(func.count()).select_from(table))
        for table in SCHEMA.sorted_tables
        if table not in converted
    }
    _verify_copied_tables(original, destination, counts, lambda *_: None)
    if has_legacy_snapshots:
        _verify_transferred_documents(original, destination)
    verify_forecast_sets(original, destination)


def migrate_archive(source, target, *, overwrite_target=False, progress=None):
    """Rebuild only OEP archive tables, copy/verify every row, and retain the source unchanged.

    The app must be stopped: no source writers, planner or UI can run during this
    maintenance operation. Target DDL commits before the copy on every backend.
    Failure can leave the target empty, but it is never activated by this function.
    Unrelated target tables are not deleted. Explicit permission is mandatory.
    A compatible encoded source is copied and verified in its original form.
    The destination advances to the current version before the copy commits.

    Returns:
        Copied row counts keyed by table name, after exact verification and commit.

    Raises:
        ValueError: Permission, source schema/content, alias or verification is invalid.
        TypeError: The source application state is not an object.
        OSError: A database operation fails. The source remains available for recovery.
    """
    if overwrite_target is not True:
        raise ValueError("Migration requires explicit target-overwrite permission")
    try:
        source_tables = set(inspect(source).get_table_names())
        with source.connect() as connection:
            source_version = _validate_transfer_source(connection, source_tables)
            state_row = connection.execute(
                select(STATE.c.payload, STATE.c.encoding).where(STATE.c.id == STATE_KEY)
            ).first()
            if state_row is None:
                raise ValueError("Source archive has no application state")
            if not isinstance(
                json.loads(unpack_binary_payload(state_row.encoding, state_row.payload)), dict
            ):
                raise TypeError("Source archive application state must be an object")
        with target.connect() as connection:
            validate_transfer_destination(connection)
        _distinct_databases(source, target)
        # Check original content before destructive target DDL. Never optimize or repair it.
        _verify_original_plans(source)
        FORECAST_BLOCK_LINKS.drop(target, checkfirst=True)
        SCHEMA.drop_all(target)
        SCHEMA.create_all(target)
        tables = SCHEMA.sorted_tables
        if source_version != SCHEMA_VERSION:
            FORECAST_BLOCK_LINKS.create(target)
            tables = LEGACY_ARCHIVE_TABLES
        with source.connect() as original, target.begin() as destination:
            counts = _copy_and_verify(original, destination, tables, progress)
            if source_version != SCHEMA_VERSION:
                prepare_archive_schema(destination, required=True)
        finish_forecast_set_upgrade(target)
        return counts
    except SQLAlchemyError:
        raise OSError(
            "Archive migration failed. Source retained and target not activated"
        ) from None
