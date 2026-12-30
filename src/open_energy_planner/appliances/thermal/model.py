"""Solver-neutral heat storage, declared heat demand and electrical heater contracts."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from math import isfinite

from open_energy_planner.core.units import SECONDS_PER_HOUR, SECONDS_PER_MINUTE
from open_energy_planner.optimization.domain import DEFAULT_SOLVER_TIME_LIMIT_SECONDS

MAX_THERMAL_STORE_ID_LENGTH = 64
MAX_THERMAL_ENTITY_ID_LENGTH = 127
MAX_THERMAL_CLOCK_SKEW_SECONDS = 5
MAX_THERMAL_HOURLY_DRAW_KWH = 100
MAX_THERMAL_INTERVAL_DRAW_KWH = 100
THERMAL_HEAT_CAPACITY_BOUNDS_KWH_PER_C = (0.001, 12)
MIN_THERMAL_CONVERSION_EFFICIENCY = 0.01
THERMAL_CONFIGURATION_BOUNDS = {
    "volume_litres": (1, 10000),
    "minimum_c": (0, 120),
    "maximum_c": (1, 120),
    "ambient_c": (0, 60),
    "loss_w_per_c": (0, 1000),
    "heater_w": (1, 30000),
}
TEMPERATURE_MAX_AGE_SECONDS = 300
THERMAL_DISPATCH_LEAD_SECONDS = DEFAULT_SOLVER_TIME_LIMIT_SECONDS + SECONDS_PER_MINUTE
THERMAL_RUNNING_POWER_FRACTION = 0.5
WATER_KWH_PER_LITRE_C = 4.186 / 3600
BUFFER_MINIMUM_DELIVERY_W = 100
BUFFER_COP_BOUNDS = (1, 8)


def number(value, lower, upper):
    """Reject nonfinite numbers, booleans and unsupported physical settings."""
    if type(value) not in (int, float) or not isfinite(value) or not lower <= value <= upper:
        raise ValueError("Invalid thermal physical quantity")
    return float(value)


class BufferMode(StrEnum):
    """Commands the installation can translate into its local hydraulic controls."""

    DIRECT = "direct_heating"
    CHARGE = "charge_buffer"
    USE = "use_buffer"


@dataclass(frozen=True)
class BufferWork:
    """A lumped water store attached to one calibrated room and its heat pump.

    Temperatures are degrees Celsius and the water capacity is thermal kWh per
    degree. Delivery is thermal watts and charging power is compressor electrical
    watts. The dimensionless charge COP converts electrical input to buffer heat.
    Direct COP converts buffer heat to equivalent electrical input by division
    for the existing room model.
    """

    initial_c: float
    minimum_c: float
    maximum_c: float
    capacity_kwh_per_c: float
    ambient_c: float
    loss_w_per_c: float
    delivery_w: float
    charge_w: float
    direct_cop: float
    charge_cop: float

    def __post_init__(self):
        """Bound each coefficient independently before creating a solver problem."""
        for field in ("minimum_c", "maximum_c", "ambient_c", "loss_w_per_c"):
            number(getattr(self, field), *THERMAL_CONFIGURATION_BOUNDS[field])
        number(self.initial_c, 0, self.maximum_c)
        if self.minimum_c >= self.maximum_c or self.ambient_c >= self.maximum_c:
            raise ValueError("Invalid buffer temperature limits")
        number(self.capacity_kwh_per_c, *THERMAL_HEAT_CAPACITY_BOUNDS_KWH_PER_C)
        number(self.delivery_w, BUFFER_MINIMUM_DELIVERY_W, 30000)
        number(self.charge_w, 100, 12000)
        for value in (self.direct_cop, self.charge_cop):
            number(value, *BUFFER_COP_BOUNDS)


@dataclass(frozen=True)
class BufferFlow:
    """Record the designed mode, end water temperature in °C and delivered thermal kWh."""

    mode: BufferMode
    end_c: float
    delivered_kwh: float


@dataclass(frozen=True)
class ThermalWork:
    """One lumped heat store. Temperature is Celsius, heat is kWh and power is watts.

    Heat demand is thermal energy extracted in each electrical billing segment.
    The state advances from state_at, or the horizon start when omitted.
    ready_at gates new heater commands, never passive loss or draw. Existing
    measured heating can continue without a repeated startup pause.
    Comfort and ending-stock deficits are visible
    service shortfalls, not permission to exceed the hard maximum temperature.
    """

    device_id: str
    ready_at: datetime
    initial_c: float
    minimum_c: float
    maximum_c: float
    ambient_c: float
    capacity_kwh_per_c: float
    loss_w_per_c: float
    heater_w: float
    efficiency: float
    demand_kwh: tuple[float, ...]
    terminal_c: float
    state_at: datetime | None = None
    initially_heating: bool = False
    ambient_profile_c: tuple[float, ...] = ()
    buffer: BufferWork | None = None
    continuation_mode: BufferMode | None = None
    continuation_until: datetime | None = None

    def __post_init__(self):
        """Require bounded physical quantities and an immutable nonnegative demand forecast."""
        if (
            not isinstance(self.device_id, str)
            or not self.device_id
            or len(self.device_id) > MAX_THERMAL_STORE_ID_LENGTH
        ):
            raise ValueError("Invalid thermal store identity")
        self._validate_dispatch_boundary()
        number(self.maximum_c, *THERMAL_CONFIGURATION_BOUNDS["maximum_c"])
        number(self.initial_c, 0, self.maximum_c)
        number(self.minimum_c, 0, self.maximum_c)
        number(self.terminal_c, self.minimum_c, self.maximum_c)
        number(self.ambient_c, 0, min(THERMAL_CONFIGURATION_BOUNDS["ambient_c"][1], self.maximum_c))
        number(self.capacity_kwh_per_c, *THERMAL_HEAT_CAPACITY_BOUNDS_KWH_PER_C)
        number(self.loss_w_per_c, *THERMAL_CONFIGURATION_BOUNDS["loss_w_per_c"])
        number(self.heater_w, *THERMAL_CONFIGURATION_BOUNDS["heater_w"])
        number(self.efficiency, MIN_THERMAL_CONVERSION_EFFICIENCY, 1)
        if self.heater_w != round(self.heater_w):
            raise ValueError("Thermal heater ratings require whole watts")
        self._validate_forecast_profiles()

    def _validate_dispatch_boundary(self):
        """Check chronological state and whether proven running heat can continue."""
        if not isinstance(self.ready_at, datetime) or self.ready_at.utcoffset() is None:
            raise ValueError("Thermal dispatch needs an aware timestamp")
        self._validate_state_admission()
        self._validate_continuation()
        if type(self.initially_heating) is not bool:
            raise TypeError("Thermal heating evidence must be boolean")
        if self.initially_heating and (self.state_at is None or self.ready_at != self.state_at):
            raise ValueError(
                "Continuing heat requires a current state and immediate dispatch boundary"
            )

    def _validate_continuation(self):
        """Freeze only a valid opening mode that the existing heater can continue."""
        until = self.continuation_until
        mode = self.continuation_mode
        if until is None and mode is None:
            return
        if not isinstance(until, datetime) or until.utcoffset() is None:
            raise ValueError("Thermal continuation needs an aware end")
        if until <= self.ready_at or not self.initially_heating:
            raise ValueError("Thermal continuation needs an active opening interval")
        allowed_modes = tuple(BufferMode) if self.buffer is not None else (BufferMode.DIRECT,)
        if mode not in allowed_modes:
            raise ValueError("Invalid thermal continuation mode")

    def _validate_state_admission(self):
        """Admit an optional aware state at or before the dispatch boundary."""
        if self.state_at is None:
            return
        if not isinstance(self.state_at, datetime) or self.state_at.utcoffset() is None:
            raise ValueError("Thermal state needs an aware initialization no later than dispatch")
        if self.state_at > self.ready_at:
            raise ValueError("Thermal state needs an aware initialization no later than dispatch")

    def _validate_forecast_profiles(self):
        """Require immutable, physically bounded per-interval demand and ambient data."""
        if not isinstance(self.demand_kwh, tuple):
            raise TypeError("Thermal demand must be immutable")
        for demand in self.demand_kwh:
            number(demand, 0, MAX_THERMAL_INTERVAL_DRAW_KWH)
        if not isinstance(self.ambient_profile_c, tuple):
            raise TypeError("Thermal ambient profile must be immutable")
        for temperature in self.ambient_profile_c:
            number(temperature, -55, self.maximum_c)

    def ambient_for(self, index):
        """Return the varying room environment or the legacy fixed tank surroundings."""
        return self.ambient_profile_c[index] if self.ambient_profile_c else self.ambient_c


@dataclass(frozen=True)
class ThermalFlow:
    """Detached heater AC intake, ending temperature and unmet comfort energy."""

    device_id: str
    ac_kwh: float
    end_c: float
    shortfall_kwh: float
    power_w: float
    unmet_draw_kwh: float = 0
    buffer: BufferFlow | None = None


def active_hours(work, step):
    """Advance physical state after its admission time, independently of heater-start readiness."""
    end = step.start + timedelta(hours=step.duration_h)
    return (
        max(0, (end - max(step.start, work.state_at or step.start)).total_seconds())
        / SECONDS_PER_HOUR
    )
