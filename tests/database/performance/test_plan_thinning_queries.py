"""Bound the round trips for one real archive-thinning page without skipping verification."""

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import event

from open_energy_planner.storage.adapters.lifecycle.retention import thin


def test_thinning_one_quarter_batches_writes_and_reuses_the_keeper(settlement):
    """Thirty-one retiring originals share one keeper, one evidence read and one hash stream."""
    _runtime, _store, documents, engine, plans = settlement
    original = plans.get_plan("original-plan")
    original_time = datetime.fromisoformat(original["generated_at"])
    now = original_time + timedelta(hours=1)
    quarter = original_time - timedelta(days=2)
    for index in range(32):
        plans.state["plan"] = {
            **original,
            "plan_id": f"candidate-{index:02}",
            "generated_at": (quarter + timedelta(seconds=index)).isoformat(),
        }
        plans.save()
    plans.state["plan"] = {**original, "plan_id": "current", "generated_at": now.isoformat()}
    plans.save()
    queries = Counter()
    payload_fetch_sizes = []
    tracked = {
        "SELECT OEP_PLAN_CONTEXTS.PLAN_ID, EXISTS": "context-status",
        "SELECT OEP_PLAN_CONTEXTS.PAYLOAD, OEP_PLAN_CONTEXTS.PAYLOAD_HASH": "context-payloads",
        "UPDATE OEP_PLAN_ACTIVATIONS SET PLAN_ID=": "detach",
        "DELETE FROM OEP_ARCHIVE_PLANS WHERE": "delete",
    }

    def capture(_connection, _cursor, statement, _parameters, context, _many):
        """Read statement types at the driver boundary without recording fixture argument values."""
        normalized = " ".join(statement.upper().split())
        if normalized.startswith("SELECT ") and " FROM OEP_ARCHIVE_STATE " in normalized:
            assert "WHERE OEP_ARCHIVE_STATE.ID =" in normalized
            queries["protected-state"] += 1
        if normalized.startswith(("SELECT ", "WITH ")) and (
            "OEP_ARCHIVE_PLANS.GENERATED_AT >=" in normalized
        ):
            queries["keeper"] += 1
        for prefix, operation in tracked.items():
            if normalized.startswith(prefix):
                queries[operation] += 1
                if operation == "context-payloads":
                    payload_fetch_sizes.append(context.execution_options.get("yield_per"))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert thin(documents, now, "UTC") == 31
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert queries == {
        "keeper": 1,
        "protected-state": 1,
        "context-status": 1,
        "context-payloads": 1,
        "detach": 1,
        "delete": 1,
    }
    assert payload_fetch_sizes == [4]
    assert plans.get_plan("candidate-00") is not None
    assert plans.get_plan("candidate-31") is None
    assert plans.get_context("candidate-31")["input_snapshot"] == original["input_snapshot"]
    assert plans.state["plan"]["plan_id"] == "current"
