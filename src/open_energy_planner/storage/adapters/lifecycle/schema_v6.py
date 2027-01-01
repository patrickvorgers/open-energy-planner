"""Convert forecast ownership without rewriting manifests or forecast blocks."""

from itertools import groupby

from sqlalchemy import func, inspect, select

from ..forecast_ownership import block_ownership, intern_block_sets
from .archive_ids import ARCHIVE_ID_BATCH
from .schema import DOCUMENT_FORECAST_BLOCK_SETS as OWNERS
from .schema import FORECAST_BLOCK_LINKS as LEGACY_LINKS
from .schema import FORECAST_BLOCK_SET_TABLES
from .schema_progress import SchemaPhase, report_schema_progress
from .schema_storage import prepare_storage_release

IMPLICIT_DDL_COMMIT = {"mysql", "mariadb"}


def create_forecast_set_tables(connection):
    """Prepare empty tables before conversion DML on engines that auto-commit DDL."""
    for table in FORECAST_BLOCK_SET_TABLES:
        table.create(connection, checkfirst=True)


def _legacy_ownership_pages(connection):
    """Read bounded, complete owner sets in primary-key order."""
    links = LEGACY_LINKS.c
    cursor = 0
    while ids := connection.scalars(
        select(links.document_id)
        .where(links.document_id > cursor)
        .distinct()
        .order_by(links.document_id)
        .limit(ARCHIVE_ID_BATCH)
    ).all():
        rows = connection.execute(
            select(links.document_id, links.block_id)
            .where(links.document_id.in_(ids))
            .order_by(links.document_id, links.block_id)
        )
        yield {
            owner: tuple(row.block_id for row in group)
            for owner, group in groupby(rows, lambda row: row.document_id)
        }
        cursor = ids[-1]


def verify_forecast_sets(source, destination, *, write=False):
    """Compare every old owner and block with the independently expanded destination."""
    total = source.scalar(select(func.count()).select_from(LEGACY_LINKS))
    verified = 0
    expansion = block_ownership().subquery()
    if total:
        report_schema_progress(SchemaPhase.INDEXING, done=0, total=total)
    for page in _legacy_ownership_pages(source):
        if write:
            ids = intern_block_sets(destination, set(page.values()))
            destination.execute(
                OWNERS.insert(),
                [{"document_id": owner, "set_id": ids[members]} for owner, members in page.items()],
            )
        rows = destination.execute(
            select(expansion)
            .where(expansion.c.document_id.in_(page))
            .order_by(expansion.c.document_id, expansion.c.block_id)
        )
        actual = {
            owner: tuple(row.block_id for row in group)
            for owner, group in groupby(rows, lambda row: row.document_id)
        }
        if actual != page:
            raise ValueError("Shared forecast block ownership verification failed")
        verified += sum(map(len, page.values()))
        report_schema_progress(SchemaPhase.INDEXING, done=verified, total=total)
    if total:
        report_schema_progress(SchemaPhase.VERIFYING)
    if (
        verified != total
        or destination.scalar(select(func.count()).select_from(expansion)) != total
    ):
        raise ValueError("Shared forecast block ownership count verification failed")


def convert_forecast_sets(connection):
    """Validate shared sets before the archive version becomes active."""
    if not inspect(connection).has_table(LEGACY_LINKS.name):
        raise OSError("Forecast ownership table is missing from the old archive")
    if connection.scalar(select(LEGACY_LINKS.c.document_id).limit(1)) is not None:
        prepare_storage_release(connection)
    create_forecast_set_tables(connection)
    verify_forecast_sets(connection, connection, write=True)
    if connection.dialect.name not in IMPLICIT_DDL_COMMIT:
        LEGACY_LINKS.drop(connection)


def finish_forecast_set_upgrade(engine):
    """Drop superseded ownership on MySQL-family engines after committing schema 6."""
    if engine.dialect.name in IMPLICIT_DDL_COMMIT:
        LEGACY_LINKS.drop(engine, checkfirst=True)
