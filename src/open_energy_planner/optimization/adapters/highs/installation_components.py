"""Focused model components for common AC conservation and independent local DC devices."""

from bisect import bisect_left
from dataclasses import dataclass
from itertools import accumulate, pairwise
from math import isclose

import highspy

from open_energy_planner.core.units import WATTS_PER_KW, WHOLE_WATT_STEP_EPSILON_KWH
from open_energy_planner.installation.model import BatteryState, InstallationProblem, PVUnit
from open_energy_planner.solar.calculation.model import SolarInverter

from .calibration import add_calibration_constraints
from .phase_import import add_phase_import, phase_import_budget


def allocate(context, identity, names, binaries=()):
    """Allocate one model-owned binding. Native expressions never escape this solver adapter."""
    binding = context.register(identity)
    for name in names:
        context.variables(binding, name, binary=name in binaries)
    return binding


def controls(intervals):
    """Resolve first billing segment per control interval without coupling equal-length unrelated steps."""
    groups = {}
    return tuple(
        groups.setdefault(step.control_group, interval_index)
        if step.control_group
        else interval_index
        for interval_index, step in enumerate(intervals)
    )


@dataclass(frozen=True)
class _StorageLimits:
    """Directional SoC power limits for one battery segment in watts."""

    charge_limit: float
    discharge_limit: float


@dataclass(frozen=True)
class _StorageSegment:
    """One battery segment before its directional SoC limits are computed."""

    interval_index: int
    duration_hours: float
    clipping: object
    released: object
    elapsed_hours: float


@dataclass(frozen=True)
class _StorageEnergyStep:
    """Energy-balance inputs for one battery segment."""

    interval_index: int
    previous: object
    duration_hours: float
    released: object


@dataclass(frozen=True)
class _StorageStep:
    """One battery segment with its duration, inverter clipping and directional limits."""

    interval_index: int
    duration_hours: float
    clipping: object
    limits: _StorageLimits
    released: object


@dataclass(frozen=True)
class _CommandConstraints:
    """Inputs for binding one segment's storage energy to a whole-watt command."""

    context: object
    variables: dict
    interval_index: int
    prior_group: tuple | None
    released: object
    limits: _StorageLimits


@dataclass(frozen=True)
class BusGrid:
    """Own total connection limits, import/export exclusivity and AC-bus conservation."""

    problem: InstallationProblem

    def declare_variables(self, context):
        """Declare exactly one pair of aggregate grid routes and direction selectors."""
        return allocate(context, "grid", ("import", "export", "direction"), ("direction",))

    def add_constraints(self, context, binding):
        """Join all inverter AC ports once while enforcing whole-installation power ratings."""
        from .appliances import energy
        from .ev import energy as ev_energy
        from .thermal import energy as thermal_energy

        context.require_binding(binding, "grid")
        grid = binding.variables
        add_constraint = context.native.addConstr
        converters = [
            context.binding("inv:" + inverter_item.inverter_id).variables
            for inverter_item in self.problem.inverters
        ]
        self._fix_mandatory_import(context, grid["direction"])
        phase_budget = phase_import_budget(self.problem)
        for interval_index, step in enumerate(context.intervals):
            duration_hours = step.duration_h
            appliance_load = energy(context, self.problem, interval_index)
            thermal_load = thermal_energy(context, self.problem, interval_index)
            if phase_budget is not None:
                add_phase_import(
                    context,
                    self.problem,
                    interval_index,
                    step.load_kwh + appliance_load + thermal_load,
                    phase_budget,
                )
            add_constraint(
                grid["import"][interval_index]
                <= self.problem.grid_import_limit_w
                * duration_hours
                / WATTS_PER_KW
                * grid["direction"][interval_index]
            )
            add_constraint(
                grid["export"][interval_index]
                <= self.problem.grid_export_limit_w
                * duration_hours
                / WATTS_PER_KW
                * (1 - grid["direction"][interval_index])
            )
            add_constraint(
                grid["import"][interval_index]
                + sum(value["export"][interval_index] for value in converters)
                == step.load_kwh
                + appliance_load
                + ev_energy(context, self.problem, interval_index)
                + thermal_load
                + grid["export"][interval_index]
                + sum(value["import"][interval_index] for value in converters)
            )

    def _fix_mandatory_import(self, context, directions):
        """Fix import when even simultaneous maximum inverter output cannot cover fixed AC load."""
        maximum_ac_w = sum(
            inverter.conversion_limit(charging=False) for inverter in self.problem.inverters
        )
        required_import = [
            int(direction)
            for step, direction in zip(context.intervals, directions, strict=True)
            if step.load_kwh
            > maximum_ac_w * step.duration_h / WATTS_PER_KW + WHOLE_WATT_STEP_EPSILON_KWH
        ]
        _fix_binary_columns(context.native, required_import, 1.0)


@dataclass(frozen=True)
class BusPV:
    """Own source availability and permitted on/off commands, distinct from physical clipping."""

    source: PVUnit
    keep_idle_enabled: bool = True

    def declare_variables(self, context):
        """Declare one source's used DC energy and proposed enabled state."""
        identity = "pv:" + self.source.source_id
        if self.source.can_curtail:
            return allocate(context, identity, ("used", "on"), ("on",))
        binding = allocate(context, identity, ("used",))
        binding.variables["on"] = (1,) * len(context.intervals)
        return binding

    def add_constraints(self, context, binding):
        """Allow reduced fixed-source production only when its actual converter/storage path saturates."""
        context.require_binding(binding, "pv:" + self.source.source_id)
        add_constraint = context.native.addConstr
        variables = binding.variables
        clipping = context.binding("inv:" + self.source.inverter_id).variables["clip"]
        control_starts = controls(context.intervals)
        availability = tuple(
            dict(step.pv_sources)[self.source.source_id] for step in context.intervals
        )
        producing_groups = {
            first
            for first, available in zip(control_starts, availability, strict=True)
            if available > 0
        }
        for interval_index, (available, first) in enumerate(
            zip(availability, control_starts, strict=True)
        ):
            add_constraint(
                variables["used"][interval_index] <= available * variables["on"][interval_index]
            )
            add_constraint(
                variables["used"][interval_index]
                >= available * (variables["on"][interval_index] - clipping[interval_index])
            )
            if not self.source.can_curtail:
                continue
            if first != interval_index:
                add_constraint(variables["on"][interval_index] == variables["on"][first])
            elif self.keep_idle_enabled and first not in producing_groups:
                add_constraint(variables["on"][interval_index] == 1)


def _add_storage_ceiling_constraints(context, variables, unit, step):
    """Enforce the charge ceiling in kWh, including measured excess and calibration.

    Outside active calibration, a ceiling equal to capacity needs only an
    endpoint bound. The validated initial state or the preceding endpoint
    already bounds the starting energy, so overflow cannot relax either bound.
    """
    battery = unit.battery
    ceiling_kwh = battery.charging_limit_kwh
    add_constraint = context.native.addConstr
    endpoint = variables["energy"][step.interval_index]
    if ceiling_kwh == battery.capacity_kwh and not unit.calibration_charge:
        add_constraint(endpoint <= ceiling_kwh)
        return
    if unit.calibration_charge:
        maximum_kwh = ceiling_kwh + (battery.capacity_kwh - ceiling_kwh) * (1 - step.released)
    else:
        maximum_kwh = ceiling_kwh
    excess = battery.capacity_kwh - ceiling_kwh
    overflow = context.native.addBinary()
    add_constraint(step.previous <= maximum_kwh + excess * overflow)
    add_constraint(endpoint <= maximum_kwh + excess * overflow)
    add_constraint(
        variables["charge"][step.interval_index]
        <= battery.charge_limit_w * step.duration_hours / WATTS_PER_KW * (1 - overflow)
    )


def _reachable_storage_energy(battery, elapsed_hours):
    """Bound stored energy using only elapsed time, terminal ratings and cell efficiencies."""
    hours_per_kw = elapsed_hours / WATTS_PER_KW
    discharged = battery.discharge_limit_w * hours_per_kw / battery.discharge_efficiency
    charged = battery.charge_limit_w * hours_per_kw * battery.charge_efficiency
    floor = min(battery.minimum_kwh, battery.initial_kwh)
    return max(floor, battery.initial_kwh - discharged), battery.initial_kwh + charged


def _power_limit_at_soc(native, energy, bands, reachable):
    """Keep every reachable closed band, including both choices at a shared boundary."""
    if len(bands) == 1:
        return bands[0][2]
    minimum, maximum = reachable
    eligible = tuple(
        band
        for band in bands
        if band[1] >= minimum - WHOLE_WATT_STEP_EPSILON_KWH
        and band[0] <= maximum + WHOLE_WATT_STEP_EPSILON_KWH
    )
    if len(eligible) == 1:
        lower, upper, watts = eligible[0]
        native.addConstr(energy >= lower)
        native.addConstr(energy <= upper)
        return watts
    return _select_soc_band(native, energy, eligible or bands)


def _select_soc_band(native, energy, bands):
    """Encode the ordered boundaries between the remaining SoC bands."""
    crossed = tuple(native.addBinary() for _ in bands[1:])
    for lower, higher in pairwise(crossed):
        native.addConstr(higher <= lower)
    selected = tuple(left - right for left, right in pairwise((1, *crossed, 0)))
    native.addConstr(
        energy >= sum(choice * lower for choice, (lower, _, _) in zip(selected, bands, strict=True))
    )
    native.addConstr(
        energy <= sum(choice * upper for choice, (_, upper, _) in zip(selected, bands, strict=True))
    )
    return sum(choice * watts for choice, (_, _, watts) in zip(selected, bands, strict=True))


@dataclass(frozen=True)
class BusBattery:
    """Own terminal limits, internal energy, reserve and exact whole-watt dispatch for one battery."""

    unit: BatteryState
    islanded: bool = False

    def declare_variables(self, context):
        """Keep all storage variables isolated under this battery's stable identity."""
        return allocate(
            context,
            "bat:" + self.unit.device_id,
            ("charge", "discharge", "energy", "direction", "full"),
            ("direction", "full"),
        )

    def add_constraints(self, context, binding):
        """Add physical storage limits and bind every segment to its command."""
        context.require_binding(binding, "bat:" + self.unit.device_id)
        variables = binding.variables
        clipping = context.binding("inv:" + self.unit.inverter_id).variables["clip"]
        groups = controls(context.intervals)
        releases = (0,) * len(groups)
        if self.unit.calibration_charge or self.unit.calibration_hold_until is not None:
            releases = add_calibration_constraints(context, binding, self.unit, groups)
        requested_powers = {}
        elapsed = accumulate(step.duration_h for step in context.intervals)
        for interval_index, (first, elapsed_hours) in enumerate(zip(groups, elapsed, strict=True)):
            segment = _StorageSegment(
                interval_index,
                context.intervals[interval_index].duration_h,
                clipping[interval_index],
                releases[interval_index],
                elapsed_hours,
            )
            limits = self._add_storage_constraints(context, variables, segment)
            prior_group = None if first == interval_index else (first, requested_powers[first])
            requested_powers[interval_index] = self._add_command_constraints(
                _CommandConstraints(
                    context,
                    variables,
                    interval_index,
                    prior_group,
                    releases[interval_index],
                    limits,
                )
            )

    def _add_storage_constraints(self, context, variables, segment):
        """Enforce power, storage energy, reserve and clipping limits for one segment."""
        interval_index = segment.interval_index
        duration_hours = segment.duration_hours
        battery = self.unit.battery
        previous = (
            variables["energy"][interval_index - 1] if interval_index else battery.initial_kwh
        )
        self._add_storage_power_constraints(context, variables, interval_index, duration_hours)
        self._add_storage_energy_constraints(
            context,
            variables,
            _StorageEnergyStep(interval_index, previous, duration_hours, segment.released),
        )
        limits = self._add_storage_soc_constraints(context, variables, segment)
        self._add_storage_full_constraints(
            context,
            variables,
            _StorageStep(
                interval_index,
                duration_hours,
                segment.clipping,
                limits,
                segment.released,
            ),
        )
        return limits

    def _add_storage_power_constraints(self, context, variables, interval_index, duration_hours):
        """Bound charge and discharge power by the configured limits and exclusive direction."""
        charge_cap, discharge_cap = self.unit.terminal_power_limits(
            context.intervals[interval_index].start
        )
        add_constraint = context.native.addConstr
        add_constraint(
            variables["charge"][interval_index]
            <= charge_cap * duration_hours / WATTS_PER_KW * variables["direction"][interval_index]
        )
        add_constraint(
            variables["discharge"][interval_index]
            <= discharge_cap
            * duration_hours
            / WATTS_PER_KW
            * (1 - variables["direction"][interval_index])
        )

    def _add_storage_energy_constraints(self, context, variables, step):
        """Enforce the storage energy balance, minimum reserve and bounded capacity."""
        battery = self.unit.battery
        add_constraint = context.native.addConstr
        interval_index = step.interval_index
        add_constraint(
            variables["energy"][interval_index]
            == step.previous
            + battery.charge_efficiency * variables["charge"][interval_index]
            - variables["discharge"][interval_index] / battery.discharge_efficiency
        )
        add_constraint(
            variables["energy"][interval_index] >= min(battery.minimum_kwh, battery.initial_kwh)
        )
        if battery.initial_kwh < battery.minimum_kwh:
            add_constraint(
                variables["discharge"][interval_index] / battery.discharge_efficiency
                <= step.previous
                - battery.minimum_kwh
                + battery.minimum_kwh * variables["direction"][interval_index]
            )
        _add_storage_ceiling_constraints(context, variables, self.unit, step)

    def _add_storage_soc_constraints(self, context, variables, segment):
        """Apply the configured directional SoC band limits and return both limits."""
        battery = self.unit.battery
        interval_index, duration_hours = segment.interval_index, segment.duration_hours
        add_constraint = context.native.addConstr
        endpoint = variables["energy"][interval_index]
        lower, upper = _reachable_storage_energy(battery, segment.elapsed_hours)
        charge_cap, discharge_cap = self.unit.terminal_power_limits(
            context.intervals[interval_index].start
        )
        charge_limit = _power_limit_at_soc(
            context.native,
            endpoint,
            self.unit.soc_bands(charging=True, cap=charge_cap),
            (lower, upper),
        )
        discharge_limit = _power_limit_at_soc(
            context.native,
            battery.capacity_kwh - endpoint,
            self.unit.soc_bands(charging=False, cap=discharge_cap),
            (battery.capacity_kwh - upper, battery.capacity_kwh - lower),
        )
        if self.unit.charge_soc_limits:
            add_constraint(
                variables["charge"][interval_index] <= charge_limit * duration_hours / WATTS_PER_KW
            )
        if self.unit.discharge_soc_limits:
            add_constraint(
                variables["discharge"][interval_index]
                <= discharge_limit * duration_hours / WATTS_PER_KW
            )
        return _StorageLimits(charge_limit, discharge_limit)

    def _add_storage_full_constraints(self, context, variables, step):
        """Link full to the active ceiling within one whole-watt charge step."""
        battery = self.unit.battery
        add_constraint = context.native.addConstr
        interval_index = step.interval_index
        energy = variables["energy"][interval_index]
        full = variables["full"][interval_index]
        minimum_step_kwh = battery.charge_efficiency * step.duration_hours / WATTS_PER_KW
        if self.unit.calibration_charge:
            active_full = context.native.addBinary()
            excess = battery.capacity_kwh - battery.charging_limit_kwh
            add_constraint(active_full <= full)
            add_constraint(active_full <= step.released)
            add_constraint(active_full >= full + step.released - 1)
            add_constraint(
                energy
                >= battery.capacity_kwh * full
                - (excess + minimum_step_kwh - WHOLE_WATT_STEP_EPSILON_KWH) * active_full
            )
        else:
            add_constraint(
                energy
                >= (battery.charging_limit_kwh - minimum_step_kwh + WHOLE_WATT_STEP_EPSILON_KWH)
                * full
            )
        add_constraint(
            variables["charge"][interval_index]
            >= (
                step.limits.charge_limit
                - battery.charge_limit_w * (1 - step.clipping + variables["full"][interval_index])
            )
            * step.duration_hours
            / WATTS_PER_KW
        )

    def _add_command_constraints(self, command):
        """Bind segment energy to a whole-watt command and keep that command across billing splits."""
        context, variables = command.context, command.variables
        interval_index = command.interval_index
        battery = self.unit.battery
        add_constraint = context.native.addConstr
        step = context.intervals[interval_index]
        duration_hours = step.duration_h
        charge_cap, discharge_cap = self.unit.terminal_power_limits(step.start)
        power = context.native.addVariable(
            lb=-charge_cap,
            ub=discharge_cap,
            type=(
                highspy.HighsVarType.kContinuous
                if self.islanded and not self.unit.calibration_charge
                else highspy.HighsVarType.kInteger
            ),
            name=f"power:{self.unit.device_id}[{interval_index}]",
        )
        if self.unit.charge_soc_limits:
            add_constraint(power >= -command.limits.charge_limit)
        if self.unit.discharge_soc_limits:
            add_constraint(power <= command.limits.discharge_limit)
        average = (
            (variables["discharge"][interval_index] - variables["charge"][interval_index])
            * WATTS_PER_KW
            / duration_hours
        )
        if self.unit.calibration_charge:
            # Full storage can stop accepting a whole-watt charge before the interval ends.
            add_constraint(power <= average)
            add_constraint(
                average <= power + battery.charge_limit_w * variables["full"][interval_index]
            )
            if self.unit.calibration_due_at is not None:
                add_constraint(average <= power + battery.charge_limit_w * (1 - command.released))
        else:
            add_constraint(power == average)
        if command.prior_group is not None:
            self._bind_group_power(command, power, duration_hours)
        return power

    def _bind_group_power(self, command, power, duration_hours):
        """Keep calibration requests or terminal energy rates constant across billing splits."""
        first, first_power = command.prior_group
        context = command.context
        if self.unit.calibration_charge:
            context.native.addConstr(power == first_power)
        else:
            for name in ("charge", "discharge"):
                energy = command.variables[name]
                context.native.addConstr(
                    energy[command.interval_index] * context.intervals[first].duration_h
                    == energy[first] * duration_hours
                )


def _nonredundant_conversion_points(points):
    """Remove intermediate samples that lie on the same AC to DC line."""
    result = []
    for end_ac, end_dc in points:
        while len(result) > 1:
            (start_ac, start_dc), (middle_ac, middle_dc) = result[-2:]
            proportion = (middle_ac - start_ac) / (end_ac - start_ac)
            if not isclose(middle_dc, start_dc + proportion * (end_dc - start_dc), rel_tol=1e-15):
                break
            result.pop()
        result.append((end_ac, end_dc))
    return result


def _converter_dc_energy(native, ac_energy, inverter, scale, maximum_dc_kwh, *, charging):
    """Enforce an adjacent power segment so the solver cannot blend across conversion stages."""
    stages = inverter.charge_stages if charging else inverter.discharge_stages
    if not stages:
        return ac_energy * inverter.efficiency if charging else ac_energy / inverter.efficiency
    points = _nonredundant_conversion_points(inverter.conversion_points(charging=charging))
    last_reachable = bisect_left(
        points,
        (maximum_dc_kwh + WHOLE_WATT_STEP_EPSILON_KWH) / scale,
        lo=1,
        key=lambda point: point[1],
    )
    if last_reachable == 1 and len(points) > 2:
        native.addConstr(ac_energy <= points[1][0] * scale)
    points = points[: last_reachable + 1]
    if len(points) == 2:
        ac_watts, dc_watts = points[-1]
        return ac_energy * (dc_watts / ac_watts)
    increments = tuple(native.addVariable(lb=0, ub=1) for _ in points[1:])
    for earlier, later in pairwise(increments):
        crossed = native.addBinary()
        native.addConstr(later <= crossed)
        native.addConstr(crossed <= earlier)
    native.addConstr(ac_energy == _segment_power(points, increments, axis=0) * scale)
    return _segment_power(points, increments, axis=1) * scale


def _segment_power(points, increments, *, axis):
    """Sum the ordered segment increments for the chosen power axis."""
    return sum(
        (end[axis] - start[axis]) * fraction
        for start, end, fraction in zip(points[:-1], points[1:], increments, strict=True)
    )


def _fix_binary_columns(native, columns, value):
    """Fix proven binary values before the native solver starts its search."""
    if columns:
        bounds = [value] * len(columns)
        if (
            native.changeColsBounds(len(columns), columns, bounds, bounds)
            != highspy.HighsStatus.kOk
        ):
            raise ValueError("Could not fix physical direction or clipping switches")


@dataclass(frozen=True)
class BusInverter:
    """Own a local DC-bus balance, one-time conversion and a shared bidirectional AC rating."""

    inverter: SolarInverter
    batteries: tuple[BatteryState, ...]
    sources: tuple[PVUnit, ...]
    couple_idle_directions: bool = True

    def declare_variables(self, context):
        """Declare physical AC ports, converter direction and saturation evidence."""
        identity = "inv:" + self.inverter.inverter_id
        if self.batteries:
            return allocate(
                context, identity, ("import", "export", "direction", "clip"), ("direction", "clip")
            )
        # PV supplies the local DC bus. Without storage, that bus has no sink for AC imports.
        binding = allocate(context, identity, ("import", "export", "clip"), ("clip",))
        binding.variables["direction"] = (0,) * len(context.intervals)
        return binding

    def _restrict_switches(self, context, variables):
        """Bound inverter switches using forecast production and physical storage limits."""
        if not self.inverter.hybrid or not self.batteries:
            return
        battery_switches = tuple(
            (unit, context.binding("bat:" + unit.device_id).variables) for unit in self.batteries
        )
        source_ids = {source.source_id for source in self.sources}
        production = tuple(
            sum(available for source_id, available in step.pv_sources if source_id in source_ids)
            for step in context.intervals
        )
        self._fix_unreachable_clipping(context, variables, battery_switches, production)
        if self.couple_idle_directions:
            self._share_idle_pv_directions(
                context, variables["direction"], battery_switches, production
            )
        self._fix_unavoidable_export(context, variables["direction"])

    @staticmethod
    def _share_idle_pv_directions(context, inverter_direction, battery_switches, production):
        """Use one direction where a single battery owns all local DC behavior."""
        if len(battery_switches) != 1:
            return
        battery_direction = battery_switches[0][1]["direction"]
        for inverter_switch, battery_switch, pv_kwh in zip(
            inverter_direction, battery_direction, production, strict=True
        ):
            if pv_kwh == 0:
                context.native.addConstr(inverter_switch == battery_switch)

    def _fix_unreachable_clipping(self, context, variables, battery_switches, production):
        """Fix clipping only below the rating, keeping the full flag for calibration."""
        discharge_w = sum(
            unit.battery.discharge_limit_w * unit.dc_efficiency for unit in self.batteries
        )
        fixable_full = tuple(
            switches["full"] for unit, switches in battery_switches if not unit.calibration_charge
        )
        ac_rating_w, dc_rating_w = self.inverter.conversion_points(charging=False)[-1]
        dc_margin_kwh = WHOLE_WATT_STEP_EPSILON_KWH * (dc_rating_w / ac_rating_w)
        impossible_columns = []
        for interval_index, (step, pv_kwh) in enumerate(
            zip(context.intervals, production, strict=True)
        ):
            hours_per_kw = step.duration_h / WATTS_PER_KW
            maximum_dc_kwh = pv_kwh + discharge_w * hours_per_kw
            if maximum_dc_kwh < dc_rating_w * hours_per_kw - dc_margin_kwh:
                impossible_columns.append(int(variables["clip"][interval_index]))
                impossible_columns.extend(int(full[interval_index]) for full in fixable_full)
        _fix_binary_columns(context.native, impossible_columns, 0.0)

    def _fix_unavoidable_export(self, context, inverter_direction):
        """Even full-rate charging cannot absorb the fixed PV surplus on this DC bus."""
        fixed_sources = {source.source_id for source in self.sources if not source.can_curtail}
        if not fixed_sources:
            return
        charge_limit_dc_w = sum(
            unit.battery.charge_limit_w / unit.dc_efficiency for unit in self.batteries
        )
        exporting = []
        for step, direction in zip(context.intervals, inverter_direction, strict=True):
            fixed_kwh = sum(
                available for source_id, available in step.pv_sources if source_id in fixed_sources
            )
            charging_kwh = charge_limit_dc_w * step.duration_h / WATTS_PER_KW
            # Import excludes clipping, so every fixed PV source would have to be used.
            if fixed_kwh > charging_kwh + WHOLE_WATT_STEP_EPSILON_KWH:
                exporting.append(int(direction))
        _fix_binary_columns(context.native, exporting, 0.0)

    def add_constraints(self, context, binding):
        """Direct PV-to-battery DC stays local and never consumes shared AC throughput."""
        context.require_binding(binding, "inv:" + self.inverter.inverter_id)
        variables = binding.variables
        self._restrict_switches(context, variables)
        add_constraint = context.native.addConstr
        pv = [
            context.binding("pv:" + source_item.source_id).variables for source_item in self.sources
        ]
        batteries = [
            (context.binding("bat:" + battery.device_id).variables, battery.dc_efficiency)
            for battery in self.batteries
        ]
        bounds = self._conversion_dc_bounds(context.intervals)
        for interval_index, (step, (import_dc_kwh, export_dc_kwh)) in enumerate(
            zip(context.intervals, bounds, strict=True)
        ):
            hours_per_kw = step.duration_h / WATTS_PER_KW
            ac_input = self.inverter.conversion_limit(charging=True) * hours_per_kw
            ac_output = self.inverter.conversion_limit(charging=False) * hours_per_kw
            add_constraint(
                variables["import"][interval_index]
                <= ac_input * variables["direction"][interval_index]
            )
            add_constraint(
                variables["export"][interval_index]
                <= ac_output * (1 - variables["direction"][interval_index])
            )
            add_constraint(
                variables["export"][interval_index] >= ac_output * variables["clip"][interval_index]
            )
            add_constraint(
                sum(source_item["used"][interval_index] for source_item in pv)
                + sum(
                    battery_variables["discharge"][interval_index] * efficiency
                    for battery_variables, efficiency in batteries
                )
                + _converter_dc_energy(
                    context.native,
                    variables["import"][interval_index],
                    self.inverter,
                    hours_per_kw,
                    import_dc_kwh,
                    charging=True,
                )
                == sum(
                    battery_variables["charge"][interval_index] / efficiency
                    for battery_variables, efficiency in batteries
                )
                + _converter_dc_energy(
                    context.native,
                    variables["export"][interval_index],
                    self.inverter,
                    hours_per_kw,
                    export_dc_kwh,
                    charging=False,
                )
            )

    def _conversion_dc_bounds(self, intervals):
        """Limit each curve by local DC sinks or sources under exclusive inverter direction."""
        source_ids = {source.source_id for source in self.sources}
        charge_dc_w = sum(
            unit.battery.charge_limit_w / unit.dc_efficiency for unit in self.batteries
        )
        discharge_dc_w = sum(
            unit.battery.discharge_limit_w * unit.dc_efficiency for unit in self.batteries
        )
        for step in intervals:
            scale = step.duration_h / WATTS_PER_KW
            available_pv_kwh = sum(
                available for source_id, available in step.pv_sources if source_id in source_ids
            )
            yield charge_dc_w * scale, available_pv_kwh + discharge_dc_w * scale
