"""Publication, collection and lazy historical reads share complete lifecycle transactions."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Event, current_thread

from sqlalchemy import event, select

from open_energy_planner.storage.adapters.lifecycle import transactions
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.retention import thin
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATION_CONTEXTS,
    PLAN_CONTEXTS,
    STATE,
    VALUES,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    canonical,
    digest,
)
from open_energy_planner.storage.adapters.payloads import unpack_binary_payload
from tests.app.savings.support.scenarios import START
from tests.database.support.plan_identity import plan_key
from tests.database.support.writer_guard import observe_guard


def test_present_context_reads_do_not_wait_for_unrelated_lifecycle_writes(settlement, monkeypatch):
    """A verified existing context remains readable while another full lifecycle transaction holds the engine guard."""
    _runtime, _store, _documents, engine, plans = settlement
    expected = plans.get_context("original-plan")
    probe = observe_guard(engine, monkeypatch, "context-reader", reject=True)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="context-reader") as readers,
        transactions.lifecycle_transaction(engine),
    ):
        result = readers.submit(plans.get_context, "original-plan").result(timeout=10)
        assert result == expected
        assert not probe.attempted.is_set()


def test_publication_cannot_lose_a_known_leaf_to_concurrent_collection(settlement, monkeypatch):
    """A collector competing after the publisher reads a known orphan cannot delete its new reference."""
    _runtime, _store, documents, engine, plans = settlement
    original = plans.get_plan("original-plan")
    database_errors = []

    def remember_constraint(error_context):
        """Retain only public error classes/codes, never query parameters or measurements."""
        error = error_context.original_exception
        database_errors.append((type(error).__name__, getattr(error, "sqlstate", None)))

    leaf = "synthetic energy leaf awaiting publication"
    document = {
        **deepcopy(original),
        "plan_id": "concurrent-publication",
        "generated_at": (START + timedelta(minutes=15)).isoformat(),
        "extra": leaf,
    }
    with engine.begin() as connection:
        connection.execute(
            VALUES.insert().values(
                id=next_archive_id(connection, VALUES),
                digest=digest(leaf),
                payload=canonical(leaf).encode("utf-8"),
            )
        )
    documents.write("retention.json", {"garbage_pending": True})
    probe = observe_guard(engine, monkeypatch, "collector")
    read_known, release_publication, collector_started, collector_finished = (
        Event(),
        Event(),
        Event(),
        Event(),
    )

    def pause_known_read(_connection, _cursor, statement, _parameters, _context, _many):
        """Hold the actual known-leaf SELECT result before new PARTS references are inserted."""
        if (
            current_thread().name.startswith("publication")
            and statement.startswith("SELECT")
            and "oep_archive_values.digest" in statement
        ):
            read_known.set()
            assert release_publication.wait(10), "Publication barrier was not released"

    def publish():
        """Exercise the real public save and active-pointer transaction."""
        plans.state["plan"] = document
        plans.save()

    def collect():
        """Signal contention before entering the actual maintenance transaction."""
        collector_started.set()
        try:
            return thin(documents, START + timedelta(days=2), "UTC")
        finally:
            collector_finished.set()

    event.listen(engine, "after_cursor_execute", pause_known_read)
    event.listen(engine, "handle_error", remember_constraint)
    try:
        with (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="publication") as publishers,
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="collector") as collectors,
        ):
            publication = publishers.submit(publish)
            try:
                assert read_known.wait(10)
                collection = collectors.submit(collect)
                assert collector_started.wait(10)
                assert probe.attempted.wait(10)
                assert probe.blocked.wait(10)
                assert not collector_finished.is_set()
                assert not release_publication.is_set()
            finally:
                release_publication.set()
            try:
                publication.result(timeout=10)
            except OSError as error:
                error.add_note(f"Observed database error classes/codes: {database_errors}")
                raise
            collection.result(timeout=10)
    finally:
        event.remove(engine, "after_cursor_execute", pause_known_read)
        event.remove(engine, "handle_error", remember_constraint)
    assert database_errors == []
    assert plans.get_plan("concurrent-publication") == document
    assert plans.get_plan("original-plan") == original
    with engine.connect() as connection:
        assert connection.scalar(select(STATE.c.plan_id)) == connection.scalar(
            select(plan_key("concurrent-publication"))
        )
        encoding, payload = connection.execute(
            select(VALUES.c.encoding, VALUES.c.payload).where(VALUES.c.digest == digest(leaf))
        ).one()
        assert unpack_binary_payload(encoding, payload).decode("utf-8") == canonical(leaf)


def test_missing_context_reads_remain_read_only_during_a_writer(settlement, monkeypatch):
    """Read an original plan without writing a compatibility projection or waiting on the writer guard."""
    _runtime, _store, _documents, engine, plans = settlement
    expected = plans.get_context("original-plan")
    with engine.begin() as connection:
        connection.execute(ACTIVATION_CONTEXTS.delete())
        connection.execute(PLAN_CONTEXTS.delete())
    probe = observe_guard(engine, monkeypatch, "context-reader", reject=True)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="context-reader") as readers,
        transactions.lifecycle_transaction(engine),
    ):
        result = readers.submit(plans.get_context, "original-plan").result(timeout=10)
        assert result == expected
        assert not probe.attempted.is_set()
    with engine.connect() as connection:
        assert connection.scalars(select(PLAN_CONTEXTS.c.plan_id)).all() == []
