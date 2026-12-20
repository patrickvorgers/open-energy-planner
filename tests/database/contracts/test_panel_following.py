"""HA panel ownership changes through actual discovery, persistence and authenticated configuration routes."""

import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from open_energy_planner.app import create_app
from open_energy_planner.solar.calculation.inverter_efficiency import InverterStage
from open_energy_planner.solar.calculation.model import (
    SolarConfiguration,
    SolarInverter,
    SolarSource,
)
from open_energy_planner.solar.storage import SolarStore
from open_energy_planner.solar.wire import document
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, SCHEMA
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
)
from tests.database.support.backends import BACKENDS
from tests.ha_contract.support.metadata import setup_metadata

TOKEN = "panel-following-test-token-0123456789"
HEADERS = {"Authorization": "Bearer " + TOKEN}


@pytest.fixture(params=BACKENDS, ids=[name for name, _ in BACKENDS])
def panel_database(request, tmp_path):
    """Own a fresh shared-schema database and dispose it after the app closes on every backend."""
    _backend, url = request.param
    engine = archive_engine(tmp_path, url)
    SCHEMA.drop_all(engine)
    try:
        yield url
    finally:
        SCHEMA.drop_all(engine)
        engine.dispose()


def manual_configuration(*, staged=False):
    """Use explicit west-facing manual geometry and an independently rated shared converter."""
    stages = (
        {
            "charge_stages": (InverterStage(2500, 0.94),),
            "discharge_stages": (InverterStage(2500, 0.95),),
        }
        if staged
        else {}
    )
    return SolarConfiguration(
        (SolarSource("array", "sensor.array", "converter", 3000, "west", tilt=35),),
        (SolarInverter("converter", 2500, efficiency=0.93, hybrid=True, **stages),),
    )


def discovery(*, issue=None, angle=95, linked=True):
    """Supply two linked planes whose forecast limit must never replace the physical 2.5 kW rating."""
    body = setup_metadata()
    body["entities"].append(
        {
            "entity_id": "sensor.array",
            "name": "Garden array",
            "unit": "kWh",
            "device_id": "array-meter",
            "device_class": "energy",
            "state_class": "total_increasing",
        }
    )
    body["suggestions"]["terms"].append({"entity_id": "sensor.array", "sign": 1})
    body["suggestions"].update(solar=True, solar_sources=["sensor.array"])
    body["suggestions"]["solar_configurations"] = [
        {
            "entity_id": "sensor.array",
            "issue": issue if linked else "solar_configuration_not_available",
            "providers": []
            if issue or not linked
            else [
                {
                    "adapter": "forecast_solar",
                    "entry_id": "garden",
                    "inverter_limit_w": 9900,
                    "panels": [
                        {
                            "panel_id": "garden.east",
                            "name": "East",
                            "capacity_w": 1400,
                            "azimuth": angle,
                            "tilt": 25,
                        },
                        {
                            "panel_id": "garden.west",
                            "name": "West",
                            "capacity_w": 1800,
                            "azimuth": 275,
                            "tilt": 40,
                        },
                    ],
                }
            ],
        }
    ]
    return body


async def settings(client):
    """Read committed settings and their independently presented ownership through the actual API."""
    response = await client.get("/v1/setup", headers=HEADERS)
    assert response.status == 200
    return await response.json()


async def upload(client, body):
    """Submit one complete synthetic catalogue without bypassing its real validation or reconciliation."""
    response = await client.post("/v1/ha/catalogue", headers=HEADERS, json=body)
    assert response.status == 200, await response.text()
    return await settings(client)


def test_setup_save_rolls_back_all_domains_and_skips_unchanged_forecasts(
    tmp_path, panel_database, monkeypatch
):
    """Roll back storage failure, retry runtime recovery and skip unchanged forecast owners."""
    from open_energy_planner.demand.runtime import DemandRuntime
    from open_energy_planner.solar.runtime import SolarRuntime

    async def scenario():
        """Exercise authenticated setup and rollback on each shared database backend."""
        app = create_app(tmp_path, TOKEN, source="home_assistant", database_url=panel_database)
        async with TestClient(TestServer(app)) as client:
            metadata = setup_metadata()
            before = await upload(client, metadata)
            proposal = {
                "installation": {
                    "grid_power_entity": "sensor.grid",
                    "import_limit_w": 5000,
                    "export_limit_w": 4000,
                    "batteries": [],
                    "inverters": [],
                },
                "demand": {
                    "annual_kwh": 3500,
                    "timezone": metadata["timezone"],
                    "terms": metadata["suggestions"]["terms"],
                },
                "solar": {"sources": [], "inverters": []},
            }
            for name, definition in proposal.items():
                definition["expected_version"] = before[name]["version"] if before[name] else None

            def reject_write(_store, _candidate):
                """Fail after the other domains have written to the open transaction."""
                raise OSError("Injected solar configuration failure")

            with monkeypatch.context() as failure:
                failure.setattr(SolarStore, "write_configuration", reject_write)
                response = await client.put("/v1/setup", json=proposal, headers=HEADERS)
                assert response.status == 503
            unchanged = await settings(client)
            assert {name: unchanged[name] for name in proposal} == {
                name: before[name] for name in proposal
            }
            with closing(SqlPlanRepository(tmp_path, database_url=panel_database)) as repository:
                with repository.engine.connect() as connection:
                    present = set(
                        connection.scalars(
                            select(DOCUMENTS.c.namespace).where(
                                DOCUMENTS.c.name == "current.json",
                                DOCUMENTS.c.namespace.in_(tuple(proposal)),
                            )
                        )
                    )
                assert present == {name for name in proposal if before[name]}

            loop = asyncio.get_running_loop()
            restored = asyncio.Event()
            restore_attempts = []
            original_configure = SolarRuntime.configure

            def transient_restore_failure(runtime, configuration):
                """Fail the first restore after commit, then signal worker recovery."""
                restore_attempts.append(configuration.version)
                if len(restore_attempts) == 1:
                    raise OSError("Injected solar history read failure")
                original_configure(runtime, configuration)
                loop.call_soon_threadsafe(restored.set)

            with monkeypatch.context() as failure:
                failure.setattr(SolarRuntime, "configure", transient_restore_failure)
                failure.setattr("open_energy_planner.solar.api.SOLAR_WORKER_POLL_SECONDS", 0.02)
                response = await client.put("/v1/setup", json=proposal, headers=HEADERS)
                assert response.status == 503
                await asyncio.wait_for(restored.wait(), 8)
                assert len(restore_attempts) == 2
            saved = await settings(client)
            assert saved["solar"]["version"] == restore_attempts[-1]
            for name, definition in proposal.items():
                definition["expected_version"] = saved[name]["version"]
            proposal["installation"]["import_limit_w"] = 6000

            def reject_reconfigure(_runtime, _candidate):
                """Fail if a physical edit tries to rebuild an unchanged forecast domain."""
                raise AssertionError("Unchanged forecast configuration was reinstalled")

            monkeypatch.setattr(DemandRuntime, "configure", reject_reconfigure)
            monkeypatch.setattr(SolarRuntime, "configure", reject_reconfigure)
            response = await client.put("/v1/setup", json=proposal, headers=HEADERS)
            assert response.status == 200, await response.text()
            changed = await response.json()
            assert changed["installation"]["import_limit_w"] == 6000
            assert changed["demand"] == saved["demand"]
            assert changed["solar"] == saved["solar"]
            assert "plan" not in changed and "settlement_request" not in changed

    asyncio.run(scenario())


async def assert_outages_keep_panel_settings(client, updated):
    """Hold the last managed geometry while provider evidence is unavailable."""
    for issue in (
        "solar_configuration_incomplete",
        "solar_configuration_unsupported",
        "solar_configuration_ambiguous",
    ):
        missing = await upload(client, discovery(issue=issue))
        assert missing["solar"] == updated["solar"]
        assert missing["panel_settings"]["sensor.array"] == {
            "state": "unavailable",
            "managed": True,
        }
    omitted = discovery()
    omitted["suggestions"].pop("solar_configurations")
    missing = await upload(client, omitted)
    assert missing["solar"] == updated["solar"]
    assert missing["panel_settings"]["sensor.array"]["managed"] is True


@pytest.mark.parametrize("staged", [False, True], ids=["fixed", "staged"])
def test_follow_update_outage_unlink_and_relink_preserve_converter_and_originals(
    tmp_path, panel_database, staged
):
    """Complete HA updates replace geometry, unknown reads retain it, and only explicit unlink enables manual writes."""
    original = manual_configuration(staged=staged)
    with closing(SqlPlanRepository(tmp_path, database_url=panel_database)) as owner:
        store = SolarStore(SqlDocuments(owner.engine, "solar"))
        store.save(original)
        original_archive = store.documents.read(f"configuration-{original.version}.json")
        assert original_archive["sources"] == [
            {
                "source_id": "array",
                "entity_id": "sensor.array",
                "inverter_id": "converter",
                "capacity_w": 3000.0,
                "orientation": "west",
                "tilt": 35.0,
                "measurement_boundary": "ac",
                "can_curtail": False,
                "panels": [],
                "ha_imports": [],
                "forecast_source": "automatic",
            }
        ]

    async def scenario():
        """Exercise metadata and configuration transport with real persistence on each backend."""
        async with TestClient(
            TestServer(
                create_app(tmp_path, TOKEN, source="home_assistant", database_url=panel_database)
            )
        ) as client:
            followed = await upload(client, discovery())
            source = followed["solar"]["sources"][0]
            assert source["capacity_w"] == 3200
            assert [(panel["azimuth"], panel["tilt"]) for panel in source["panels"]] == [
                (95, 25),
                (275, 40),
            ]
            assert followed["solar"]["inverters"] == document(original)["inverters"]
            assert followed["panel_settings"]["sensor.array"] == {
                "state": "following",
                "managed": True,
            }
            unchanged = await upload(client, discovery())
            assert unchanged["solar"]["version"] == followed["solar"]["version"]
            updated = await upload(client, discovery(angle=110))
            assert updated["solar"]["version"] != followed["solar"]["version"]
            assert updated["solar"]["sources"][0]["panels"][0]["azimuth"] == 110
            tampered = deepcopy(updated["solar"])
            tampered["expected_version"] = tampered.pop("version")
            tampered["sources"][0]["panels"][0]["azimuth"] = 180
            response = await client.put("/v1/solar", headers=HEADERS, json=tampered)
            assert response.status == 400
            assert "managed in Home Assistant" in await response.text()
            await assert_outages_keep_panel_settings(client, updated)
            released = await upload(client, discovery(linked=False))
            assert (
                released["solar"]["sources"][0]["panels"]
                == updated["solar"]["sources"][0]["panels"]
            )
            assert released["solar"]["sources"][0]["ha_imports"] == []
            assert released["panel_settings"]["sensor.array"] == {
                "state": "manual",
                "managed": False,
            }
            manual = deepcopy(released["solar"])
            manual["expected_version"] = manual.pop("version")
            manual["sources"][0]["panels"][0]["azimuth"] = 125
            response = await client.put("/v1/solar", headers=HEADERS, json=manual)
            assert response.status == 200, await response.text()
            relinked = await upload(client, discovery(angle=80))
            assert relinked["solar"]["sources"][0]["panels"][0]["azimuth"] == 80
            assert relinked["solar"]["inverters"] == document(original)["inverters"]
            notices = await client.get("/v1/notifications", headers=HEADERS)
            assert notices.status == 200
            payload = await notices.json()
            following = next(
                notice
                for notice in payload["notifications"]
                if notice["code"] == "solar_panel_settings_following"
            )
            assert following["message"] == (
                "Home Assistant panel settings are now followed. "
                "Previous manual settings: "
                "1400 Wp at 125° with 25° tilt, 1800 Wp at 275° with 40° tilt. "
                "Current settings: "
                "1400 Wp at 80° with 25° tilt, 1800 Wp at 275° with 40° tilt."
            )
            assert following["auto_clear_minutes"] == 5
        async with TestClient(
            TestServer(
                create_app(tmp_path, TOKEN, source="home_assistant", database_url=panel_database)
            )
        ) as client:
            retained = await settings(client)
            assert retained["solar"]["sources"][0]["panels"][0]["azimuth"] == 80
            assert retained["panel_settings"]["sensor.array"] == {
                "state": "unavailable",
                "managed": True,
            }

    asyncio.run(scenario())
    with closing(SqlPlanRepository(tmp_path, database_url=panel_database)) as owner:
        store = SolarStore(SqlDocuments(owner.engine, "solar"))
        assert store.current.inverters == original.inverters
        archived = store.documents.read(f"configuration-{original.version}.json")
        assert archived == original_archive


def test_cancelled_acknowledged_unlink_still_announces_manual_ownership(tmp_path, panel_database):
    """Cancellation after acknowledged persistence keeps both the committed unlink and its informational notice."""
    with closing(SqlPlanRepository(tmp_path, database_url=panel_database)) as owner:
        SolarStore(SqlDocuments(owner.engine, "solar")).save(manual_configuration())

    async def scenario():
        """Cancel at the persistence return boundary while retaining real storage and runtime installation."""
        app = create_app(tmp_path, TOKEN, source="home_assistant", database_url=panel_database)
        handler = next(
            route.handler.__self__
            for route in app.router.routes()
            if route.method == "POST" and route.resource.canonical == "/v1/ha/catalogue"
        )
        async with TestClient(TestServer(app)) as client:
            await upload(client, discovery())
            handler.catalogue.receive(discovery(linked=False), datetime.now(UTC))
            persist = handler.persist

            async def cancel_after_acceptance(*arguments, **options):
                """Model a cancellation that the drained writer propagates after installing its commit."""
                await persist(*arguments, **options)
                raise asyncio.CancelledError()

            handler.persist = cancel_after_acceptance
            async with handler.lock:
                with pytest.raises(asyncio.CancelledError):
                    await handler.reconcile()
            current = await settings(client)
            assert current["solar"]["sources"][0]["ha_imports"] == []
            assert current["panel_settings"]["sensor.array"] == {
                "state": "manual",
                "managed": False,
            }
            notices = await client.get("/v1/notifications", headers=HEADERS)
            payload = await notices.json()
            manual_notice = next(
                notice
                for notice in payload["notifications"]
                if notice["code"] == "solar_panel_settings_manual"
            )
            assert manual_notice["auto_clear_minutes"] == 5

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "issue",
    [
        "solar_configuration_incomplete",
        "solar_configuration_unsupported",
        "solar_configuration_ambiguous",
    ],
)
def test_unavailable_first_link_allows_manual_geometry(tmp_path, panel_database, issue):
    """Allow explicit manual geometry only after fresh discovery confirms unavailable provider settings."""

    async def scenario():
        """Keep a missing installation explicit through real discovery and attempted solar writes."""
        app = create_app(tmp_path, TOKEN, source="home_assistant", database_url=panel_database)
        handler = next(
            route.handler.__self__
            for route in app.router.routes()
            if route.method == "POST" and route.resource.canonical == "/v1/ha/catalogue"
        )
        async with TestClient(TestServer(app)) as client:
            candidate = document(manual_configuration())
            candidate["expected_version"] = None
            response = await client.put("/v1/solar", headers=HEADERS, json=candidate)
            assert response.status == 400
            assert (await settings(client))["solar"] is None
            current = await upload(client, discovery(issue=issue))
            assert current["solar"] is None
            assert current["panel_settings"]["sensor.array"] == {
                "state": "manual_fallback",
                "managed": False,
            }
            handler.catalogue.updated -= timedelta(minutes=16)
            confirmed = await settings(client)
            assert confirmed["catalogue"]["stale"] is False
            assert confirmed["solar"] is None
            assert confirmed["panel_settings"]["sensor.array"] == {
                "state": "manual_fallback",
                "managed": False,
            }
            handler.catalogue.confirmed -= timedelta(minutes=16)
            stale = await settings(client)
            assert stale["catalogue"]["stale"] is True
            assert stale["panel_settings"]["sensor.array"] == {
                "state": "unavailable",
                "managed": True,
            }
            response = await client.put("/v1/solar", headers=HEADERS, json=candidate)
            assert response.status == 400
            assert (await settings(client))["solar"] is None
            await upload(client, discovery(issue=issue))
            response = await client.put("/v1/solar", headers=HEADERS, json=candidate)
            assert response.status == 200, await response.text()
            saved = (await settings(client))["solar"]["sources"][0]
            assert saved["capacity_w"] == 3000
            assert saved["ha_imports"] == []

    asyncio.run(scenario())


def test_manual_override_survives_provider_updates_restart_and_reenables_following(
    tmp_path, panel_database
):
    """Persist explicit manual geometry even when HA changes, then adopt the latest complete provider again."""
    original = manual_configuration()
    with closing(SqlPlanRepository(tmp_path, database_url=panel_database)) as owner:
        SolarStore(SqlDocuments(owner.engine, "solar")).save(original)

    async def scenario():
        """Exercise both ownership transitions through authenticated configuration writes."""
        async with TestClient(
            TestServer(
                create_app(tmp_path, TOKEN, source="home_assistant", database_url=panel_database)
            )
        ) as client:
            followed = await upload(client, discovery())
            candidate = deepcopy(followed["solar"])
            candidate["expected_version"] = candidate.pop("version")
            candidate["sources"][0]["manual_panel_settings"] = True
            response = await client.put("/v1/solar", headers=HEADERS, json=candidate)
            assert response.status == 400
            assert (await settings(client))["solar"] == followed["solar"]
            candidate["sources"][0]["ha_imports"] = []
            candidate["sources"][0]["panels"][0]["azimuth"] = 123
            response = await client.put("/v1/solar", headers=HEADERS, json=candidate)
            assert response.status == 200, await response.text()
            saved = (await settings(client))["solar"]
            assert saved["sources"][0]["manual_panel_settings"] is True
            assert saved["sources"][0]["panels"][0]["azimuth"] == 123
            for body in (
                discovery(angle=85),
                discovery(issue="solar_configuration_incomplete"),
                discovery(linked=False),
            ):
                refreshed = await upload(client, body)
                assert refreshed["solar"] == saved
                assert refreshed["panel_settings"]["sensor.array"]["state"] == "manual_override"
        async with TestClient(
            TestServer(
                create_app(tmp_path, TOKEN, source="home_assistant", database_url=panel_database)
            )
        ) as client:
            restarted = await settings(client)
            assert restarted["solar"] == saved
            assert restarted["panel_settings"]["sensor.array"]["managed"] is False
            candidate = deepcopy(restarted["solar"])
            candidate["expected_version"] = candidate.pop("version")
            candidate["sources"][0]["manual_panel_settings"] = False
            response = await client.put("/v1/solar", headers=HEADERS, json=candidate)
            assert response.status == 400
            assert "Wait for complete Home Assistant panel settings" in await response.text()
            assert (await settings(client))["solar"] == saved
            latest = await upload(client, discovery(angle=82))
            assert latest["solar"] == saved
            assert latest["panel_settings"]["sensor.array"]["automatic"] == {
                "state": "following",
                "managed": True,
            }
            candidate = deepcopy(latest["solar"])
            candidate["expected_version"] = candidate.pop("version")
            handler = next(
                route.handler.__self__
                for route in client.server.app.router.routes()
                if route.method == "POST" and route.resource.canonical == "/v1/ha/catalogue"
            )
            handler.catalogue.confirmed -= timedelta(minutes=16)
            assert (await settings(client))["catalogue"]["stale"] is True
            candidate["sources"][0]["manual_panel_settings"] = False
            response = await client.put("/v1/solar", headers=HEADERS, json=candidate)
            assert response.status == 400
            assert (await settings(client))["solar"] == saved
            await upload(client, discovery(angle=82))
            provider = discovery(angle=82)["suggestions"]["solar_configurations"][0]["providers"][0]
            candidate["sources"][0].update(
                manual_panel_settings=False, panels=provider["panels"], ha_imports=[provider]
            )
            response = await client.put("/v1/solar", headers=HEADERS, json=candidate)
            assert response.status == 200, await response.text()
            followed = await upload(client, discovery(angle=90))
            assert followed["solar"]["sources"][0]["panels"][0]["azimuth"] == 90
            assert followed["solar"]["sources"][0]["ha_imports"]
            assert not followed["solar"]["sources"][0].get("manual_panel_settings", False)
            assert followed["panel_settings"]["sensor.array"] == {
                "state": "following",
                "managed": True,
            }
            assert followed["solar"]["inverters"] == document(original)["inverters"]

    asyncio.run(scenario())


def test_failed_unlink_and_malformed_discovery_do_not_release_ownership(
    tmp_path, panel_database, monkeypatch
):
    """A failed durable unlink and a malformed replacement retain accepted geometry and HA ownership."""
    with closing(SqlPlanRepository(tmp_path, database_url=panel_database)) as owner:
        SolarStore(SqlDocuments(owner.engine, "solar")).save(manual_configuration())

    async def scenario():
        """Use real requests and reject the store write before its acknowledged configuration can change."""
        async with TestClient(
            TestServer(
                create_app(tmp_path, TOKEN, source="home_assistant", database_url=panel_database)
            )
        ) as client:
            accepted = await upload(client, discovery())
            malformed = discovery(angle=999)
            response = await client.post("/v1/ha/catalogue", headers=HEADERS, json=malformed)
            assert response.status == 400
            assert (await settings(client))["solar"] == accepted["solar"]
            notices = await client.get("/v1/notifications", headers=HEADERS)
            original_notices = await notices.json()

            def fail_save(_store, _candidate):
                """Simulate unavailable storage without changing either the archive or runtime settings."""
                raise OSError("synthetic panel storage unavailable")

            with monkeypatch.context() as failure:
                failure.setattr(SolarStore, "save", fail_save)
                response = await client.post(
                    "/v1/ha/catalogue", headers=HEADERS, json=discovery(linked=False)
                )
                assert response.status == 500
                retained = await settings(client)
                assert retained["solar"] == accepted["solar"]
                assert retained["panel_settings"]["sensor.array"] == {
                    "state": "unavailable",
                    "managed": True,
                }
                notices = await client.get("/v1/notifications", headers=HEADERS)
                text = await notices.text()
                assert "solar_panel_settings_manual" not in text
                assert "Garden array" in text
                assert original_notices
            recovered = await upload(client, discovery(linked=False))
            assert recovered["panel_settings"]["sensor.array"] == {
                "state": "manual",
                "managed": False,
            }

    asyncio.run(scenario())
