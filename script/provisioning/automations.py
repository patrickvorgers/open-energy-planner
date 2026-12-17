"""Build owned example automation definitions without calling Supervisor or writing HA configuration."""

import json
from pathlib import Path

from script.provisioning.device_examples import (
    PROFILE_FILE,
    identity,
)

_SIMULATOR_AUTOMATIONS = json.loads(
    Path(__file__).with_name("simulator_automations.json").read_text(encoding="utf-8")
)


def _entity(rows, suffix):
    """Require exactly one enabled entity for an app-owned technical identity."""
    matches = [row["entity_id"] for row in rows if row["unique_id"].endswith(suffix)]
    if len(matches) != 1:
        raise LookupError("Waiting for a unique virtual simulator entity")
    return matches[0]


def _bind(value, inputs):
    """Resolve simulator bindings in a plain Home Assistant automation definition."""
    if isinstance(value, dict):
        return {key: _bind(item, inputs) for key, item in value.items()}
    if isinstance(value, list):
        return [_bind(item, inputs) for item in value]
    if isinstance(value, str) and value.startswith("$"):
        return inputs[value[1:]]
    return value


def simulator_automation(kind, **inputs):
    """Build a lab automation from the provided synthetic device bindings."""
    return _bind(
        _SIMULATOR_AUTOMATIONS[kind], {"cancel_action": [], "cancelled_trigger": [], **inputs}
    )


def _example(key, name, kind, inputs):
    """Name one owned simulator automation."""
    return key, {
        "alias": "OEP lab: " + name,
        "description": "Development simulation only. No physical equipment is selected.",
        **simulator_automation(kind, **inputs),
    }


def _appliance_automations(rows, states, journal):
    """Build examples for owned appliances with uniquely matched virtual devices."""
    for name in json.loads(PROFILE_FILE.read_text()):
        source = f"sensor.oep_test_{name}_energy"
        key = "automation:" + name
        if source not in journal.state["appliances"] or key in journal.state["completed"]:
            continue
        device = _virtual_appliance(rows, states, source)
        yield _example(key, name.replace("_", " "), "appliance", _appliance_inputs(name, device))


def _virtual_appliance(rows, states, source):
    """Require one simulator task entity with a registered appliance device."""
    candidates = {
        row["entity_id"]: row for row in rows if row["unique_id"].endswith("_task_status")
    }
    matches = [
        candidates[state["entity_id"]]
        for state in states
        if state["entity_id"] in candidates
        and state.get("attributes", {}).get("source_entity") == source
    ]
    if len(matches) != 1 or not matches[0].get("device_id"):
        raise LookupError("Waiting for a virtual appliance device")
    return matches[0]["device_id"]


def _appliance_inputs(name, device):
    """Bind the concrete lab actions and state triggers for the simulator."""
    inputs = {
        "appliance": device,
        "start_action": [{"action": "oep_test_fixture." + name + "_start"}],
        "cancel_action": [{"action": "oep_test_fixture." + name + "_cancel"}],
    }
    for field, status in (
        ("started_trigger", "running"),
        ("completed_trigger", "completed"),
        ("cancelled_trigger", "cancelled"),
    ):
        inputs[field] = [
            {"trigger": "state", "entity_id": f"sensor.oep_test_{name}_status", "to": status}
        ]
    return inputs


def _ev_automations(rows, completed):
    """Bind charging controls for owned wallboxes to their registered entities."""
    for index, suffix in enumerate(("a", "b")):
        key = "automation:wallbox-" + suffix
        if key in completed:
            continue
        point = identity("wallbox-" + suffix)
        inputs = {
            "permission": _entity(rows, "_ev_" + point + "_charging"),
            "power": _entity(rows, "_ev_" + point + "_power"),
            "charge_action": [
                {
                    "action": "oep_test_fixture.ev_power",
                    "data": {"point": index, "power_w": "{{ requested_power_w }}"},
                }
            ],
            "stop_action": [
                {"action": "oep_test_fixture.ev_power", "data": {"point": index, "power_w": 0}}
            ],
        }
        yield _example(key, "wallbox " + suffix.upper(), "ev", inputs)


def _boiler_automation(rows):
    """Bind the owned thermal example to its registered heating permission."""
    inputs = {
        "permission": _entity(rows, "_thermal_" + identity("boiler") + "_requested_heating"),
        "heat_action": [{"action": "oep_test_fixture.boiler_heater", "data": {"enabled": True}}],
        "stop_action": [{"action": "oep_test_fixture.boiler_heater", "data": {"enabled": False}}],
    }
    return _example("automation:boiler", "electric boiler", "thermal", inputs)


def automations(registry, states, journal):
    """Resolve virtual entities from registered identities and build simulator automations."""
    rows = [
        row
        for row in registry
        if row.get("platform") == "open_energy_planner" and not row.get("disabled_by")
    ]
    definitions = list(_appliance_automations(rows, states, journal))
    completed = journal.state["completed"]
    if "owns:ev" in completed:
        definitions.extend(_ev_automations(rows, completed))
    if "owns:thermal" in completed and "automation:boiler" not in completed:
        definitions.append(_boiler_automation(rows))
    return definitions
