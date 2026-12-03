"""Bound the round trips for one real archive-thinning page without skipping verification."""

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import event

from open_energy_planner.storage.adapters.lifecycle.retention import thin


def test_thinning_one_quarter_batches_writes_and_reuses_the_keeper(settlement):
    """Thirty-one removed originals share one keeper and one pair of transaction writes."""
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
    tracked = {
        "SELECT OEP_ARCHIVE_PLANS.PLAN_ID FROM OEP_ARCHIVE_PLANS WHERE OEP_ARCHIVE_PLANS.GENERATED_AT >=": "keeper",
        "SELECT OEP_ARCHIVE_STATE.PLAN_ID FROM OEP_ARCHIVE_STATE WHERE": "active",
        "UPDATE OEP_PLAN_ACTIVATIONS SET PLAN_ID=": "detach",
        "DELETE FROM OEP_ARCHIVE_PLANS WHERE": "delete",
    }

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Read statement types at the driver boundary without recording fixture argument values."""
        normalized = " ".join(statement.upper().split())
        for prefix, operation in tracked.items():
            if normalized.startswith(prefix):
                queries[operation] += 1

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert thin(plans, documents, now, "UTC") == 31
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert queries == {"keeper": 1, "active": 1, "detach": 1, "delete": 1}
    assert plans.get_plan("candidate-00") is not None
    assert plans.get_plan("candidate-31") is None
    assert plans.get_context("candidate-31")["input_snapshot"] == original["input_snapshot"]
    assert plans.state["plan"]["plan_id"] == "current"
