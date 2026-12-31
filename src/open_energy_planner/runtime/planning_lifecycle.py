"""Run the app's planning clocks and persist explicit enable intent."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiohttp import web

from open_energy_planner.home_assistant.plan_api import command_mode

from .diagnostics.input_expiry import PlanningIntervalElapsed
from .diagnostics.planning_notifications import INTERVAL_NOTICE_ATTEMPTS

if TYPE_CHECKING:
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.planning import InputSnapshot, PlanningCoordinator
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    from .settings_reads import ApplicationStateLock

MAX_REQUEST_ID_LENGTH = 128

WAITING_TITLES = {
    "waiting_for_measurements": "Waiting for Home Assistant measurements",
    "sources_not_configured": "Planning setup is incomplete",
    "forecasts_not_configured": "Planning setup is incomplete",
    "required_measurement_unavailable": "Waiting for a required Home Assistant measurement",
    "required_measurement_expired": "Waiting for a fresh Home Assistant measurement",
    "demand_forecast_pending": "Waiting for a consumption forecast",
    "demand_forecast_expired": "Waiting for an updated consumption forecast",
    "solar_forecast_unavailable": "Waiting for a solar forecast",
    "market_prices_unavailable": "Waiting for market prices",
    "home_assistant_tariffs_unavailable": "Waiting for Home Assistant script rates",
}

TIMEOUT_STAGES = {
    "worker_startup": "solver startup",
    "model_build": "model preparation",
    "reserve": "battery reserve recovery",
    "thermal": "thermal planning",
    "appliances": "appliance planning",
    "ev": "EV charging",
    "calibration": "battery calibration",
    "consumption": "self-consumption optimization",
    "financial": "price optimization",
    "result_assembly": "plan preparation",
    "ere_comparison": "EV credit comparison",
    "result_return": "plan handoff",
}

TIMEOUT_REASONS = {
    "reserve_recovery_time_limit": "battery reserve recovery",
    "battery_calibration_time_limit": "battery calibration",
    "ev_service_time_limit": "EV charging",
    "consumption_time_limit": "self-consumption optimization",
    "thermal_service_time_limit": "thermal planning",
    "appliance_admission_time_limit": "appliance planning",
}


def _failed_planning_message(planner):
    """Describe the recorded stop without exposing raw solver output."""
    stage = TIMEOUT_STAGES.get(planner.timeout_phase) or TIMEOUT_REASONS.get(planner.reason)
    if stage:
        return "retry", f"Planning timed out during {stage}", "Planning will retry automatically."
    if planner.reason == "worker_timeout":
        title = "Planning calculation timed out"
    elif planner.block_text:
        title = planner.block_text.title
    else:
        title = "The calculation did not return a usable plan"
    return "retry", title, "Check calculation history for details."


def _waiting_planning_message(reason, blocker):
    """Reuse the existing blocker guidance for the first missing input."""
    fallback_title = blocker.title if blocker else "Waiting for planning inputs"
    detail = blocker.message if blocker else "This starts automatically when the inputs are ready."
    return "waiting", WAITING_TITLES.get(reason, fallback_title), detail


def _current_plan_message(plan, acknowledged):
    """Describe an active plan whose command validity has already been checked."""
    if plan["plan_id"] == acknowledged:
        return "confirmed", "Plan confirmed by Home Assistant", ""
    return "confirming", "Waiting for Home Assistant to confirm the plan", ""


def _elapsed_interval_message(planner, plan, acknowledged):
    """Keep transient retries quiet while reporting repeated loss of a usable plan."""
    if plan:
        return _current_plan_message(plan, acknowledged)
    if planner.interval_misses >= INTERVAL_NOTICE_ATTEMPTS:
        return "retry", planner.block_text.title, planner.block_text.message
    return "waiting", "Waiting for the next planning attempt", "Planning retries automatically."


def _failed_message_with_plan(planner, plan, acknowledged):
    """Report a failure while retaining the confirmation state of any active plan."""
    phase, title, detail = _failed_planning_message(planner)
    if plan:
        confirmation = (
            "The current plan remains confirmed by Home Assistant."
            if plan["plan_id"] == acknowledged
            else "Home Assistant has yet to confirm the current plan."
        )
        detail = f"{detail} {confirmation}"
    return phase, title, detail


def _calculating_message(planner):
    """Name the calculation phase according to whether a plan has been published."""
    title = (
        "Calculating a new plan" if planner.first_plan_published else "Calculating the first plan"
    )
    return "calculating", title, "The plan will be checked before Home Assistant can use it."


def planning_message(planner, plan, acknowledged):
    """Describe the live phase using the current command authority."""
    if planner.status in {"failed", "not_ready"} and isinstance(
        planner.block_text, PlanningIntervalElapsed
    ):
        return _elapsed_interval_message(planner, plan, acknowledged)
    if planner.status == "failed":
        return _failed_message_with_plan(planner, plan, acknowledged)
    if planner.status == "not_ready":
        return _waiting_planning_message(planner.reason, planner.block_text)
    if plan:
        return _current_plan_message(plan, acknowledged)
    if planner.status == "calculating":
        return _calculating_message(planner)
    return "waiting", "Waiting for planning inputs", ""


@dataclass(frozen=True, kw_only=True)
class PlanningLifecycle:
    """Own planning startup, live scheduling and explicit command enablement."""

    planner: PlanningCoordinator
    live: LiveInputs | None
    capture: Callable[[], InputSnapshot]
    lock: ApplicationStateLock
    repository: SqlPlanRepository
    publish_status: Callable[[], None]
    save_state: Callable[[], Awaitable[None]]
    tick_appliances: Callable[[], Awaitable[None]]

    async def startup(self, _app):
        """Start synthetic planning while live mode waits for matching measurements."""
        if not self.live:
            self.planner.submit(self.capture())

    async def cleanup(self, _app):
        """Drain the app's live clock and appliance ticks before closing the planner."""
        tasks = [asyncio.create_task(self.tick_appliances())]
        if self.live:
            tasks.append(asyncio.create_task(self.live.run(self.lock)))
            tasks.append(asyncio.create_task(self.live.run_measurement_recovery(self.lock)))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await self.planner.close()

    async def display_readiness(self, _request):
        """Expose current planning progress separately from the retained plan list."""
        state, _, plan = command_mode(self.repository, self.live)
        message = None
        if self.live is not None and state["enabled"]:
            phase, title, detail = planning_message(self.planner, plan, state["acknowledged_plan"])
            message = {
                "phase": phase,
                "title": title,
                "detail": detail,
                "active_plan": plan is not None,
                "plan_id": plan["plan_id"] if plan else None,
            }
        return web.json_response({"message": message}, headers={"Cache-Control": "no-store"})

    async def enabled(self, request):
        """Persist explicit enable intent and replan once per new resume request."""
        body = await request.json()
        if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
            raise web.HTTPBadRequest(text="enabled must be boolean")
        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= MAX_REQUEST_ID_LENGTH:
            raise web.HTTPBadRequest(text="A control request identifier is required")
        async with self.lock:
            if body["enabled"] and request_id != self.repository.state["last_control_id"]:
                if self.live:
                    await self.live.refresh_async(force=True)
                else:
                    self.planner.submit(self.capture())
            self.repository.state["enabled"] = body["enabled"]
            self.repository.state["last_control_id"] = request_id
            self.publish_status()
            await self.save_state()
            return web.json_response(
                {
                    "accepted": True,
                    "enabled": self.repository.state["enabled"],
                    "request_id": request_id,
                }
            )
