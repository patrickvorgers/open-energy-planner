"""Compile configured local physics and cached forecasts into complete live planning input."""

from bisect import bisect_right
from datetime import timedelta

from open_energy_planner.core.units import SECONDS_PER_HOUR
from open_energy_planner.home_assistant.observations import InputsUnavailable, PlanningBasis
from open_energy_planner.installation.forecast_policy import (
    FORECAST_MAX_AGE_MINUTES,
    HOUSEHOLD_DEMAND_EXPIRY_SOURCE,
)
from open_energy_planner.solar.calculation.model import horizon, version

from ..demand.basis import DemandEvidence
from ..optimization.domain import Interval
from ..runtime.diagnostics.input_expiry import future_input_notice
from ..solar.basis import SolarEvidence, matching_forecast_deadline, solar_forecast_deadline
from .calibration import CALIBRATION_PLANNING_WINDOW
from .model import BatteryState, InstallationProblem, PVUnit, island_problem
from .power_schedule import BATTERY_OVERRIDE_SUFFIX

COVERAGE_TOLERANCE_HOURS = 1e-08
SOLAR_EXPIRY_SOURCE = "Solar production forecast"


class EnergySeries:
    """Index interval means once so synchronous HA refreshes touch only overlapping forecast rows."""

    def __init__(self, rows, energy_field):
        """Precompute ends/rates and reject overlapping or unordered evidence rather than double-counting it."""
        values = []
        for row in rows:
            end = row.start + timedelta(hours=row.duration_h)
            if values and values[-1][1] > row.start:
                raise InputsUnavailable("installation_forecast_coverage_missing")
            values.append((row.start, end, getattr(row, energy_field) / row.duration_h))
        if not values:
            raise InputsUnavailable("installation_forecast_coverage_missing")
        self.rows = tuple(values)
        self.ends = tuple(row[1] for row in values)
        self.end = self.ends[-1]

    def integral(self, start, end):
        """Integrate declared energy rates exactly over a covered half-open interval, never extrapolating gaps."""
        total = covered = 0.0
        index = bisect_right(self.ends, start)
        while index < len(self.rows) and self.rows[index][0] < end:
            left, right, rate = self.rows[index]
            overlap = (min(end, right) - max(start, left)).total_seconds() / SECONDS_PER_HOUR
            if overlap > 0:
                total += rate * overlap
                covered += overlap
            index += 1
        if (
            start >= end
            or abs(covered - (end - start).total_seconds() / SECONDS_PER_HOUR)
            > COVERAGE_TOLERANCE_HOURS
        ):
            raise InputsUnavailable("installation_forecast_coverage_missing")
        return total


class _BatteryObservations:
    """Index one capture with its required bindings for per-device battery state validation."""

    def __init__(self, configuration, report):
        """Retain selected bindings and present readings by their exact observation key."""
        self.readings = {reading.key: reading for reading in report.readings}
        self.specs = {binding.key: binding for binding in configuration.bindings}

    def _require(self, key, entity, unit):
        """Require one reading to match the configured sensor and its normalized units."""
        reading = self.readings.get(key)
        binding = self.specs.get(key)
        if reading is None or binding is None or not binding.required:
            raise InputsUnavailable("battery_sources_required")
        if reading.entity_id != entity or reading.unit != unit:
            raise InputsUnavailable("battery_sources_required")
        return reading

    def schedule_overridden(self, battery):
        """Use a confirmed on state for this battery's selected optional override."""
        reading = self.readings.get(f"battery.{battery.device_id}{BATTERY_OVERRIDE_SUFFIX}")
        return reading is not None and reading.value == 1

    def state(self, battery):
        """Resolve bounded stored energy after validating both SoC and power evidence."""
        prefix = f"battery.{battery.device_id}"
        soc = self._require(f"{prefix}.soc", battery.soc_entity, "%")
        self._require(f"{prefix}.power", battery.power_entity, "W")
        try:
            return battery.state(soc.value)
        except ValueError:
            raise InputsUnavailable("battery_state_outside_configured_bounds") from None


def _configured_converters(settings, solar):
    """Merge equal shared converter definitions without changing configured converter order."""
    converters = {inverter.inverter_id: inverter for inverter in settings.inverters}
    for inverter in solar.inverters:
        if inverter.inverter_id in converters and converters[inverter.inverter_id] != inverter:
            raise InputsUnavailable("inverter_configuration_conflict")
        converters[inverter.inverter_id] = inverter
    return converters


def _forecast_intervals(load, pv, sources, now):
    """Align cached energy to the common covered horizon, retaining configured PV identities."""
    rows = {source.source_id: [] for source in sources}
    if rows:
        for row in pv.energies:
            if row.source_id in rows:
                rows[row.source_id].append(row)
    if any(not values for values in rows.values()):
        raise InputsUnavailable("installation_forecast_coverage_missing")
    load_series = EnergySeries(load.steps, "kwh")
    pv_series = {key: EnergySeries(values, "dc_kwh") for key, values in rows.items()}
    end = min([load_series.end, *(series.end for series in pv_series.values())])
    intervals = []
    for start, duration in horizon(now):
        left, right = max(now, start), min(end, start + timedelta(hours=duration))
        if left >= right:
            continue
        values = tuple((key, series.integral(left, right)) for key, series in pv_series.items())
        intervals.append(
            Interval(
                left,
                (right - left).total_seconds() / SECONDS_PER_HOUR,
                0,
                0,
                load_series.integral(left, right),
                sum(value for _, value in values),
                pv_sources=values,
            )
        )
    if not intervals:
        raise InputsUnavailable("installation_forecast_coverage_missing")
    return tuple(intervals), tuple(rows)


def _forecast_deadline(load, pv, source_ids):
    """Expire the basis with the earliest applicable forecast or demand-weather deadline."""
    maximum_age = timedelta(minutes=FORECAST_MAX_AGE_MINUTES)
    deadlines = [(load.freshness_at + maximum_age, HOUSEHOLD_DEMAND_EXPIRY_SOURCE)]
    if source_ids:
        deadlines.append((solar_forecast_deadline(pv), SOLAR_EXPIRY_SOURCE))
    if load.weather_valid_until is not None:
        deadlines.append((load.weather_valid_until, "Weather forecast used for household demand"))
    return min(deadlines, key=lambda evidence: evidence[0])


def _basis_version(settings, load, solar_version, states):
    """Bind forecasts and active directives independently of the moving search boundary."""
    return version(
        (
            settings.version,
            load.version,
            solar_version,
            tuple(
                (
                    unit.device_id,
                    unit.calibration_charge,
                    unit.calibration_hold_until.isoformat()
                    if unit.calibration_hold_until
                    else None,
                    unit.calibration_hold_hours,
                    *(
                        (unit.schedule_timezone, unit.power_schedule_overridden)
                        if unit.power_schedule is not None
                        else ()
                    ),
                )
                for unit in states
            ),
        )
    )


def _current_forecast_deadline(load, pv, sources, now):
    """Report expiration only after the installation has admitted both forecast identities."""
    deadline, source = _forecast_deadline(load, pv, sources)
    if deadline <= now:
        if source == SOLAR_EXPIRY_SOURCE:
            raise InputsUnavailable("solar_forecast_unavailable", retains_commands=True)
        raise InputsUnavailable(
            "demand_forecast_expired",
            block_text=future_input_notice(source, deadline),
            retains_commands=True,
        )
    return deadline, source


class InstallationBasisSource:
    """Own no network/model work: compose explicit settings, measured state and immutable cached forecasts."""

    def __init__(self, store, demand, solar):
        """Borrow app-owned settings and independent runtime caches."""
        self.store, self.demand, self.solar = store, demand, solar

    def _battery_states(self, settings, observations, now, timezone):
        """Combine each battery's observed state with its configured calibration policy."""
        states = []
        for battery in settings.batteries:
            state = observations.state(battery)
            if battery.calibration_enabled and self.store.calibration.issue:
                raise InputsUnavailable("battery_calibration_unreadable")
            charge, hold_until = (
                self.store.calibration.directive(battery, now)
                if battery.calibration_enabled
                else (False, None)
            )
            window_end = now + CALIBRATION_PLANNING_WINDOW if charge else None
            states.append(
                BatteryState(
                    battery.device_id,
                    battery.inverter_id,
                    state,
                    battery.dc_efficiency,
                    battery.can_follow_grid,
                    charge_soc_limits=battery.charge_soc_limits,
                    discharge_soc_limits=battery.discharge_soc_limits,
                    power_schedule=battery.power_schedule,
                    power_schedule_overridden=bool(
                        battery.power_schedule
                        and battery.power_schedule.override_entity
                        and observations.schedule_overridden(battery)
                    ),
                    schedule_timezone=timezone if battery.power_schedule is not None else None,
                    calibration_charge=charge,
                    calibration_hold_until=hold_until,
                    calibration_hold_hours=battery.calibration_hold_hours
                    if charge or hold_until is not None
                    else None,
                    calibration_due_at=window_end,
                )
            )
        return states

    def _demand_forecast(self, now):
        """Require a matching cached forecast for the configured residual household."""
        demand = self.demand
        if demand.store.issue or demand.configuration is None or demand.forecast is None:
            raise InputsUnavailable("demand_forecast_pending")
        load = demand.forecast
        if load.configuration_version != demand.configuration.version or load.freshness_at > now:
            raise InputsUnavailable("demand_forecast_expired")
        if load.scope != "residual_household" or load.excluded_devices:
            raise InputsUnavailable("separate_load_planning_not_configured")
        return load

    def _solar_forecast(self, report, now):
        """Require a matching forecast for the configured PV and installation location."""
        solar = self.solar
        configuration = solar.configuration
        if solar.store.issue or configuration is None:
            raise InputsUnavailable("solar_configuration_required")
        forecast = solar.forecast
        if (
            configuration.sources
            and matching_forecast_deadline(configuration, forecast, report.location, now) is None
        ):
            raise InputsUnavailable("solar_forecast_unavailable")
        return configuration, forecast

    def _peak_policy(self, settings, report, now, island_mode):
        """Use the billing peak only for an opted-in, grid-connected installation."""
        if island_mode or settings.monthly_peak_target_kw is None:
            return None
        return self.store.monthly_peak.policy(settings, report, now)

    def current(self, configuration, now, *, report=None, island_mode=False):
        """Reject missing core inputs and compile every converter only at its own AC/DC boundary."""
        settings = self.store.current
        if self.store.issue:
            raise InputsUnavailable(self.store.issue)
        if settings is None:
            return None
        if configuration.revision != settings.version or report is None:
            raise InputsUnavailable("installation_measurements_pending")
        if report.location is None and any(
            battery.power_schedule for battery in settings.batteries
        ):
            raise InputsUnavailable("installation_measurements_pending")
        load = self._demand_forecast(now)
        solar, pv = self._solar_forecast(report, now)
        converters = _configured_converters(settings, solar)
        states = self._battery_states(
            settings,
            _BatteryObservations(configuration, report),
            now,
            report.location.timezone if report.location else None,
        )
        deadline, expiry_source = _current_forecast_deadline(load, pv, solar.sources, now)
        intervals, source_ids = _forecast_intervals(load, pv, solar.sources, now)
        problem = InstallationProblem(
            intervals,
            tuple(converters.values()),
            tuple(states),
            tuple(
                PVUnit(source.source_id, source.inverter_id, source.can_curtail)
                for source in solar.sources
            ),
            settings.import_limit_w,
            settings.export_limit_w,
            connection_phases=settings.effective_connection_phases,
            monthly_peak=self._peak_policy(settings, report, now, island_mode),
        )
        solar_evidence = (
            (
                SolarEvidence(
                    pv.version,
                    pv.configuration_version,
                    pv.weather_version,
                    source_ids,
                    pv.model,
                    pv.quality,
                ),
            )
            if source_ids
            else ()
        )
        return PlanningBasis(
            configuration.revision,
            _basis_version(settings, load, pv.version if source_ids else solar.version, states),
            "contract_required",
            deadline,
            island_problem(problem) if island_mode else problem,
            demand_evidence=(
                DemandEvidence(
                    load.version,
                    load.configuration_version,
                    load.training_version,
                    load.model,
                    load.quality,
                    load.excluded_devices,
                ),
            ),
            solar_evidence=solar_evidence,
            expiry_source=expiry_source,
        )
