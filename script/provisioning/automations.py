"""Build owned example automation definitions without calling Supervisor or writing HA configuration."""

import json

from script.provisioning.device_examples import (
    PROFILE_FILE,
    identity,
)


def _entity(rows, suffix):
    """Require exactly one enabled entity for an app-owned technical identity."""
    matches = [row["entity_id"] for row in rows if row["unique_id"].endswith(suffix)]
    if len(matches) != 1:
        raise LookupError("Waiting for a unique virtual simulator entity")
    return matches[0]


def _blueprint(key, name, filename, inputs):
    """Name one owned automation while retaining all execution semantics in the release blueprint."""
    return key, {
        "alias": "OEP lab: " + name,
        "description": "Development simulation only. No physical equipment is selected.",
        "use_blueprint": {"path": "open_energy_planner/" + filename + ".yaml", "input": inputs},
    }


def _appliance_automations(rows, states, journal):
    """Build examples for owned appliances with uniquely matched virtual devices."""
    for name in json.loads(PROFILE_FILE.read_text()):
        source = f"sensor.oep_test_{name}_energy"
        key = "automation:" + name
        if source not in journal.state["appliances"] or key in journal.state["completed"]:
            continue
        device = _virtual_appliance(rows, states, source)
        yield _blueprint(key, name.replace("_", " "), "appliance", _appliance_inputs(name, device))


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
    """Bind the concrete lab actions and state triggers without changing the shipped blueprint."""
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
        yield _blueprint(key, "wallbox " + suffix.upper(), "ev", inputs)


def _boiler_automation(rows):
    """Bind the owned thermal example to its registered heating permission."""
    inputs = {
        "permission": _entity(rows, "_thermal_" + identity("boiler") + "_requested_heating"),
        "heat_action": [{"action": "oep_test_fixture.boiler_heater", "data": {"enabled": True}}],
        "stop_action": [{"action": "oep_test_fixture.boiler_heater", "data": {"enabled": False}}],
    }
    return _blueprint("automation:boiler", "electric boiler", "thermal", inputs)


def automations(registry, states, journal):
    """Resolve virtual entities from registered identities and instantiate the shipped blueprints."""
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
