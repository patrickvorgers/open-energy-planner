"""Verify that the HA projection uses the archived interval and battery identities."""

import json
from datetime import UTC, datetime, timedelta

from open_energy_planner.home_assistant import plan_api
from open_energy_planner.installation.commands import execution_document


def _original_battery_plan():
    """Build two differently sized batteries and a split first control interval."""
    now = datetime(2026, 12, 13, tzinfo=UTC)
    return {
        "plan_id": "original-plan",
        "input_snapshot": {
            "problem": {
                "batteries": [
                    {"device_id": "large", "battery": {"capacity_kwh": 8}},
                    {"device_id": "small", "battery": {"capacity_kwh": 4}},
                ],
                "intervals": [
                    {
                        "start": (now + timedelta(minutes=offset)).isoformat(),
                        "duration_h": duration / 60,
                        "control_group": group,
                    }
                    for offset, duration, group in ((0, 5, 1), (5, 10, 1), (15, 15, 2))
                ],
            }
        },
        "expected_flows": [
            {
                "batteries": [
                    {"device_id": "small", "end_kwh": small},
                    {"device_id": "large", "end_kwh": large},
                ]
            }
            for large, small in ((2, 1), (3, 2), (4, 0))
        ],
    }


def test_execution_forecast_keeps_last_soc_of_control_group():
    """Keep 3/8 and 2/4 at the first group's end, then independent 4/8 and 0/4."""
    plan = _original_battery_plan()
    projection = execution_document(plan)
    assert projection == {
        "plan_id": "original-plan",
        "battery_soc": {
            "ends": ["2026-12-13T00:15:00+00:00", "2026-12-13T00:30:00+00:00"],
            "percent": {"large": [37.5, 50], "small": [50, 0]},
        },
    }
    assert "battery_soc" not in plan
    plan["expected_flows"][-1]["batteries"].pop()
    assert execution_document(plan) == {"plan_id": "original-plan"}


def test_optional_forecast_yields_to_command_response_budget(monkeypatch):
    """A forecast that would exceed the peer limit leaves plan identity and context intact."""
    monkeypatch.setattr(plan_api, "MAX_HA_PLAN_RESPONSE_BYTES", 100)
    encoded = plan_api._render_plan_response(
        "instance", _original_battery_plan(), {"enabled": True}
    )
    assert json.loads(encoded) == {
        "instance_id": "instance",
        "plan": {"plan_id": "original-plan"},
        "enabled": True,
    }


def test_execution_grid_prediction_uses_each_original_interval_and_sign(monkeypatch):
    """Five minutes with .025 kWh import is 300 W. Ten minutes with .025 kWh export is -150 W."""
    plan = _original_battery_plan()
    for interval_flow, (imported, exported) in zip(
        plan["expected_flows"], ((0.025, 0), (0, 0.025), (0, 0)), strict=True
    ):
        interval_flow.update(grid_import=imported, grid_export=exported)
    packet = execution_document(plan)
    assert packet["grid_power"] == {
        "ends": [
            "2026-12-13T00:05:00+00:00",
            "2026-12-13T00:15:00+00:00",
            "2026-12-13T00:30:00+00:00",
        ],
        "watts": [300, -150, 0],
    }
    assert "grid_power" not in plan
    # A gap between physical intervals must not be presented as one consistent series.
    interval = plan["input_snapshot"]["problem"]["intervals"][1]
    interval["start"] = "2026-12-13T00:06:00+00:00"
    assert "grid_power" not in execution_document(plan)
    interval["start"] = "2026-12-13T00:05:00+00:00"
    assert execution_document(None) is None
    monkeypatch.setattr(plan_api, "MAX_HA_PLAN_RESPONSE_BYTES", 100)
    assert json.loads(plan_api._render_plan_response("instance", plan, {"enabled": True})) == {
        "instance_id": "instance",
        "plan": {"plan_id": "original-plan"},
        "enabled": True,
    }
