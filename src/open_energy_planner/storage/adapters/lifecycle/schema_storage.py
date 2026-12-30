"""Release local file space after a committed archive schema upgrade."""

from pathlib import Path
from shutil import disk_usage

from sqlalchemy import inspect

from .schema_progress import SchemaPhase, report_schema_progress

PENDING_STORAGE_RELEASE = "oep_schema_storage_release"


def _sqlite_archive_path(connection):
    """Find the main file through SQLite, including connections opened with a URI."""
    filename = connection.exec_driver_sql(
        "SELECT file FROM pragma_database_list WHERE name = 'main'"
    ).scalar_one()
    return Path(filename) if filename else None


def _check_free_space(path, database_bytes, *, phase):
    """Allow for a rebuilt database and its journal on the archive volume."""
    if disk_usage(path.parent).free < 2 * database_bytes:
        raise OSError(
            f"Insufficient free space on the SQLite archive volume for {phase}. "
            "Free space on that volume and restart Open Energy Planner"
        )


def prepare_storage_release(connection):
    """Record pending file compaction atomically with the converted archive."""
    if connection.dialect.name == "sqlite" and (path := _sqlite_archive_path(connection)):
        pages = connection.exec_driver_sql("PRAGMA page_count").scalar_one()
        page_size = connection.exec_driver_sql("PRAGMA page_size").scalar_one()
        _check_free_space(path, pages * page_size, phase="the database update")
        mark_storage_release(connection)


def mark_storage_release(connection):
    """Make post-commit SQLite compaction resumable without repeating a validated conversion."""
    if connection.dialect.name == "sqlite" and _sqlite_archive_path(connection):
        connection.exec_driver_sql(
            f"CREATE TABLE IF NOT EXISTS {PENDING_STORAGE_RELEASE} (id INTEGER)"
        )


def _truncate_wal(connection):
    """Ensure the rewritten pages reach the main file and release journal space."""
    busy, _, _ = connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()
    if busy:
        raise OSError("SQLite archive checkpoint is busy. Close other archive readers and restart")


def _compact_storage(connection):
    """Release file space while retaining the durable restart marker."""
    path = _sqlite_archive_path(connection)
    if path is None:
        raise OSError("Pending storage release requires a file-backed SQLite archive")
    report_schema_progress(SchemaPhase.RELEASING)
    _truncate_wal(connection)
    _check_free_space(path, path.stat().st_size, phase="storage release")
    connection.exec_driver_sql("VACUUM")
    _truncate_wal(connection)


def finish_storage_release(engine, *, publish_binding=None):
    """Publish a verified binding before clearing any pending compaction marker."""
    if engine.dialect.name != "sqlite":
        if publish_binding is not None:
            publish_binding()
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        pending = inspect(connection).has_table(PENDING_STORAGE_RELEASE)
        if pending:
            _compact_storage(connection)
        if publish_binding is not None:
            publish_binding()
        if pending:
            connection.exec_driver_sql(f"DROP TABLE IF EXISTS {PENDING_STORAGE_RELEASE}")
