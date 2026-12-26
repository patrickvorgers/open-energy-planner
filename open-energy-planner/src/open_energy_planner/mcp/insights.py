"""Expose bounded read-only diagnostics and operating summaries."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from aiohttp import web

from ..build_info import BUILD_STATUS
from ..contracts.api import SAVED_CONTRACT
from ..installation.api import INSTALLATION_SETTINGS
from ..notifications.api import NOTIFICATIONS
from ..optimization.performance import CALCULATION_DAY, CALCULATION_DETAIL, HISTORY_RETENTION_DAYS
from ..runtime.diagnostics.capture_summary import capture_summary
from ..storage.adapters.lifecycle.retention import (
    ALL_PLANS_HOURS,
    HOURLY_PLANS_DAYS,
    QUARTER_PLANS_DAYS,
)
from ..storage.api import STORAGE_CAPACITY, STORAGE_HISTORY
from .planning import PlanningToolError, _instant
from .reports import _DATE, _INSTANT, _fields, _tool
from .solver_capture import calculation_capture

_MAX_NOTIFICATIONS = 16
_MAX_DEVICES = 24
_MAX_CALCULATIONS = 30
_MAX_PROGRESS_SAMPLES = 32
_NOTICE_FIELDS = (
    "owner",
    "code",
    "title",
    "message",
    "level",
    "state",
    "since",
    "blocks",
    "action_label",
    "action_path",
    "stale",
)
_CALCULATION_FIELDS = (
    "id",
    "started_at",
    "finished_at",
    "duration_seconds",
    "strategy",
    "intervals",
    "reason",
    "plan_id",
    "currency",
    "solve_seconds",
    "build_seconds",
    "first_candidate_seconds",
    "worker_start_seconds",
    "financial_started_seconds",
    "stop_reason",
    "time_limit_seconds",
)
_CALCULATION_DETAIL_FIELDS = (
    *_CALCULATION_FIELDS,
    "timeout_progress",
    "ev_fallback_attempt",
    "reserve_proof",
)
_CONFIGURATION_FIELDS = (
    "version",
    "import_limit_w",
    "export_limit_w",
    "connection_phases",
    "fuse_a",
    "phase_voltage_v",
    "grid_power_entity",
    "grid_power_inverted",
    "grid_export_entity",
    "additional_grid_power_entities",
    "additional_grid_export_entities",
)
_DEVICE_FIELDS = (
    "id",
    "kind",
    "name",
    "energy_entity",
    "configured",
    "calibration",
    "reserve_status",
    "can_follow_grid",
    "can_curtail",
    "configuration",
)
_BUDGET_FIELDS = (
    "rule_id",
    "effective_from",
    "period_start",
    "cap_kwh",
    "measured_at",
    "used_kwh",
    "remaining_kwh",
    "export_since_opening_kwh",
)

INSIGHT_TOOLS = (
    _tool(
        "get_diagnostics",
        "Read current actionable OEP notifications, plan readiness and HA build contact.",
    ),
    _tool(
        "get_installation",
        "Read configured energy devices, grid limits, battery reserve and calibration.",
    ),
    _tool(
        "get_contract",
        "Read the saved price/bonus rule at a time and the current measured bonus budget.",
        {"at": _INSTANT},
    ),
    _tool(
        "get_planning_performance",
        "Read recent calculations for a day or one calculation with solver details.",
        {"day": _DATE, "calculation_id": "Calculation ID returned by the daily summary."},
    ),
    _tool(
        "get_solver_capture",
        "Read solver diagnostics for a calculation, or the latest opt-in local capture status.",
        {
            "calculation_id": "Calculation ID returned by get_planning_performance. Omit for local capture status only."
        },
    ),
    _tool(
        "get_data_storage",
        "Read active database capacity and recently retained daily size measurements.",
        {"period": "week, month or quarter. Defaults to month."},
    ),
)


class InsightTools:
    """Read the same domain owners as the corresponding screens."""

    def __init__(self, app, planning, directory):
        """Keep storage, notices and calculation ownership in their app services."""
        self.app = app
        self.planning = planning
        self.directory = Path(directory)

    def _result(self, result):
        """Attach the installation ID to each view."""
        return {"installation_id": self.planning.installation_id, **result}

    def get_diagnostics(self):
        """Return interpreted notices and build evidence without forwarding raw diagnostic detail."""
        document = self.app[NOTIFICATIONS].document()
        notices = document["notifications"]
        status = self.planning.get_planning_status()
        return self._result(
            {
                **_fields(
                    status,
                    (
                        "status",
                        "reason",
                        "latest_measurement_at",
                        "plan",
                        "home_assistant_acknowledged_plan_id",
                    ),
                ),
                "build_contact": _fields(
                    self.app[BUILD_STATUS](),
                    ("app", "integration", "integration_last_seen", "status", "blocking_mismatch"),
                ),
                "notifications": [
                    _fields(notice, _NOTICE_FIELDS) for notice in notices[:_MAX_NOTIFICATIONS]
                ],
                "unavailable_sources": document["unavailable_sources"],
                "truncated": len(notices) > _MAX_NOTIFICATIONS,
            }
        )

    async def get_installation(self):
        """Return configured device limits, calibration and source bindings relevant to energy planning."""
        document = await self.app[INSTALLATION_SETTINGS]()
        devices = [
            _fields(device, _DEVICE_FIELDS)
            for device in (document["devices"] or ())
            if device.get("configured")
        ]
        live = self.planning.live
        readings = () if live is None or live.configuration is None else live.configuration.bindings
        configuration = _fields(document["configuration"] or {}, _CONFIGURATION_FIELDS)
        return self._result(
            {
                "configured": document["configuration"] is not None,
                "configuration": configuration,
                "devices": devices[:_MAX_DEVICES],
                "meter_bindings": [
                    {
                        "role": binding.key,
                        "entity_id": binding.entity_id,
                        "quantity": binding.quantity,
                    }
                    for binding in readings[:_MAX_DEVICES]
                ],
                "warnings": document["warnings"],
                "configuration_unavailable": bool(document["issue"]),
                "truncated": max(len(devices), len(readings)) > _MAX_DEVICES,
            }
        )

    async def get_contract(self, *, at=None):
        """Return the chosen rule and only the budget measured for the currently active bonus."""
        try:
            timestamp = _instant(at) if at is not None else datetime.now(UTC)
        except (ValueError, OverflowError):
            raise PlanningToolError(
                "Provide an ISO timestamp with an explicit UTC offset."
            ) from None
        result = await self.app[SAVED_CONTRACT](timestamp)
        budget = result.get("current_bonus_budget")
        if budget is not None:
            result["current_bonus_budget"] = {
                **_fields(budget, _BUDGET_FIELDS),
                "available": budget.get("issue") is None,
                "next_step": "Check the Bonus budget panel for missing opening or export-meter evidence."
                if budget.get("issue")
                else None,
            }
        return self._result({"at": timestamp.isoformat(), **result})

    async def get_planning_performance(self, *, day=None, calculation_id=None):
        """Read the latest or slowest recorded calculations and allow a detailed follow-up."""
        if calculation_id is not None:
            if day is not None:
                raise PlanningToolError("Choose either a day or a calculation ID.")
            row = await self._calculation_detail(calculation_id)
            progress = row.get("progress", [])
            return self._result(
                {
                    "calculation": {
                        **_fields(row, _CALCULATION_DETAIL_FIELDS),
                        "progress": progress[-_MAX_PROGRESS_SAMPLES:],
                    },
                    "progress_truncated": len(progress) > _MAX_PROGRESS_SAMPLES,
                }
            )
        result = await self.app[CALCULATION_DAY](day)
        rows = result.pop("calculations")
        slowest = max(rows, key=lambda row: row["duration_seconds"], default=None)
        return self._result(
            {
                **result,
                "count": len(rows),
                "calculations": [
                    _fields(row, _CALCULATION_FIELDS) for row in rows[-_MAX_CALCULATIONS:]
                ],
                "slowest": _fields(slowest, _CALCULATION_FIELDS) if slowest else None,
                "truncated": len(rows) > _MAX_CALCULATIONS,
            }
        )

    async def _calculation_detail(self, calculation_id):
        """Use the same retained identity and error handling for both solver views."""
        try:
            return await self.app[CALCULATION_DETAIL](calculation_id)
        except (web.HTTPNotFound, web.HTTPGone):
            raise PlanningToolError("Calculation not found in retained history.") from None

    async def get_solver_capture(self, *, calculation_id=None):
        """Check recorded evidence without returning inputs or starting a solve."""
        if calculation_id is None:
            return self._result(await asyncio.to_thread(capture_summary, self.directory))
        recorded = await self._calculation_detail(calculation_id)
        return self._result(await calculation_capture(self.directory, calculation_id, recorded))

    async def get_data_storage(self, *, period="month"):
        """Read observed capacity and bounded growth without connection or recovery secrets."""
        if period not in ("week", "month", "quarter"):
            raise PlanningToolError("Choose week, month or quarter for database growth.")
        capacity = await self.app[STORAGE_CAPACITY]()
        try:
            history = await self.app[STORAGE_HISTORY](period)
        except (OSError, ValueError, TypeError, KeyError):
            history = {
                "issue": "Database growth history is unavailable. Check the database connection."
            }
        return self._result(
            {
                "capacity": capacity,
                "growth": history,
                "retention": {
                    "all_plans_hours": ALL_PLANS_HOURS,
                    "quarter_plan_days": QUARTER_PLANS_DAYS,
                    "hourly_plan_days": HOURLY_PLANS_DAYS,
                    "planning_performance_days": HISTORY_RETENTION_DAYS,
                },
            }
        )
