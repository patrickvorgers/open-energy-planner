"""Daily calculation reads bounded chronology and prices once per replay on every backend."""

from datetime import timedelta

import pytest
from sqlalchemy import event

from open_energy_planner.core.calendar import day_window
from open_energy_planner.prices.model import MAX_PRICE_POINTS, PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.storage.adapters.published import retain
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.savings.daily import DailySavings
from open_energy_planner.savings.storage.adapters.sqlalchemy import stamp
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import ACTIVATIONS
from tests.app.savings.support.scenarios import bindings, contract, frame


@pytest.mark.parametrize(
    "day,zone,quarters", [("2026-10-22", "UTC", 96), ("2026-10-25", "Europe/Amsterdam", 100)]
)
def test_full_day_replay_query_budget_preserves_independent_amounts(
    settlement, day, zone, quarters, record_testsuite_property
):
    """Import-only quarters cost .30 on both sides. Repricing raises both costs equally within the same query budget."""
    runtime, store, _docs, engine, _plans = settlement
    start, end = day_window(day, zone)
    with engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.insert().values(activated_at=stamp(start), plan_id="original-plan")
        )
        retain(
            connection,
            (
                PriceSeries(
                    "synthetic-day",
                    "NL",
                    "EUR",
                    start - timedelta(hours=1),
                    None,
                    None,
                    tuple(
                        PricePoint(
                            start + timedelta(minutes=15 * index),
                            start + timedelta(minutes=15 * (index + 1)),
                            0.1,
                            PriceKind.PUBLISHED,
                            15,
                        )
                        for index in range(quarters)
                    ),
                ),
            ),
        )
    store.put_frames(
        tuple(frame(start=start + timedelta(minutes=15 * index)) for index in range(quarters)),
        {"bindings": bindings(), "seeds": [], "location": None},
    )
    statements = []

    def count(_connection, _cursor, statement, _parameters, _context, _many):
        """Measure real SQL round trips instead of assuming a helper call performs one query."""
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    reports = []
    counts = []
    try:
        for _ in range(2):
            statements.clear()
            report = DailySavings(runtime).calculate(
                day, zone, contract(buy="market + 0.2"), end + timedelta(hours=1), start
            )
            reports.append(report)
            assert report["scenarios"]["actual"]["totals"]["purchase"] == pytest.approx(
                quarters * 0.3
            )
            assert report["cash"]["without_battery_cost"] == pytest.approx(quarters * 0.3)
            assert report["cash"]["actual_cost"] == pytest.approx(quarters * 0.3)
            assert report["cash"]["coverage_seconds"] == quarters * 900
            assert report["cash"]["savings"] == 0
            counts.append(len(statements))
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert reports[0] == reports[1]
    record_testsuite_property(f"{engine.dialect.name}:{day}:replay-selects", str(counts))
    assert max(counts) <= 12, f"Day replays issued {counts} SELECT statements"
    with engine.begin() as connection:
        retain(
            connection,
            (
                PriceSeries(
                    "synthetic-correction",
                    "NL",
                    "EUR",
                    end + timedelta(hours=1),
                    None,
                    None,
                    (
                        PricePoint(
                            start, start + timedelta(minutes=15), 0.4, PriceKind.PUBLISHED, 15
                        ),
                    ),
                ),
            ),
        )
    corrected = DailySavings(runtime).calculate(
        day, zone, contract(buy="market + 0.2"), end + timedelta(hours=2), start
    )
    assert corrected["scenarios"]["actual"]["totals"]["purchase"] == pytest.approx(
        quarters * 0.3 + 0.3
    )
    assert corrected["cash"]["actual_cost"] == pytest.approx(quarters * 0.3 + 0.3)
    assert corrected["cash"]["without_battery_cost"] == pytest.approx(quarters * 0.3 + 0.3)
    assert corrected["cash"]["savings"] == 0
    assert corrected["published_price_versions"] != reports[0]["published_price_versions"]


@pytest.mark.parametrize("quarters", [96, MAX_PRICE_POINTS])
def test_published_price_save_and_reload_batch_projection_reads(
    settlement, quarters, record_testsuite_property
):
    """Both archive entry points use two SELECTs for a normal day or the maximum-size source."""
    _runtime, _store, _docs, engine, _plans = settlement
    start, _end = day_window("2026-10-22", "UTC")
    step = timedelta(minutes=15)
    source = PriceSeries(
        "published-fixture",
        "NL",
        "EUR",
        start,
        None,
        None,
        tuple(
            PricePoint(start + i * step, start + (i + 1) * step, 0.1, PriceKind.PUBLISHED, 15)
            for i in range(quarters)
        ),
    )
    prices = PriceStore(SqlDocuments(engine, "prices"))
    assert prices.load() == ()
    statements, document_reads = [], []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Observe actual published-state and cursor reads."""
        sql = statement.lower().lstrip()
        if sql.startswith("select") and "oep_published_price" in sql:
            statements.append(statement)
        if sql.startswith("select") and "oep_documents" in sql:
            document_reads.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        prices.save((source,))
        first_save = len(statements)
        statements.clear()
        prices.save((source,))
        repeated_save = len(statements)
        statements.clear()
        document_reads.clear()
        assert prices.load() == (source,)
        reload = len(statements)
        assert len(document_reads) == 2
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    counts = (first_save, repeated_save, reload)
    record_testsuite_property(f"{engine.dialect.name}:{quarters}:published-selects", str(counts))
    assert counts == (2, 2, 2)
