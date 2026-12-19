"""Expose a bounded historical-plan simulation to the authorized Planning page."""

import asyncio
from datetime import datetime
from threading import Event

from aiohttp import web

from open_energy_planner.home_assistant.names import display_plan
from open_energy_planner.optimization.adapters.process.worker import run_child
from open_energy_planner.optimization.battery_simulation import (
    SIMULATION_WORKER_SECONDS,
    Scenario,
    run_simulation,
)


async def _scenario(request):
    """Parse only the user-owned range, device preference and physical action."""
    try:
        body = await request.json()
        if not isinstance(body, dict) or body.keys() - {
            "start",
            "end",
            "device_id",
            "action",
            "power_w",
        }:
            raise ValueError
        return Scenario(
            datetime.fromisoformat(body["start"]),
            datetime.fromisoformat(body["end"]),
            body.get("device_id"),
            body["action"],
            body.get("power_w"),
        )
    except (ValueError, KeyError, TypeError, OverflowError):
        raise web.HTTPBadRequest(text="Invalid battery simulation request.") from None


def register(app, repository, catalogue, *, mark_command_free):
    """Register one independent simulation lane per app without changing its published plan."""
    running = asyncio.Lock()

    async def simulate(request):
        """Return transient scenario evidence, leaving the active and archived plans intact."""
        mark_command_free(request)
        scenario = await _scenario(request)
        if running.locked():
            raise web.HTTPConflict(text="A battery simulation is already running.")
        async with running:
            try:
                original = await asyncio.to_thread(
                    repository.get_plan, request.match_info["plan_id"]
                )
            except (OSError, ValueError):
                raise web.HTTPServiceUnavailable(
                    text="Plan archive unavailable or invalid"
                ) from None
            if original is None:
                raise web.HTTPNotFound(text="Original plan not found.")
            result = await _run(original, scenario)
            if result.get("plan") is not None:
                result["plan"] = display_plan(result["plan"], catalogue.value)
            return web.json_response({"plan_id": original["plan_id"], **result})

    app.router.add_post("/v1/plans/{plan_id}/battery-simulation", simulate)


async def _run(original, scenario):
    """Bound native work and reap a cancelled request before releasing the simulation lane."""
    cancel = Event()
    worker = asyncio.create_task(
        asyncio.to_thread(
            run_child,
            run_simulation,
            (original, scenario),
            SIMULATION_WORKER_SECONDS,
            cancel=cancel,
        )
    )
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancel.set()
        await asyncio.gather(worker, return_exceptions=True)
        raise
    except TimeoutError:
        return {"status": "timeout"}
    except (OSError, RuntimeError, ValueError):
        return {"status": "unavailable"}
