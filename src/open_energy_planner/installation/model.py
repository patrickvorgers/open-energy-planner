"""Immutable installation settings and solver-neutral multi-inverter planning contracts."""

import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from open_energy_planner.appliances.cycles.model import ApplianceWork
from open_energy_planner.appliances.ev.model import EVFlow, EVWork
from open_energy_planner.appliances.thermal.model import (
    ThermalFlow,
    ThermalWork,
)
from open_energy_planner.core.electrical import (
    SUPPORTED_PHASE_COUNTS,
    connection_phases,
    normalize_phase,
)
from open_energy_planner.core.units import FULL_SOC_PERCENT, SECONDS_PER_HOUR
from open_energy_planner.installation.monthly_peak import MonthlyPeak
from open_energy_planner.solar.calculation.model import SolarInverter, identity, number, version

from ..appliances.ev.ere import BookingCredit
from ..optimization.domain import Battery, Costs, Interval, nonnegative
from ..optimization.export_bonus import ExportBonus
from .calibration import (
    DEFAULT_CALIBRATION_HOLD_HOURS,
    DEFAULT_CALIBRATION_INTERVAL_DAYS,
    MAX_CALIBRATION_HOLD_HOURS,
    MAX_CALIBRATION_INTERVAL_DAYS,
    MIN_CALIBRATION_HOLD_HOURS,
)
from .power_schedule import BatteryPowerSchedule
from .soc_limits import SocPowerLimit, discharge_reserve_kwh, normalize_soc_limits, power_bands
from .valuation import TerminalValuation

DEFAULT_MINIMUM_SOC_PERCENT = 10
DEFAULT_MAXIMUM_SOC_PERCENT = FULL_SOC_PERCENT
DEFAULT_CELL_EFFICIENCY = 0.95
DEFAULT_NEW_CHARGE_EFFICIENCY = 0.98
DEFAULT_NEW_DISCHARGE_EFFICIENCY = 0.97
MIN_POSITIVE_BATTERY_SETTING = 1e-06
MAX_BATTERY_NUMERIC_SETTING = 1000000.0
MAX_DEVICE_POWER_W = 10000000.0
MAX_EXPORT_BONUSES = 8


def _aware_datetime(value):
    """Recognize timestamps that can be compared on the installation timeline."""
    return isinstance(value, datetime) and value.utcoffset() is not None


def _is_sensor_entity(entity):
    """Recognize the exact sensor ID form used for explicit measurement bindings."""
    return isinstance(entity, str) and re.fullmatch(r"sensor\.[a-z0-9_]+", entity) is not None


def _normalize_soc_limits(owner, charge_w, discharge_w):
    """Freeze limits and verify they remain within the battery terminal ratings."""
    for name, rating, charging in (
        ("charge_soc_limits", charge_w, True),
        ("discharge_soc_limits", discharge_w, False),
    ):
        object.__setattr__(
            owner, name, normalize_soc_limits(getattr(owner, name), rating, charging=charging)
        )


def _validate_power_schedule(schedule, charge_w, discharge_w):
    """Keep schedule limits in the same units as the stored battery ratings."""
    if schedule is not None:
        if not isinstance(schedule, BatteryPowerSchedule):
            raise TypeError("Invalid battery power schedule")
        schedule.validate_ratings(charge_w, discharge_w)


def _omit_default_battery_settings(battery):
    """Keep the persisted shape and identity of settings predating optional capabilities."""
    optional_defaults = {
        "power_schedule": None,
        "charge_soc_limits": (),
        "discharge_soc_limits": (),
        "energy_entity": None,
        "charge_energy_entity": None,
        "can_follow_grid": False,
        "recover_reserve": False,
        "maximum_soc": DEFAULT_MAXIMUM_SOC_PERCENT,
    }
    for key, default in optional_defaults.items():
        if battery[key] == default:
            del battery[key]
    if (
        not battery["calibration_enabled"]
        and battery["calibration_interval_days"] == DEFAULT_CALIBRATION_INTERVAL_DAYS
        and battery["calibration_hold_hours"] == DEFAULT_CALIBRATION_HOLD_HOURS
    ):
        del battery["calibration_enabled"]
        del battery["calibration_interval_days"]
        del battery["calibration_hold_hours"]


@dataclass(frozen=True)
class InstalledBattery:
    """Define terminal ratings, sensors and converter connection for one battery.

    Energies are kWh. Wear is contract currency per internal kWh discharged.
    """

    device_id: str
    inverter_id: str
    soc_entity: str
    power_entity: str
    capacity_kwh: float
    charge_limit_w: float
    discharge_limit_w: float
    minimum_soc: float = DEFAULT_MINIMUM_SOC_PERCENT
    charge_efficiency: float = DEFAULT_CELL_EFFICIENCY
    discharge_efficiency: float = DEFAULT_CELL_EFFICIENCY
    wear_cost_per_kwh: float = 0
    power_inverted: bool = False
    dc_efficiency: float = 1
    can_follow_grid: bool = False
    energy_entity: str | None = None
    charge_energy_entity: str | None = None
    recover_reserve: bool = False
    calibration_enabled: bool = False
    calibration_interval_days: int = DEFAULT_CALIBRATION_INTERVAL_DAYS
    calibration_hold_hours: float = DEFAULT_CALIBRATION_HOLD_HOURS
    charge_soc_limits: tuple[SocPowerLimit, ...] = ()
    discharge_soc_limits: tuple[SocPowerLimit, ...] = ()
    maximum_soc: float = DEFAULT_MAXIMUM_SOC_PERCENT
    power_schedule: BatteryPowerSchedule | None = None

    def __post_init__(self):
        """Validate finite terminal ratings and keep investment-related wear disabled by default."""
        identity(self.device_id)
        identity(self.inverter_id)
        self._validate_measurement_bindings()
        self._normalize_ratings()
        if isinstance(self.power_schedule, dict):
            object.__setattr__(self, "power_schedule", BatteryPowerSchedule(**self.power_schedule))
        _validate_power_schedule(self.power_schedule, self.charge_limit_w, self.discharge_limit_w)
        _normalize_soc_limits(self, self.charge_limit_w, self.discharge_limit_w)
        if type(self.power_inverted) is not bool:
            raise TypeError("Power inversion must be boolean")
        if type(self.can_follow_grid) is not bool:
            raise TypeError("Grid-following permission must be boolean")
        if type(self.recover_reserve) is not bool:
            raise TypeError("Reserve recovery must be boolean")
        self._validate_calibration()
        self.state(self.minimum_soc)

    def _validate_measurement_bindings(self):
        """Require distinct Energy meter roles and actual sensor bindings."""
        for energy_entity in (self.energy_entity, self.charge_energy_entity):
            if energy_entity is not None and not _is_sensor_entity(energy_entity):
                raise ValueError("Battery Energy association requires a sensor")
        if (
            self.charge_energy_entity is not None
            and self.charge_energy_entity == self.energy_entity
        ):
            raise ValueError("Battery charge and discharge meters must differ")
        for entity in (self.soc_entity, self.power_entity):
            if not _is_sensor_entity(entity):
                raise ValueError("Battery measurements require sensors")

    def _normalize_ratings(self):
        """Keep terminal limits, efficiencies and reserve finite in their original units."""
        number(self.minimum_soc, 0, FULL_SOC_PERCENT)
        for name, lower, upper in (
            ("capacity_kwh", MIN_POSITIVE_BATTERY_SETTING, MAX_BATTERY_NUMERIC_SETTING),
            ("charge_limit_w", 0, MAX_DEVICE_POWER_W),
            ("discharge_limit_w", 0, MAX_DEVICE_POWER_W),
            ("charge_efficiency", MIN_POSITIVE_BATTERY_SETTING, 1),
            ("discharge_efficiency", MIN_POSITIVE_BATTERY_SETTING, 1),
            ("wear_cost_per_kwh", 0, MAX_BATTERY_NUMERIC_SETTING),
            ("minimum_soc", 0, FULL_SOC_PERCENT),
            ("maximum_soc", 0, FULL_SOC_PERCENT),
            ("dc_efficiency", MIN_POSITIVE_BATTERY_SETTING, 1),
        ):
            number(getattr(self, name), lower, upper)
            object.__setattr__(self, name, float(getattr(self, name)))
        if self.maximum_soc < self.minimum_soc:
            raise ValueError("Maximum state of charge must not be below minimum state of charge")

    def _validate_calibration(self):
        """Check the optional schedule and ensure an enabled battery can charge."""
        if type(self.calibration_enabled) is not bool:
            raise TypeError("Calibration permission must be boolean")
        if (
            type(self.calibration_interval_days) is not int
            or not 1 <= self.calibration_interval_days <= MAX_CALIBRATION_INTERVAL_DAYS
        ):
            raise ValueError("Calibration interval must be between 1 and 180 whole days")
        number(self.calibration_hold_hours, MIN_CALIBRATION_HOLD_HOURS, MAX_CALIBRATION_HOLD_HOURS)
        object.__setattr__(self, "calibration_hold_hours", float(self.calibration_hold_hours))
        if self.calibration_enabled and not self.charge_limit_w:
            raise ValueError("Calibration requires charging capability")

    def state(self, soc):
        """Retain measured energy below reserve. The model forbids further discharge and owns recovery timing."""
        number(soc, 0, FULL_SOC_PERCENT)
        return Battery(
            self.capacity_kwh,
            self.capacity_kwh * soc / FULL_SOC_PERCENT,
            self.capacity_kwh * self.minimum_soc / FULL_SOC_PERCENT,
            self.charge_limit_w,
            self.discharge_limit_w,
            self.charge_efficiency,
            self.discharge_efficiency,
            self.wear_cost_per_kwh,
            self.recover_reserve,
            None
            if self.maximum_soc == FULL_SOC_PERCENT
            else self.capacity_kwh * self.maximum_soc / FULL_SOC_PERCENT,
        )


class MissingBatteryInverter(ValueError):
    """Report the affected battery when its configured inverter is missing."""

    def __init__(self, device_id):
        """Keep the original validation message and the battery identity."""
        super().__init__("Battery inverter reference missing")
        self.device_id = device_id


@dataclass(frozen=True)
class Installation:
    """One grid with optional independent batteries. PV definitions remain owned by solar configuration."""

    grid_power_entity: str
    import_limit_w: float
    export_limit_w: float
    inverters: tuple[SolarInverter, ...] = ()
    batteries: tuple[InstalledBattery, ...] = ()
    grid_power_inverted: bool = False
    grid_export_entity: str | None = None
    additional_grid_power_entities: tuple[str, ...] = ()
    additional_grid_export_entities: tuple[str, ...] = ()
    island_mode_entity: str | None = None
    island_mode_inverted: bool = False
    connection_phases: int | None = None
    fuse_a: float | None = None
    phase_voltage_v: int | None = None
    monthly_peak_target_kw: float | None = None
    monthly_peak_entity: str | None = None

    def __post_init__(self):
        """Reject ambiguous shared converters, duplicated sensors and invented connection limits."""
        number(self.import_limit_w, 0, MAX_DEVICE_POWER_W)
        number(self.export_limit_w, 0, MAX_DEVICE_POWER_W)
        object.__setattr__(self, "import_limit_w", float(self.import_limit_w))
        object.__setattr__(self, "export_limit_w", float(self.export_limit_w))
        if not isinstance(self.grid_power_entity, str) or not self.grid_power_entity.startswith(
            "sensor."
        ):
            raise ValueError("Grid power sensor required")
        self._validate_island_settings()
        self._validate_phase_settings()
        self._validate_monthly_peak_settings()
        if type(self.grid_power_inverted) is not bool:
            raise TypeError("Grid inversion must be boolean")
        if not isinstance(self.inverters, tuple) or not isinstance(self.batteries, tuple):
            raise TypeError("Installation collections must be immutable")
        inverter_ids = {inverter.inverter_id for inverter in self.inverters}
        if len(inverter_ids) != len(self.inverters) or len(
            {battery_item.device_id for battery_item in self.batteries}
        ) != len(self.batteries):
            raise ValueError("Duplicate installation identity")
        self._validate_measurement_roles(inverter_ids)

    def _validate_monthly_peak_settings(self):
        """Validate the optional tariff goal and its live meter binding."""
        if self.monthly_peak_target_kw is not None:
            number(self.monthly_peak_target_kw, 0.001, MAX_DEVICE_POWER_W / 1000)
            object.__setattr__(self, "monthly_peak_target_kw", float(self.monthly_peak_target_kw))
        if self.monthly_peak_entity is not None and not _is_sensor_entity(self.monthly_peak_entity):
            raise ValueError("Monthly peak requires a power sensor")

    @property
    def effective_connection_phases(self):
        """Read the explicit count or derive the old configuration's effective count."""
        return self.connection_phases or connection_phases(self.import_limit_w)

    def _validate_phase_settings(self):
        """Accept legacy omissions and validate explicit wiring and optional electrical limits."""
        if self.connection_phases is not None and (
            type(self.connection_phases) is not int
            or self.connection_phases not in SUPPORTED_PHASE_COUNTS
        ):
            raise ValueError("Choose a single-phase or three-phase grid connection")
        if self.fuse_a is not None:
            number(self.fuse_a, 0, MAX_DEVICE_POWER_W)
        if self.phase_voltage_v is not None:
            number(self.phase_voltage_v, 1, 300)
        for inverter in self.inverters:
            normalize_phase(inverter.phase, connection=self.effective_connection_phases)

    def _validate_island_settings(self):
        """Require an explicit Home Assistant binary sensor and a valid inversion flag."""
        entity = self.island_mode_entity
        if entity is not None and (
            not isinstance(entity, str) or not entity.startswith("binary_sensor.")
        ):
            raise ValueError("Island mode requires a binary sensor")
        if type(self.island_mode_inverted) is not bool:
            raise TypeError("Island mode inversion must be boolean")
        if self.island_mode_inverted and entity is None:
            raise ValueError("Island mode inversion requires a sensor")

    def _validate_measurement_roles(self, inverter_ids):
        """Join grid and battery measurements after the topology identities are known."""
        entities = self._grid_measurement_entities()
        for battery in self.batteries:
            if battery.inverter_id not in inverter_ids:
                raise MissingBatteryInverter(battery.device_id)
            entities.extend((battery.soc_entity, battery.power_entity))
        if len(set(entities)) != len(entities):
            raise ValueError("Measurement roles must be disjoint")

    def _grid_measurement_entities(self):
        """Validate the remaining grid bindings and return the distinct roles to compare."""
        if not isinstance(self.additional_grid_power_entities, tuple):
            raise TypeError("Invalid additional grid power sensors")
        if not all(map(_is_sensor_entity, self.additional_grid_power_entities)):
            raise ValueError("Grid measurements require sensors")
        if not isinstance(self.additional_grid_export_entities, tuple) or not all(
            map(_is_sensor_entity, self.additional_grid_export_entities)
        ):
            raise ValueError("Invalid additional grid export sensors")
        export_meter = self._grid_export_meter()
        entities = [
            self.grid_power_entity,
            *self.additional_grid_power_entities,
            *self.additional_grid_export_entities,
        ]
        if export_meter is not None:
            entities.append(export_meter)
        return entities

    def _grid_export_meter(self):
        """Require a primary cumulative energy sensor when export meters are configured."""
        entity = self.grid_export_entity
        if entity is None:
            if self.additional_grid_export_entities:
                raise ValueError("Grid export requires its first cumulative meter")
        elif not _is_sensor_entity(entity):
            raise ValueError("Grid export requires an energy sensor")
        return entity

    @property
    def version(self):
        """Bind measurements, settings and plans to the exact installation definition."""
        return version(self.record())

    def record(self):
        """Keep existing immutable configuration hashes unchanged when the new capability is absent."""
        data = asdict(self)
        data["inverters"] = tuple(inverter.record() for inverter in self.inverters)
        for field in (
            "island_mode_entity",
            "connection_phases",
            "fuse_a",
            "phase_voltage_v",
            "monthly_peak_target_kw",
            "monthly_peak_entity",
        ):
            if data[field] is None:
                data.pop(field)
        if not data["island_mode_inverted"]:
            data.pop("island_mode_inverted")
        for field in (
            "additional_grid_power_entities",
            "additional_grid_export_entities",
        ):
            values = data.pop(field)
            if values:
                data[field] = list(values)
        for battery in data["batteries"]:
            _omit_default_battery_settings(battery)
        return data


@dataclass(frozen=True)
class PVUnit:
    """One source's control permission and converter, separate from its interval DC forecast."""

    source_id: str
    inverter_id: str
    can_curtail: bool

    def __post_init__(self):
        """Require stable source/converter IDs and an explicit boolean control permission."""
        identity(self.source_id)
        identity(self.inverter_id)
        if type(self.can_curtail) is not bool:
            raise TypeError("Curtailment permission must be boolean")


@dataclass(frozen=True)
class BatteryState:
    """Bind independent battery state to one physical inverter without aggregating SoC."""

    device_id: str
    inverter_id: str
    battery: Battery
    dc_efficiency: float = 1
    can_follow_grid: bool = False
    calibration_charge: bool = False
    calibration_hold_until: datetime | None = None
    calibration_hold_hours: float | None = None
    calibration_due_at: datetime | None = None
    calibration_earliest_at: datetime | None = None
    charge_soc_limits: tuple[SocPowerLimit, ...] = ()
    discharge_soc_limits: tuple[SocPowerLimit, ...] = ()
    power_schedule: BatteryPowerSchedule | None = None
    schedule_timezone: str | None = None
    power_schedule_overridden: bool = False

    def __post_init__(self):
        """Keep each battery's measured state typed and independently identified."""
        identity(self.device_id)
        identity(self.inverter_id)
        if not isinstance(self.battery, Battery):
            raise TypeError("Validated battery state required")
        number(self.dc_efficiency, MIN_POSITIVE_BATTERY_SETTING, 1)
        _normalize_soc_limits(self, self.battery.charge_limit_w, self.battery.discharge_limit_w)
        if type(self.can_follow_grid) is not bool:
            raise TypeError("Grid-following permission must be boolean")
        self._validate_calibration()
        if isinstance(self.power_schedule, dict):
            object.__setattr__(self, "power_schedule", BatteryPowerSchedule(**self.power_schedule))
        _validate_power_schedule(
            self.power_schedule, self.battery.charge_limit_w, self.battery.discharge_limit_w
        )
        if type(self.power_schedule_overridden) is not bool:
            raise TypeError("Battery power override must be boolean")
        if self.power_schedule_overridden and not (
            self.power_schedule and self.power_schedule.override_entity
        ):
            raise ValueError("An active battery power override needs a configured entity")
        if self.power_schedule is not None:
            ZoneInfo(self.schedule_timezone)

    def terminal_power_limits(self, instant):
        """Resolve the time limits independently of measured storage and SoC bands."""
        charge, discharge = self.battery.charge_limit_w, self.battery.discharge_limit_w
        if (
            not self.power_schedule_overridden
            and self.power_schedule is not None
            and self.power_schedule.contains(instant, self.schedule_timezone)
        ):
            return self.power_schedule.limits(charge, discharge)
        return charge, discharge

    def _validate_calibration(self):
        """Check frozen calibration state and keep both completion bounds aware."""
        if type(self.calibration_charge) is not bool:
            raise TypeError("Calibration charge must be boolean")
        if self.calibration_hold_until is not None and not _aware_datetime(
            self.calibration_hold_until
        ):
            raise ValueError("Calibration hold requires an aware deadline")
        if self.calibration_hold_hours is not None:
            number(
                self.calibration_hold_hours, MIN_CALIBRATION_HOLD_HOURS, MAX_CALIBRATION_HOLD_HOURS
            )
        for bound in (self.calibration_due_at, self.calibration_earliest_at):
            if bound is not None and not _aware_datetime(bound):
                raise ValueError("Calibration completion bounds require aware times")
        self._validate_calibration_window()

    def soc_bands(self, *, charging, cap=None):
        """Resolve optional directional terminal limits against available battery capacity."""
        limits = self.charge_soc_limits if charging else self.discharge_soc_limits
        rating = self.battery.charge_limit_w if charging else self.battery.discharge_limit_w
        bands = power_bands(limits, self.battery.capacity_kwh, rating, charging=charging)
        if cap is None:
            return bands
        return tuple((lower, upper, min(power, cap)) for lower, upper, power in bands)

    def _validate_calibration_window(self):
        """Check that the configured charging window can complete in chronological order."""
        due = self.calibration_due_at
        earliest = self.calibration_earliest_at
        if due is not None and (not self.calibration_charge or self.calibration_hold_hours is None):
            raise ValueError("Scheduled calibration requires a charging window and duration")
        if earliest is not None and (due is None or earliest > due):
            raise ValueError("Calibration requires an ordered completion window")


def shared_inverter_ids(batteries, pv_sources):
    """Return the converters connected to both battery storage and PV."""
    return {battery.inverter_id for battery in batteries} & {
        source.inverter_id for source in pv_sources
    }


def _validate_device_work(
    work: tuple, work_type: type, identity_fields: tuple[str, ...], error_message: str
) -> None:
    """Require a typed immutable collection with each dispatch identity used only once."""
    if not isinstance(work, tuple) or any(not isinstance(item, work_type) for item in work):
        raise ValueError(error_message)
    for field in identity_fields:
        if len({getattr(item, field) for item in work}) != len(work):
            raise ValueError(error_message)


@dataclass(frozen=True)
class InstallationProblem:
    """A common AC bus with local DC buses. Every converter and battery retains its own hard limits."""

    intervals: tuple[Interval, ...]
    inverters: tuple[SolarInverter, ...]
    batteries: tuple[BatteryState, ...]
    pv_sources: tuple[PVUnit, ...]
    grid_import_limit_w: float
    grid_export_limit_w: float
    export_bonuses: tuple[ExportBonus, ...] = ()
    terminal_valuations: tuple[TerminalValuation, ...] = ()
    appliances: tuple[ApplianceWork, ...] = ()
    ev_work: tuple[EVWork, ...] = ()
    reserve_checkpoints: tuple[datetime, ...] = ()
    thermal_work: tuple[ThermalWork, ...] = ()
    ere_credits: tuple[BookingCredit, ...] = ()
    connection_phases: int | None = None
    ev_phase_configured: bool = False
    monthly_peak: MonthlyPeak | None = None
    islanded: bool = False

    def __post_init__(self):
        """Validate immutable installation structure, limits and aligned billing inputs.

        Intervals form a nonempty tuple contiguous in absolute time. Interval and
        physical value objects are assumed to have passed their own validation.
        Grid import/export limits are finite nonnegative watts. Export bonuses
        form a tuple bounded by MAX_EXPORT_BONUSES, containing ExportBonus rules
        with unique IDs and one rate per interval. Each rule owns validation of
        its caps, periods and initial export counter.

        Physical collections are tuples with unique inverter identities, resolved
        inverter references and unambiguous battery/PV command IDs. Every interval
        supplies exactly the declared PV source quantities. Shared PV/battery
        converters require hybrid capability. Work tuples enforce their respective
        type and identity constraints, including interval-aligned thermal
        demand. Reserve checkpoints are unique ordered timezone-aware interval
        ends. Optional terminal valuations match all batteries, configured reserves
        and usable capacity. Validation builds no native model or persistent state.

        Raises:
            ValueError: Interval coverage, grid bounds, bonus shape/alignment/IDs,
                work collections, reserve checkpoints, physical links, PV quantities
                or terminal valuation coverage/bounds violate these contracts.
            TypeError: Physical collections or terminal valuations are not tuples,
                a terminal valuation has the wrong type, or a grid limit is not numeric.
        """
        if not isinstance(self.intervals, tuple) or not self.intervals:
            raise ValueError("At least one immutable interval is required")
        self._validate_export_bonuses()
        self._validate_time_and_grid_limits()
        if self.islanded and (self.grid_import_limit_w or self.grid_export_limit_w):
            raise ValueError("Island planning requires zero grid transfer")
        self._validate_connection_phases()
        self._validate_work()
        self._validate_topology()

    @property
    def phase_import_limit_w(self):
        """Resolve the predicted import limit per phase when mapped loads use the grid."""
        if self.connection_phases is None:
            return None
        if not (
            self.ev_phase_configured
            or any(inverter.phase for inverter in self.inverters)
            or any(work.phase for work in self.ev_work)
        ):
            return None
        return self.grid_import_limit_w / self.connection_phases

    def _validate_connection_phases(self):
        """Bound immutable electrical inputs before constructing native constraints."""
        if self.connection_phases is not None and (
            type(self.connection_phases) is not int
            or self.connection_phases not in SUPPORTED_PHASE_COUNTS
        ):
            raise ValueError("Choose a single-phase or three-phase grid connection")
        if type(self.ev_phase_configured) is not bool:
            raise ValueError("Invalid EV phase assignment state")
        for inverter in self.inverters:
            normalize_phase(inverter.phase, connection=self.connection_phases)

    def _validate_export_bonuses(self):
        """Keep immutable bonus rules unique and aligned to the billing intervals."""
        if (
            not isinstance(self.export_bonuses, tuple)
            or len(self.export_bonuses) > MAX_EXPORT_BONUSES
        ):
            raise ValueError("At most eight immutable export bonus rules are supported")
        if any(
            not isinstance(rule, ExportBonus) or len(rule.rates) != len(self.intervals)
            for rule in self.export_bonuses
        ):
            raise ValueError("Export bonuses require aligned billing segments")
        if len({rule.rule_id for rule in self.export_bonuses}) != len(self.export_bonuses):
            raise ValueError("Duplicate export bonus rule")

    def _validate_time_and_grid_limits(self):
        """Require contiguous time coverage and finite nonnegative grid limits in watts."""
        for left, right in zip(self.intervals[:-1], self.intervals[1:], strict=True):
            if left.start + timedelta(hours=left.duration_h) != right.start:
                raise ValueError("Intervals must be contiguous in absolute time")
        for name in ("grid_import_limit_w", "grid_export_limit_w"):
            nonnegative(name, getattr(self, name))

    def _validate_topology(self):
        """Validate converter membership before checking battery and PV relationships."""
        if not all(
            isinstance(values, tuple)
            for values in (self.inverters, self.batteries, self.pv_sources)
        ):
            raise TypeError("Physical collections must be immutable")
        inverter_ids = {inverter.inverter_id for inverter in self.inverters}
        if len(inverter_ids) != len(self.inverters) or any(
            connected_device.inverter_id not in inverter_ids
            for connected_device in (*self.batteries, *self.pv_sources)
        ):
            raise ValueError("Invalid physical inverter links")
        battery_states = {state.device_id: state for state in self.batteries}
        if len(battery_states) != len(self.batteries):
            raise ValueError("Duplicate battery state")
        self._validate_terminal_valuations(battery_states)
        self._validate_pv_sources(battery_states.keys())
        self._validate_shared_inverters()

    def _validate_terminal_valuations(self, battery_states):
        """Match optional terminal curves by battery identity, reserve and usable capacity."""
        curves = self._immutable_terminal_valuations()
        if not curves:
            return
        error_message = "Terminal valuations must match all batteries and reserves"
        if (
            len(curves) != len(battery_states)
            or {curve.device_id for curve in curves} != battery_states.keys()
        ):
            raise ValueError(error_message)
        for curve in curves:
            unit = battery_states[curve.device_id]
            reserve = discharge_reserve_kwh(unit)
            if curve.reserve_kwh != reserve or curve.usable_kwh > max(
                0, unit.battery.charging_limit_kwh - reserve
            ):
                raise ValueError(error_message)

    def _immutable_terminal_valuations(self):
        """Admit only immutable terminal curve records before matching physical batteries."""
        curves = self.terminal_valuations
        if not isinstance(curves, tuple):
            raise TypeError("Immutable terminal valuations required")
        if not all(isinstance(curve, TerminalValuation) for curve in curves):
            raise TypeError("Immutable terminal valuations required")
        return curves

    def _validate_pv_sources(self, battery_ids):
        """Keep command identities distinct and require every declared PV quantity per interval."""
        source_ids = {source.source_id for source in self.pv_sources}
        if len(source_ids) != len(self.pv_sources) or source_ids & battery_ids:
            raise ValueError("Ambiguous command identities")
        for step in self.intervals:
            if set(dict(step.pv_sources)) != source_ids or len(step.pv_sources) != len(source_ids):
                raise ValueError("Per-source PV quantities required")

    def _validate_shared_inverters(self):
        """Require hybrid capability where PV and batteries share an inverter."""
        shared = shared_inverter_ids(self.batteries, self.pv_sources)
        if any(
            not inverter.hybrid and inverter.inverter_id in shared for inverter in self.inverters
        ):
            raise ValueError("PV and battery sharing requires a hybrid inverter")

    def _validate_work(self):
        """Validate device work uniqueness and reserve checkpoints against the original intervals."""
        interval_ends = {step.start + timedelta(hours=step.duration_h) for step in self.intervals}
        self._validate_thermal_work()
        self._validate_reserve_checkpoints(interval_ends)
        _validate_device_work(
            self.ev_work,
            EVWork,
            ("session_id", "point_id", "vehicle_id"),
            "Invalid or multiply connected EV work",
        )
        for work in self.ev_work:
            normalize_phase(work.phase, connection=self.connection_phases)
        _validate_device_work(
            self.appliances,
            ApplianceWork,
            ("task_id", "entity_id"),
            "Invalid or overlapping appliance work",
        )

    def _validate_thermal_work(self):
        """Require one work item per heat store and interval-aligned demand and ambient data."""
        error_message = "Invalid thermal storage work"
        _validate_device_work(self.thermal_work, ThermalWork, ("device_id",), error_message)
        interval_count = len(self.intervals)
        if any(len(work.demand_kwh) != interval_count for work in self.thermal_work):
            raise ValueError(error_message)
        if any(
            work.ambient_profile_c and len(work.ambient_profile_c) != interval_count
            for work in self.thermal_work
        ):
            raise ValueError(error_message)

    def _validate_reserve_checkpoints(self, interval_ends):
        """Keep only unique ordered aware reserve checkpoints at interval ends."""
        error_message = "Invalid original reserve checkpoints"
        if not isinstance(self.reserve_checkpoints, tuple) or any(
            not _aware_datetime(checkpoint) or checkpoint not in interval_ends
            for checkpoint in self.reserve_checkpoints
        ):
            raise ValueError(error_message)
        if tuple(sorted(set(self.reserve_checkpoints))) != self.reserve_checkpoints:
            raise ValueError(error_message)


def island_problem(problem):
    """Freeze zero grid transfer and fixed-power battery control for island operation."""
    return replace(
        problem,
        grid_import_limit_w=0,
        grid_export_limit_w=0,
        islanded=True,
        connection_phases=None,
        batteries=tuple(replace(battery, can_follow_grid=False) for battery in problem.batteries),
    )


@dataclass(frozen=True)
class BatteryFlow:
    """Charge/discharge at the DC battery terminals and final internal stored energy, all in kWh."""

    device_id: str
    charge_kwh: float
    discharge_kwh: float
    end_kwh: float


@dataclass(frozen=True)
class InverterFlow:
    """AC import/export at one converter. Clipping is physical saturation rather than a curtailment command."""

    inverter_id: str
    import_kwh: float
    export_kwh: float
    clipping: bool


@dataclass(frozen=True)
class PVFlow:
    """A source's used DC energy and explicit on/off command permission outcome."""

    source_id: str
    used_kwh: float
    enabled: bool


@dataclass(frozen=True)
class InstallationFlow:
    """One AC-balanced interval with per-device physical evidence."""

    grid_import: float
    grid_export: float
    batteries: tuple[BatteryFlow, ...]
    inverters: tuple[InverterFlow, ...]
    solar: tuple[PVFlow, ...]
    ev: tuple[EVFlow, ...] = ()
    thermal: tuple[ThermalFlow, ...] = ()


@dataclass(frozen=True)
class InstallationPlan:
    """Retain physical outcomes and independently checkable financial totals.

    For scheduled batteries, calibration_starts=None lets legacy candidates infer
    holds from their flows. An empty tuple means the solver selected no holds.
    Otherwise each pair gives a battery ID and a zero-based control start
    index into the problem's intervals.
    """

    flows: tuple[InstallationFlow, ...]
    costs: Costs
    export_bonus_results: tuple = ()
    appliance_starts: tuple[tuple[str, object], ...] = ()
    ere_timing: tuple[tuple[str, str], ...] = ()
    calibration_starts: tuple[tuple[str, int], ...] | None = None


def slice_interval(step, start, end):
    """Scale every forecast energy at the interval's declared mean rate when billing/time boundaries split it."""
    duration = (end - start).total_seconds() / SECONDS_PER_HOUR
    fraction = duration / step.duration_h
    return replace(
        step,
        start=start,
        duration_h=duration,
        load_kwh=step.load_kwh * fraction,
        pv_kwh=step.pv_kwh * fraction,
        pv_sources=tuple((key, value * fraction) for key, value in step.pv_sources),
    )
