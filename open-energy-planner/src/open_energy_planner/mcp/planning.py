"""Project bounded, read-only MCP views from committed planning and observation evidence."""

from datetime import UTC, datetime, timedelta

from ..home_assistant.plan_api import command_mode
from ..planning_policy import FINE_INTERVAL_MINUTES


class PlanningToolError(ValueError):
    """Carry a user-facing input or plan-availability error."""


def _instant(value):
    """Require an ISO timestamp with an explicit UTC offset."""
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Provide an ISO timestamp with an explicit UTC offset.")
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("Provide an ISO timestamp with an explicit UTC offset.")
    return timestamp.astimezone(UTC)


def _quarter(timestamp):
    """Align the selected point to the shared UTC chart quarter."""
    start = timestamp.replace(
        minute=timestamp.minute // FINE_INTERVAL_MINUTES * FINE_INTERVAL_MINUTES,
        second=0,
        microsecond=0,
    )
    return start, start + timedelta(minutes=FINE_INTERVAL_MINUTES)


def _end(interval):
    """Read the recorded interval's absolute end from its elapsed duration."""
    return _instant(interval["start"]) + timedelta(hours=interval["duration_h"])


def _segment(interval, flow, rates, coverage):
    """Project only the energy and original prices within the covered time range."""
    start, end = coverage
    fraction = (end - start) / (_end(interval) - _instant(interval["start"]))
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "import_rate_per_kwh": interval["buy_price"],
        "export_rate_per_kwh": interval["sell_price"],
        "price_kind": rates.get("price_kind"),
        "grid_import_kwh": flow["grid_import"] * fraction,
        "grid_export_kwh": flow["grid_export"] * fraction,
        "forecast_load_kwh": interval["load_kwh"] * fraction,
        "forecast_available_solar_dc_kwh": interval["pv_kwh"] * fraction,
        "battery_charge_dc_kwh": sum(row["charge_kwh"] for row in flow["batteries"]) * fraction,
        "battery_discharge_dc_kwh": sum(row["discharge_kwh"] for row in flow["batteries"])
        * fraction,
        "ev_charge_ac_kwh": sum(row["ac_kwh"] for row in flow.get("ev", [])) * fraction,
    }


def _interval_segments(plan, start, end):
    """Use the covered part of each frozen planning interval and retain price provenance."""
    snapshot = plan["input_snapshot"]
    tariffs = list(snapshot.get("tariff_evidence", ()))
    for interval, flow in zip(
        snapshot["problem"]["intervals"], plan["expected_flows"], strict=True
    ):
        interval_start = _instant(interval["start"])
        covered_start, covered_end = max(start, interval_start), min(end, _end(interval))
        if covered_start < covered_end:
            rates = next(
                (
                    row
                    for row in tariffs
                    if _instant(row["start"]) <= interval_start < _instant(row["end"])
                ),
                {},
            )
            yield _segment(interval, flow, rates, (covered_start, covered_end))


def _ev_report(ev, now, plan_snapshot):
    """Separate recent charge observations from the measurements frozen into a plan."""
    report = ev.report
    if report is None:
        return None
    points = ev.live(now)
    frozen = {
        row["work"]["point_id"]: row.get("recognition", {}).get("captured_at")
        for row in plan_snapshot.get("ev_evidence", [])
    }
    return {
        "observed_at": report["at"],
        "fresh": bool(points),
        "points": [
            {
                "charge_point_id": point["id"],
                "connected": point.get("connected"),
                "power_w": point.get("power_w"),
                "plan_observed_at": frozen.get(point["id"]),
            }
            for point in points
        ],
    }


class PlanningTools:
    """Read current app evidence without scheduling jobs, writing state or reading full archives."""

    def __init__(self, repository, planner, live, ev):
        """Bind the same app services used by Home Assistant and the Planning view."""
        self.repository = repository
        self.planner = planner
        self.live = live
        self.ev = ev
        self.installation_id = repository.state["instance_id"]

    @staticmethod
    def _plan_fields(plan):
        """Share plan identity and cost context across MCP reads."""
        return {
            "plan_id": plan["plan_id"],
            "generated_at": plan["generated_at"],
            "valid_until": plan["valid_until"],
            "strategy": plan["strategy"],
            "currency": plan.get("currency"),
        }

    def get_active_plan(self):
        """Return the active plan's horizon, command deadline and independent economic costs."""
        state, _, plan = command_mode(self.repository, self.live)
        if plan is None:
            return {"installation_id": state["instance_id"], "plan": None}
        intervals = plan["input_snapshot"]["problem"]["intervals"]
        return {
            "installation_id": state["instance_id"],
            "plan": {
                **self._plan_fields(plan),
                "start": intervals[0]["start"],
                "end": _end(intervals[-1]).isoformat(),
                "economic_costs": plan["independent_costs"],
            },
        }

    def get_plan_interval(self, *, at, plan_id=None):
        """Reject superseded plans and report only evidence within the requested quarter."""
        try:
            start, end = _quarter(_instant(at))
        except (ValueError, OverflowError):
            raise PlanningToolError(
                "Provide an ISO timestamp with an explicit UTC offset."
            ) from None
        state, _, plan = command_mode(self.repository, self.live)
        if plan is None:
            raise PlanningToolError("There is no active plan.")
        if plan_id is not None and plan_id != plan["plan_id"]:
            raise PlanningToolError("The requested plan is no longer active.")
        segments = list(_interval_segments(plan, start, end))
        if not segments:
            raise PlanningToolError("The selected quarter is outside the active plan.")
        return {
            "installation_id": state["instance_id"],
            **self._plan_fields(plan),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "segments": segments,
        }

    def get_planning_status(self):
        """Report planner status, accepted measurements and the Home Assistant receipt."""
        state, _, plan = command_mode(self.repository, self.live)
        observed = self.live.report if self.live else None
        snapshot = plan["input_snapshot"] if plan else {}
        return {
            "installation_id": state["instance_id"],
            "status": self.planner.status,
            "reason": self.planner.reason,
            "enabled": state["enabled"],
            "latest_measurement_at": observed.captured_at.isoformat() if observed else None,
            "plan": {**self._plan_fields(plan), "measured_at": snapshot.get("measured_at")}
            if plan
            else None,
            "home_assistant_acknowledged_plan_id": state["acknowledged_plan"],
            "ev_observation": _ev_report(self.ev, datetime.now(UTC), snapshot),
        }
