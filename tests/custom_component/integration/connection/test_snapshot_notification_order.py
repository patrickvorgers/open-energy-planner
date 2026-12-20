"""Check that action-required advice uses the actual authority and domain ordering."""

from custom_components.open_energy_planner.snapshot_notifications import (
    select_snapshot_notification,
)


def test_snapshot_advice_prioritizes_required_sources_over_recoverable_domain_warnings():
    """Only the matched required bindings with actionable errors interrupt lower-priority advice."""
    required = {
        ("grid.power", "sensor.grid"),
        ("battery.soc", "sensor.battery"),
        ("battery.power", "sensor.battery_old"),
    }
    issues = [
        {"key": "grid.power", "entity_id": "sensor.old_grid", "reason": "missing_entity"},
        {"key": "battery.power", "entity_id": "sensor.battery_old", "reason": "stale"},
        {"key": "battery.soc", "entity_id": "sensor.battery", "reason": "invalid_soc"},
        {"key": "grid.power", "entity_id": "sensor.grid", "reason": "invalid_timestamp"},
    ]
    data = {
        "installation": {"issue": "corrupt", "warnings": ["fixed_pv_export_limit"]},
        "bonus_history": {"issue": "bonus_counter_cache_unreadable"},
        "demand": {"history_issues": {"sensor.household": "recorder_unavailable"}},
        "solar": {"history_issues": {"sensor.solar": "unsupported_statistics"}},
        "savings_status": {"action_required": True},
    }
    planning = {"reason": "energy_configuration_changed"}

    assert select_snapshot_notification(data, planning, issues, required)[0] == (
        "installation_configuration_unreadable"
    )
    del data["installation"]["issue"]
    assert select_snapshot_notification(data, planning, issues, required)[0] == (
        "energy_configuration_changed"
    )
    assert select_snapshot_notification(data, None, issues, required) == (
        "measurement_sources_unusable",
        "Check the selected sensors, device classes, units and timestamps in Home Assistant: sensor.battery, sensor.grid",
    )
    ignored_issues = issues[:2]
    assert select_snapshot_notification(data, None, ignored_issues, required)[0] == (
        "bonus_counter_cache_unreadable"
    )
    data["bonus_history"]["issue"] = "recorder_unavailable"
    for domain, expected in (
        ("demand", "demand_history_unavailable"),
        ("solar", "solar_history_unavailable"),
        ("bonus_history", "bonus_history_unavailable"),
        ("installation", "fixed_pv_export_limit"),
        ("savings_status", "savings_unavailable"),
    ):
        assert select_snapshot_notification(data, None, ignored_issues, required)[0] == expected
        del data[domain]
    assert select_snapshot_notification(data, None, ignored_issues, required) is None
