"""Ordinary example automation identities without lifecycle acceptance."""

import pytest

from script.provisioning import device_examples as examples
from script.provisioning.automations import automations
from tests.provisioning.support.registry import example_registry


def test_ambiguous_virtual_identities_are_rejected(tmp_path):
    """Two registry rows for the same technical point never select arbitrary equipment."""
    journal = examples.ExampleJournal(tmp_path / "examples.json")
    registry, states = example_registry(journal)
    duplicate = {
        **next(
            row
            for row in registry
            if row["entity_id"] == "binary_sensor.renamed_wallbox_a_charging"
        ),
        "entity_id": "binary_sensor.duplicate",
    }
    registry.append(duplicate)
    with pytest.raises(LookupError, match="unique virtual"):
        automations(registry, states, journal)


def test_owned_example_definitions_follow_current_entities_and_receipts(tmp_path):
    """Skip completed work and keep the remaining definitions in profile and wallbox order."""
    journal = examples.ExampleJournal(tmp_path / "examples.json")
    registry, states = example_registry(journal)
    journal.complete("automation:washing_machine", "automation:wallbox-a")
    definitions = dict(automations(registry, states, journal))

    assert list(definitions) == [
        "automation:dishwasher",
        "automation:dryer",
        "automation:wallbox-b",
        "automation:boiler",
    ]
    dishwasher = definitions["automation:dishwasher"]["use_blueprint"]
    assert dishwasher["path"] == "open_energy_planner/appliance.yaml"
    assert dishwasher["input"] == {
        "appliance": "virtual-dishwasher",
        "start_action": [{"action": "oep_test_fixture.dishwasher_start"}],
        "cancel_action": [{"action": "oep_test_fixture.dishwasher_cancel"}],
        "started_trigger": [
            {
                "trigger": "state",
                "entity_id": "sensor.oep_test_dishwasher_status",
                "to": "running",
            }
        ],
        "completed_trigger": [
            {
                "trigger": "state",
                "entity_id": "sensor.oep_test_dishwasher_status",
                "to": "completed",
            }
        ],
        "cancelled_trigger": [
            {
                "trigger": "state",
                "entity_id": "sensor.oep_test_dishwasher_status",
                "to": "cancelled",
            }
        ],
    }
    wallbox = definitions["automation:wallbox-b"]["use_blueprint"]
    assert wallbox["path"] == "open_energy_planner/ev.yaml"
    assert wallbox["input"]["permission"] == "binary_sensor.renamed_wallbox_b_charging"
    assert wallbox["input"]["power"] == "sensor.renamed_wallbox_b_power"
    assert wallbox["input"]["charge_action"] == [
        {
            "action": "oep_test_fixture.ev_power",
            "data": {"point": 1, "power_w": "{{ requested_power_w }}"},
        }
    ]
    boiler = definitions["automation:boiler"]["use_blueprint"]
    assert boiler["path"] == "open_energy_planner/thermal.yaml"
    assert boiler["input"]["permission"] == "binary_sensor.renamed_boiler"
