"""Small, plain wire contract. No Home Assistant, transport, ORM or solver imports."""

from bisect import bisect_left, bisect_right
from copy import deepcopy
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import datetime, timedelta
from itertools import pairwise
from math import isfinite
from re import fullmatch
from uuid import UUID

from .battery_dispatch import DISPATCH_FIELDS, BatteryDispatch, parse_dispatch
from .const import RELEASE
from .measurement_sources import FULL_SOC_PERCENT
from .measurements import Quantity, SourceBinding
from .wire_limits import MAX_SNAPSHOT_RESPONSE_BYTES, validate_projection_size

MAX_INSTALLATION_STEPS = 1024
MAX_PLAN_FORECAST_POINTS = 1024
MAX_CALIBRATION_INTERVAL_DAYS = 180
MIN_CALIBRATION_HOLD_HOURS = 0.25
MAX_CALIBRATION_HOLD_HOURS = 24
MAX_THERMAL_HEATER_W = 30000
THERMAL_CONFIGURATION_BOUNDS = {
    "volume_litres": (1, 10000),
    "minimum_c": (0, 120),
    "maximum_c": (1, 120),
    "ambient_c": (0, 60),
    "loss_w_per_c": (0, 1000),
    "heater_w": (1, MAX_THERMAL_HEATER_W),
}
THERMAL_PROFILE_HOURS = 24
MAX_THERMAL_HOURLY_DRAW_KWH = 100
EXECUTION_WINDOW = timedelta(minutes=30)

MAX_PROTOCOL_IDENTIFIER_LENGTH = 128
MAX_TEXT_ATTRIBUTE_LENGTH = 160
MAX_NUMERIC_ATTRIBUTE_MAGNITUDE = 10000000.0
MAX_DOCUMENT_FIELDS = 32
MAX_COMMAND_POWER_W = 10000000
MAX_BATTERY_SOC_LIMITS = 12


class RevokedPlan(ValueError):
    """An otherwise valid candidate belongs to an already revoked or older generation."""


def timestamp(value):
    """Parse an ISO timestamp and reject values without an explicit timezone."""
    if not isinstance(value, str):
        raise ValueError("Timestamp must be an ISO string")  # noqa: TRY004 - Preserve the existing ValueError validation contract.
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone")
    return result


def identifier(value):
    """Require a nonblank string identity of at most 128 characters."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_PROTOCOL_IDENTIFIER_LENGTH
    ):
        raise ValueError("Invalid identifier")
    return value


_DEVICE_CONFIGURATION_FIELDS = {
    "source_id",
    "entity_id",
    "inverter_id",
    "capacity_w",
    "orientation",
    "tilt",
    "measurement_boundary",
    "can_curtail",
    "device_id",
    "soc_entity",
    "power_entity",
    "capacity_kwh",
    "charge_limit_w",
    "discharge_limit_w",
    "minimum_soc",
    "maximum_soc",
    "charge_efficiency",
    "discharge_efficiency",
    "wear_cost_per_kwh",
    "power_inverted",
    "dc_efficiency",
    "can_follow_grid",
    "recover_reserve",
    "calibration_enabled",
    "calibration_interval_days",
    "calibration_hold_hours",
    "energy_entity",
    "charge_energy_entity",
    "inverter",
    "grid_power_entity",
    "grid_power_inverted",
    "grid_export_entity",
    "import_limit_w",
    "export_limit_w",
}


def _validate_device_capabilities(device):
    """Check advertised capabilities and source identity before admitting settings."""
    if "reserve_status" in device and (
        device.get("kind") != "battery"
        or device["reserve_status"]
        not in (
            "measurement_unavailable",
            "reserve_satisfied",
            "recovery_required",
            "below_reserve",
        )
    ):
        raise ValueError("Invalid reserve status")
    for flag in ("configured", "can_curtail", "can_follow_grid"):
        if flag in device and type(device[flag]) is not bool:
            raise ValueError("Invalid device capability")
    if device.get("energy_entity") is not None:
        identifier(device["energy_entity"])


def _validate_battery_setting(key, value):
    """Apply the explicit battery policy checks required by the metadata contract."""
    if key == "calibration_enabled" and type(value) is not bool:
        raise ValueError("Invalid calibration permission")
    if key == "calibration_interval_days" and (
        type(value) is not int or not 1 <= value <= MAX_CALIBRATION_INTERVAL_DAYS
    ):
        raise ValueError("Invalid calibration interval")
    if key == "calibration_hold_hours" and not _calibration_hold_allowed(value):
        raise ValueError("Invalid calibration hold")
    if key == "recover_reserve" and type(value) is not bool:
        raise ValueError("Invalid reserve recovery permission")


def _calibration_hold_allowed(value):
    """Admit only finite numeric durations within the configured hold range."""
    return (
        type(value) in (int, float)
        and isfinite(value)
        and MIN_CALIBRATION_HOLD_HOURS <= value <= MAX_CALIBRATION_HOLD_HOURS
    )


def _device_property_values(key, value):
    """Check the dedicated inverter shape before reading its bounded attributes."""
    if key != "inverter":
        return (value,)
    if not isinstance(value, dict) or set(value) != {
        "inverter_id",
        "ac_limit_w",
        "efficiency",
        "hybrid",
    }:
        raise ValueError("Invalid inverter configuration")
    return value.values()


def _validate_device_property(item):
    """Admit only scalar values that can safely appear as Home Assistant attributes."""
    if item is None or type(item) is bool:
        return
    if isinstance(item, str) and len(item) <= MAX_TEXT_ATTRIBUTE_LENGTH:
        return
    if (
        type(item) in (int, float)
        and isfinite(item)
        and abs(item) <= MAX_NUMERIC_ATTRIBUTE_MAGNITUDE
    ):
        return
    raise ValueError("Invalid device property")


def _validate_soc_power_limits(device, configuration):
    """Admit optional app-owned bands and check the measurement binding."""
    if "soc_power_limits" not in device:
        return
    limits = device["soc_power_limits"]
    if device.get("kind") != "battery":
        raise ValueError("Invalid battery SoC power limits")
    if not isinstance(limits, dict) or set(limits) != {"charge", "discharge"}:
        raise ValueError("Invalid battery SoC power limits")
    SourceBinding("battery.soc", identifier(configuration.get("soc_entity")), Quantity.SOC)
    for direction, points in limits.items():
        _validate_soc_direction(points, configuration, direction)


def _validate_soc_direction(points, configuration, direction):
    """Check directional ratings, the normal operating boundary and band count."""
    charging = direction == "charge"
    boundary_key, default_boundary = (
        ("maximum_soc", FULL_SOC_PERCENT) if charging else ("minimum_soc", 0)
    )
    rating = configuration.get(f"{direction}_limit_w")
    boundary = configuration.get(boundary_key, default_boundary)
    if not _in_numeric_range(rating, MAX_COMMAND_POWER_W):
        raise ValueError("Invalid battery SoC power limits")
    if not _in_numeric_range(boundary, FULL_SOC_PERCENT):
        raise ValueError("Invalid battery SoC power limits")
    if not isinstance(points, list) or len(points) > MAX_BATTERY_SOC_LIMITS:
        raise ValueError("Invalid battery SoC power limits")
    _validate_soc_limit_points(points, rating, charging=charging)


def _in_numeric_range(value, maximum):
    """Accept real numeric values in a nonnegative range, excluding booleans and nonfinite values."""
    return type(value) in (int, float) and 0 <= value <= maximum


def _soc_limit_values(point, rating, *, charging):
    """Validate one bounded threshold and its whole-direction power cap."""
    if not isinstance(point, dict) or set(point) != {"soc_percent", "power_w"}:
        raise ValueError("Invalid battery SoC power limit")
    soc, power = point["soc_percent"], point["power_w"]
    excluded_endpoint = FULL_SOC_PERCENT if charging else 0
    if not _in_numeric_range(soc, FULL_SOC_PERCENT) or soc == excluded_endpoint:
        raise ValueError("Invalid battery SoC power limit")
    if not _in_numeric_range(power, rating):
        raise ValueError("Invalid battery SoC power limit")
    return soc, power


def _validate_soc_limit_points(points, rating, *, charging):
    """Require increasing thresholds and power that tightens towards the battery extreme."""
    previous_soc, previous_power = -1, rating if charging else 0
    for point in points:
        soc, power = _soc_limit_values(point, rating, charging=charging)
        loosens = power > previous_power if charging else power < previous_power
        if soc <= previous_soc or loosens:
            raise ValueError("Invalid battery SoC power limit")
        previous_soc, previous_power = soc, power


def validate_device_configuration(device):
    """Validate descriptive peer metadata before making it available to Home Assistant."""
    _validate_device_capabilities(device)
    configuration = device.get("configuration", {})
    if not isinstance(configuration, dict) or configuration.keys() - _DEVICE_CONFIGURATION_FIELDS:
        raise ValueError("Invalid device configuration")
    _validate_soc_power_limits(device, configuration)
    for key, value in configuration.items():
        _validate_battery_setting(key, value)
        for item in _device_property_values(key, value):
            _validate_device_property(item)


@dataclass(frozen=True)
class DeviceCommand:
    """One configured virtual device's immutable target. No physical driver knowledge."""

    device_id: str
    kind: str
    power_w: int | float | None = None
    enabled: bool | None = None
    mode: str = "fixed_power"
    fallback_power_w: int | None = None
    vehicle_id: str | None = None
    session_id: str | None = None
    buffer_mode: str | None = None
    buffer_delivery_w: float | None = None
    dispatch: BatteryDispatch | None = None

    @property
    def objective(self):
        """Find the control objective for modern commands and supported legacy documents."""
        if self.dispatch is not None:
            return self.dispatch.objective
        return {
            "follow_grid_target": "follow_grid_target",
            "follow_solar_surplus": "charge_from_surplus",
        }.get(self.mode)

    @property
    def solar_surplus(self):
        """Expose the optional charge-only proposal independently of fixed power."""
        return self.mode == "follow_solar_surplus"

    @property
    def automation_mode(self):
        """Keep existing battery automations on their signed fixed target."""
        return "fixed_power" if self.solar_surplus else self.mode

    @property
    def automation_power_w(self):
        """Publish the fixed charge until the automation elects to follow surplus."""
        return self.fallback_power_w if self.solar_surplus else self.power_w


def device_commands(body):
    """Validate the bounded per-device target mapping before a complete plan is accepted."""
    if not isinstance(body, dict) or len(body) > MAX_DOCUMENT_FIELDS:
        raise ValueError("Invalid device targets")
    result = []
    for key, value in body.items():
        identity = identifier(key)
        if not isinstance(value, dict):
            raise TypeError("Device target requires an object")
        if value.get("kind") == "battery" and set(value) in (
            {"kind", "power_w"},
            {"kind", "power_w", "mode"},
            {"kind", "power_w", "mode", "fallback_power_w"},
            {"kind", "power_w", "mode"} | DISPATCH_FIELDS,
        ):
            result.append(_battery_target(identity, value))
        elif (
            value.get("kind") == "solar"
            and set(value) == {"kind", "enabled"}
            and type(value["enabled"]) is bool
        ):
            result.append(DeviceCommand(identity, "solar", enabled=value["enabled"]))
        elif value.get("kind") == "ev" and set(value) == {
            "kind",
            "power_w",
            "vehicle_id",
            "session_id",
        }:
            result.append(_ev_target(identity, value))
        elif value.get("kind") == "thermal" and set(value) - {
            "buffer_mode",
            "buffer_delivery_w",
        } == {"kind", "power_w"}:
            result.append(_thermal_target(identity, value))
        else:
            raise ValueError("Invalid device capability target")
    return tuple(sorted(result, key=lambda device_command: device_command.device_id))


def _battery_target(identity, value):
    """Validate fixed whole watts or an explicit grid-following target without watts."""
    power = value["power_w"]
    mode = value.get("mode", "fixed_power")
    if "objective" in value:
        dispatch = parse_dispatch(value, MAX_COMMAND_POWER_W)
        return DeviceCommand(identity, "battery", power_w=power, mode=mode, dispatch=dispatch)
    if mode not in ("fixed_power", "follow_grid_target", "follow_solar_surplus"):
        raise ValueError("Invalid battery control mode")
    fallback = _battery_fallback(mode, value)
    if mode != "fixed_power" and power is not None:
        raise ValueError("Grid following has no fixed battery target")
    if mode == "fixed_power" and (type(power) is not int or abs(power) > MAX_COMMAND_POWER_W):
        raise ValueError("Battery target requires bounded whole watts")
    return DeviceCommand(
        identity,
        "battery",
        power_w=power,
        mode=mode,
        fallback_power_w=fallback,
    )


def _battery_fallback(mode, value):
    """Require a bounded signed charging fallback only for charge-only following."""
    fallback = value.get("fallback_power_w")
    if mode == "follow_solar_surplus":
        if type(fallback) is not int or not -MAX_COMMAND_POWER_W <= fallback < 0:
            raise ValueError("Solar surplus following requires a fixed charging fallback")
    elif "fallback_power_w" in value:
        raise ValueError("Only solar surplus following has a charging fallback")
    return fallback


def _ev_target(identity, value):
    """Validate a bounded EV charging target and its vehicle and session identifiers."""
    power = value["power_w"]
    if (
        type(power) not in (int, float)
        or not isfinite(power)
        or not 0 <= power <= MAX_COMMAND_POWER_W
    ):
        raise ValueError("EV charging target requires bounded nonnegative watts")
    return DeviceCommand(
        identity,
        "ev",
        power_w=power,
        vehicle_id=identifier(value["vehicle_id"]),
        session_id=identifier(value["session_id"]),
    )


def _require_thermal_power(power):
    """Require a finite nonnegative whole-watt heater target inside bounds."""
    if (
        type(power) not in (int, float)
        or not isfinite(power)
        or not 0 <= power <= MAX_THERMAL_HEATER_W
        or not float(power).is_integer()
    ):
        raise ValueError("Thermal target requires bounded whole nonnegative watts")


def _thermal_buffer_target(value):
    """Validate the optional buffer mode and its matching delivery power."""
    mode = value.get("buffer_mode")
    if "buffer_mode" in value and mode not in ("charge_buffer", "use_buffer", "direct_heating"):
        raise ValueError("Invalid thermal buffer mode")
    delivery = value.get("buffer_delivery_w")
    if mode == "use_buffer":
        if not _bounded_thermal_quantity(delivery, 100, MAX_THERMAL_HEATER_W):
            raise ValueError("Invalid thermal buffer delivery")
    elif "buffer_delivery_w" in value:
        raise ValueError("Thermal buffer delivery requires use mode")
    return mode, delivery


def _thermal_target(identity, value):
    """Validate a bounded whole-watt heating target."""
    power = value["power_w"]
    _require_thermal_power(power)
    mode, delivery = _thermal_buffer_target(value)
    return DeviceCommand(
        identity, "thermal", power_w=power, buffer_mode=mode, buffer_delivery_w=delivery
    )


@dataclass(frozen=True)
class Command:
    """Represent the grid control mode and the validated commands for each device."""

    grid_control_mode: str
    devices: tuple[DeviceCommand, ...] = ()

    @property
    def mode(self):
        """Expose fixed-power or grid-following mode without interpreting device-specific control."""
        return {
            "zero_grid": "follow_grid_target",
            "solar_surplus": "follow_solar_surplus",
        }.get(self.grid_control_mode, "fixed_power")

    @property
    def solar_surplus(self):
        """Identify the optional proposal for the grid connection."""
        return self.grid_control_mode == "solar_surplus"

    @property
    def automation_grid_mode(self):
        """Preserve inactive/zero-grid states for existing grid automations."""
        return "inactive" if self.solar_surplus else self.grid_control_mode

    @property
    def automation_mode(self):
        """Keep the original grid target applicability contract."""
        return "fixed_power" if self.solar_surplus else self.mode


@dataclass(frozen=True)
class Step:
    """Apply one virtual command over an aware half-open interval [start, end)."""

    start: datetime
    end: datetime
    command: Command


def validate_ev_context(context, steps):
    """Bind every EV command to one immutable car/session, time window and physical capability."""
    devices = _device_ids_for_kind(steps[0], "ev")
    if context is None:
        if devices:
            raise ValueError("EV commands require session context")
        return
    by_point = _execution_points(_ev_execution_rows(context))
    if set(by_point) != devices:
        raise ValueError("EV commands and session context disagree")
    for step, command in _commands_of_kind(steps, "ev"):
        _validate_ev_step_target(step, command, by_point[command.device_id])


def _ev_execution_rows(context):
    """Check execution size, revision and row shape before binding any EV work."""
    if not isinstance(context, dict) or set(context) != {"revision", "work"}:
        raise ValueError("Invalid EV execution context")
    rows = context["work"]
    validate_projection_size(context, MAX_SNAPSHOT_RESPONSE_BYTES)
    if not isinstance(rows, list):
        raise TypeError("Invalid EV execution membership")
    if rows:
        identifier(context["revision"])
    return rows


def _device_ids_for_kind(step, kind):
    """Read the fixed kind membership from the first admitted execution step."""
    return {device.device_id for device in step.command.devices if device.kind == kind}


def _commands_of_kind(steps, kind):
    """Yield typed execution instructions in their original step and device order."""
    for step in steps:
        for command in step.command.devices:
            if command.kind == kind:
                yield step, command


def _execution_points(rows):
    """Validate EV work windows and require a unique point, vehicle and session for each row."""
    by_point = {}
    identities = {"vehicle_id": set(), "session_id": set()}
    required = {
        "point_id",
        "vehicle_id",
        "session_id",
        "maximum_w",
        "minimum_w",
        "control",
        "ready_at",
        "deadline",
    }
    for row in rows:
        if not isinstance(row, dict) or not required <= set(row) <= required | {
            "continuation_until"
        }:
            raise ValueError("Invalid EV execution fields")
        point_id = identifier(row["point_id"])
        if point_id in by_point:
            raise ValueError("Duplicate EV execution point")
        by_point[point_id] = row
        _reserve_ev_execution_identities(row, identities)
        _validate_ev_execution_power(row)
        ready, deadline = timestamp(row["ready_at"]), timestamp(row["deadline"])
        if ready >= deadline:
            raise ValueError("Invalid EV execution window")
        if (
            "continuation_until" in row
            and not ready < timestamp(row["continuation_until"]) < deadline
        ):
            raise ValueError("Invalid EV continuation window")
    return by_point


def _reserve_ev_execution_identities(row, identities):
    """Prevent any vehicle or session from being bound to a second charge point."""
    for key, seen in identities.items():
        value = identifier(row[key])
        if value in seen:
            raise ValueError("Multiply connected EV execution identity")
        seen.add(value)


def _is_whole_ev_power(value):
    """Require a finite, non-boolean whole-watt execution limit."""
    return type(value) in (int, float) and isfinite(value) and float(value).is_integer()


def _validate_ev_execution_power(row):
    """Check representable limits independently of EV membership and timestamps."""
    minimum, maximum = row["minimum_w"], row["maximum_w"]
    if not (_is_whole_ev_power(minimum) and _is_whole_ev_power(maximum)):
        raise ValueError("Invalid EV execution power limits")
    if not 0 <= minimum <= maximum <= MAX_COMMAND_POWER_W or maximum <= 0:
        raise ValueError("Invalid EV execution power limits")
    if row["control"] not in ("on_off", "variable"):
        raise ValueError("Invalid EV execution power limits")


def _validate_ev_step_target(step, command, work):
    """Keep a step bound to the same EV work identity, charging window and power range."""
    if command.vehicle_id != work["vehicle_id"] or command.session_id != work["session_id"]:
        raise ValueError("EV command identity changed")
    if not command.power_w:
        return
    if not _ev_execution_window_contains(step, work) or not _ev_step_power_allowed(command, work):
        raise ValueError("EV command exceeds its physical execution window or power")


def _ev_execution_window_contains(step, work):
    """Check the half-open execution interval against the admitted EV window."""
    return step.start >= timestamp(work["ready_at"]) and step.end <= timestamp(work["deadline"])


def _ev_step_power_allowed(command, work):
    """Respect both the permitted charge-point range and a fixed on/off setpoint."""
    if not work["minimum_w"] <= command.power_w <= work["maximum_w"]:
        return False
    return work["control"] != "on_off" or command.power_w == work["maximum_w"]


def validate_thermal_context(context, steps):
    """Bind every heater target to bounded immutable configuration and a unique Energy meter."""
    devices = _device_ids_for_kind(steps[0], "thermal")
    if context is None:
        if devices:
            raise ValueError("Thermal commands require execution context")
        return
    by_id = _thermal_execution_devices(context)
    if set(by_id) != devices:
        raise ValueError("Thermal commands and execution context disagree")
    for step, command in _commands_of_kind(steps, "thermal"):
        _validate_thermal_command(step.start, command, by_id[command.device_id])


def _thermal_execution_devices(context):
    """Reserve each admitted thermal identity before checking its planned steps."""
    rows = _thermal_execution_rows(context)
    by_id, seen = (
        {},
        {key: set() for key in ("energy_entity", "temperature_entity", "power_entity")},
    )
    for row in rows:
        if isinstance(row, dict) and row.get("kind") == "space_heating":
            identity = validate_space_heating_context(row, by_id, seen)
        else:
            identity = validate_boiler_context(row, by_id, seen)
        by_id[identity] = row
    return by_id


def _thermal_execution_rows(context):
    """Decode the frozen roster envelope and its revision before reading devices."""
    if not isinstance(context, dict) or set(context) != {"revision", "devices"}:
        raise ValueError("Invalid thermal execution context")
    rows = context["devices"]
    validate_projection_size(context, MAX_SNAPSHOT_RESPONSE_BYTES)
    if not isinstance(rows, list):
        raise TypeError("Invalid thermal execution membership")
    revision = context["revision"]
    if rows and not (isinstance(revision, str) and fullmatch(r"[0-9a-f]{64}", revision)):
        raise ValueError("Invalid thermal execution revision")
    return rows


def _validate_thermal_buffer(command, row, buffer_mode):
    """Check buffer context, mode-specific power and coil delivery limits."""
    if ("buffer" in row) != (buffer_mode is not None):
        raise ValueError("Thermal buffer command requires matching execution context")
    required_power = {"charge_buffer": row["heater_w"], "use_buffer": 0}.get(buffer_mode)
    if required_power is not None and command.power_w != required_power:
        raise ValueError("Thermal buffer mode and electrical power disagree")
    if buffer_mode == "use_buffer" and command.buffer_delivery_w > row["buffer"]["delivery_w"]:
        raise ValueError("Thermal buffer delivery exceeds the coil rating")


def _validate_thermal_dispatch(start, command, row, buffer_mode):
    """Require space heating commands to respect the room dispatch boundary."""
    active = command.power_w or buffer_mode == "use_buffer"
    if not active or row.get("kind") != "space_heating":
        return
    if start < timestamp(row["ready_at"]):
        raise ValueError("Space heating command precedes its dispatch boundary")
    mode = buffer_mode or "direct_heating"
    if _changes_opening_mode(row, start, mode):
        raise ValueError("Space heating command changes mode before its dispatch boundary")


def _changes_opening_mode(row, start, mode):
    """Allow only the previously active mode before ordinary dispatch."""
    until = row.get("continuation_until")
    if until is None or start >= timestamp(until):
        return False
    return mode != row["continuation_mode"]


def _validate_thermal_command(start, command, row):
    """Check the heater's fixed power and room dispatch boundary for one interval."""
    if command.power_w not in (0, row["heater_w"]):
        raise ValueError("Thermal command differs from fixed heater power")
    buffer_mode = getattr(command, "buffer_mode", None)
    _validate_thermal_buffer(command, row, buffer_mode)
    _validate_thermal_dispatch(start, command, row, buffer_mode)


def validate_boiler_context(row, by_id, seen):
    """Validate one boiler and reserve its physical entity bindings."""
    fields = {
        "id",
        "energy_entity",
        "temperature_entity",
        "power_entity",
        "volume_litres",
        "minimum_c",
        "maximum_c",
        "ambient_c",
        "loss_w_per_c",
        "heater_w",
        "draw_profile_kwh",
        "enabled",
    }
    if not isinstance(row, dict) or set(row) != fields:
        raise ValueError("Invalid thermal execution fields")
    identity = identifier(row["id"])
    if str(UUID(identity)) != identity or identity in by_id or row["enabled"] is not True:
        raise ValueError("Invalid thermal execution identity or permission")
    _reserve_boiler_execution_sources(row, seen)
    validate_boiler_quantities(row)
    return identity


def _reserve_boiler_execution_sources(row, seen):
    """Require legal boiler source domains and keep each physical role unique."""
    for field, entities in seen.items():
        value = identifier(row[field])
        pattern = (
            r"(?:sensor|water_heater)\.[a-z0-9_]+"
            if field == "temperature_entity"
            else r"sensor\.[a-z0-9_]+"
        )
        if not fullmatch(pattern, value) or value in entities:
            raise ValueError("Invalid or duplicate thermal source")
        entities.add(value)


def _bounded_thermal_quantity(value, minimum, maximum):
    """Compare JSON numbers against finite bounds without coercing large integers."""
    return type(value) in (int, float) and minimum <= value <= maximum


def validate_boiler_quantities(row):
    """Validate bounded boiler measurements and expected thermal demand."""
    for field, (minimum, maximum) in THERMAL_CONFIGURATION_BOUNDS.items():
        value = row[field]
        if not _bounded_thermal_quantity(value, minimum, maximum):
            raise ValueError("Invalid thermal execution quantity")
    if (
        row["minimum_c"] > row["maximum_c"]
        or row["ambient_c"] > row["maximum_c"]
        or not float(row["heater_w"]).is_integer()
    ):
        raise ValueError("Invalid thermal execution bounds")
    _validate_thermal_draw_profile(row["draw_profile_kwh"])


def _validate_thermal_draw_profile(profile):
    """Require a bounded 24-hour profile with positive demand."""
    if (
        not isinstance(profile, list)
        or len(profile) != THERMAL_PROFILE_HOURS
        or any(
            not _bounded_thermal_quantity(value, 0, MAX_THERMAL_HOURLY_DRAW_KWH)
            for value in profile
        )
        or sum(profile) <= 0
    ):
        raise ValueError("Invalid thermal demand profile")


def validate_space_heating_context(row, by_id, seen):
    """Bind configured heating power to one independent thermostat and a bounded setpoint."""
    if set(row) - {"buffer", "continuation_mode", "continuation_until"} != {
        "id",
        "kind",
        "energy_entity",
        "climate_entity",
        "heater_w",
        "target_c",
        "maximum_preheat_c",
        "ready_at",
    }:
        raise ValueError("Invalid space heating execution fields")
    identity = identifier(row["id"])
    meter = identifier(row["energy_entity"])
    climate = identifier(row["climate_entity"])
    if str(UUID(identity)) != identity or identity in by_id:
        raise ValueError("Invalid or duplicate space heating source")
    _validate_space_heating_entities(meter, climate, seen["energy_entity"])
    _validate_space_heating_quantities(row)
    if "buffer" in row:
        buffer = row["buffer"]
        validate_space_heating_buffer(buffer)
        if buffer["temperature_entity"] in seen["temperature_entity"]:
            raise ValueError("Duplicate space heating buffer temperature sensor")
        seen["temperature_entity"].add(buffer["temperature_entity"])
    ready = timestamp(row["ready_at"])
    if "continuation_until" in row or "continuation_mode" in row:
        _validate_space_heating_continuation(row, ready)
    seen["energy_entity"].add(meter)
    return identity


def _validate_space_heating_continuation(row, ready):
    """Require a bounded opening mode from the same configured heat source."""
    modes = (
        ("direct_heating", "charge_buffer", "use_buffer")
        if "buffer" in row
        else ("direct_heating",)
    )
    until = row.get("continuation_until")
    if row.get("continuation_mode") not in modes or until is None:
        raise ValueError("Invalid thermal continuation context")
    if timestamp(until) <= ready:
        raise ValueError("Invalid thermal continuation boundary")


BUFFER_COP_BOUNDS = (1, 8)
BUFFER_COP_FIELDS = ("direct_cop", "charge_cop")
BUFFER_COP_ENTITIES = frozenset(f"{field}_entity" for field in BUFFER_COP_FIELDS)


def validate_space_heating_buffer(row):
    """Validate buffer temperature authority and complete physics in received context."""
    bounds = {
        "volume_litres": (1, 10000),
        "minimum_c": (0, 120),
        "maximum_c": (1, 120),
        "ambient_c": (0, 60),
        "loss_w_per_c": (0, 1000),
        "delivery_w": (100, 30000),
        "direct_cop": BUFFER_COP_BOUNDS,
        "charge_cop": BUFFER_COP_BOUNDS,
    }
    if not isinstance(row, dict) or set(row) - BUFFER_COP_ENTITIES != bounds.keys() | {
        "enabled",
        "temperature_entity",
    }:
        raise ValueError("Invalid space heating buffer binding")
    bindings = {"temperature_entity"} | (BUFFER_COP_ENTITIES & row.keys())
    if row["enabled"] is not True or any(
        not fullmatch(r"sensor\.[a-z0-9_]+", identifier(row[field])) for field in bindings
    ):
        raise ValueError("Invalid space heating buffer binding")
    if not all(
        _bounded_thermal_quantity(row[field], low, high) for field, (low, high) in bounds.items()
    ):
        raise ValueError("Invalid space heating buffer quantity")
    if max(row["minimum_c"], row["ambient_c"]) >= row["maximum_c"]:
        raise ValueError("Invalid space heating buffer temperature limits")


def _validate_space_heating_entities(meter, climate, used_meters):
    """Require a unique Energy meter and a thermostat from the expected domains."""
    if not fullmatch(r"sensor\.[a-z0-9_]+", meter) or meter in used_meters:
        raise ValueError("Invalid or duplicate space heating source")
    if not fullmatch(r"climate\.[a-z0-9_]+", climate):
        raise ValueError("Invalid or duplicate space heating source")


def _validate_space_heating_quantities(row):
    """Check the fixed input and thermostat ceiling before accepting a room command."""
    for field, lower, upper in (
        ("heater_w", 100, 12000),
        ("target_c", 0, 50),
        ("maximum_preheat_c", 0, 3),
    ):
        value = row[field]
        if not _bounded_thermal_quantity(value, lower, upper):
            raise ValueError("Invalid space heating execution quantity")
    if not float(row["heater_w"]).is_integer() or row["target_c"] + row["maximum_preheat_c"] > 50:
        raise ValueError("Invalid space heating execution bounds")


def _parse_plan_step(raw, previous_end):
    """Validate the next contiguous interval and its concrete device commands."""
    if not isinstance(raw, dict):
        raise ValueError("Invalid step")  # noqa: TRY004 - Preserve the existing ValueError validation contract.
    start, end = timestamp(raw.get("start")), timestamp(raw.get("end"))
    grid_control_mode = raw.get("grid_control_mode")
    if grid_control_mode not in ("zero_grid", "inactive", "solar_surplus") or start >= end:
        raise ValueError("Invalid interval or grid control mode")
    if previous_end not in (None, start):
        raise ValueError("Plan intervals must be contiguous")
    devices = device_commands(raw.get("devices"))
    _validate_step_objectives(grid_control_mode, devices)
    return Step(start, end, Command(grid_control_mode, devices))


def _validate_step_objectives(grid_control_mode, devices):
    """Match site regulation and charge-only authority to battery objectives."""
    has_grid_follower = any(item.objective == "follow_grid_target" for item in devices)
    if has_grid_follower != (grid_control_mode == "zero_grid"):
        raise ValueError("Grid command and battery follower modes disagree")
    surplus = [item for item in devices if item.objective == "charge_from_surplus"]
    if not surplus and grid_control_mode != "solar_surplus":
        return
    if len(surplus) == 1:
        expected_mode = "inactive" if surplus[0].dispatch is not None else "solar_surplus"
        if grid_control_mode == expected_mode:
            return
    raise ValueError("Solar surplus requires exactly one charge-only battery")


def _parse_plan_steps(raw_steps):
    """Check that the ordered device capabilities remain stable across valid steps."""
    if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= MAX_INSTALLATION_STEPS:
        raise ValueError("Invalid step count")
    first = _parse_plan_step(raw_steps[0], None)
    membership = tuple((item.device_id, item.kind) for item in first.command.devices)
    steps = [first]
    for raw in raw_steps[1:]:
        step = _parse_plan_step(raw, steps[-1].end)
        if tuple((item.device_id, item.kind) for item in step.command.devices) != membership:
            raise ValueError("Plan device capabilities changed within one revision")
        steps.append(step)
    return steps


@dataclass(frozen=True)
class BatterySocForecast:
    """Keep immutable time coordinates and validated per-battery forecast percentages."""

    ends: tuple[datetime, ...]
    percent: dict[str, tuple[float, ...]]
    zero_grid: tuple[bool, ...]


def _soc_percentages(values, count):
    """Accept one bounded percentage per point, including measured scale endpoints."""
    if not isinstance(values, list) or len(values) != count:
        raise ValueError("Invalid battery forecast length")
    if any(type(value) not in (int, float) or not 0 <= value <= 100 for value in values):
        raise ValueError("Invalid battery forecast percent")
    return tuple(values)


def _forecast_sample_ends(raw, start, end, *, complete=True):
    """Require increasing sample endpoints covering the accepted plan horizon."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_PLAN_FORECAST_POINTS:
        raise ValueError("Invalid forecast sample count")
    ends = tuple(timestamp(value) for value in raw)
    if (
        ends[0] <= start
        or ends[-1] > end
        or (complete and ends[-1] != end)
        or any(before >= after for before, after in pairwise(ends))
    ):
        raise ValueError("Invalid forecast boundaries")
    return ends


def _battery_soc_forecast(raw, steps, *, complete=True):
    """Validate optional display data independently of the executable command schedule."""
    if not isinstance(raw, dict):
        return None
    batteries = {
        device.device_id for device in steps[0].command.devices if device.kind == "battery"
    }
    raw_percent = raw.get("percent")
    if not isinstance(raw_percent, dict) or not batteries or raw_percent.keys() != batteries:
        return None
    try:
        ends = _forecast_sample_ends(
            raw.get("ends"), steps[0].start, steps[-1].end, complete=complete
        )
        return _build_soc_forecast(ends, raw_percent, steps)
    except (ValueError, OverflowError):
        return None


def _build_soc_forecast(ends, raw_percent, steps):
    """Associate each ending sample with the grid mode immediately before its boundary."""
    command_ends = [step.end for step in steps]
    return BatterySocForecast(
        ends,
        {device: _soc_percentages(values, len(ends)) for device, values in raw_percent.items()},
        tuple(
            steps[bisect_left(command_ends, end)].command.grid_control_mode == "zero_grid"
            for end in ends
        ),
    )


@dataclass(frozen=True)
class GridPowerForecast:
    """Keep signed whole-watt predictions at the grid AC boundary."""

    ends: tuple[datetime, ...]
    watts: tuple[int, ...]

    def at(self, now):
        """Read the forecast for the active half-open interval within the plan horizon."""
        return self.watts[bisect_right(self.ends, now)]


def _grid_power_forecast(raw, steps):
    """Treat missing or malformed display evidence independently of command authority."""
    if not isinstance(raw, dict):
        return None
    try:
        ends = _forecast_sample_ends(raw.get("ends"), steps[0].start, steps[-1].end)
        watts = raw.get("watts")
        if not isinstance(watts, list) or len(watts) != len(ends):
            return None
        if any(
            type(power) is not int or abs(power) > MAX_NUMERIC_ATTRIBUTE_MAGNITUDE
            for power in watts
        ):
            return None
        return GridPowerForecast(ends, tuple(watts))
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class Plan:
    """Keep a validated plan's identity, strategy, configuration and time-bounded commands."""

    plan_id: str
    generated_at: datetime
    valid_until: datetime
    config_revision: str
    strategy: str
    steps: tuple[Step, ...]
    battery_soc: BatterySocForecast | None = None
    grid_power: GridPowerForecast | None = None
    island_mode: bool = False
    bounded_execution: bool = False
    execution_cutoff: datetime | None = None

    @classmethod
    def parse(cls, document, config_revision):
        """Validate release, configuration, solution status, contiguous commands and validity.

        Fixed battery targets and thermal heater targets require bounded whole watts.
        EV targets accept finite bounded nonnegative watts, including fractional values,
        with matching vehicle/session context. Battery grid following requires a None
        fixed target. Availability and applicability are separate projection concerns.
        """
        if not isinstance(document, dict) or document.get("release") != RELEASE:
            raise ValueError("Release mismatch or invalid plan")
        if type(document.get("schema")) is not int or document["schema"] != 3:
            raise ValueError("Unsupported plan schema")
        if document.get("device_commands") is not True:
            raise ValueError("Plan schema does not match command capabilities")
        if document.get("config_revision") != config_revision:
            raise ValueError("Configuration mismatch")
        if document.get("strategy") not in ("minimize cost", "minimize consumption"):
            raise ValueError("Invalid strategy")
        if document.get("solution_status") not in ("optimal", "feasible"):
            raise ValueError("No usable candidate")
        steps = _parse_plan_steps(document.get("steps"))
        island_mode = _island_mode(document, steps)
        validate_ev_context(document.get("ev_context"), steps)
        validate_thermal_context(document.get("thermal_context"), steps)
        made, until, cutoff = _plan_timing(document, steps)
        bounded = document.get("bounded_execution", False)
        if type(bounded) is not bool:
            raise ValueError("Invalid execution window")
        return cls(
            identifier(document.get("plan_id")),
            made,
            until,
            identifier(config_revision),
            document["strategy"],
            tuple(steps),
            _battery_soc_forecast(document.get("battery_soc"), steps, complete=not bounded),
            _grid_power_forecast(document.get("grid_power"), steps),
            island_mode,
            bounded,
            cutoff,
        )


def _plan_timing(document, steps):
    """Validate the coverage and any independently required safety cutoff."""
    made = timestamp(document.get("generated_at"))
    until = timestamp(document.get("valid_until"))
    if not (steps[0].start < until <= steps[-1].end and made < until):
        raise ValueError("Invalid coverage or validity")
    cutoff = document.get("execution_cutoff")
    return made, until, timestamp(cutoff) if cutoff is not None else None


def _island_mode(document, steps):
    """Reject explicit grid exchange or regulation when running in island mode."""
    island = document.get("island_mode", False)
    if type(island) is not bool:
        raise ValueError("Invalid island mode")
    if island and any(
        item.dispatch is not None and item.dispatch.requires_grid
        for step in steps
        for item in step.command.devices
    ):
        raise ValueError("Island commands cannot use the grid")
    return island


@dataclass(frozen=True)
class Projection:
    """Pair operational status with a command only when local execution is currently permitted."""

    status: str
    command: Command | None
    # Forecast-only boundaries must not emit a new equipment command event.
    battery_soc_index: int | None = dataclass_field(default=None, compare=False)
    grid_power_w: int | None = dataclass_field(default=None, compare=False)


class Schedule:
    """Execute an accepted plan locally. Keep freshness separate from connection state."""

    def __init__(self, config_revision="demo-1"):
        """Track local execution authority for one configuration before accepting a plan."""
        self.config_revision = config_revision
        self.plan = None
        self.document = None
        self.suspended = False
        self.invalidated_generation = None
        self.revocation_reason = None
        self.enabled = True
        self.resume_after = None

    @staticmethod
    def _execution_window(candidate, now):
        """Freeze only the contiguous commands covered by the first acceptance."""
        end = now + EXECUTION_WINDOW
        if candidate.steps[0].start > now or candidate.valid_until < end:
            raise ValueError("Plan does not cover the execution window")
        if candidate.execution_cutoff is not None:
            end = min(end, candidate.execution_cutoff)
        if end <= now:
            raise ValueError("Plan execution authority ended")
        steps = tuple(
            replace(step, start=max(step.start, now), end=min(step.end, end))
            for step in candidate.steps
            if step.end > now and step.start < end
        )
        return replace(candidate, valid_until=end, steps=steps)

    def validate_candidate(self, document, now):
        """Parse and check a complete candidate before acknowledging it to the app."""
        candidate = Plan.parse(document, self.config_revision)
        if not candidate.bounded_execution:
            raise ValueError("Missing bounded execution offer")
        if self._check_candidate(candidate, document, now):
            self._execution_window(candidate, now)
        return candidate

    def install_candidate(self, candidate, document, now):
        """Install a parsed candidate after checking local authority and elapsed time again."""
        if not self._check_candidate(candidate, document, now):
            return False
        self.plan, self.document = self._execution_window(candidate, now), deepcopy(document)
        self.revocation_reason = None
        return True

    def _check_candidate(self, candidate, document, now):
        """Keep plan identity, revision and local validity checks independent of parsing."""
        self._check_candidate_validity(candidate, now)
        if self.plan:
            if candidate.plan_id == self.plan.plan_id:
                if document != self.document:
                    raise ValueError("Plan ID reused with different contents")
                return False
            if candidate.generated_at <= self.plan.generated_at:
                raise ValueError("Older candidate cannot replace current plan")
        return True

    def _check_candidate_validity(self, candidate, now):
        """Check candidate configuration and timing before considering replacement."""
        if candidate.config_revision != self.config_revision:
            raise RevokedPlan("Plan was prepared for a different configuration")
        if (
            self.invalidated_generation is not None
            and candidate.generated_at <= self.invalidated_generation
        ):
            raise RevokedPlan("Invalidated or older plan cannot be reactivated")
        if candidate.generated_at > now or candidate.valid_until <= now:
            raise ValueError("Future generation or expired candidate")

    def invalidate(self, reason=None):
        """Revoke commands and require a strictly newer generation, including after recovery."""
        if self.plan and (
            self.invalidated_generation is None
            or self.plan.generated_at > self.invalidated_generation
        ):
            self.invalidated_generation = self.plan.generated_at
        self.plan = self.document = None
        if reason is not None:
            self.revocation_reason = reason
        self.suspended = False

    def pause(self, now):
        """Disable projection immediately and record the boundary for a later explicit resume."""
        self.enabled = False
        self.resume_after = now

    def resume(self, now):
        """Enable intent while requiring a newly generated plan after this resume boundary."""
        self.enabled = True
        self.resume_after = now

    def _command_unavailable_status(self, now):
        """Return the first reason execution is blocked, before selecting a planned interval."""
        if not self.enabled:
            return "paused"
        if self._needs_newer_plan_after_resume():
            return "waiting_for_new_plan"
        if self.suspended or not self.plan:
            return "not_ready"
        if now >= self.plan.valid_until:
            return "expired"
        return None

    def _needs_newer_plan_after_resume(self):
        """Require post-resume evidence independently of suspension or expiry."""
        return self.resume_after is not None and (
            self.plan is None or self.plan.generated_at <= self.resume_after
        )

    def project(self, now):
        """Return the current half-open step only while enabled, fresh and within plan validity."""
        if status := self._command_unavailable_status(now):
            return Projection(status, None)
        for step in self.plan.steps:
            if step.start <= now < step.end:
                forecast = self.plan.battery_soc
                index = (
                    bisect_right(forecast.ends, now)
                    if forecast and now < forecast.ends[-1]
                    else None
                )
                grid_power = self.plan.grid_power
                watts = grid_power.at(now) if grid_power else None
                return Projection("active", step.command, index, watts)
        return Projection("not_ready", None)

    def command_window(self, now, target):
        """Return the identity and execution window for the current admitted instruction."""
        if self._command_unavailable_status(now):
            return None
        plan = self.plan
        for step in plan.steps:
            if step.start <= now < step.end and target in step.command.devices:
                until = min(step.end, plan.valid_until)
                return {
                    "plan_id": plan.plan_id,
                    "valid_from": max(step.start, plan.generated_at).isoformat(),
                    "valid_until": until.isoformat(),
                    "island_mode": plan.island_mode,
                }
        return None

    def next_boundary(self, now):
        """Return the next step or expiry boundary, or None without an enabled plan."""
        if not self.plan or not self.enabled or self.suspended:
            return None
        values = [self.plan.valid_until]
        values.extend(step_item.end for step_item in self.plan.steps)
        values.extend(step_item.start for step_item in self.plan.steps)
        forecast = self.plan.battery_soc
        if forecast and (index := bisect_right(forecast.ends, now)) < len(forecast.ends):
            values.append(forecast.ends[index])
        return min((value_item for value_item in values if value_item > now), default=None)

    def next_refresh_boundary(self, now):
        """Refresh grid display samples without changing equipment command deadlines."""
        boundary = self.next_boundary(now)
        forecast = self.plan.grid_power if boundary is not None else None
        if forecast is None:
            return boundary
        index = bisect_right(forecast.ends, now)
        return min(boundary, forecast.ends[index]) if index < len(forecast.ends) else boundary
