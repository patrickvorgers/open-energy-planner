"""Validate the measurement metadata for an Energy-owned installation draft."""

from .setup_errors import SensorMetadataIssue, SetupBlocker

_UNITS = {"power": ("W", "kW"), "energy": ("Wh", "kWh", "MWh"), "battery": ("%",)}
_TOTALS = ("total", "total_increasing")
_BATTERY_SENSORS = (
    ("soc_entity", "battery", "battery_soc"),
    ("power_entity", "power", "battery_power"),
)


def _require_sensor(entities, entity, kind, area, role, *, assigned):
    """Allow an empty class only when Energy assigned this entity to this exact role."""
    item = entities.get(entity)
    if item is None:
        code = "battery_power_sensor" if role == "battery_power" else f"sensor_{kind}"
        raise SetupBlocker(code, area, entity)
    checks = [
        ("unit_of_measurement", _UNITS[kind], item["unit"]),
        ("device_class", (kind,), item["device_class"]),
    ]
    if kind == "energy":
        checks.append(("state_class", _TOTALS, item["state_class"]))
    for attribute, expected, found in checks:
        if found in expected or (attribute == "device_class" and assigned and found == ""):
            continue
        issue = SensorMetadataIssue(role, attribute, expected, found)
        raise SetupBlocker("sensor_metadata", area, entity, metadata=issue)


def _validate_connection(entities, physical, hints):
    """Check all grid readings against their exact Energy power or export assignment."""
    for entity in (physical.grid_power_entity, *physical.additional_grid_power_entities):
        _require_sensor(
            entities,
            entity,
            "power",
            "connection",
            "grid_power",
            assigned=entity in hints.get("grid_power_entities", ()),
        )
    exports = (physical.grid_export_entity, *physical.additional_grid_export_entities)
    assigned = (*hints.get("settlement", {}).get("exports", ()), hints["grid_export"])
    for entity in filter(None, exports):
        _require_sensor(
            entities, entity, "energy", "connection", "grid_export", assigned=entity in assigned
        )


def _validate_battery_sensors(entities, physical, hints):
    """Match SoC and power to the Energy entry for the same battery, including older hints."""
    batteries = {hint["energy_entity"]: hint for hint in hints["batteries"]}
    for battery in physical.batteries:
        hint = batteries.get(battery.energy_entity, {})
        for field, kind, role in _BATTERY_SENSORS:
            entity = getattr(battery, field)
            _require_sensor(
                entities, entity, kind, "battery", role, assigned=entity == hint.get(field)
            )


def _battery_meter_roles(hints):
    """Identify cumulative battery meters so a failure opens the corresponding battery editor."""
    return {
        hint[field]: role
        for hint in hints["batteries"]
        for field, role in (
            ("energy_entity", "battery_discharge"),
            ("charge_energy_entity", "battery_charge"),
        )
        if hint.get(field)
    }


def _validate_balance(entities, terms, hints):
    """Validate cumulative meters with role names from the accepted Energy balance."""
    battery_meters = _battery_meter_roles(hints)
    assigned = {term["entity_id"] for term in hints["terms"]}
    for term in terms:
        entity = term.entity_id
        if entity in battery_meters:
            area, role = "battery", battery_meters[entity]
        elif entity in hints["solar_sources"]:
            area, role = "solar", "solar_energy"
        else:
            area, role = "connection", "grid_import" if term.sign == 1 else "grid_export"
        _require_sensor(entities, entity, "energy", area, role, assigned=entity in assigned)


def validate_setup_sensors(physical, load, catalogue):
    """Check live and cumulative measurement roles after validating Energy membership."""
    entities = {item["entity_id"]: item for item in catalogue["entities"]}
    hints = catalogue["suggestions"]
    _validate_connection(entities, physical, hints)
    _validate_battery_sensors(entities, physical, hints)
    _validate_balance(entities, load.terms, hints)
