"""Validate the measurement metadata for an Energy-owned installation draft."""

from .setup_errors import SensorMetadataIssue, SetupBlocker

_UNITS = {"power": ("W", "kW"), "energy": ("Wh", "kWh", "MWh"), "battery": ("%",)}
_TOTALS = ("total", "total_increasing")
_ROLES = {
    "grid_power": ("power", "connection", "sensor_power"),
    "grid_import": ("energy", "connection", "sensor_energy"),
    "grid_export": ("energy", "connection", "sensor_energy"),
    "solar_energy": ("energy", "solar", "sensor_energy"),
    "battery_discharge": ("energy", "battery", "sensor_energy"),
    "battery_charge": ("energy", "battery", "sensor_energy"),
    "battery_soc": ("battery", "battery", "sensor_battery"),
    "battery_power": ("power", "battery", "battery_power_sensor"),
}
_GRID_BALANCE_ROLES = {1: "grid_import", -1: "grid_export"}
_BATTERY_SENSORS = (
    ("soc_entity", "battery_soc"),
    ("power_entity", "battery_power"),
)


def _metadata_checks(item, kind, assigned):
    """Yield the required comparisons in the order that the wizard reports failures."""
    yield "unit_of_measurement", _UNITS[kind], item["unit"]
    device_class = item["device_class"]
    if device_class or not assigned:
        yield "device_class", (kind,), device_class
    if kind == "energy":
        yield "state_class", _TOTALS, item["state_class"]


def _require_sensor(entities, entity, role, *, assigned):
    """Allow an empty class only when Energy assigned this entity to this exact role."""
    kind, area, missing_code = _ROLES[role]
    item = entities.get(entity)
    if item is None:
        raise SetupBlocker(missing_code, area, entity)
    for attribute, expected, found in _metadata_checks(item, kind, assigned):
        if found not in expected:
            issue = SensorMetadataIssue(role, attribute, expected, found)
            raise SetupBlocker("sensor_metadata", area, entity, metadata=issue)


def _validate_connection(entities, physical, hints):
    """Check all grid readings against their exact Energy power or export assignment."""
    for entity in (physical.grid_power_entity, *physical.additional_grid_power_entities):
        _require_sensor(
            entities,
            entity,
            "grid_power",
            assigned=entity in hints.get("grid_power_entities", ()),
        )
    exports = (physical.grid_export_entity, *physical.additional_grid_export_entities)
    assigned = (*hints.get("settlement", {}).get("exports", ()), hints["grid_export"])
    for entity in filter(None, exports):
        _require_sensor(entities, entity, "grid_export", assigned=entity in assigned)


def _validate_battery_sensors(entities, physical, hints):
    """Match SoC and power to the Energy entry for the same battery, including older hints."""
    batteries = {hint["energy_entity"]: hint for hint in hints["batteries"]}
    for battery in physical.batteries:
        hint = batteries.get(battery.energy_entity, {})
        for field, role in _BATTERY_SENSORS:
            entity = getattr(battery, field)
            _require_sensor(entities, entity, role, assigned=entity == hint.get(field))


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
    roles = dict.fromkeys(hints["solar_sources"], "solar_energy")
    roles.update(_battery_meter_roles(hints))
    assigned = {term["entity_id"] for term in hints["terms"]}
    for term in terms:
        entity = term.entity_id
        role = roles.get(entity, _GRID_BALANCE_ROLES[term.sign])
        _require_sensor(entities, entity, role, assigned=entity in assigned)


def validate_setup_sensors(physical, load, catalogue):
    """Check live and cumulative measurement roles after validating Energy membership."""
    entities = {item["entity_id"]: item for item in catalogue["entities"]}
    hints = catalogue["suggestions"]
    _validate_connection(entities, physical, hints)
    _validate_battery_sensors(entities, physical, hints)
    _validate_balance(entities, load.terms, hints)
