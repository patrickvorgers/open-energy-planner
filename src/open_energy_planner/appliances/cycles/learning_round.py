"""Publish a compact Activity result from the appliance learning adapter."""

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Outcome


def _reported_devices(service, results):
    """Validate the outcome codes and keep current or retained appliance identities."""
    if not isinstance(results, dict) or not results:
        raise ValueError("Unsupported appliance operation or fields")
    if any(status not in ("completed", "failed") for status in results.values()):
        raise ValueError("Unsupported appliance operation or fields")
    labels = {row["entity_id"]: row["name"] for row in service.consumers.options}
    return [
        {"label": labels.get(entity, entity), "outcome": status}
        for entity, status in results.items()
        if entity in labels or entity in service.state["devices"]
    ]


async def record(app, service, results):
    """Use owned device labels and fixed outcomes for one completed learning round."""
    devices = _reported_devices(service, results)
    if not devices or not (events := app.get(EVENTS)):
        return
    failed = any(device["outcome"] == "failed" for device in devices)
    detail = " • ".join(f"{device['label']}: {device['outcome']}" for device in devices)
    activity = await events.start("appliances", "history", "Learn appliance profiles")
    await events.finish(
        activity,
        Outcome.FAILED if failed else Outcome.COMPLETED,
        detail,
        usable=not failed,
        context={"appliance_results": devices},
    )
