"""Verify the relationship between plan receipt and compatible live measurements."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.home_assistant.observations import (
    Observation,
    ObservationReport,
    SourceConfiguration,
    SourceSpec,
)
from open_energy_planner.runtime.connection_check import connection_evidence


@pytest.fixture
def connection():
    """Create an independent command interval and normalized HA capture with signed watts."""

    def evidence(
        *, receipt, power, age, grid=None, follow=False, old_revision=False, surplus=False
    ):
        """Read the real projection with a committed plan and a synthetic accepted observation."""
        now = datetime.now(UTC)
        generated = now - timedelta(minutes=2)
        bindings = (
            SourceSpec("battery.home.power", "sensor.battery_power", "power", True, 1, 120, None),
            SourceSpec("grid.power", "sensor.grid_power", "power", True, 1, 120, None),
        )
        observed = now - timedelta(seconds=age)
        readings = tuple(
            Observation(binding.key, binding.entity_id, value, "W", observed, observed, "ha_report")
            for binding, value in zip(bindings, (power, grid), strict=True)
            if value is not None
        )
        live = SimpleNamespace(
            command_offer_withheld=False,
            configuration=SourceConfiguration("revision", bindings),
            report=ObservationReport(
                "sample", "prior" if old_revision else "revision", observed, readings, ()
            ),
        )
        command = {
            "kind": "battery",
            "mode": "follow_grid_target" if follow else "fixed_power",
            "power_w": None if follow else -1500,
        }
        if surplus:
            command["fallback_power_w"] = -400
        plan = {
            "config_revision": "revision",
            "plan_id": "original",
            "generated_at": generated.isoformat(),
            "valid_until": (now + timedelta(minutes=10)).isoformat(),
            "steps": [
                {
                    "start": (now - timedelta(minutes=1)).isoformat(),
                    "end": (now + timedelta(minutes=10)).isoformat(),
                    "devices": {"home": command},
                }
            ],
        }
        repository = SimpleNamespace(
            committed_control_state=lambda: {
                "plan": plan,
                "enabled": True,
                "command_suspended": False,
                "acknowledged_plan": receipt,
            }
        )
        return connection_evidence(repository, live, SimpleNamespace(configuration=None), now=now)

    return evidence


@pytest.mark.parametrize(
    ("receipt", "power", "age", "expected"),
    [
        ("other", -1500, 5, "unverified"),
        ("original", -1430, 5, "matches"),
        ("original", -1399, 5, "differs"),
        ("original", 1500, 5, "differs"),
        ("original", None, 5, "unverified"),
        ("original", -1500, 75, "unverified"),
        ("original", -1500, 180, "unverified"),
    ],
)
def test_fixed_battery_response_requires_receipt_and_matching_interval_evidence(
    connection, receipt, power, age, expected
):
    """Receipt alone, an old reading, or a previous interval cannot verify signed power."""
    result = connection(receipt=receipt, power=power, age=age)
    assert result["acknowledged"] is (receipt == "original")
    assert result["batteries"][0]["response"] == expected


def test_grid_follow_checks_aggregate_meter_instead_of_fixed_battery_power(connection):
    """An inverter can match the zero-grid intent while using nonzero battery power."""
    matched = connection(receipt="original", power=-1500, age=5, grid=60, follow=True)
    missing = connection(receipt="original", power=0, age=5, follow=True)
    assert matched["batteries"][0]["response"] == "grid_matches"
    assert missing["batteries"][0]["response"] == "grid_unverified"


@pytest.mark.parametrize(("power", "expected"), [(-400, "unverified"), (300, "differs")])
def test_solar_surplus_does_not_require_exact_grid_zero(connection, power, expected):
    """Residual export is expected, while battery discharge violates the command."""
    result = connection(
        receipt="original", power=power, age=5, grid=-350, follow=True, surplus=True
    )
    assert result["batteries"][0]["response"] == expected


def test_old_configuration_cannot_establish_battery_response(connection):
    """An accepted measurement from a prior revision cannot verify the current plan."""
    result = connection(receipt="original", power=-1500, age=5, old_revision=True)
    assert result["acknowledged"] is True
    assert result["batteries"][0]["response"] == "unverified"


def test_connection_check_uses_authenticated_read_only_route(tmp_path):
    """The real route protects its evidence and exposes an empty check before discovery."""

    async def scenario():
        """Authenticate through the production middleware and inspect the startup response."""
        token = "local-connection-check-test-token"
        app = create_app(tmp_path, token, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/v1/connection-check")
            assert response.status == 401
            response = await client.get(
                "/v1/connection-check", headers={"Authorization": f"Bearer {token}"}
            )
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            evidence = (await response.json())["connection"]
            assert evidence["plan_id"] is None
            assert evidence["acknowledged"] is False
            assert evidence["batteries"] == []

    asyncio.run(scenario())
