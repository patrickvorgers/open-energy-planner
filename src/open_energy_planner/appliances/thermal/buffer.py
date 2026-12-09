"""Physical quantities and operating modes for a space heating buffer."""

from open_energy_planner.appliances.thermal.model import WATER_KWH_PER_LITRE_C, BufferWork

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
