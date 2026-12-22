"""Own the active database version and the conversion path between released schemas."""

from collections.abc import Callable

from sqlalchemy import false, inspect, literal, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from .schema import META, SCHEMA
from .schema_progress import SchemaPhase, report_schema_progress
from .schema_storage import prepare_storage_release
from .schema_v2 import MARKER, convert_v1_archive, finish_compact_upgrade

ENCODED_ARCHIVE_SCHEMA_VERSION = 2
SCHEMA_VERSION = 3
SCHEMA_META_ID = 1


def _retain_phase_compatible_archive(connection):
    """Keep immutable settings bytes. Missing wiring is interpreted by the installation reader."""
    validate_archive_columns(connection, set(inspect(connection).get_table_names()))


# Keys are source versions. A function advances exactly one version.
SCHEMA_CONVERSIONS: dict[int, Callable[[Connection], None]] = {
    1: convert_v1_archive,
    ENCODED_ARCHIVE_SCHEMA_VERSION: _retain_phase_compatible_archive,
}


def read_schema_version(connection):
    """Read the singleton independently of other probe rows in the metadata table."""
    return connection.scalar(select(META.c.version).where(META.c.id == SCHEMA_META_ID))


def _create_baseline(connection, existing_tables, required):
    """Permit creating a schema only when no application data requires an explicit conversion."""
    tables = [table for table in SCHEMA.tables.values() if table.name in existing_tables]
    populated = False
    if tables:
        probes = [select(literal(1)).select_from(table).exists() for table in tables]
        populated = any(connection.execute(select(*probes)).one())
    if required or populated:
        raise OSError("Active archive metadata is missing. Restore it before starting")
    SCHEMA.create_all(connection)
    connection.execute(META.insert().values(id=SCHEMA_META_ID, version=SCHEMA_VERSION))


def _apply_conversions(connection, version):
    """Validate the entire path first and advance metadata only after each conversion returns."""
    if (
        type(version) is not int
        or not 0 < version < SCHEMA_VERSION
        or any(source not in SCHEMA_CONVERSIONS for source in range(version, SCHEMA_VERSION))
    ):
        raise ValueError(
            "Unsupported archive schema version. Prepare the archive before starting this build"
        )
    report_schema_progress(SchemaPhase.PREPARING)
    if (
        connection.dialect.name == "sqlite"
        and not connection.connection.driver_connection.in_transaction
    ):
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    if version == 1:
        prepare_storage_release(connection)
    for source in range(version, SCHEMA_VERSION):
        SCHEMA_CONVERSIONS[source](connection)
        connection.execute(
            META.update().where(META.c.id == SCHEMA_META_ID).values(version=source + 1)
        )


def validate_archive_columns(connection, existing_tables):
    """Check that present archive tables resolve every declared column without reading rows."""
    checks = [
        select(table).where(false()).exists()
        for table in SCHEMA.tables.values()
        if table.name in existing_tables
    ]
    if checks:
        try:
            connection.execute(select(*checks)).close()
        except SQLAlchemyError:
            raise OSError("Archive tables do not match the active schema") from None


def prepare_archive_schema(connection, *, required):
    """Validate an existing archive or initialize an empty one in the caller's transaction."""
    existing_tables = set(inspect(connection).get_table_names())
    version = read_schema_version(connection) if META.name in existing_tables else None
    if version is None:
        validate_archive_columns(connection, existing_tables)
        _create_baseline(connection, existing_tables, required)
        return
    if version != SCHEMA_VERSION:
        _apply_conversions(connection, version)
        existing_tables = set(inspect(connection).get_table_names())
    if not SCHEMA.tables.keys() <= existing_tables:
        raise OSError("Active archive schema is incomplete. Restore it before starting")
    validate_archive_columns(connection, existing_tables)
    if MARKER in existing_tables:
        finish_compact_upgrade(connection)
