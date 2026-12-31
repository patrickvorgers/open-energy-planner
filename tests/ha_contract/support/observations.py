"""Reusable typed source bindings for HA observations."""

from open_energy_planner.home_assistant.observation_wire import parse_configuration


def configuration(*, battery=True, optional=False):
    """Build explicit typed sensor bindings with or without battery measurements."""
    bindings = [{"key": "grid.power", "entity_id": "sensor.grid", "quantity": "power"}]
    if battery:
        bindings.extend(
            [
                {"key": "battery.soc", "entity_id": "sensor.soc", "quantity": "soc"},
                {"key": "battery.power", "entity_id": "sensor.battery", "quantity": "power"},
            ]
        )
    if optional:
        bindings.append(
            {"key": "pv.power", "entity_id": "sensor.pv", "quantity": "power", "required": False}
        )
    return parse_configuration({"bindings": bindings}, revision="sources-1")
