"""Offline, explicitly destructive target rebuild using portable SQLAlchemy operations."""

import json
from uuid import uuid4

from sqlalchemy import func, inspect, select, tuple_
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.storage.adapters.payloads import unpack_binary_payload

from .schema import META, PLAN_IDENTITIES, PLANS, SCHEMA, STATE
from .schema_v2 import has_v1_archive_tables
from .schema_versions import (
    ENCODED_ARCHIVE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    read_schema_version,
    validate_archive_columns,
)
from .sqlalchemy import STATE_KEY, SqlPlanRepository

MIGRATION_BATCH_ROWS = 250
PROBE_ID_LIMIT = 2**31 - 1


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
    version = read_schema_version(connection) if META.name in tables else None
    validate_archive_columns(connection, tables)
    if version not in (None, ENCODED_ARCHIVE_SCHEMA_VERSION, SCHEMA_VERSION):
        raise ValueError("Unsupported destination archive schema")
    return bool(tables & SCHEMA.tables.keys())


def _validate_transfer_source(connection, tables, *, allow_encoded_source):
    """Identify a released older schema before checking the current table inventory."""
    version = read_schema_version(connection) if META.name in tables else None
    if version == 1 and has_v1_archive_tables(tables):
        raise SourceArchiveNeedsUpgrade("Restore the previous database so OEP can upgrade it")
    if not SCHEMA.tables.keys() <= tables:
        raise ValueError("Source archive schema is incomplete")
    if version not in (ENCODED_ARCHIVE_SCHEMA_VERSION, SCHEMA_VERSION):
        raise ValueError("Unsupported source archive schema")
    validate_archive_columns(connection, tables)
    if version == ENCODED_ARCHIVE_SCHEMA_VERSION and allow_encoded_source is not True:
        raise SourceArchiveNeedsUpgrade("Restore the previous database so OEP can upgrade it")


def migrate_archive(
    source, target, *, overwrite_target=False, progress=None, allow_encoded_source=False
):
    """Rebuild only OEP archive tables, copy/verify every row, and retain the source unchanged.

    The app must be stopped: no source writers, planner or UI can run during this
    maintenance operation. Target DDL commits before the copy on every backend.
    Failure can leave the target empty, but it is never activated by this function.
    Unrelated target tables are not deleted. Explicit permission is mandatory.
    The startup caller may copy the compatible encoded archive version when it
    will run the registered upgrade before publishing the destination binding.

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
            _validate_transfer_source(
                connection, source_tables, allow_encoded_source=allow_encoded_source
            )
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
        SCHEMA.drop_all(target)
        SCHEMA.create_all(target)
        with source.connect() as original, target.begin() as destination:
            counts = _copy_and_verify(original, destination, SCHEMA.sorted_tables, progress)
        return counts
    except SQLAlchemyError:
        raise OSError(
            "Archive migration failed. Source retained and target not activated"
        ) from None
