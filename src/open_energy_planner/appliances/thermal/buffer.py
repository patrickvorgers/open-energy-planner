"""Physical quantities and operating modes for a space heating buffer."""

from dataclasses import dataclass
from enum import StrEnum

from open_energy_planner.appliances.thermal.model import (
    THERMAL_CONFIGURATION_BOUNDS,
    THERMAL_HEAT_CAPACITY_BOUNDS_KWH_PER_C,
    WATER_KWH_PER_LITRE_C,
    number,
)

BUFFER_MINIMUM_DELIVERY_W = 100
BUFFER_COP_BOUNDS = (1, 8)
BUFFER_COP_FIELDS = ("direct_cop", "charge_cop")
BUFFER_COP_ENTITIES = frozenset(f"{field}_entity" for field in BUFFER_COP_FIELDS)


def configured_buffer(row, temperature, heater_w, observation=None):
    """Translate simple buffer settings and the inherited heat pump into solver inputs."""
    observed = observation or {}
    return BufferWork(
        temperature,
        row["minimum_c"],
        row["maximum_c"],
        row["volume_litres"] * WATER_KWH_PER_LITRE_C,
        row["ambient_c"],
        row["loss_w_per_c"],
        row["delivery_w"],
        heater_w,
        observed.get("direct_cop", row["direct_cop"]),
        observed.get("charge_cop", row["charge_cop"]),
    )


class BufferMode(StrEnum):
    """Commands the installation can translate into its local hydraulic controls."""

    DIRECT = "direct_heating"
    CHARGE = "charge_buffer"
    USE = "use_buffer"


@dataclass(frozen=True)
class BufferWork:
    """A lumped store attached to one calibrated room and its existing heat pump."""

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
    """Record the selected mode and measured units needed for independent validation."""

    mode: BufferMode
    end_c: float
    delivered_kwh: float
