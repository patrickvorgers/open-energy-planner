"""Bounded vehicle/charge-point settings, using HA identities rather than vendor APIs."""

from datetime import time
from uuid import UUID

from open_energy_planner.appliances.ev.model import (
    AC_EFFICIENCY_DEFAULTS,
    MAX_EFFICIENCY_STAGES,
    MAX_EV_CAPACITY_KWH,
    MAX_EV_POWER_W,
    number,
    validated_efficiency_stages,
)
from open_energy_planner.core.units import FULL_SOC_PERCENT


def identity(value):
    """Require an opaque UUID, separating durable OEP identities from editable HA names."""
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Invalid EV configuration identity")
    return value


def entity(value, domain):
    """Reject arbitrary provider identifiers and transport paths at the configuration boundary."""
    if (
        not isinstance(value, str)
        or len(value) > 127
        or not value.startswith(domain + ".")
        or not value.split(".", 1)[1].replace("_", "").isalnum()
        or not value.isascii()
    ):
        raise ValueError("Invalid Home Assistant entity")
    return value


def charging_efficiency(row):
    """Validate per-car mode and bounded, increasing AC and battery power anchors."""
    phases = row.get("charging_phases")
    if phases is None and "efficiency_stages" not in row:
        return {}
    if type(phases) is not int or phases not in AC_EFFICIENCY_DEFAULTS:
        raise ValueError("Choose one or three AC charging phases")
    stages = row.get(
        "efficiency_stages",
        [
            {"power_w": power, "efficiency_percent": efficiency}
            for power, efficiency in AC_EFFICIENCY_DEFAULTS[phases]
        ],
    )
    if not isinstance(stages, list) or not 1 <= len(stages) <= MAX_EFFICIENCY_STAGES:
        raise ValueError(f"Use 1 to {MAX_EFFICIENCY_STAGES} charging efficiency stages")
    if any(
        not isinstance(stage, dict) or set(stage) != {"power_w", "efficiency_percent"}
        for stage in stages
    ):
        raise ValueError("Specify AC power and efficiency for every charging stage")
    checked = validated_efficiency_stages(
        tuple((stage["power_w"], stage["efficiency_percent"]) for stage in stages)
    )
    return {
        "charging_phases": phases,
        "efficiency_stages": [
            {"power_w": power, "efficiency_percent": efficiency} for power, efficiency in checked
        ],
    }


def _timestamp_attribute(row):
    """Validate the optional Home Assistant attribute that provides sample time."""
    attribute = row.get("soc_timestamp_attribute")
    if attribute is not None and (
        not isinstance(attribute, str)
        or not attribute
        or len(attribute) > 64
        or attribute.strip() != attribute
        or not attribute.isprintable()
    ):
        raise ValueError("Invalid SoC sample timestamp attribute")
    return attribute


def _recognition_sources(row, metadata):
    """Normalize each configured recognition source against its required domain."""
    optional = {}
    for field, domain in (
        ("connected_entity", "binary_sensor"),
        ("charging_entity", "binary_sensor"),
        ("location_entity", "device_tracker"),
    ):
        source_id = row.get(field)
        if source_id is not None and entity(source_id, domain) not in metadata:
            raise ValueError("Select an available vehicle recognition source")
        optional[field] = source_id
    return optional


def _vehicle(row, metadata):
    """Validate one vehicle and normalize its optional recognition and charging settings."""
    if not isinstance(row, dict) or set(row) - {
        "soc_timestamp_attribute",
        "connected_entity",
        "charging_entity",
        "location_entity",
        "charging_phases",
        "efficiency_stages",
    } != {
        "id",
        "soc_entity",
        "capacity_kwh",
        "maximum_w",
        "target_soc",
        "departure_time",
    }:
        raise ValueError("Invalid vehicle fields")
    identity(row["id"])
    source = metadata.get(entity(row["soc_entity"], "sensor"), {})
    if source.get("unit") != "%" or source.get("device_class") not in {"battery", ""}:
        raise ValueError("Select the vehicle's battery percentage sensor")
    number(row["capacity_kwh"], 0.1, MAX_EV_CAPACITY_KWH)
    number(row["maximum_w"], 1, MAX_EV_POWER_W)
    number(row["target_soc"], 0, FULL_SOC_PERCENT)
    departure = time.fromisoformat(row["departure_time"])
    if departure.tzinfo or departure.second or departure.microsecond:
        raise ValueError("Use a daily local departure time with minute precision")
    if round(row["maximum_w"]) != row["maximum_w"]:
        raise ValueError("Maximum charging power requires whole watts")
    attribute = _timestamp_attribute(row)
    optional = _recognition_sources(row, metadata)
    efficiency = charging_efficiency(row)
    normalized = {key: value for key, value in row.items() if key != "charging_phases"}
    return {**normalized, **optional, "soc_timestamp_attribute": attribute, **efficiency}


def _validate_charge_point_sources(row, metadata, consumers):
    """Check the Energy-owned power link before admitting the physical connection source."""
    entity(row["energy_entity"], "sensor")
    energy_source = next(
        (source for source in consumers.options if source["entity_id"] == row["energy_entity"]),
        None,
    )
    if energy_source is not None:
        if not energy_source.get("power_entity"):
            raise ValueError(
                "Configure device power consumption in Home Assistant Energy before saving this charge point"
            )
        if row["power_entity"] != energy_source["power_entity"]:
            raise ValueError(
                "Use the power sensor configured for this device in Home Assistant Energy"
            )
    power = metadata.get(entity(row["power_entity"], "sensor"), {})
    if power.get("device_class") != "power" or power.get("unit") not in ("W", "kW"):
        raise ValueError("Select an AC charging power sensor")
    if entity(row["connected_entity"], "binary_sensor") not in metadata:
        raise ValueError("Select the charge point's vehicle-connected binary sensor")


def _charge_point(row, metadata, consumers, vehicle_ids, appliances):
    """Validate one Energy-owned charge point and its permitted vehicles."""
    if not isinstance(row, dict) or set(row) != {
        "id",
        "energy_entity",
        "power_entity",
        "connected_entity",
        "minimum_w",
        "maximum_w",
        "control",
        "vehicle_ids",
    }:
        raise ValueError("Invalid charge-point fields")
    identity(row["id"])
    _validate_charge_point_sources(row, metadata, consumers)
    if row["control"] not in ("read_only", "on_off", "variable"):
        raise ValueError("Invalid charge-point control mode")
    number(row["maximum_w"], 1, MAX_EV_POWER_W)
    number(
        row["minimum_w"],
        0,
        row["maximum_w"] if row["control"] == "variable" else MAX_EV_POWER_W,
    )
    if any(round(row[key]) != row[key] for key in ("minimum_w", "maximum_w")):
        raise ValueError("Charge-point limits require whole watts")
    allowed = row["vehicle_ids"]
    if (
        not isinstance(allowed, list)
        or not allowed
        or len(set(allowed)) != len(allowed)
        or not set(allowed) <= vehicle_ids
    ):
        raise ValueError("Select the vehicles allowed at this charge point")
    if appliances.state["devices"].get(row["energy_entity"], {}).get("shiftable"):
        raise ValueError("A charge point cannot also be a shiftable cycle appliance")
    return dict(row)


def configuration(body, catalogue, consumers, appliances, previous_points):
    """Validate one complete replacement against current HA metadata and Energy ownership.

    Labels are supplied by HA, not trusted user text. A charge point must own a
    disjoint Energy consumer. Unknown or overlapping meters cannot be shifted.
    """
    if not isinstance(body, dict) or set(body) != {"vehicles", "points"}:
        raise ValueError("Specify vehicles and charge points")
    metadata = {row["entity_id"]: row for row in catalogue["entities"]}
    if not isinstance(body["vehicles"], list) or not isinstance(body["points"], list):
        raise TypeError("Expected vehicle and charge-point lists")
    vehicles = [_vehicle(row, metadata) for row in body["vehicles"]]
    vehicle_ids = {row["id"] for row in vehicles}
    if len(vehicle_ids) != len(vehicles) or len({row["soc_entity"] for row in vehicles}) != len(
        vehicles
    ):
        raise ValueError("Vehicle identities and SoC sensors must be unique")
    points = [
        _charge_point(row, metadata, consumers, vehicle_ids, appliances) for row in body["points"]
    ]
    if len({row["id"] for row in points}) != len(points) or len(
        {row["energy_entity"] for row in points}
    ) != len(points):
        raise ValueError("Charge-point identities and Energy meters must be unique")
    if vehicle_ids & {row["id"] for row in points}:
        raise ValueError("Vehicles and charge points require distinct identities")
    if any(
        len({row[field] for row in points}) != len(points)
        for field in ("power_entity", "connected_entity")
    ):
        raise ValueError("Each charge point requires its own power and connected source")
    from open_energy_planner.appliances.forecasting import parse_selection
    from open_energy_planner.appliances.sources import replacement_selection, validate_membership

    selected = parse_selection(replacement_selection(consumers.selected, previous_points, points))
    validate_membership(selected, consumers.options)
    return {"vehicles": vehicles, "points": points}, selected
