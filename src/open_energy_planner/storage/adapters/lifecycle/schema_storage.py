"""Release local file space after a committed archive schema upgrade."""

from pathlib import Path
from shutil import disk_usage

from sqlalchemy import inspect

from .schema_progress import SchemaPhase, report_schema_progress

PENDING_STORAGE_RELEASE = "oep_schema_storage_release"


def _sqlite_archive_path(connection):
    """Find the main file through SQLite, including connections opened with a URI."""
    if connection.dialect.name == "sqlite":
        for _, name, filename in connection.exec_driver_sql("PRAGMA database_list"):
            if name == "main" and filename:
                return Path(filename)
    return None


def _check_free_space(path, database_bytes, *, phase):
    """Allow for a rebuilt database and its journal on the archive volume."""
    if disk_usage(path.parent).free < 2 * database_bytes:
        raise OSError(
            f"Insufficient free space on the SQLite archive volume for {phase}. "
            "Free space on that volume and restart Open Energy Planner"
        )


def prepare_storage_release(connection):
    """Record pending file compaction atomically with the converted archive."""
    if (path := _sqlite_archive_path(connection)) is not None:
        pages = connection.exec_driver_sql("PRAGMA page_count").scalar_one()
        page_size = connection.exec_driver_sql("PRAGMA page_size").scalar_one()
        _check_free_space(path, pages * page_size, phase="the database update")
        connection.exec_driver_sql(
            f"CREATE TABLE IF NOT EXISTS {PENDING_STORAGE_RELEASE} (id INTEGER)"
        )


def _truncate_wal(connection):
    """Ensure the rewritten pages reach the main file and release journal space."""
    busy, _, _ = connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()
    if busy:
        raise OSError("SQLite archive checkpoint is busy. Close other archive readers and restart")


def finish_storage_release(engine):
    """Compact a pending file upgrade before runtime writers can use the archive."""
    if engine.dialect.name != "sqlite":
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        if not inspect(connection).has_table(PENDING_STORAGE_RELEASE):
            return
        path = _sqlite_archive_path(connection)
        if path is None:
            raise OSError("Pending storage release requires a file-backed SQLite archive")
        report_schema_progress(SchemaPhase.RELEASING)
        _truncate_wal(connection)
        _check_free_space(path, path.stat().st_size, phase="storage release")
        connection.exec_driver_sql("VACUUM")
        _truncate_wal(connection)
        connection.exec_driver_sql(f"DROP TABLE IF EXISTS {PENDING_STORAGE_RELEASE}")
