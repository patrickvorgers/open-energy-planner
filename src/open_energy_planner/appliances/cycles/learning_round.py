"""Publish a compact Activity result from the appliance learning adapter."""

import asyncio
from uuid import NAMESPACE_URL, UUID, uuid5

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Outcome


def _reported_devices(service, results):
    """Validate the outcome codes and keep current or retained appliance identities."""
    if not isinstance(results, dict) or not results:
        raise ValueError("Unsupported appliance operation or fields")
    if any(status not in ("completed", "failed", "skipped") for status in results.values()):
        raise ValueError("Unsupported appliance operation or fields")
    labels = {row["entity_id"]: row["name"] for row in service.consumers.options}
    return [
        {"label": labels.get(entity, entity), "outcome": status}
        for entity, status in results.items()
        if entity in labels or entity in service.state["devices"]
    ]


def _round_activity(devices):
    """Keep an empty import from recovering a previous learning failure."""
    outcomes = {device["outcome"] for device in devices}
    if "failed" in outcomes:
        return Outcome.FAILED
    return Outcome.COMPLETED if "completed" in outcomes else Outcome.SKIPPED


def _round_identity(report):
    """Reserve stable Activity IDs for this producer without exposing other Activity rows."""
    if not isinstance(report, dict) or set(report) != {"id", "results"}:
        raise ValueError("Unsupported appliance operation or fields")
    identity = report["id"]
    if not isinstance(identity, str) or len(identity) != 32 or UUID(hex=identity).hex != identity:
        raise ValueError("Unsupported appliance operation or fields")
    return uuid5(NAMESPACE_URL, f"/v1/appliances/learning_round/{identity}").hex


async def record(app, service, report):
    """Use owned device labels and fixed outcomes for one completed learning round."""
    identity = _round_identity(report)
    devices = _reported_devices(service, report["results"])
    if not devices or not (events := app.get(EVENTS)):
        return
    await _publish(events, identity, devices)


async def _publish(events, identity, devices):
    """Acknowledge only a durable terminal row and reuse it after a lost response."""
    owner, kind = "appliances", "history"
    await events.flush()
    if await asyncio.to_thread(events.store.finished, identity, owner, kind):
        return
    detail = ", ".join(f"{device['label']}: {device['outcome'].capitalize()}" for device in devices)
    outcome = _round_activity(devices)
    activity = await events.start(owner, kind, "Learn appliance profiles", identity=identity)
    await events.finish(
        activity,
        outcome,
        detail,
        usable=outcome == Outcome.COMPLETED,
        context={"appliance_results": devices},
    )
    await events.flush()
    if not await asyncio.to_thread(events.store.finished, identity, owner, kind):
        raise OSError("Appliance learning result could not be saved")
