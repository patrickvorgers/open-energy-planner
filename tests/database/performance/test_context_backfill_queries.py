"""Bounded archive backfill avoids repeating lookups already answered by its candidate query."""

from sqlalchemy import event

from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATION_CONTEXTS,
    PLAN_CONTEXTS,
)


def test_legacy_context_backfill_reads_each_selected_plan_once(settlement):
    """Read each original's complete record graph within the bounded query budget."""
    _runtime, _store, _documents, engine, plans = settlement
    original = plans.get_plan("original-plan")
    expected = plans.get_context("original-plan")
    for index in range(32):
        plans.state["plan"] = {**original, "plan_id": f"retained-plan-{index:02}"}
        plans.save()
    with engine.begin() as connection:
        connection.execute(ACTIVATION_CONTEXTS.delete())
        connection.execute(PLAN_CONTEXTS.delete())

    selects = 0
    context_inserts = []

    def count(_connection, _cursor, statement, _parameters, _context, many):
        """Count immutable reads and context writes on the actual backend cursor."""
        nonlocal selects
        statement = statement.lstrip().upper()
        if statement.startswith("SELECT "):
            selects += 1
        elif statement.startswith("INSERT INTO OEP_PLAN_CONTEXTS "):
            context_inserts.append(many)

    event.listen(engine, "before_cursor_execute", count)
    try:
        first_batch = plans.preserve_history(limit=32)
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert first_batch == {"contexts": 32, "activations": 32}
    assert context_inserts == [True]
    # Two candidate selectors plus the root, snapshot and problem records per original.
    assert selects <= 2 + 3 * 32
    # The starting plan has a recorded activation and the fixture's historical activation.
    assert plans.preserve_history(limit=32) == {"contexts": 1, "activations": 2}
    assert plans.preserve_history(limit=32) == {"contexts": 0, "activations": 0}
    assert plans.get_context("original-plan") == expected
