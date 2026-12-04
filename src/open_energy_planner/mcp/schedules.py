"""Expose planned flows and device evidence without returning control claims."""

import asyncio
from datetime import timedelta

from aiohttp import web

from ..appliances.cycles.api import CYCLE_STATUS
from ..appliances.cycles.model import restore_profile
from ..appliances.ev.api import EV_SETTINGS
from ..appliances.thermal.api import THERMAL_STATUS
from ..core.units import HOURS_PER_DAY, MINUTES_PER_HOUR, SECONDS_PER_MINUTE
from ..home_assistant.plan_api import command_mode
from ..planning_policy import FINE_INTERVAL_MINUTES
from ..savings.api import PLAN_WINDOW
from .planning import PlanningToolError, _instant, _interval_segments
from .reports import _INSTANT, _fields, _period, _tool

# Calendar days can last 25 hours when the clocks change.
_MAX_PLAN_WINDOW = timedelta(hours=25)
_MAX_DEVICES = 16
_MAX_PLANS = 20
_MAX_PLAN_SEGMENTS = 100
_MAX_DEVICE_STEPS = HOURS_PER_DAY * MINUTES_PER_HOUR // FINE_INTERVAL_MINUTES
_FLOW_COLUMNS = (
    "start_offset_seconds",
    "end_offset_seconds",
    "import_rate_per_kwh",
    "export_rate_per_kwh",
    "price_kind",
    "grid_import_kwh",
    "grid_export_kwh",
    "forecast_load_kwh",
    "forecast_available_solar_dc_kwh",
    "battery_charge_dc_kwh",
    "battery_discharge_dc_kwh",
    "ev_charge_ac_kwh",
)
_EV_SCHEDULE_FIELDS = (
    "deadline",
    "initial_soc",
    "target_soc",
    "required_kwh",
    "planned_kwh",
    "predicted_soc",
    "shortfall_kwh",
)
_DEVICE_READERS = {"cycle": CYCLE_STATUS, "ev": EV_SETTINGS, "thermal": THERMAL_STATUS}

SCHEDULE_TOOLS = (
    _tool(
        "get_plan_history",
        "List retained plans in reverse publication order. Use plan IDs for historical comparisons.",
        {"before": "Use the next_before plan ID returned by this tool."},
    ),
    _tool(
        "get_plan_window",
        "Read original optimizer flows and economic comparisons for up to 25 hours of an active or retained plan.",
        {
            "start": _INSTANT,
            "end": _INSTANT,
            "plan_id": "Retained plan ID. Defaults to the active plan.",
        },
        required=("start", "end"),
    ),
    _tool(
        "get_device_status",
        "Read EV requests, thermal planning or appliance cycles. Select a device for its timeline when available.",
        {
            "kind": "ev, thermal or cycle.",
            "device_id": {
                "description": "ID from the corresponding device list.",
                "maxLength": 255,
            },
            "from_time": "Optional timeline lower bound. " + _INSTANT,
        },
        required=("kind",),
    ),
)


def _ev_vehicle(row):
    """Report charging intent and the accepted SoC basis without returning source configuration."""
    return {
        **_fields(row, ("id", "name", "target_soc", "next_departure", "capacity_kwh", "maximum_w")),
        "actual": _fields(
            row.get("actual") or {},
            ("soc", "measured_soc", "basis", "observed_at", "estimate_updated_at", "stored_kwh"),
        ),
        "charging_request": _fields(
            row.get("charging_request") or {}, ("status", "target_soc", "departure", "created_at")
        ),
    }


def _ev_point(row):
    """Preserve session readiness and planned outcome separately from measured charging."""
    return {
        **_fields(
            row,
            (
                "id",
                "name",
                "vehicle_id",
                "status",
                "energy_issue",
                "execution_issue",
                "session_request_status",
                "control",
                "minimum_w",
                "maximum_w",
            ),
        ),
        "actual": _fields(row.get("actual") or {}, ("connected", "power_w", "observed_at")),
        "schedule": _fields(row.get("schedule") or {}, _EV_SCHEDULE_FIELDS),
    }


def _cycle_profile(value):
    """Report complete cycle duration and AC energy without returning the power trace."""
    try:
        profile = restore_profile(value)
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}
    return {
        "duration_minutes": profile.duration_seconds / SECONDS_PER_MINUTE,
        "energy_kwh": profile.energy_kwh,
        "evidence": profile.evidence,
        "samples": profile.samples,
    }


def _cycle_row(row):
    """Return cycle evidence with task status and no attempt authorization."""
    task = row.get("task") or {}
    return {
        **_fields(
            row,
            (
                "entity_id",
                "name",
                "power_entity",
                "profile_kind",
                "learning_status",
                "planning_issue",
                "shiftable",
                "finish_before",
            ),
        ),
        "profile": _cycle_profile(row.get("profile")),
        "learned_profile": _cycle_profile(row.get("learned_profile")),
        "observed_run": _fields(
            row.get("observed_run") or {}, ("status", "started_at", "observed_until", "energy_kwh")
        ),
        "task": {
            **_fields(
                task,
                ("status", "deadline", "scheduled_start", "expected_duration_minutes", "plan_id"),
            ),
            "execution": _fields(
                task.get("attempt") or {}, ("status", "started_at", "completed_at", "requested_at")
            ),
        },
    }


def _thermal_row(row):
    """Keep accepted measurements and predicted thermal comfort in separate fields."""
    return {
        **_fields(
            row,
            (
                "id",
                "name",
                "issue",
                "enabled",
                "minimum_c",
                "maximum_c",
                "heater_w",
                "unmet_draw_kwh",
                "comfort_shortfall_kwh",
                "ending_target_c",
                "ending_stock_shortfall_kwh",
            ),
        ),
        "actual": _fields(row.get("actual") or {}, ("temperature_c", "power_w", "observed_at")),
    }


def _timeline(columns, rows, lower):
    """Keep a bounded chronological page and provide the first omitted interval."""
    remaining = [row for row in rows if lower is None or _instant(row[0]) >= lower]
    return {
        "columns": columns,
        "rows": remaining[:_MAX_DEVICE_STEPS],
        "next_from_time": remaining[_MAX_DEVICE_STEPS][0]
        if len(remaining) > _MAX_DEVICE_STEPS
        else None,
    }


def _ev_timeline(plan, requested, lower):
    """Match commands to the currently corroborated charge session."""
    if plan is None or requested is None or not requested.get("schedule"):
        return None
    point_id = requested["id"]
    session_id = requested["schedule"].get("session_id")
    rows = []
    for step in plan["steps"]:
        command = step["devices"].get(point_id)
        if command and command.get("kind") == "ev" and command.get("session_id") == session_id:
            rows.append((step["start"], step["end"], command["power_w"]))
    return _timeline(("start", "end", "planned_charge_w"), rows, lower)


def _thermal_timeline(requested, lower):
    """Expose the retained boiler prediction in its original intervals."""
    columns = ("start", "end", "power_w", "end_c", "shortfall_kwh")
    rows = [tuple(step.get(column) for column in columns) for step in requested.get("planned", ())]
    return _timeline(columns, rows, lower)


def _select(rows, device_id, key="id"):
    """Match a device identity before applying the response limit."""
    return rows if device_id is None else [row for row in rows if row.get(key) == device_id]


def _ev_selection(document, device_id):
    """Match the exact charge point first, or select the requested vehicle and its points."""
    points = _select(document["points"], device_id)
    if device_id is None:
        return points, document["vehicles"], None
    if points:
        vehicle_id = points[0]["vehicle_id"]
        vehicles = [] if vehicle_id is None else _select(document["vehicles"], vehicle_id)
    else:
        vehicles = _select(document["vehicles"], device_id)
        points = _select(document["points"], device_id, "vehicle_id")
    return points, vehicles, points[0] if len(points) == 1 else None


def _plan_intervals(plan, window):
    """Use compact offsets so one ordinary calendar day fits one MCP reply."""
    left, right = window
    segments = list(_interval_segments(plan, left, right))
    rows = []
    for segment in segments[:_MAX_PLAN_SEGMENTS]:
        rows.append(
            (
                (_instant(segment["start"]) - left).total_seconds(),
                (_instant(segment["end"]) - left).total_seconds(),
                *(segment[column] for column in _FLOW_COLUMNS[2:]),
            )
        )
    return {
        "optimizer_origin": left.isoformat(),
        "optimizer_columns": _FLOW_COLUMNS,
        "optimizer_intervals": rows,
        "next_optimizer_start": segments[_MAX_PLAN_SEGMENTS]["start"]
        if len(segments) > _MAX_PLAN_SEGMENTS
        else None,
    }


class ScheduleTools:
    """Read immutable plans and current device projections from their owners."""

    def __init__(self, app, planning):
        """Keep device state and plan publication owned by the app."""
        self.app = app
        self.planning = planning

    def _result(self, result):
        """Attach the installation ID to each device or plan result."""
        return {"installation_id": self.planning.installation_id, **result}

    async def get_plan_history(self, *, before=None):
        """Read only retained plan identities, with a cursor for older publications."""
        try:
            rows = await asyncio.to_thread(
                self.planning.repository.list_plans, limit=_MAX_PLANS + 1, before=before
            )
        except (ValueError, TypeError):
            raise PlanningToolError("Choose a retained plan-history cursor.") from None
        except OSError:
            raise PlanningToolError("Plan archive unavailable. Check storage and retry.") from None
        return self._result(
            {
                "plans": rows[:_MAX_PLANS],
                "next_before": rows[_MAX_PLANS - 1]["plan_id"] if len(rows) > _MAX_PLANS else None,
            }
        )

    async def get_plan_window(self, *, start, end, plan_id=None):
        """Combine frozen tariff and optimizer flows with comparable independent costs."""
        window = _period(start, end, _MAX_PLAN_WINDOW)
        active = None
        if plan_id is None:
            _, _, active = command_mode(self.planning.repository, self.planning.live)
            if active is None:
                raise PlanningToolError("There is no active plan.")
            plan_id = active["plan_id"]
        try:
            plan, financial = await self.app[PLAN_WINDOW](plan_id, window, plan=active)
        except web.HTTPNotFound:
            raise PlanningToolError("Original plan not found.") from None
        except (OSError, ValueError, TypeError, KeyError):
            raise PlanningToolError(
                "Original plan evidence is unavailable. Check storage and retry."
            ) from None
        return self._result(
            {
                **self.planning._plan_fields(plan),
                **financial,
                **_plan_intervals(plan, window),
            }
        )

    async def get_device_status(self, *, kind, device_id=None, from_time=None):
        """List available devices or explain one device with its original timeline."""
        if kind not in _DEVICE_READERS:
            raise PlanningToolError("Choose ev, thermal or cycle for the device kind.")
        try:
            lower = _instant(from_time) if from_time is not None else None
        except (ValueError, OverflowError):
            raise PlanningToolError(
                "Provide an ISO timestamp with an explicit UTC offset."
            ) from None
        if lower is not None and (device_id is None or kind == "cycle"):
            raise PlanningToolError("Choose an EV charge point or thermal device for the timeline.")
        document = await self.app[_DEVICE_READERS[kind]]()
        if kind == "ev":
            return self._result(self._ev_status(document, device_id, lower))
        return self._result(_other_devices(kind, document, device_id, lower))

    def _ev_status(self, document, device_id, lower):
        """Return EV intent and connect a requested charge point with its matched advice."""
        points, vehicles, requested = _ev_selection(document, device_id)
        _, _, plan = command_mode(self.planning.repository, self.planning.live)
        return {
            "kind": "ev",
            **_fields(document, ("issue", "timezone", "observed_at")),
            "points": [_ev_point(row) for row in points[:_MAX_DEVICES]],
            "vehicles": [_ev_vehicle(row) for row in vehicles[:_MAX_DEVICES]],
            "timeline": _ev_timeline(plan, requested, lower),
            "truncated": max(len(points), len(vehicles)) > _MAX_DEVICES,
        }


def _other_devices(kind, document, device_id, lower):
    """Return committed cycle or thermal evidence for the requested identifier."""
    thermal = kind == "thermal"
    project = _thermal_row if thermal else _cycle_row
    rows = _select(document["devices"], device_id, "id" if thermal else "entity_id")
    result = {
        "kind": kind,
        "issue": document.get("issue"),
        "devices": [project(row) for row in rows[:_MAX_DEVICES]],
        "truncated": len(rows) > _MAX_DEVICES,
    }
    if thermal:
        applications = _select(document["applications"], device_id)
        result["applications"] = [
            _fields(
                row,
                (
                    "id",
                    "name",
                    "kind",
                    "energy_entity",
                    "status",
                    "issue",
                    "actual_temperature_c",
                    "target_c",
                    "planning_status",
                ),
            )
            for row in applications[:_MAX_DEVICES]
        ]
        result["truncated"] |= len(applications) > _MAX_DEVICES
        if device_id is not None and rows:
            result["timeline"] = _thermal_timeline(rows[0], lower)
    return result
