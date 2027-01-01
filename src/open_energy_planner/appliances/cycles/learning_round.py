"""Publish a compact Activity result from the appliance learning adapter."""

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Outcome


async def record(app, service, results):
    """Use owned device labels and fixed outcomes for one completed learning round."""
    labels = {row["entity_id"]: row["name"] for row in service.consumers.options}
    if not isinstance(results, dict) or not 1 <= len(results) <= len(labels):
        raise ValueError("Unsupported appliance operation or fields")
    if any(
        entity not in labels or status not in ("completed", "failed")
        for entity, status in results.items()
    ):
        raise ValueError("Unsupported appliance operation or fields")
    if not (events := app.get(EVENTS)):
        return
    failed = "failed" in results.values()
    detail = " • ".join(f"{labels[entity]}: {status}" for entity, status in results.items())
    activity = await events.start("appliances", "history", "Learn appliance profiles")
    await events.finish(
        activity, Outcome.FAILED if failed else Outcome.COMPLETED, detail, usable=not failed
    )
