"""Expose the committed command identity and materialize its commands only on demand."""

import asyncio
import json
from datetime import UTC, datetime

from aiohttp import web

from open_energy_planner.build_info import RELEASE
from open_energy_planner.core.units import BYTES_PER_KIB
from open_energy_planner.home_assistant.observation_wire import configuration_document
from open_energy_planner.installation.commands import execution_document
from open_energy_planner.runtime.diagnostics.http import phase, timed_lock
from open_energy_planner.storage.writes import complete_write

NO_STORE = {"Cache-Control": "no-store"}
MAX_HA_PLAN_RESPONSE_BYTES = 4 * BYTES_PER_KIB * BYTES_PER_KIB


def command_mode(repository, live):
    """Read committed command state and the active configuration revision.

    Use the demo revision when no live configuration exists. Return None for the
    plan if it is missing, expired, or for another revision, or if control is
    disabled or commands are suspended.
    """
    state = repository.committed_control_state()
    plan = state["plan"]
    revision = live.configuration.revision if live and live.configuration else "demo-1"
    if not _has_command_authority(state, revision):
        return state, revision, None
    if live is not None and live.command_offer_withheld:
        return state, revision, None
    expires_at = datetime.fromisoformat(plan["valid_until"])
    return state, revision, plan if expires_at > datetime.now(UTC) else None


def _has_command_authority(state, revision):
    """Check physical command authority independently of availability of a new offer."""
    plan = state["plan"]
    return (
        state["enabled"]
        and not state["command_suspended"]
        and plan is not None
        and plan["config_revision"] == revision
    )


def retain_local_commands(state, revision, offered_plan):
    """Distinguish an expired offer from withdrawal of the committed command authority."""
    return offered_plan is None and _has_command_authority(state, revision)


def _require_current_plan(repository, live, plan_id, conflict_text):
    """Read the committed authority and reject a mismatched or inactive requested plan."""
    state, _revision, current = command_mode(repository, live)
    if current is None or current["plan_id"] != plan_id:
        raise web.HTTPConflict(text=conflict_text)
    return state, current


def register_status(app, repository, planner, live):
    """Expose current command status and active measurement bindings without reading the plan archive."""

    async def status(_request):
        """Return a small durable identity without a plan archive read or refresh."""
        state, revision, plan = command_mode(repository, live)
        return web.json_response(
            {
                "release": RELEASE,
                "instance_id": state["instance_id"],
                "enabled": state["enabled"],
                **({"command_suspended": True} if state["command_suspended"] else {}),
                "config_revision": revision,
                "measurements_required": bool(live and live.configuration),
                "plan_id": plan["plan_id"] if plan is not None else None,
                **(
                    {"retain_local_commands": True}
                    if retain_local_commands(state, revision, plan)
                    else {}
                ),
                "acknowledged_plan": state["acknowledged_plan"],
                "planning": {"status": planner.status, "reason": planner.reason},
            },
            headers=NO_STORE,
        )

    async def measurement_config(request):
        """Read the exact active measurement binding without visiting optional setup or history."""
        configuration = live.configuration if live else None
        if configuration is None or configuration.revision != request.query.get("revision"):
            raise web.HTTPConflict(
                text="The requested measurement configuration is no longer active"
            )
        return web.json_response(
            {
                "instance_id": repository.committed_control_state()["instance_id"],
                "measurement_config": configuration_document(configuration),
            },
            headers=NO_STORE,
        )

    app.router.add_get("/v1/ha/plan-status", status)
    app.router.add_get("/v1/ha/measurement-config", measurement_config)


def _render_plan_response(instance_id, current, context, *, handoff_at=None):
    """Keep optional display data from pushing executable commands over the HA wire limit."""
    plan = execution_document(current, handoff_at=handoff_at)
    response = {"instance_id": instance_id, "plan": plan, **context}
    encoded = json.dumps(response)
    for field in ("grid_power", "battery_soc"):
        if plan is not None and len(encoded) > MAX_HA_PLAN_RESPONSE_BYTES and plan.pop(field, None):
            encoded = json.dumps(response)
    return encoded


def plan_handler(repository, live, lock, command_context):
    """Build the immutable command read with current authority checked before and after rendering."""

    async def plan(request):
        """Project one immutable command revision and reject a superseded read."""
        requested_id = request.query.get("plan_id")
        async with timed_lock(request, "plan_capture_wait", lock):
            state, current = _require_current_plan(
                repository, live, requested_id, "The requested plan is no longer active"
            )
            context = command_context()
        with phase(request, "plan_projection"):
            document = await asyncio.to_thread(
                _render_plan_response,
                state["instance_id"],
                current,
                context,
                handoff_at=datetime.now(UTC),
            )
        _require_current_plan(
            repository, live, requested_id, "The requested plan is no longer active"
        )
        return web.Response(text=document, content_type="application/json", headers=NO_STORE)

    return plan


def register_acknowledgement(app, repository, live, lock):
    """Register the durable acceptance receipt under the shared app state lock."""

    async def acknowledge(request):
        """Record acceptance only for the current plan ID. Reject stale acknowledgements."""
        body = await request.json()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Invalid acknowledgement")
        async with lock:
            plan_id = body.get("plan_id")
            state, _current = _require_current_plan(
                repository, live, plan_id, "Acknowledgement refers to an inactive plan"
            )
            if state["acknowledged_plan"] != plan_id:
                cancellation = await complete_write(repository.record_plan_acknowledgement, plan_id)
                if cancellation is not None:
                    raise cancellation
        return web.json_response({"accepted": True})

    app.router.add_post("/v1/ack", acknowledge)
