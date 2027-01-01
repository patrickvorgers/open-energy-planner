"""Reusable typed source bindings for HA observations."""

from datetime import UTC, datetime

from open_energy_planner.home_assistant.observation_wire import parse_configuration

NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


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


def report_body(config=None, *, now=NOW, soc=50):
    """Build normalized observation JSON with explicit source identities and sample/report times."""
    config = config or configuration()
    return {
        "config_revision": config.revision,
        "captured_at": now.isoformat(),
        "issues": [],
        "readings": [
            {
                "key": spec.key,
                "entity_id": spec.entity_id,
                "value": soc if spec.quantity == "soc" else 0,
                "unit": "%" if spec.quantity == "soc" else "W",
                "observed_at": now.isoformat(),
                "reported_at": now.isoformat(),
                "timestamp_kind": "ha_report",
            }
            for spec in config.bindings
        ],
    }
