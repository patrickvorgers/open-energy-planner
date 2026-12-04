"""Prove the two read boundaries share actual EV service evidence."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from tests.app.ev.support.devices import (
    CAR,
    OTHER_CAR,
    POINT,
    SESSION,
    catalogue,
    observations,
    settings,
)
from tests.app.runtime.test_mcp import _ADMIN, _settings
from tests.app.runtime.test_mcp_reports import _call
from tests.ha_contract.support.metadata import setup_metadata


def test_http_and_mcp_share_fresh_ev_assignment_and_request(tmp_path):
    """A reconnect withdraws the same vehicle and leaves the durable request intact."""

    async def scenario():
        """Configure the real routes and compare three successive evidence states."""
        app = create_app(tmp_path, _ADMIN["Authorization"].split()[-1], source="home_assistant")
        async with TestClient(TestServer(app)) as client:

            async def post(path, body):
                """Write only synthetic test data through the real HTTP API."""
                response = await client.post(path, headers=_ADMIN, json=body)
                assert response.status == 200, await response.text()
                return await response.json()

            async def ev_status(query_id, expected_id, expected_status):
                """Compare matching public evidence and check the MCP redaction boundary."""
                http = await client.get("/v1/ev", headers=_ADMIN)
                assert http.status == 200, await http.text()
                state = await http.json()
                mcp = (
                    await _call(client, token, "get_device_status", kind="ev", device_id=query_id)
                )["structuredContent"]
                (http_point,) = state["points"]
                (mcp_point,) = mcp["points"]
                assert http_point["vehicle_id"] == mcp_point["vehicle_id"] == expected_id
                assert http_point["status"] == mcp_point["status"] == expected_status
                for field in (
                    "control",
                    "energy_issue",
                    "execution_issue",
                    "session_request_status",
                ):
                    if http_point[field] is not None:
                        assert mcp_point[field] == http_point[field]
                    else:
                        assert mcp_point.get(field) is None
                assert mcp_point["actual"]["connected"] is http_point["actual"]["connected"] is True
                assert mcp_point["actual"]["power_w"] == http_point["actual"]["power_w"] == 0
                assert "session_id" not in mcp_point["actual"]
                if expected_id is None:
                    assert mcp["vehicles"] == []
                else:
                    (mcp_car,) = mcp["vehicles"]
                    http_car = next(car for car in state["vehicles"] if car["id"] == expected_id)
                    assert mcp_car["actual"]["soc"] == http_car["actual"]["soc"] == 50
                    assert mcp_car["charging_request"]["status"] == "planned"
                    assert mcp_car["charging_request"]["target_soc"] == 85
                    assert (
                        mcp_car["charging_request"]["departure"]
                        == http_car["charging_request"]["departure"]
                    )
                    assert "soc_entity" not in mcp_car
                return http_point

            discovery, charging = setup_metadata(), catalogue()
            discovery["entities"].extend(
                {"state_class": "", "device_id": "", **row} for row in charging["entities"]
            )
            discovery["suggestions"]["consumers"] = charging["suggestions"]["consumers"]
            await post("/v1/ha/catalogue", discovery)
            token = (await _settings(client, "POST"))["token"]
            initial = await client.get("/v1/ev", headers=_ADMIN)
            configured = await post(
                "/v1/ev/configuration",
                {
                    "expected_version": (await initial.json())["configuration_version"],
                    "configuration": settings(),
                },
            )
            service = SimpleNamespace(configuration_version=configured["configuration_version"])
            now = datetime.now(UTC)
            await post("/v1/ev/observations", observations(service, now))
            await ev_status(POINT, None, "vehicle_unknown")
            await post(
                "/v1/ev/assign", {"point_id": POINT, "vehicle_id": CAR, "session_id": SESSION}
            )
            request_id = str(uuid4())
            await post(
                "/v1/ev/requests", {"request_id": request_id, "vehicle_id": CAR, "target_soc": 85}
            )
            assigned = await ev_status(CAR, CAR, "ready")
            assert assigned["actual"]["session_id"] == SESSION
            competing_request = str(uuid4())
            await post(
                "/v1/ev/requests",
                {"request_id": competing_request, "vehicle_id": OTHER_CAR, "target_soc": 80},
            )

            retained_capture = max(datetime.now(UTC), now + timedelta(microseconds=1))
            await post("/v1/ev/observations", observations(service, retained_capture))
            retained = await ev_status(POINT, CAR, "ready")
            assert retained["recognition"]["origin"] == "manual"

            new_session = str(uuid4())
            await post(
                "/v1/ev/observations",
                observations(
                    service,
                    max(datetime.now(UTC), retained_capture + timedelta(microseconds=1)),
                    session=new_session,
                ),
            )
            unbound = await ev_status(POINT, None, "vehicle_unknown")
            assert unbound["actual"]["session_id"] == new_session
            assert unbound["recognition"]["origin"] == "ambiguous"
            old = await client.post(
                "/v1/ev/assign",
                headers=_ADMIN,
                json={"point_id": POINT, "vehicle_id": CAR, "session_id": SESSION},
            )
            assert old.status == 400
            history = await client.get("/v1/ev/requests", headers=_ADMIN)
            retained = {row["id"]: row["status"] for row in (await history.json())["requests"]}
            assert retained == {request_id: "planned", competing_request: "planned"}

    asyncio.run(scenario())
