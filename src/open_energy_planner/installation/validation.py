"""Independent arithmetic checks for multi-inverter physics, saturation and financial settlement."""

from dataclasses import dataclass, fields
from datetime import timedelta
from math import ceil, isfinite

from open_energy_planner.core.electrical import (
    PHASES,
    ev_works_without_phase_room,
    phase_share,
)
from open_energy_planner.core.units import WATTS_PER_KW, WHOLE_WATT_STEP_EPSILON_KWH

from ..appliances.ev.ere import credit_income
from ..optimization.domain import Costs
from ..optimization.export_bonus import settle
from .calibration import calibration_hold_ends, calibration_restricts
from .model import BatteryFlow, InstallationPlan, InverterFlow, PVFlow
from .soc_limits import direction_caps, soc_command_allowed

DEFAULT_VALIDATION_TOLERANCE = 1e-07
WHOLE_WATT_TOLERANCE = 1e-05


def island_command_power(power):
    """Project a forecast to whole watts without increasing the requested magnitude."""
    rounded = round(power)
    return rounded if abs(power - rounded) <= WHOLE_WATT_TOLERANCE else int(power)


def _require(condition, reason):
    """Reject invalid or incomplete evidence before it can become an HA command."""
    if not condition:
        raise ValueError(reason)


def _previous_bonus_counter(bonus, result, interval_index):
    """Use the accepted last counter only inside the same capped period."""
    if interval_index == 0:
        return bonus.initial_kwh
    if bonus.periods[interval_index] == bonus.periods[interval_index - 1]:
        return result.counters_kwh[interval_index - 1]
    return 0


def _validate_grid_exchange(problem, flow, duration_hours, tolerance):
    """Enforce the physical limits and a single direction for each grid interval."""
    for value, limit in (
        (flow.grid_import, problem.grid_import_limit_w * duration_hours / WATTS_PER_KW),
        (flow.grid_export, problem.grid_export_limit_w * duration_hours / WATTS_PER_KW),
    ):
        if not (isfinite(value) and -tolerance <= value <= limit + tolerance):
            raise ValueError("Grid bound")
    if not min(flow.grid_import, flow.grid_export) <= tolerance:
        raise ValueError("Grid direction")


def _validate_appliance_starts(problem, plan):
    """Check identities and timing against fixed starts and scheduling windows."""
    starts = dict(plan.appliance_starts)
    _require(
        len(starts) == len(plan.appliance_starts)
        and set(starts) <= {work.task_id for work in problem.appliances},
        "Appliance start identities",
    )
    for work in problem.appliances:
        if work.task_id not in starts:
            _require(work.fixed_start is None, "Committed appliance disappeared")
            continue
        start = starts[work.task_id]
        _require(start.utcoffset() is not None, "Aware appliance start")
        if work.fixed_start is not None:
            _require(start == work.fixed_start, "Committed appliance start changed")
        else:
            from open_energy_planner.appliances.cycles.model import (
                DURATION_ALLOWANCE_SECONDS,
                PROFILE_STEP_SECONDS,
            )

            _require(
                start >= max(work.ready_at, problem.intervals[0].start)
                and start.timestamp() % PROFILE_STEP_SECONDS == 0
                and start
                + timedelta(seconds=work.profile.duration_seconds + DURATION_ALLOWANCE_SECONDS)
                <= work.deadline
                and start + timedelta(seconds=work.profile.duration_seconds)
                <= problem.intervals[-1].start + timedelta(hours=problem.intervals[-1].duration_h),
                "Appliance time window",
            )
    return starts


def _validate_bonus_settlement(problem, plan, settled, close):
    """Validate reported bonus evidence and price the independently settled export."""
    _require(len(settled) == len(plan.export_bonus_results), "Missing bonus evidence")
    revenue = 0
    for rule, expected, reported in zip(
        problem.export_bonuses, settled, plan.export_bonus_results, strict=True
    ):
        _require(
            expected.rule_id == reported.rule_id
            and len(expected.quota_kwh) == len(reported.quota_kwh)
            and len(expected.counters_kwh) == len(reported.counters_kwh),
            "Bonus result shape",
        )
        _require(
            all(
                close(claimed_bonus, expected_bonus)
                for claimed_bonus, expected_bonus in zip(
                    (*expected.quota_kwh, *expected.counters_kwh),
                    (*reported.quota_kwh, *reported.counters_kwh),
                    strict=True,
                )
            ),
            "Bonus settlement",
        )
        revenue += sum(
            rate * quota_kwh for rate, quota_kwh in zip(rule.rates, expected.quota_kwh, strict=True)
        )
    return revenue


class _BatteryTrajectories:
    """Track stored energy, fixed calibration commands and wear for one plan check."""

    def __init__(self, problem, hold_ends, tolerance, close):
        """Seed per-battery stored energy and empty calibration and wear totals for this check."""
        self.batteries = problem.batteries
        self.islanded = problem.islanded
        self.tolerance = tolerance
        self.close = close
        self.stored = {unit.device_id: unit.battery.initial_kwh for unit in self.batteries}
        self.hold_ends = hold_ends
        self.group_starts = {}
        self.calibration_commands = {}
        self.calibration_active = {}
        self.wear = 0

    def _require_finite_energy(self, flow):
        """Reject nonfinite or negative battery terminal energy."""
        tolerance = self.tolerance
        _require(
            all(
                isfinite(value) and value >= -tolerance
                for value in (flow.charge_kwh, flow.discharge_kwh, flow.end_kwh)
            ),
            "Finite battery energy",
        )

    def _direction_cap(self, unit, endpoint, *, charging):
        """Return the active directional power cap for this terminal energy."""
        battery = unit.battery
        limits = unit.charge_soc_limits if charging else unit.discharge_soc_limits
        if not limits:
            return battery.charge_limit_w if charging else battery.discharge_limit_w
        return max(direction_caps(unit, endpoint, self.tolerance, charging=charging), default=0)

    def _require_terminal_bounds(self, unit, flow, step):
        """Check terminal power limits and exclusive battery direction."""
        charge_cap = self._direction_cap(unit, flow.end_kwh, charging=True)
        discharge_cap = self._direction_cap(unit, flow.end_kwh, charging=False)
        scheduled_charge, scheduled_discharge = unit.terminal_power_limits(step.start)
        duration_hours = step.duration_h
        charge_cap = min(charge_cap, scheduled_charge)
        discharge_cap = min(discharge_cap, scheduled_discharge)
        tolerance = self.tolerance
        _require(
            flow.charge_kwh <= charge_cap * duration_hours / WATTS_PER_KW + tolerance
            and flow.discharge_kwh <= discharge_cap * duration_hours / WATTS_PER_KW + tolerance
            and min(flow.charge_kwh, flow.discharge_kwh) <= tolerance,
            "Battery terminal bounds",
        )

    def _require_ceiling(self, flow, previous, maximum_kwh):
        """Allow measured excess to discharge only and block charging above the ceiling."""
        tolerance = self.tolerance
        if previous > maximum_kwh + tolerance:
            _require(
                flow.charge_kwh <= tolerance and flow.end_kwh <= previous + tolerance,
                "Battery maximum state of charge",
            )
        else:
            _require(
                flow.end_kwh <= maximum_kwh + tolerance,
                "Battery maximum state of charge",
            )

    def _checked_remaining_charge(self, unit, flow, step, calibration_charge):
        """Check terminal energy bounds and update the previous state for this battery."""
        battery = unit.battery
        previous = self.stored[unit.device_id]
        self._require_finite_energy(flow)
        self._require_terminal_bounds(unit, flow, step)
        _require(
            min(battery.minimum_kwh, previous) - self.tolerance
            <= flow.end_kwh
            <= battery.capacity_kwh + self.tolerance,
            "Battery reserve",
        )
        maximum_kwh = battery.capacity_kwh if calibration_charge else battery.charging_limit_kwh
        self._require_ceiling(flow, previous, maximum_kwh)
        _require(
            self.close(
                flow.end_kwh,
                previous
                + flow.charge_kwh * battery.charge_efficiency
                - flow.discharge_kwh / battery.discharge_efficiency,
            ),
            "Stored energy conservation",
        )
        remaining_charge = max(0, maximum_kwh - previous) / battery.charge_efficiency
        self.stored[unit.device_id] = flow.end_kwh
        return remaining_charge

    def _checked_power(self, unit, flow, duration_hours, calibration_charge):
        """Check rounding before the calibration group commits to its whole-watt request."""
        battery = unit.battery
        power = (flow.discharge_kwh - flow.charge_kwh) * WATTS_PER_KW / duration_hours
        if calibration_charge and power <= 0 and self.close(flow.end_kwh, battery.capacity_kwh):
            power = -ceil(max(0, -power) - WHOLE_WATT_TOLERANCE)
            _require(
                -power <= battery.charge_limit_w + self.tolerance,
                "Whole-watt calibration charge limit",
            )
        elif self.islanded and not unit.calibration_charge:
            return island_command_power(power)
        else:
            _require(abs(power - round(power)) <= WHOLE_WATT_TOLERANCE, "Whole-watt command")
        return power

    def _check_calibration(self, unit, restricted, flow):
        """Keep measured or legacy calibration holds from emitting active discharge."""
        if restricted and unit.calibration_due_at is None:
            _require(
                flow.discharge_kwh <= self.tolerance, "Battery calibration forbids active discharge"
            )

    def check_interval(self, step, interval_index, battery_flows):
        """Build this interval's commands while checking reserve and accumulating wear."""
        duration_hours = step.duration_h
        group_key = step.control_group or interval_index
        first_group = next(iter(self.group_starts), group_key) == group_key
        group_start = self.group_starts.setdefault(group_key, step.start)
        commands = []
        for unit in self.batteries:
            battery, flow = unit.battery, battery_flows[unit.device_id]
            restricted = calibration_restricts(
                unit, self.hold_ends[unit.device_id], group_start, first_group
            )
            self._check_calibration(unit, restricted, flow)
            calibration_charge = unit.calibration_charge and restricted
            self.calibration_active[unit.device_id] = calibration_charge
            remaining_charge = self._checked_remaining_charge(unit, flow, step, calibration_charge)
            power = self._checked_power(unit, flow, duration_hours, calibration_charge)
            if calibration_charge:
                charge_cap, discharge_cap = unit.terminal_power_limits(step.start)
                command_key = (group_key, unit.device_id)
                power = self.calibration_commands.setdefault(command_key, round(power))
                _require(
                    -charge_cap <= power <= discharge_cap,
                    "Whole-watt calibration charge limit",
                )
                _require(
                    soc_command_allowed(unit, power, flow.end_kwh, self.tolerance),
                    "Calibration command exceeds the SoC power limit",
                )
                _require(
                    self.close(
                        flow.charge_kwh,
                        min(max(0, -power) * duration_hours / WATTS_PER_KW, remaining_charge),
                    )
                    and self.close(
                        flow.discharge_kwh, max(0, power) * duration_hours / WATTS_PER_KW
                    ),
                    "Calibration charge must follow its whole-watt request until full",
                )
            commands.append((unit.device_id, round(power)))
            self.wear += (
                battery.wear_cost_per_kwh * flow.discharge_kwh / battery.discharge_efficiency
            )
        return commands


@dataclass(frozen=True)
class _ClippedStorage:
    """One clipped inverter's attached battery and active charge ceiling."""

    unit: object
    flow: object
    maximum_kwh: float


def _storage_acceptance_saturated(connection, step, close):
    """Clipping needs the battery at its ceiling, within one Watt-step, or at full acceptance."""
    flow = connection.flow
    duration_hours = step.duration_h
    minimum_step_kwh = connection.unit.battery.charge_efficiency * duration_hours / WATTS_PER_KW
    saturated_kwh = connection.maximum_kwh - minimum_step_kwh + WHOLE_WATT_STEP_EPSILON_KWH
    if flow.end_kwh >= saturated_kwh or close(flow.end_kwh, saturated_kwh):
        return True
    charge_cap, _ = connection.unit.terminal_power_limits(step.start)
    return any(
        close(flow.charge_kwh, min(watts, charge_cap) * duration_hours / WATTS_PER_KW)
        for watts in direction_caps(
            connection.unit, flow.end_kwh, WHOLE_WATT_TOLERANCE, charging=True
        )
    )


def _validate_converter_bounds(flow, ac_input, ac_output, tolerance):
    """Check native directional limits before trusting clipping or DC flow evidence."""
    values = (flow.import_kwh, flow.export_kwh)
    _require(
        type(flow.clipping) is bool
        and all(
            isfinite(value) and -tolerance <= value <= capacity + tolerance
            for value, capacity in zip(values, (ac_input, ac_output), strict=True)
        )
        and min(values) <= tolerance,
        "Converter bounds",
    )


def _validate_clipped_storage(batteries, step, close, calibration_active):
    """Require every attached battery to demonstrate saturated storage acceptance."""
    for unit, flow in batteries:
        maximum_kwh = (
            unit.battery.capacity_kwh
            if calibration_active.get(unit.device_id, False)
            else unit.battery.charging_limit_kwh
        )
        connection = _ClippedStorage(unit, flow, maximum_kwh)
        _require(
            _storage_acceptance_saturated(connection, step, close),
            "Clipping requires saturated storage acceptance",
        )


@dataclass(frozen=True)
class _IntervalFlows:
    """Index one interval's battery, inverter and Solar flows by their physical IDs."""

    batteries: dict[str, BatteryFlow]
    inverters: dict[str, InverterFlow]
    solar: dict[str, PVFlow]


def _interval_flows(problem, flow):
    """Bind the physical channels exactly once and reject duplicates before using their values."""
    battery_flows = {battery_entry.device_id: battery_entry for battery_entry in flow.batteries}
    inverter_flows = {inverter_flow.inverter_id: inverter_flow for inverter_flow in flow.inverters}
    solar_flows = {solar_flow.source_id: solar_flow for solar_flow in flow.solar}
    _require(
        len(battery_flows) == len(flow.batteries) == len(problem.batteries)
        and set(battery_flows) == {unit.device_id for unit in problem.batteries},
        "Battery identities",
    )
    _require(
        len(inverter_flows) == len(flow.inverters) == len(problem.inverters)
        and set(inverter_flows)
        == {inverter_item.inverter_id for inverter_item in problem.inverters},
        "Inverter identities",
    )
    _require(
        len(solar_flows) == len(flow.solar) == len(problem.pv_sources)
        and set(solar_flows) == {pv_source.source_id for pv_source in problem.pv_sources},
        "PV identities",
    )
    return _IntervalFlows(battery_flows, inverter_flows, solar_flows)


def _pv_commands(problem, step, flows, tolerance):
    """Check PV permission and energy before accepting clipping or building source commands."""
    commands = []
    for source in problem.pv_sources:
        solar_flow = flows.solar[source.source_id]
        available = dict(step.pv_sources)[source.source_id]
        _require(
            type(solar_flow.enabled) is bool and (source.can_curtail or solar_flow.enabled),
            "PV control permission",
        )
        _require(
            isfinite(solar_flow.used_kwh)
            and -tolerance <= solar_flow.used_kwh <= available + tolerance,
            "PV available energy",
        )
        if not solar_flow.enabled:
            _require(abs(solar_flow.used_kwh) <= tolerance, "Disabled PV produces")
        elif available - solar_flow.used_kwh > tolerance:
            _require(flows.inverters[source.inverter_id].clipping, "Undeclared PV clipping")
        commands.append((source.source_id, solar_flow.enabled))
    return commands


def _ac_load(problem, step, flow, starts):
    """Rebuild the AC load independently from measured background and admitted device work."""
    return (
        step.load_kwh
        + sum(vehicle.ac_kwh for vehicle in flow.ev)
        + sum(store.ac_kwh for store in flow.thermal)
        + sum(
            work.profile.energy(
                starts[work.task_id], step.start, step.start + timedelta(hours=step.duration_h)
            )
            for work in problem.appliances
            if work.task_id in starts
        )
    )


def _validate_phase_import(problem, step, flow, background, tolerance, delivered):
    """Reconstruct phase loads from independently extracted AC flows and wiring evidence."""
    limit_w = problem.phase_import_limit_w
    if limit_w is None:
        return
    factor = step.duration_h / WATTS_PER_KW
    ev_phases = {work.session_id: work.phase for work in problem.ev_work}
    inverter_phases = {inverter.inverter_id: inverter.phase for inverter in problem.inverters}
    vehicles = tuple((ev_phases[row.session_id], row.ac_kwh) for row in flow.ev)
    converters = tuple((inverter_phases[row.inverter_id], row.import_kwh) for row in flow.inverters)
    draws = (*vehicles, *converters)
    for phase in PHASES[: problem.connection_phases]:
        load = background / problem.connection_phases
        load += sum(phase_share(assignment, phase) * energy for assignment, energy in draws)
        _require(load <= limit_w * factor + tolerance, "Phase import limit")
    if any(assignment and energy > tolerance for assignment, energy in converters):
        _require(
            all(
                delivered[work.session_id] + tolerance >= work.required_kwh
                for work in ev_works_without_phase_room(problem, step, limit_w)
            ),
            "Battery charging requires room for the minimum EV demand",
        )
        total = background + sum(energy for _, energy in draws)
        _require(
            total <= problem.grid_import_limit_w * factor + tolerance,
            "Battery charging exceeds aggregate import headroom",
        )


class _PlanValidation:
    """Bind the physical evidence and tolerance for one independent plan check."""

    def __init__(self, problem, plan, tolerance):
        """Prepare per-plan commands, battery trajectories and bonus state."""
        self.problem, self.plan, self.tolerance = problem, plan, tolerance
        self.starts = _validate_appliance_starts(problem, plan)
        self.hold_ends = calibration_hold_ends(problem, plan)
        self.batteries = _BatteryTrajectories(problem, self.hold_ends, tolerance, self.close)
        self.groups = {}
        self.ev_delivered = {work.session_id: 0.0 for work in problem.ev_work}
        self.settled = tuple(
            settle(export_bonus, tuple(flow.grid_export for flow in plan.flows))
            for export_bonus in problem.export_bonuses
        )

    def close(self, left_value, right_value):
        """Compare finite quantities with the same absolute tolerance throughout the check."""
        return (
            isfinite(left_value)
            and isfinite(right_value)
            and abs(left_value - right_value) <= self.tolerance
        )

    def _validate_protected_export(self, flow, interval_index):
        """Keep battery export out of windows with protected unused bonus allowance."""
        tolerance = self.tolerance
        for bonus, result in zip(self.problem.export_bonuses, self.settled, strict=True):
            if not bonus.prevent_battery_export or not bonus.prevent_battery_export[interval_index]:
                continue
            previous_counter = _previous_bonus_counter(bonus, result, interval_index)
            if bonus.caps_kwh[interval_index] - previous_counter > tolerance and not (
                min(flow.grid_export, sum(battery.discharge_kwh for battery in flow.batteries))
                <= tolerance
            ):
                raise ValueError("Battery export during protected bonus window")

    def _validate_inverters(self, step, flows, calibration_active):
        """Validate DC conservation and the evidence required to declare clipping."""
        problem, close = self.problem, self.close
        duration_hours = step.duration_h
        for inverter in problem.inverters:
            inverter_flow = flows.inverters[inverter.inverter_id]
            hours_per_kw = duration_hours / WATTS_PER_KW
            ac_input = inverter.conversion_limit(charging=True) * hours_per_kw
            ac_output = inverter.conversion_limit(charging=False) * hours_per_kw
            _validate_converter_bounds(inverter_flow, ac_input, ac_output, self.tolerance)
            local = [
                (unit, flows.batteries[unit.device_id])
                for unit in problem.batteries
                if unit.inverter_id == inverter.inverter_id
            ]
            _require(
                close(
                    sum(
                        flows.solar[pv_source.source_id].used_kwh
                        for pv_source in problem.pv_sources
                        if pv_source.inverter_id == inverter.inverter_id
                    )
                    + sum(flow.discharge_kwh * unit.dc_efficiency for unit, flow in local)
                    + inverter.dc_energy(inverter_flow.import_kwh, duration_hours, charging=True),
                    sum(flow.charge_kwh / unit.dc_efficiency for unit, flow in local)
                    + inverter.dc_energy(inverter_flow.export_kwh, duration_hours, charging=False),
                ),
                "DC conservation",
            )
            if inverter_flow.clipping:
                _require(
                    close(inverter_flow.export_kwh, ac_output),
                    "Clipping requires saturated AC output",
                )
                _validate_clipped_storage(local, step, close, calibration_active)

    def _check_interval(self, step, flow, interval_index):
        """Require physical conservation and consistent control commands before paying for flow."""
        problem, tolerance = self.problem, self.tolerance
        flows = _interval_flows(problem, flow)
        _validate_grid_exchange(problem, flow, step.duration_h, tolerance)
        self._validate_protected_export(flow, interval_index)
        ac_load = _ac_load(problem, step, flow, self.starts)
        if problem.phase_import_limit_w is not None:
            background = ac_load - sum(vehicle.ac_kwh for vehicle in flow.ev)
            _validate_phase_import(problem, step, flow, background, tolerance, self.ev_delivered)
            for vehicle in flow.ev:
                self.ev_delivered[vehicle.session_id] += vehicle.stored_kwh
        _require(
            self.close(
                flow.grid_import
                + sum(inverter_flow.export_kwh for inverter_flow in flows.inverters.values()),
                ac_load
                + flow.grid_export
                + sum(inverter_flow.import_kwh for inverter_flow in flows.inverters.values()),
            ),
            "AC conservation",
        )
        commands = self.batteries.check_interval(step, interval_index, flows.batteries)
        commands.extend(_pv_commands(problem, step, flows, tolerance))
        self._validate_inverters(step, flows, self.batteries.calibration_active)
        if step.control_group:
            _require(
                self.groups.setdefault(step.control_group, commands) == commands,
                "Control group command changed",
            )

    def _check_completed_holds(self):
        """Require a complete planned calibration hold before later battery discharge."""
        for unit in self.problem.batteries:
            if unit.calibration_due_at is not None and any(
                battery.device_id == unit.device_id and battery.discharge_kwh > self.tolerance
                for flow in self.plan.flows
                for battery in flow.batteries
            ):
                _require(
                    self.hold_ends[unit.device_id] is not None,
                    "Battery calibration discharge requires a complete planned hold",
                )

    def accepted_costs(self):
        """Recalculate settlement only after the ordered physical checks succeed."""
        problem, plan = self.problem, self.plan
        purchase = sale = 0
        for interval_index, (step, flow) in enumerate(
            zip(problem.intervals, plan.flows, strict=True)
        ):
            self._check_interval(step, flow, interval_index)
            purchase += step.buy_price * flow.grid_import
            sale += step.sell_price * flow.grid_export
        self._check_completed_holds()
        revenue = _validate_bonus_settlement(problem, plan, self.settled, self.close)
        wear = self.batteries.wear
        cash = purchase - sale - revenue + wear
        terminal = sum(
            curve.value(self.batteries.stored[curve.device_id])
            for curve in problem.terminal_valuations
        )
        ere_income = credit_income(problem, plan.flows)
        costs = Costs(
            purchase, sale, revenue, wear, cash, terminal, cash - terminal - ere_income, ere_income
        )
        _validate_financial_totals(costs, plan.costs, self.close)
        return costs


def validate(problem, plan, tolerance=DEFAULT_VALIDATION_TOLERANCE):
    """Recompute conservation, limits, reserve, whole commands and costs without importing solver code."""
    _require(
        isinstance(plan, InstallationPlan) and len(plan.flows) == len(problem.intervals),
        "Installation plan shape",
    )
    from open_energy_planner.appliances.ev.validation import validate as validate_ev

    validate_ev(problem, plan, tolerance)
    from open_energy_planner.appliances.thermal.validation import validate as validate_thermal

    validate_thermal(problem, plan, tolerance)
    return _PlanValidation(problem, plan, tolerance).accepted_costs()


def _validate_financial_totals(expected, proposed, close):
    """Compare every independently recomputed financial component before returning it."""
    _require(
        all(
            close(getattr(expected, field.name), getattr(proposed, field.name))
            for field in fields(expected)
        ),
        "Financial totals",
    )
