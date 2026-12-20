"""Reconcile app-owned virtual thermal entities with the Home Assistant registry."""

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, projection_id
from .subentries import add_grouped_entities, retire_empty_groups


def register_entities(coordinator, async_add_entities, platform):
    """Reconcile virtual thermal entities without changing user-assigned names or source devices."""
    from .thermal_controls import (
        BufferTarget,
        RoomHeatRequested,
        RoomPreheatTarget,
        ThermalEnabled,
        ThermalHeating,
        ThermalMinimum,
        ThermalOperatingMode,
        ThermalSensor,
    )

    definitions = {
        "sensor": [
            (key, ThermalSensor)
            for key in (
                "temperature",
                "planned_power",
                "predicted_temperature",
                "comfort_shortfall",
            )
        ],
        "binary_sensor": [
            ("requested_heating", ThermalHeating),
            ("measured_heating", ThermalHeating),
        ],
        "number": [("minimum_c", ThermalMinimum)],
        "switch": [("enabled", ThermalEnabled)],
    }.get(platform, [])
    entities, removing = {}, set()
    hass, entry = coordinator.hass, coordinator.entry

    async def remove(key, entity):
        """Remove withdrawn virtual entities and only their now-empty virtual device."""
        registry = er.async_get(hass)
        registered = registry.async_get(entity.entity_id)
        device_id = registered.device_id if registered else None
        await entity.async_remove()
        if registry.async_get(entity.entity_id):
            registry.async_remove(entity.entity_id)
        if device_id and not er.async_entries_for_device(registry, device_id):
            devices = dr.async_get(hass)
            if devices.async_get(device_id):
                devices.async_remove_device(device_id)
        entities.pop(key, None)
        removing.discard(key)
        update()
        retire_empty_groups(coordinator)

    def desired_entities():
        """Collect the eligible virtual entities for this platform."""
        thermal = getattr(coordinator, "thermal", {})
        desired = {
            (row["id"], key): (row, factory)
            for row in thermal.get("devices", [])
            for key, factory in definitions
        }
        if platform == "select":
            desired.update(
                {
                    (row["id"], "operating_mode"): (row, ThermalOperatingMode)
                    for row in thermal.get("shared_sources", [])
                }
            )
        if platform == "sensor":
            desired.update(
                {
                    (row["id"], "preheat_target"): (row, RoomPreheatTarget)
                    for row in thermal.get("climate_bindings", [])
                    if "energy_entity" in row
                }
            )
            desired.update(
                {
                    (row["id"], key): (row, BufferTarget)
                    for row in thermal.get("climate_bindings", [])
                    if "buffer" in row
                    for key in (
                        "buffer_mode",
                        "buffer_power",
                        "buffer_delivery",
                        "buffer_target",
                        "buffer_valid_until",
                    )
                }
            )
        if platform == "binary_sensor":
            desired.update(
                {
                    (row["id"], "room_heat_requested"): (row, RoomHeatRequested)
                    for row in thermal.get("climate_bindings", [])
                    if "energy_entity" in row
                }
            )
        return desired

    def refresh_name(row):
        """Keep the app-managed device name current without changing its registry identity."""
        registry = dr.async_get(hass)
        identifier = (DOMAIN, projection_id(entry) + "_thermal_" + row["id"])
        device = registry.async_get_device_by_identifier(identifier, entry.entry_id)
        if device and device.name != row["name"]:
            registry.async_update_device(device.id, name=row["name"])

    def retire_undesired(desired):
        """Schedule one removal for each entity no longer in the active projection."""
        for key, entity in list(entities.items()):
            if key not in desired and key not in removing:
                removing.add(key)
                entry.async_create_task(hass, remove(key, entity), "Remove thermal entity")

    @callback
    def update():
        """Create stable app-owned entities and reconcile changed catalogue membership."""
        desired = desired_entities()
        additions = []
        for key, (row, factory) in desired.items():
            refresh_name(row)
            if key not in entities and key not in removing:
                entities[key] = factory(coordinator, row, key[1])
                additions.append(entities[key])
        if additions:
            add_grouped_entities(coordinator, async_add_entities, additions)
        retire_undesired(desired)

    entry.async_on_unload(coordinator.subscribe(update))
    update()
