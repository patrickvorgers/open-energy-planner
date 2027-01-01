"""Publish independent per-device commands only after full physical and financial validation."""

from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from math import ceil
from uuid import uuid4

from open_energy_planner.core.units import FULL_SOC_PERCENT, WATTS_PER_KW
from open_energy_planner.installation.monthly_peak import peak_summary

from ..build_info import RELEASE
from ..planning_policy import HA_EXECUTION_WINDOW, command_deadline
from .battery_dispatch import fixed_dispatch, grid_dispatch, project_battery_dispatch
from .battery_flows import battery_flow_attribution
from .battery_soc_projection import battery_soc_projection
from .calibration import calibration_hold_ends, calibration_restricts
from .grid_power_projection import grid_power_projection
from .surplus_following import mark_solar_surplus_step
from .validation import DEFAULT_VALIDATION_TOLERANCE, island_command_power

PLAN_SCHEMA_VERSION = 3
WHOLE_WATT_TOLERANCE = 1e-05
CALIBRATION_ENERGY_ROUNDOFF_KWH = 1e-07
ZERO_GRID_MAX_EXCHANGE_W = 50
HA_HANDOFF_MARGIN = timedelta(minutes=1)


def _battery_groups(problem, segments, hold_ends, *, grid_connected):
    """Freeze calibration rules at group start and require every segment for grid following."""
    units = {unit.device_id: unit for unit in problem.batteries}
    stored = {identity: unit.battery.initial_kwh for identity, unit in units.items()}
    groups = {}
    for interval_index, segment in enumerate(segments):
        interval, flow, route = segment
        group = interval.control_group or interval_index
        if group not in groups:
            restricted = {
                identity
                for identity, unit in units.items()
                if calibration_restricts(unit, hold_ends[identity], interval.start, not groups)
            }
            groups[group] = _BatteryGroup(set(units) - restricted, restricted)
        # Use the same power margin even when replanning shortens the first interval.
        grid_exchange_w = (
            (abs(flow.grid_import) + abs(flow.grid_export)) * WATTS_PER_KW / interval.duration_h
        )
        eligible = (
            _grid_followers(
                units, stored, grid_exchange_w, _blocked_followers(flow.batteries, route)
            )
            if grid_connected
            else set()
        )
        selection = groups[group]
        selection.followers.intersection_update(eligible)
        # One calibration setpoint spans billing segments, including full-battery clipping.
        if route is not None:
            selection.record_calibration_import(route)
        stored.update({battery.device_id: battery.end_kwh for battery in flow.batteries})
    return groups


def _blocked_followers(batteries, routes):
    """Preserve planned charging whose source is the grid or cannot be proved to be solar."""
    blocked = set()
    for battery in batteries:
        if battery.charge_kwh <= DEFAULT_VALIDATION_TOLERANCE:
            continue
        charge = (routes or {}).get(battery.device_id, {}).get("charge", {})
        if (
            not charge
            or charge.get("grid_import", 0) > WHOLE_WATT_TOLERANCE
            or charge.get("other", 0) > DEFAULT_VALIDATION_TOLERANCE
        ):
            blocked.add(battery.device_id)
    return blocked


def _can_follow_grid(unit, stored_kwh):
    """Require local regulation capability and enough stored energy to follow the grid."""
    return unit.can_follow_grid and stored_kwh >= unit.battery.minimum_kwh


def _grid_followers(units, stored, grid_exchange_w, blocked):
    """Select permitted batteries with enough stored energy for a near-zero exchange."""
    if grid_exchange_w > ZERO_GRID_MAX_EXCHANGE_W + WHOLE_WATT_TOLERANCE:
        return set()
    return {
        identity
        for identity, unit in units.items()
        if identity not in blocked and _can_follow_grid(unit, stored[identity])
    }


@dataclass
class _BatteryGroup:
    """Track the followers and one fixed calibration request per battery in a control group."""

    followers: set[str]
    restricted: set[str]
    calibration_commands: dict[str, int] = field(default_factory=dict)
    calibration_import: dict[str, float] = field(default_factory=dict)

    def record_calibration_import(self, routes):
        """Keep planned grid charging permission stable through a calibration control group."""
        for identity in self.restricted:
            imports = routes.get(identity, {}).get("charge", {}).get("grid_import", 0)
            self.calibration_import[identity] = self.calibration_import.get(identity, 0) + imports


def _battery_power_w(unit, battery, duration_h, calibration_charge, *, islanded=False):
    """Round only the bounded final calibration charge before validating whole watts."""
    power = (battery.discharge_kwh - battery.charge_kwh) * WATTS_PER_KW / duration_h
    if islanded and not unit.calibration_charge:
        return island_command_power(power)
    if (
        calibration_charge
        and power <= 0
        and abs(battery.end_kwh - unit.battery.capacity_kwh) <= CALIBRATION_ENERGY_ROUNDOFF_KWH
    ):
        power = -ceil(max(0, -power) - WHOLE_WATT_TOLERANCE)
    rounded = round(power)
    if abs(power - rounded) > WHOLE_WATT_TOLERANCE:
        raise ValueError("Fractional device command")
    return rounded


def _battery_commands(units, batteries, interval, group, routes, *, grid_connected, islanded):
    """Map terminal DC energy to signed whole watts, keeping one calibration target per group."""
    commands = {}
    for battery in batteries:
        unit = units[battery.device_id]
        calibration_charge = unit.calibration_charge and battery.device_id in group.restricted
        power = _battery_power_w(
            unit, battery, interval.duration_h, calibration_charge, islanded=islanded
        )
        if calibration_charge:
            power = group.calibration_commands.setdefault(battery.device_id, power)
        following = battery.device_id in group.followers
        command = {
            "kind": "battery",
            "mode": "follow_grid_target" if following else "fixed_power",
            "power_w": None if following else power,
        }
        if routes is not None:
            command["dispatch"] = _planned_dispatch(
                unit, power, group, routes, interval.start, grid_connected=grid_connected
            )
        commands[battery.device_id] = command
    return commands


def _planned_dispatch(unit, power, group, routes, start, *, grid_connected):
    """Use the whole-group source for calibration and the validated route otherwise."""
    identity = unit.device_id
    if identity in group.followers:
        return grid_dispatch(*unit.terminal_power_limits(start))
    route = routes.get(identity, {})
    if unit.calibration_charge and identity in group.restricted:
        route = {"charge": {"grid_import": group.calibration_import[identity]}}
    return fixed_dispatch(power, route, grid_connected=grid_connected)


def _ev_command_power(work, power_w):
    """Preserve true idle and serialize supported on/off or variable charging power."""
    if abs(power_w) <= WHOLE_WATT_TOLERANCE:
        return 0
    if work.control == "on_off":
        return round(power_w)
    return min(work.maximum_w, max(work.minimum_w, power_w))


def _add_non_battery_commands(problem, flow, commands, duration_hours):
    """Add PV, EV and thermal controls, preserving source identity and collision checks."""
    _add_solar_commands(problem, flow, commands)
    _add_ev_commands(problem, flow, commands)
    _add_thermal_commands(problem, flow, commands, duration_hours)


def _add_solar_commands(problem, flow, commands):
    """Publish curtailment commands for controllable PV sources with collision checks."""
    for source in problem.pv_sources:
        if not source.can_curtail:
            continue
        solar_flow = next(row for row in flow.solar if row.source_id == source.source_id)
        if source.source_id in commands:
            raise ValueError("PV and battery command identities collide")
        commands[source.source_id] = {"kind": "solar", "enabled": solar_flow.enabled}


def _add_ev_commands(problem, flow, commands):
    """Publish serialized EV charging power for every selected point."""
    for work, vehicle_flow in zip(problem.ev_work, flow.ev, strict=True):
        commands[work.point_id] = {
            "kind": "ev",
            "power_w": _ev_command_power(work, vehicle_flow.power_w),
            "vehicle_id": work.vehicle_id,
            "session_id": work.session_id,
        }


def _add_thermal_commands(problem, flow, commands, duration_hours):
    """Publish thermal power and optional buffer delivery for every selected appliance."""
    for work, heating in zip(problem.thermal_work, flow.thermal, strict=True):
        if work.device_id in commands:
            raise ValueError("Thermal command identity collides with another device")
        commands[work.device_id] = {"kind": "thermal", "power_w": round(heating.power_w)}
        if heating.buffer is not None:
            target = commands[work.device_id]
            target["buffer_mode"] = heating.buffer.mode.value
            if target["buffer_mode"] == "use_buffer":
                delivery = round(heating.buffer.delivered_kwh * WATTS_PER_KW / duration_hours, 6)
                target["buffer_delivery_w"] = min(work.buffer.delivery_w, delivery)


def _append_step(steps, step, *, require_adjacency):
    """Extend equal controls inside a group or compact them across an already continuous EV plan."""
    if steps and _same_controls(steps[-1], step, require_adjacency):
        steps[-1]["end"] = step["end"]
    else:
        steps.append(step)


def _same_controls(previous, step, require_adjacency):
    """Keep distinct instructions and optionally respect their time boundary."""
    if require_adjacency and previous["end"] != step["start"]:
        return False
    return all(previous[key] == step[key] for key in ("devices", "grid_control_mode"))


def _plan_steps(problem, flows, hold_ends, routes, *, grid_connected):
    """Build device steps across billing boundaries, preserving each observable control change."""
    steps = []
    units = {unit.device_id: unit for unit in problem.batteries}
    groups = _battery_groups(
        problem,
        zip(problem.intervals, flows, routes, strict=True),
        hold_ends,
        grid_connected=grid_connected,
    )
    previous_group = None
    for interval_index, (interval, flow, route) in enumerate(
        zip(problem.intervals, flows, routes, strict=True)
    ):
        group_key = interval.control_group or interval_index
        group = groups[group_key]
        commands = _battery_commands(
            units,
            flow.batteries,
            interval,
            group,
            route,
            grid_connected=grid_connected,
            islanded=problem.islanded,
        )
        _add_non_battery_commands(problem, flow, commands, interval.duration_h)
        step = {
            "start": interval.start.isoformat(),
            "end": (interval.start + timedelta(hours=interval.duration_h)).isoformat(),
            "grid_control_mode": "zero_grid" if group.followers else "inactive",
            "devices": commands,
        }
        if group_key == previous_group:
            _append_step(steps, step, require_adjacency=True)
        else:
            steps.append(step)
        previous_group = group_key
    if problem.ev_work:
        compact = []
        for step in steps:
            _append_step(compact, step, require_adjacency=False)
        steps = compact
    return steps


def _validate_controlled_components(snapshot, starts):
    """Require owned EV and thermal loads and verify coverage for scheduled appliance work."""
    from open_energy_planner.demand.calculation.composition import validate_components

    problem = snapshot.problem
    ev_sources = {
        tuple(row["work"][key] for key in ("point_id", "vehicle_id", "session_id")): row[
            "energy_entity"
        ]
        for row in snapshot.ev_evidence
    }
    thermal_sources = {
        row["configuration"]["id"]: row["configuration"]["energy_entity"]
        for row in snapshot.thermal_evidence
    }
    if (
        len(ev_sources) != len(snapshot.ev_evidence)
        or set(ev_sources)
        != {(work.point_id, work.vehicle_id, work.session_id) for work in problem.ev_work}
        or len(thermal_sources) != len(snapshot.thermal_evidence)
        or set(thermal_sources) != {work.device_id for work in problem.thermal_work}
    ):
        raise ValueError("Household component ownership unavailable")
    validate_components(
        replace(
            problem, appliances=tuple(work for work in problem.appliances if work.task_id in starts)
        ),
        snapshot.load_components,
        controlled_entities=tuple(ev_sources.values()) + tuple(thermal_sources.values()),
    )


def _ev_context(snapshot):
    """Bind executable EV commands to their original sessions, power bounds and deadlines."""
    continuation = {
        row["work"]["point_id"]: row["continuation_until"].isoformat()
        for row in snapshot.ev_evidence
        if row.get("continuation_until") is not None
    }
    return {
        "revision": snapshot.ev_revision,
        "work": [
            {
                **{
                    key: getattr(work, key)
                    for key in (
                        "point_id",
                        "vehicle_id",
                        "session_id",
                        "maximum_w",
                        "minimum_w",
                        "control",
                    )
                },
                "ready_at": work.ready_at.isoformat(),
                "deadline": work.deadline.isoformat(),
                **(
                    {"continuation_until": continuation[work.point_id]}
                    if work.point_id in continuation
                    else {}
                ),
            }
            for work in snapshot.problem.ev_work
        ],
    }


def _appliance_schedule(problem, starts):
    """Project only admitted cycles, retaining their exact duration and interval energy."""
    schedule = []
    for work in problem.appliances:
        if work.task_id not in starts:
            continue
        start = starts[work.task_id]
        schedule.append(
            {
                "task_id": work.task_id,
                "entity_id": work.entity_id,
                "start": start.isoformat(),
                "end": (start + timedelta(seconds=work.profile.duration_seconds)).isoformat(),
                "energy_kwh": work.profile.energy_kwh,
                "interval_kwh": [
                    work.profile.energy(
                        start, interval.start, interval.start + timedelta(hours=interval.duration_h)
                    )
                    for interval in problem.intervals
                ],
            }
        )
    return schedule


def _ev_schedule(work_items, flows):
    """Report stored kWh, predicted SoC and remaining demand for each planned EV session."""
    schedule = []
    for work in work_items:
        planned_kwh = sum(
            next(row.stored_kwh for row in flow.ev if row.session_id == work.session_id)
            for flow in flows
        )
        schedule.append(
            {
                "point_id": work.point_id,
                "vehicle_id": work.vehicle_id,
                "session_id": work.session_id,
                "deadline": work.deadline.isoformat(),
                "initial_soc": work.initial_soc,
                "target_soc": work.target_soc,
                "required_kwh": work.required_kwh,
                "planned_kwh": planned_kwh,
                "predicted_soc": work.initial_soc
                + planned_kwh / work.capacity_kwh * FULL_SOC_PERCENT,
                "shortfall_kwh": max(0, work.required_kwh - planned_kwh),
            }
        )
    return schedule


def _ere_schedule(problem, plan):
    """Expose timing evidence only for eligible sessions with a projected booking cap."""
    return {
        "periods": [
            {
                "start": credit.start.isoformat(),
                "end": credit.end.isoformat(),
                "sessions": [
                    work.session_id for work in problem.ev_work if work.point_id in credit.point_ids
                ],
            }
            for credit in problem.ere_credits
        ],
        "timing": dict(plan.ere_timing),
        "expected_income": plan.costs.ere_income,
    }


def _calibration_forecast(problem, hold_ends):
    """Record the measured or predicted hold end independently of native decisions."""
    forecast = {}
    for unit in problem.batteries:
        if not (unit.calibration_charge or unit.calibration_hold_until is not None):
            continue
        hold_hours = unit.calibration_hold_hours
        hold_until = (
            hold_ends[unit.device_id]
            if unit.calibration_due_at is not None
            else unit.calibration_hold_until
        )
        forecast[unit.device_id] = {
            "hold_hours": hold_hours,
            "hold_until": hold_until.isoformat() if hold_until is not None else None,
            "estimated": unit.calibration_charge,
        }
    return forecast


def _calibration_command_cutoff(steps, calibration):
    """Stop before a command that assumes calibration has completed."""
    conditional = {
        identity: datetime.fromisoformat(record["hold_until"])
        for identity, record in calibration.items()
        if record["hold_until"] is not None
    }
    for step in steps:
        start = datetime.fromisoformat(step["start"])
        if any(
            start >= end
            and (
                step["devices"][identity]["mode"] == "follow_grid_target"
                or step["devices"][identity]["power_w"] > 0
            )
            for identity, end in conditional.items()
        ):
            return start
    return None


def _command_valid_until(snapshot, now, calibration_cutoff):
    """Keep the original planning offer bounded independently of a peer acceptance."""
    last = snapshot.problem.intervals[-1]
    return min(
        last.start + timedelta(hours=last.duration_h),
        command_deadline(now),
        snapshot.future_valid_until or command_deadline(now),
        calibration_cutoff or command_deadline(now),
    ).isoformat()


def plan_document(snapshot, result, costs, now):
    """Build a complete compatible envelope with typed commands and immutable physical evidence.

    Require matched EV/thermal source identities and complete component coverage
    for emitted controls. The independently validated result determines which
    optional cycles actually emit a schedule. Omitted cycles do not block ordinary
    household publication. Preserve all original work in the archived snapshot.

    Raises:
        ValueError: Controlled source ownership, coverage or command mapping is invalid.
    """
    problem = snapshot.problem
    plan = result.plan
    starts = dict(plan.appliance_starts)
    _validate_controlled_components(snapshot, starts)
    hold_ends = calibration_hold_ends(problem, plan)
    record = snapshot.record()
    expected_flows = [asdict(flow_item) for flow_item in plan.flows]
    routes = battery_flow_attribution(record["problem"], expected_flows)
    steps = _plan_steps(
        problem,
        plan.flows,
        hold_ends,
        routes or [{}] * len(expected_flows),
        grid_connected=not snapshot.island_mode and not problem.islanded,
    )
    calibration = _calibration_forecast(problem, hold_ends)
    calibration_cutoff = _calibration_command_cutoff(steps, calibration)
    mark_solar_surplus_step(problem, plan.flows, steps, grid_margin_w=ZERO_GRID_MAX_EXCHANGE_W)
    return {
        "schema": PLAN_SCHEMA_VERSION,
        "release": RELEASE,
        "plan_id": str(uuid4()),
        "config_revision": snapshot.config_revision,
        "generated_at": now.isoformat(),
        "valid_until": _command_valid_until(snapshot, now, calibration_cutoff),
        **({"execution_cutoff": calibration_cutoff.isoformat()} if calibration_cutoff else {}),
        "strategy": snapshot.strategy,
        "solution_status": result.status.value,
        "input_snapshot_id": snapshot.snapshot_id,
        "input_sha256": snapshot.digest,
        "input_snapshot": record,
        "island_mode": snapshot.island_mode,
        **(
            {"grid_mode_boundary": snapshot.grid_mode_boundary}
            if snapshot.grid_mode_boundary
            else {}
        ),
        **(
            {"battery_power_overrides": snapshot.battery_power_overrides}
            if snapshot.battery_power_overrides
            else {}
        ),
        **(
            {"battery_override_boundary": snapshot.battery_override_boundary}
            if snapshot.battery_override_boundary
            else {}
        ),
        "command_resolution_w": 1,
        "battery_power_side": "battery_terminal_dc",
        "device_commands": True,
        "thermal_context": {
            "revision": snapshot.thermal_revision,
            "devices": [deepcopy(row["configuration"]) for row in snapshot.thermal_evidence],
        },
        "ev_context": _ev_context(snapshot),
        "independent_costs": asdict(costs),
        "expected_flows": expected_flows,
        **(
            {"monthly_peaks": peak_summary(problem.monthly_peak, problem.intervals, plan.flows)}
            if problem.monthly_peak is not None
            else {}
        ),
        "expected_bonuses": [asdict(bonus_result) for bonus_result in plan.export_bonus_results],
        "steps": steps,
        **({"battery_calibration": calibration} if calibration else {}),
        "appliance_schedule": _appliance_schedule(problem, starts),
        "ev_schedule": _ev_schedule(problem.ev_work, plan.flows),
        **({"ere": _ere_schedule(problem, plan)} if problem.ere_credits else {}),
    }


def simulation_document(original, problem, plan, costs, *, status):
    """Project validated alternative flows for Planning without creating an executable plan."""
    expected_flows = [asdict(flow) for flow in plan.flows]
    routes = battery_flow_attribution(asdict(problem), expected_flows)
    hold_ends = calibration_hold_ends(problem, plan)
    steps = _plan_steps(
        problem,
        plan.flows,
        hold_ends,
        routes or [{}] * len(expected_flows),
        grid_connected=not problem.islanded,
    )
    for step in steps:
        for device in step["devices"].values():
            device.pop("dispatch", None)
    return {
        **original,
        "device_commands": False,
        "solution_status": status.value,
        "independent_costs": costs,
        "expected_flows": expected_flows,
        "expected_bonuses": [asdict(bonus) for bonus in plan.export_bonus_results],
        "appliance_schedule": _appliance_schedule(problem, dict(plan.appliance_starts)),
        "ev_schedule": _ev_schedule(problem.ev_work, plan.flows),
        "steps": steps,
        **({"ere": _ere_schedule(problem, plan)} if problem.ere_credits else {}),
    }


def _bound_execution_offer(document, handoff_at):
    """Allow transfer margin. Home Assistant clips the offer at acceptance."""
    start = handoff_at - HA_HANDOFF_MARGIN
    end = handoff_at + HA_EXECUTION_WINDOW + HA_HANDOFF_MARGIN
    steps = []
    for step in document["steps"]:
        left = max(start, datetime.fromisoformat(step["start"]))
        right = min(end, datetime.fromisoformat(step["end"]))
        if left < right:
            steps.append({**step, "start": left.isoformat(), "end": right.isoformat()})
    if not steps:
        return None
    document["steps"] = steps
    document["valid_until"] = steps[-1]["end"]
    document["bounded_execution"] = True
    _bound_display_forecasts(document, datetime.fromisoformat(steps[0]["start"]), end)
    return document


def _bound_display_forecasts(document, start, end):
    """Retain the original SoC sample times and the grid forecast active at each boundary."""
    if soc := document.get("battery_soc"):
        sample_indices = [
            sample_index
            for sample_index, stamp in enumerate(soc["ends"])
            if start < datetime.fromisoformat(stamp) <= end
        ]
        document["battery_soc"] = {
            "ends": [soc["ends"][sample_index] for sample_index in sample_indices],
            "percent": {
                device: [values[sample_index] for sample_index in sample_indices]
                for device, values in soc["percent"].items()
            },
        }
    if grid := document.get("grid_power"):
        ends, watts = [], []
        for stamp, value in zip(grid["ends"], grid["watts"], strict=True):
            boundary = datetime.fromisoformat(stamp)
            if boundary <= start:
                continue
            ends.append(min(boundary, end).isoformat())
            watts.append(value)
            if boundary >= end:
                break
        document["grid_power"] = {"ends": ends, "watts": watts}


def execution_document(plan, *, handoff_at=None):
    """Keep native execution transport bounded, leaving original physical/financial evidence in the archive API."""
    if plan is None or not _has_battery_dispatch(plan):
        return None
    document = deepcopy(
        {
            key: value
            for key, value in plan.items()
            if key
            in {
                "schema",
                "release",
                "plan_id",
                "config_revision",
                "generated_at",
                "valid_until",
                "strategy",
                "solution_status",
                "input_snapshot_id",
                "input_sha256",
                "command_resolution_w",
                "battery_power_side",
                "device_commands",
                "grid_mode_boundary",
                "battery_power_overrides",
                "battery_override_boundary",
                "island_mode",
                "execution_cutoff",
                "steps",
                "ev_context",
                "thermal_context",
            }
        }
    )
    for step in document.get("steps", ()):
        project_battery_dispatch(step)
    if forecast := battery_soc_projection(plan):
        document["battery_soc"] = forecast
    if forecast := grid_power_projection(plan):
        document["grid_power"] = forecast
    return _bound_execution_offer(document, handoff_at) if handoff_at is not None else document


def _has_battery_dispatch(plan):
    """Wait for a current plan when upgrading from a command without permission evidence."""
    return all(
        "dispatch" in target
        for step in plan.get("steps", ())
        for target in step.get("devices", {}).values()
        if target.get("kind") == "battery"
    )
