"""Serialize complete archive mutations sharing the single app-owned engine."""

from contextlib import contextmanager
from threading import Lock, RLock
from weakref import WeakKeyDictionary

_registry_lock = Lock()
_engine_locks = WeakKeyDictionary()


@contextmanager
def lifecycle_transaction(engine):
    """Hold one reentrant engine guard until commit or rollback.

    Plan publication, document stores, activity retention, settlement and price
    selection must not interleave existence checks with another writer. The guard
    starts before the first SQL and covers commit or rollback. Borrowed connections
    remain owned by their caller and ordinary reads do not take this guard.
    Independent engines remain independent. This guard cannot serialize another
    process or external database writer. Multiple writable app processes are not supported.
    """
    with _registry_lock:
        guard = _engine_locks.get(engine)
        if guard is None:
            guard = RLock()
            _engine_locks[engine] = guard
    with guard, engine.begin() as connection:
        yield connection


@contextmanager
def archive_snapshot(engine):
    """Read linked archive rows from one snapshot without taking the writer guard."""
    with engine.connect() as connection:
        if connection.dialect.name != "sqlite":
            connection = connection.execution_options(isolation_level="REPEATABLE READ")
        with connection.begin():
            if connection.dialect.name == "sqlite":
                # sqlite3's legacy mode otherwise begins no read transaction for SELECT.
                connection.exec_driver_sql("BEGIN")
            yield connection
