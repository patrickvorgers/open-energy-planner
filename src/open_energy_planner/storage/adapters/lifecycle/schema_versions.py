"""Own the active database version and the conversion path between released schemas."""

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import false, inspect, literal, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from .schema import FORECAST_BLOCK_LINKS, META, SCHEMA
from .schema_progress import (
    SCHEMA_CONVERSION,
    ConversionProgress,
    SchemaPhase,
    report_schema_progress,
)
from .schema_storage import prepare_storage_release
from .schema_v2 import MARKER, convert_v1_archive, finish_compact_upgrade
from .schema_v4 import convert_document_links
from .schema_v5 import convert_appliance_snapshots
from .schema_v6 import IMPLICIT_DDL_COMMIT, convert_forecast_sets, create_forecast_set_tables

ENCODED_ARCHIVE_SCHEMA_VERSION = 2
PHASE_ARCHIVE_SCHEMA_VERSION = 3
DOCUMENT_LINK_SCHEMA_VERSION = 4
APPLIANCE_SNAPSHOT_SCHEMA_VERSION = 5
SCHEMA_VERSION = 6
SCHEMA_META_ID = 1


class UnsupportedSchemaVersion(ValueError):
    """The archive uses a schema version that this build cannot convert."""

    def __init__(self, version, supported=None):
        """Retain the found version and the schema version this build supports."""
        self.version = version
        self.supported = SCHEMA_VERSION if supported is None else supported
        super().__init__(
            f"Unsupported archive schema version {version}. "
            f"This build supports schema version {self.supported}. "
            "Prepare the archive before starting this build"
        )


def _retain_phase_compatible_archive(connection):
    """Keep immutable settings bytes. Missing wiring is interpreted by the installation reader."""
    validate_archive_columns(connection, set(inspect(connection).get_table_names()))


@dataclass(frozen=True)
class SchemaConversion:
    """An ordered conversion and its user-facing progress name."""

    apply: Callable[[Connection], None]
    label: str


# Keys are source versions. A function advances exactly one version.
SCHEMA_CONVERSIONS = {
    1: SchemaConversion(convert_v1_archive, "Compact the archive"),
    ENCODED_ARCHIVE_SCHEMA_VERSION: SchemaConversion(
        _retain_phase_compatible_archive, "Check installation compatibility"
    ),
    PHASE_ARCHIVE_SCHEMA_VERSION: SchemaConversion(
        convert_document_links, "Update archive references"
    ),
    DOCUMENT_LINK_SCHEMA_VERSION: SchemaConversion(
        convert_appliance_snapshots, "Split appliance snapshots"
    ),
    APPLIANCE_SNAPSHOT_SCHEMA_VERSION: SchemaConversion(
        convert_forecast_sets, "Share forecast block sets"
    ),
}


def read_schema_version(connection):
    """Read the singleton independently of other probe rows in the metadata table."""
    return connection.scalar(select(META.c.version).where(META.c.id == SCHEMA_META_ID))


def _create_baseline(connection, existing_tables, required):
    """Permit creating a schema only when no application data requires an explicit conversion."""
    tables = [
        table
        for table in (*SCHEMA.tables.values(), FORECAST_BLOCK_LINKS)
        if table.name in existing_tables
    ]
    populated = False
    if tables:
        probes = [select(literal(1)).select_from(table).exists() for table in tables]
        populated = any(connection.execute(select(*probes)).one())
    if required or populated:
        raise OSError("Active archive metadata is missing. Restore it before starting")
    SCHEMA.create_all(connection)
    connection.execute(META.insert().values(id=SCHEMA_META_ID, version=SCHEMA_VERSION))


def _conversion_path(version):
    """Reject unsupported markers before issuing any archive writes."""
    if (
        type(version) is not int
        or not 0 < version < SCHEMA_VERSION
        or any(source not in SCHEMA_CONVERSIONS for source in range(version, SCHEMA_VERSION))
    ):
        raise UnsupportedSchemaVersion(version)
    return range(version, SCHEMA_VERSION)


def _prepare_conversion_storage(connection, version):
    """Start SQLite DDL atomically and reserve MySQL-family tables before conversion writes."""
    report_schema_progress(SchemaPhase.PREPARING)
    if (
        connection.dialect.name == "sqlite"
        and not connection.connection.driver_connection.in_transaction
    ):
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    if version == 1:
        prepare_storage_release(connection)
    if version != 1 and connection.dialect.name in IMPLICIT_DDL_COMMIT:
        create_forecast_set_tables(connection)


def _apply_conversions(connection, version):
    """Advance metadata only after each step in the validated path returns."""
    path = _conversion_path(version)
    _prepare_conversion_storage(connection, version)
    for step, source in enumerate(path, 1):
        conversion = SCHEMA_CONVERSIONS[source]
        token = SCHEMA_CONVERSION.set(
            ConversionProgress(step, SCHEMA_VERSION - version, conversion.label)
        )
        try:
            report_schema_progress(SchemaPhase.CONVERTING)
            conversion.apply(connection)
            connection.execute(
                META.update().where(META.c.id == SCHEMA_META_ID).values(version=source + 1)
            )
        finally:
            SCHEMA_CONVERSION.reset(token)


def validate_archive_columns(connection, existing_tables):
    """Check that present archive tables resolve every declared column without reading rows."""
    checks = [
        select(table).where(false()).exists()
        for table in (*SCHEMA.tables.values(), FORECAST_BLOCK_LINKS)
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
    if version != SCHEMA_VERSION or MARKER in existing_tables:
        report_schema_progress(SchemaPhase.SAVING)
