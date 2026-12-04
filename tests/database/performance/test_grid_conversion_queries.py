"""Prove bounded statement execution during compatible offline archive conversion."""

from copy import deepcopy

import pytest
from sqlalchemy import event

from open_energy_planner.storage.adapters.lifecycle.schema import (
    PLAN_CONTEXTS,
    PLANS,
    RECORDS,
    VALUES,
)
from script.app.convert_grid_control_mode import convert_archive
from tests.database.migrations.test_grid_control_mode import (
    IDENTITY_TABLES,
    archive_rows,
    archives,
)

__all__ = ["archives"]


def _seed_plan_page(engine, repository, original, shared_snapshot):
    """Seed a full conversion page and a short final page with the chosen snapshot shape."""
    identities = [f"extra-{index:02}" for index in range(35)]
    with engine.begin() as connection:
        for index, identity in enumerate(identities):
            plan = {**original, "plan_id": identity}
            if not shared_snapshot:
                plan["input_snapshot"] = {
                    "problem": {"intervals": [{"duration_h": 0.25, "price": index}]}
                }
            repository._write_plan(connection, plan)
    return {identity: repository.get_plan(identity) for identity in identities}


def _measure_conversion(engine):
    """Record database submissions during the actual verified write."""
    statements = []

    def capture(_connection, _cursor, statement, parameters, _context, executemany):
        """Record driver submissions and the number of statements each bind batch represents."""
        executions = len(parameters) if executemany else 1
        statements.append((" ".join(statement.upper().split()), executions))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert convert_archive(engine, apply=True) == (37, 38)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    return statements


def _assert_batched_statements(statements):
    """Bound updates and existence checks while allowing driver-specific bind execution."""
    plans_table = PLANS.name.upper()
    contexts_table = PLAN_CONTEXTS.name.upper()
    plan_updates = [
        executions
        for statement, executions in statements
        if statement.startswith(f"UPDATE {plans_table} ")
    ]
    context_updates = [
        executions
        for statement, executions in statements
        if statement.startswith(f"UPDATE {contexts_table} ")
    ]
    assert plan_updates == [1, 1]
    # PyMySQL can send one UPDATE for each payload in an executemany batch.
    assert context_updates == [32, 6]
    assert (
        sum(
            executions
            for statement, executions in statements
            if statement.startswith("SELECT ") and f" FROM {contexts_table} " in statement
        )
        <= 5
    )
    for table in (RECORDS, VALUES):
        assert (
            sum(
                executions
                for statement, executions in statements
                if statement.startswith("SELECT ") and f" FROM {table.name.upper()} " in statement
            )
            <= 8
        )


@pytest.mark.parametrize("shared_snapshot", [True, False])
def test_offline_conversion_batches_plan_pointers_and_detached_verification(
    archives, shared_snapshot
):
    """Bound writes and verify full and short pages even with distinct immutable snapshots."""
    engine, repository, original = archives
    originals = _seed_plan_page(engine, repository, original, shared_snapshot)
    original_identity_rows = archive_rows(engine, IDENTITY_TABLES)
    _assert_batched_statements(_measure_conversion(engine))
    assert archive_rows(engine, IDENTITY_TABLES) == original_identity_rows
    for identity, old in originals.items():
        expected = deepcopy(old)
        expected["schema"] = 3
        for step in expected["steps"]:
            step["grid_control_mode"] = "zero_grid" if step.pop("grid_active") else "inactive"
        assert repository.get_plan(identity) == expected
        assert repository.get_context(identity)["steps"] == expected["steps"]
    assert convert_archive(engine, apply=True) == (0, 0)
