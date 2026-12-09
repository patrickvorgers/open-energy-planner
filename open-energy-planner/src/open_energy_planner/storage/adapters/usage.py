"""Read capacity evidence from the active database without changing retained data."""

import shutil
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.core.units import BYTES_PER_KIB

LOW_FREE_BYTES = BYTES_PER_KIB**3
LOW_FREE_FRACTION = 0.05


class CapacityStatus(StrEnum):
    """Describe measured capacity separately from unavailable or unknown evidence."""

    OK = "ok"
    LOW = "low"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"


@dataclass
class StorageUsage:
    """Hold bytes and measurement quality without exposing connection details or paths."""

    backend: str
    database_bytes: int | None = None
    database_estimated: bool = False
    disk_total_bytes: int | None = None
    disk_free_bytes: int | None = None
    measurement_failed: bool = False

    @property
    def status(self) -> CapacityStatus:
        """Warn on either capacity limit, even when another measurement failed."""
        free_bytes, total_bytes = self.disk_free_bytes, self.disk_total_bytes
        if free_bytes is not None and total_bytes:
            below_limit = (
                free_bytes < LOW_FREE_BYTES or free_bytes / total_bytes < LOW_FREE_FRACTION
            )
            if below_limit:
                return CapacityStatus.LOW
        if self.measurement_failed:
            return CapacityStatus.UNAVAILABLE
        if free_bytes is None:
            return CapacityStatus.UNKNOWN
        return CapacityStatus.OK


def storage_usage(engine) -> StorageUsage:
    """Synchronously measure the active database using read-only filesystem or SQL operations.

    Async callers must run this function in a worker to avoid blocking the event loop.

    SQLite includes the main file, WAL and shared-memory sidecar logical sizes.
    External sizes cover the whole connected database, including non-OEP tables.
    Server filesystem space and quotas are deliberately unknown. Failures retain
    independent evidence and never expose exception text or fall back to local disk.
    """
    backend = engine.dialect.name
    usage = StorageUsage(backend, database_estimated=backend in ("mysql", "mariadb"))
    if backend == "sqlite":
        _measure_sqlite(engine, usage)
    else:
        _measure_server(engine, usage)
    return usage


def _measure_sqlite(engine, usage: StorageUsage) -> None:
    """Keep volume capacity available when a file size cannot be read."""
    database = engine.url.database
    if not database or database == ":memory:" or engine.url.query.get("uri"):
        return
    path = Path(database)
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        usage.measurement_failed = True
        return
    try:
        usage.database_bytes = _sqlite_file_bytes(path)
    except OSError:
        usage.database_bytes = None
        usage.measurement_failed = True
    try:
        disk = _sqlite_volume_usage(path)
        usage.disk_total_bytes, usage.disk_free_bytes = disk.total, disk.free
    except OSError:
        usage.measurement_failed = True


def _sqlite_file_bytes(path: Path) -> int:
    """Count the database and only its present WAL and shared-memory sidecars."""
    total = path.stat().st_size
    for suffix in ("-wal", "-shm"):
        try:
            total += Path(str(path) + suffix).stat().st_size
        except FileNotFoundError:
            pass
    return total


def _sqlite_volume_usage(path: Path):
    """Measure the file's actual mount, falling back to the parent only if the file is missing."""
    try:
        return shutil.disk_usage(path)
    except FileNotFoundError:
        return shutil.disk_usage(path.parent)


def _measure_server(engine, usage: StorageUsage) -> None:
    """Use only the connected backend's database-size query."""
    query = {
        "postgresql": "SELECT pg_database_size(current_database())",
        "mysql": "SELECT COALESCE(SUM(data_length + index_length), 0) "
        "FROM information_schema.tables WHERE table_schema = DATABASE()",
        "mariadb": "SELECT COALESCE(SUM(data_length + index_length), 0) "
        "FROM information_schema.tables WHERE table_schema = DATABASE()",
    }.get(usage.backend)
    if query is None:
        return
    try:
        with engine.connect() as connection:
            usage.database_bytes = int(connection.execute(text(query)).scalar_one())
    except (SQLAlchemyError, TypeError, ValueError):
        usage.measurement_failed = True
