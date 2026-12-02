"""Prove bounded statement execution during compatible offline archive conversion."""

from copy import deepcopy

from sqlalchemy import event

from open_energy_planner.storage.adapters.lifecycle.schema import PLAN_CONTEXTS, PLANS
from script.app.convert_grid_control_mode import convert_archive
from tests.database.migrations.test_grid_control_mode import (
    IDENTITY_TABLES,
    archive_rows,
    archives,
)

__all__ = ["archives"]


def test_offline_conversion_batches_plan_pointers_and_detached_verification(archives):
    """Rewrite one page of old plans and linked contexts with one update per table."""
    engine, repository, original = archives
    identities = [f"extra-{index:02}" for index in range(8)]
    with engine.begin() as connection:
        for identity in identities:
            repository._write_plan(connection, {**original, "plan_id": identity})
    original_identity_rows = archive_rows(engine, IDENTITY_TABLES)
    originals = {identity: repository.get_plan(identity) for identity in identities}
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Count actual plan writes and detached context verification on this backend."""
        statements.append(" ".join(statement.upper().split()))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert convert_archive(engine, apply=True) == (10, 11)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    plans_table = PLANS.name.upper()
    contexts_table = PLAN_CONTEXTS.name.upper()
    assert sum(statement.startswith(f"UPDATE {plans_table} ") for statement in statements) == 1
    assert sum(statement.startswith(f"UPDATE {contexts_table} ") for statement in statements) == 1
    assert (
        sum(
            statement.startswith("SELECT ") and f" FROM {contexts_table} " in statement
            for statement in statements
        )
        <= 3
    )
    assert archive_rows(engine, IDENTITY_TABLES) == original_identity_rows
    for identity, old in originals.items():
        expected = deepcopy(old)
        expected["schema"] = 3
        for step in expected["steps"]:
            step["grid_control_mode"] = "zero_grid" if step.pop("grid_active") else "inactive"
        assert repository.get_plan(identity) == expected
        assert repository.get_context(identity)["steps"] == expected["steps"]
    assert convert_archive(engine, apply=True) == (0, 0)
