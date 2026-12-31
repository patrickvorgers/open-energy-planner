"""Production live bootstrap over authenticated HTTP, with no synthetic installation/basis injection."""

import asyncio
import logging
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web
from sqlalchemy.exc import SQLAlchemyError

from custom_components.open_energy_planner.protocol import Plan as WirePlan
from open_energy_planner.app import create_app
from open_energy_planner.build_info import BUILD_INFO, HEADER_FIELDS
from open_energy_planner.installation import api as installation_api
from open_energy_planner.installation.commands import execution_document
from open_energy_planner.installation.model import (
    BatteryState,
    InstallationProblem,
    InstalledBattery,
)
from open_energy_planner.installation.storage import parse as parse_installation
from open_energy_planner.optimization.domain import Interval
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.service import PriceService
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.savings.model import PendingSettlement
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.contract.support.settings import settings
from tests.app.demand.test_demand_app import definition
from tests.app.planning.test_live_app import TOKEN, Solver
from tests.app.solar.support import SITE, fixture_weather
from tests.database.support.archive import list_documents, make_store, read_plan

MINIMUM_HORIZON_STEPS = 192


def installation(count=0):
    """Declare optional independent 2 kWh batteries. No current SoC is fabricated as persistent configuration."""
    return {
        "grid_power_entity": "sensor.grid",
        "import_limit_w": 5000,
        "export_limit_w": 5000,
        "inverters": [
            {"inverter_id": f"inv{index}", "ac_limit_w": 2000, "efficiency": 0.96}
            for index in range(count)
        ],
        "batteries": [
            asdict(
                InstalledBattery(
                    f"bat{index}",
                    f"inv{index}",
                    f"sensor.soc{index}",
                    f"sensor.power{index}",
                    2,
                    1000,
                    1000,
                    energy_entity=f"sensor.discharge{index}",
                )
            )
            for index in range(count)
        ],
    }


async def observe(session, url, configuration, *, unavailable=None, peak_w=0, peer=False):
    """Forward normalized sensor readings for exactly the selected generation, or one explicit source fault."""
    now = datetime.now(UTC).isoformat()
    readings, issues = [], []
    for binding in configuration["bindings"]:
        if binding["key"] == unavailable:
            issues.append(
                {"key": binding["key"], "entity_id": binding["entity_id"], "reason": "unavailable"}
            )
        else:
            readings.append(
                {
                    "key": binding["key"],
                    "entity_id": binding["entity_id"],
                    "value": {"grid.monthly_peak": peak_w}.get(
                        binding["key"], 50 if binding["quantity"] == "soc" else 0
                    ),
                    "unit": "%" if binding["quantity"] == "soc" else "W",
                    "observed_at": now,
                    "reported_at": now,
                    "timestamp_kind": "ha_state",
                }
            )
    body = {
        "version": now,
        "config_revision": configuration["revision"],
        "captured_at": now,
        "readings": readings,
        "issues": issues,
        "location": asdict(SITE),
    }
    headers = (
        {
            "X-OEP-View": "commands",
            **{header: BUILD_INFO[field] or "" for field, header in HEADER_FIELDS.items()},
        }
        if peer
        else {}
    )
    async with session.post(url + "/v1/observations", json=body, headers=headers) as response:
        assert response.status == 200, await response.text()
        return await response.json()


def test_unreadable_calibration_accepts_first_live_capture_and_keeps_recovery_visible(tmp_path):
    """A restored corrupt ledger blocks calibration, not authenticated measurements, and is never silently reset."""
    from open_energy_planner.installation.storage import InstallationStore, sources
    from open_energy_planner.storage.adapters.documents import SqlDocuments

    physical = installation(1)
    physical["batteries"][0]["calibration_enabled"] = True
    settings = parse_installation(physical)
    with closing(SqlPlanRepository(tmp_path)) as repository:
        documents = SqlDocuments(repository.engine, "installation")
        InstallationStore(documents).save(settings)
        documents.write("battery-calibration.json", {"schema": 1, "batteries": {}})

    async def scenario():
        """Submit real HTTP captures and verify the existing unavailable state remains visible."""
        from aiohttp.test_utils import TestServer

        async with (
            TestServer(create_app(tmp_path, TOKEN, source="home_assistant")) as server,
            ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session,
        ):
            configuration = asdict(sources(settings))
            await observe(session, str(server.make_url("")).rstrip("/"), configuration)
            await observe(session, str(server.make_url("")).rstrip("/"), configuration)
            async with session.get(server.make_url("/v1/installation")) as response:
                assert response.status == 200
                assert (await response.json())["devices"][0]["calibration"] == {
                    "status": "unavailable"
                }
        with closing(SqlPlanRepository(tmp_path)) as repository:
            restored = InstallationStore(SqlDocuments(repository.engine, "installation"))
            assert restored.calibration.issue == "battery_calibration_unreadable"
            assert restored.calibration.state == {}

    asyncio.run(scenario())


def test_healthy_calibration_write_failure_still_rejects_capture(tmp_path, monkeypatch):
    """A genuine observation persistence failure must not be mistaken for a known unreadable-ledger recovery state."""
    from open_energy_planner.installation.storage import InstallationStore, sources
    from open_energy_planner.storage.adapters.documents import SqlDocuments

    physical = installation(1)
    physical["batteries"][0]["calibration_enabled"] = True
    settings = parse_installation(physical)
    with closing(SqlPlanRepository(tmp_path)) as repository:
        InstallationStore(SqlDocuments(repository.engine, "installation")).save(settings)

    def refuse_observation(self, report):
        """Fail the healthy ledger writer without changing its explicit recovery status."""
        raise OSError("Synthetic observation write failure")

    monkeypatch.setattr(InstallationStore, "observe", refuse_observation)

    async def scenario():
        """Require the real authenticated route to retain the storage failure rather than report success."""
        from aiohttp.test_utils import TestServer

        async with (
            TestServer(create_app(tmp_path, TOKEN, source="home_assistant")) as server,
            ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session,
        ):
            with pytest.raises(AssertionError, match="500"):
                await observe(
                    session, str(server.make_url("")).rstrip("/"), asdict(sources(settings))
                )

    asyncio.run(scenario())


@pytest.mark.parametrize("fail_write", [False, True])
def test_monthly_peak_ingress_keeps_receipt_independent_of_calibration(
    tmp_path, monkeypatch, fail_write
):
    """A real peer capture durably stores the peak, or still accepts live data if its write fails."""
    from aiohttp.test_utils import TestServer

    from open_energy_planner.installation.storage import InstallationStore, sources
    from open_energy_planner.storage.adapters.documents import SqlDocuments

    physical = {
        **installation(int(fail_write)),
        "monthly_peak_target_kw": 5,
        "monthly_peak_entity": "sensor.p1_monthly_peak",
    }
    if fail_write:
        physical["batteries"][0]["calibration_enabled"] = True
    settings = parse_installation(physical)
    with closing(SqlPlanRepository(tmp_path)) as repository:
        InstallationStore(SqlDocuments(repository.engine, "installation")).save(settings)

    if fail_write:
        write = SqlDocuments.write

        def reject_peak_only(self, name, value):
            """Reject only the optional write and leave calibration and other state usable."""
            if name == "measured-monthly-peak.json":
                raise OSError("Synthetic monthly peak storage error")
            return write(self, name, value)

        monkeypatch.setattr(SqlDocuments, "write", reject_peak_only)

    async def scenario():
        """Receive a confirmed HA receipt even after the optional sensor disappears."""
        async with (
            TestServer(create_app(tmp_path, TOKEN, source="home_assistant")) as server,
            ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session,
        ):
            configuration = asdict(sources(settings))
            url = str(server.make_url("")).rstrip("/")
            receipt = await observe(session, url, configuration, peak_w=5800, peer=True)
            assert receipt["accepted"] is True
            receipt = await observe(
                session, url, configuration, unavailable="grid.monthly_peak", peer=True
            )
            assert receipt["accepted"] is True

    asyncio.run(scenario())
    with closing(SqlPlanRepository(tmp_path)) as reopened:
        documents = SqlDocuments(reopened.engine, "installation")
        if fail_write:
            assert not documents.exists("measured-monthly-peak.json")
        else:
            assert documents.read("measured-monthly-peak.json")["peak_kw"] == 5.8


def test_calibration_observation_completes_off_loop_without_forecasts(tmp_path, monkeypatch):
    """Authenticated captures advance durable calibration independently of missing forecasts and reject replay."""
    import threading

    from open_energy_planner.installation.storage import InstallationStore, sources
    from open_energy_planner.storage.adapters.documents import SqlDocuments

    physical = installation(1)
    physical["batteries"][0].update(calibration_enabled=True, calibration_hold_hours=0.25)
    settings = parse_installation(physical)
    with closing(SqlPlanRepository(tmp_path)) as repository:
        store = InstallationStore(SqlDocuments(repository.engine, "installation"))
        store.save(settings)
        start = datetime.now(UTC) - timedelta(minutes=15, seconds=2)
        rows = store.calibration.configured(settings, start - timedelta(hours=1))
        rows["bat0"]["enabled_at"] = (start - timedelta(hours=1)).isoformat()
        store.calibration.write(rows)
        store.calibration.install(rows)
        for minute in (0, 5, 10, 14):
            capture = SimpleNamespace(
                captured_at=start + timedelta(minutes=minute),
                readings=tuple(
                    SimpleNamespace(
                        key=f"battery.bat0.{key}",
                        entity_id=entity,
                        value=value,
                        unit=unit,
                        timestamp_kind="ha_state",
                        observed_at=start + timedelta(minutes=minute),
                    )
                    for key, entity, value, unit in (
                        ("soc", "sensor.soc0", 100 if minute == 0 else 98, "%"),
                        ("power", "sensor.power0", 0, "W"),
                    )
                ),
            )
            store.observe(capture)
        assert store.calibration.state["bat0"]["completed_at"] is None

    async def scenario():
        """Run the real authenticated app route and inspect committed evidence after its response."""
        from aiohttp.test_utils import TestServer

        loop_thread = threading.get_ident()
        worker_threads = []
        original = InstallationStore.observe

        def record_thread(self, report):
            """Keep SQL progress writes off the interface loop while executing the real observer."""
            worker_threads.append(threading.get_ident())
            original(self, report)

        monkeypatch.setattr(InstallationStore, "observe", record_thread)

        async with (
            TestServer(create_app(tmp_path, TOKEN, source="home_assistant")) as server,
            ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session,
        ):
            now = datetime.now(UTC).isoformat()
            configuration = sources(settings)
            body = {
                "version": "calibration-final",
                "config_revision": settings.version,
                "captured_at": now,
                "issues": [],
                "readings": [
                    {
                        "key": binding.key,
                        "entity_id": binding.entity_id,
                        "value": 98 if binding.quantity == "soc" else 0,
                        "unit": "%" if binding.quantity == "soc" else "W",
                        "observed_at": now,
                        "reported_at": now,
                        "timestamp_kind": "ha_state",
                    }
                    for binding in configuration.bindings
                ],
            }
            async with session.post(server.make_url("/v1/observations"), json=body) as response:
                assert response.status == 200, await response.text()
            async with session.get(server.make_url("/v1/installation")) as response:
                assert response.status == 200
                device = (await response.json())["devices"][0]
                assert device["calibration"]["completed_at"] == now
            async with session.post(server.make_url("/v1/observations"), json=body) as response:
                assert response.status == 400
            assert worker_threads and all(thread != loop_thread for thread in worker_threads)
        with closing(SqlPlanRepository(tmp_path)) as repository:
            restored = InstallationStore(SqlDocuments(repository.engine, "installation"))
            assert restored.calibration.state["bat0"]["completed_at"] == now

    asyncio.run(scenario())


def _expired_snapshot(planning, previous_expiry):
    """Retain the first expiry seen while this test waits for a new plan."""
    # The first partial quarter can end while HiGHS is still solving.
    if previous_expiry is None and planning["reason"] == "input_expired_during_solve":
        return planning["requested_snapshot_id"]
    return previous_expiry


def _demand_horizon_complete(state):
    """Check that cached demand coverage has caught up to the current quarter."""
    forecast = state["demand"]["forecast"]
    return bool(forecast and len(forecast["steps"]) >= MINIMUM_HORIZON_STEPS)


async def _retry_expired_plan(session, url, capture_configuration):
    """Request a new solve, optionally after capturing fresh observations."""
    if capture_configuration is not None:
        await observe(session, url, capture_configuration)
    async with session.post(url + "/v1/replan") as response:
        assert response.ok, await response.text()


async def _wait_for_live_plan_snapshot(
    session, url, configuration, *, previous_plan_id=None, minimum_steps=0
):
    """Wait for the requested horizon, retrying after demand coverage recovers."""
    expired_snapshot = None
    capture_configuration = configuration
    for _ in range(500):
        async with session.get(url + "/v1/snapshot") as response:
            assert response.ok, await response.text()
            state = await response.json()
        plan = state["plan"]
        new_plan = plan and plan["plan_id"] != previous_plan_id
        if new_plan and (not minimum_steps or len(plan["steps"]) >= minimum_steps):
            return state
        planning = state["planning"]
        expired_snapshot = _expired_snapshot(planning, expired_snapshot)
        still_expired = expired_snapshot and planning["requested_snapshot_id"] == expired_snapshot
        if (new_plan or still_expired) and _demand_horizon_complete(state):
            await _retry_expired_plan(session, url, capture_configuration)
            capture_configuration = None
            if new_plan:
                previous_plan_id = plan["plan_id"]
        await asyncio.sleep(0.05)
    pytest.fail(f"Live plan was not published. Last planning state: {planning}")


@pytest.mark.parametrize("short_publication", [False, True])
def test_replacement_plan_waits_for_current_demand_coverage(short_publication):
    """Keep waiting past the old plan and incomplete horizon, then request one fresh solve."""

    async def scenario():
        """Supply the publication states in order without depending on the wall-clock quarter."""
        from aiohttp.test_utils import TestServer

        previous = {"plan_id": "original"}
        short = {"plan_id": "short", "steps": [None] * 191}
        replacement = {"plan_id": "replacement", "steps": [None] * 192}
        configuration = {"revision": "new-configuration", "bindings": []}
        intermediate = short if short_publication else previous
        states = iter(((intermediate, 191), (intermediate, 192), (replacement, 192)))
        events = []

        async def snapshot(_):
            plan, steps = next(states)
            events.append(steps)
            return web.json_response(
                {
                    "plan": plan,
                    "planning": {
                        "reason": None if short_publication else "input_expired_during_solve",
                        "requested_snapshot_id": "expired",
                    },
                    "demand": {"forecast": {"steps": [None] * steps}},
                }
            )

        async def observations(request):
            events.append((await request.json())["config_revision"])
            return web.json_response({})

        async def replan(_):
            events.append("replan")
            return web.json_response({})

        app = web.Application()
        app.router.add_get("/v1/snapshot", snapshot)
        app.router.add_post("/v1/observations", observations)
        app.router.add_post("/v1/replan", replan)
        async with TestServer(app) as server, ClientSession() as session:
            state = await _wait_for_live_plan_snapshot(
                session,
                str(server.make_url("/")).rstrip("/"),
                configuration,
                previous_plan_id=previous["plan_id"],
                minimum_steps=MINIMUM_HORIZON_STEPS if short_publication else 0,
            )
        assert state["plan"] == replacement
        assert events == [191, 192, configuration["revision"], "replan", 192]

    asyncio.run(scenario())


async def _assert_rebound_battery_plan(session, url, metadata, previous_plan):
    """Republish from revised HA capacity and SoC while retaining user-owned reserve and power."""
    updated = deepcopy(metadata)
    first = updated["suggestions"]["batteries"][0]
    first.update(capacity_kwh=3, soc_entity="sensor.rebound_battery_soc")
    updated["entities"].append(
        {
            "entity_id": first["soc_entity"],
            "name": "Synthetic replacement SoC",
            "unit": "%",
            "device_id": "bat0",
            "device_class": "battery",
            "state_class": "measurement",
        }
    )
    async with session.post(url + "/v1/ha/catalogue", json=updated) as response:
        assert response.ok, await response.text()
    async with session.get(url + "/v1/setup") as response:
        assert response.ok
        edited = (await response.json())["installation"]["batteries"][0]
    assert edited["capacity_kwh"] == 3
    assert edited["soc_entity"] == first["soc_entity"]
    assert edited["minimum_soc"] == 60 and edited["recover_reserve"]
    assert edited["charge_limit_w"] == 1000

    async with session.get(url + "/v1/snapshot") as response:
        configuration = (await response.json())["measurement_config"]
    assert configuration["revision"] != previous_plan["config_revision"]
    bindings = {binding["key"]: binding["entity_id"] for binding in configuration["bindings"]}
    assert bindings["battery.bat0.soc"] == first["soc_entity"]
    await observe(session, url, configuration)
    async with session.post(url + "/v1/replan") as response:
        assert response.ok, await response.text()
    snapshot = await _wait_for_live_plan_snapshot(
        session, url, configuration, previous_plan_id=previous_plan["plan_id"]
    )
    revised = snapshot["plan"]
    WirePlan.parse(execution_document(revised), configuration["revision"])
    cell = revised["input_snapshot"]["problem"]["batteries"][0]["battery"]
    assert cell["initial_kwh"] == 1.5
    assert cell["minimum_kwh"] == pytest.approx(1.8)
    assert revised["expected_flows"][0]["batteries"][0]["charge_kwh"] > 0
    assert revised["device_commands"] is True


@pytest.mark.parametrize(
    "count,solar,reference_error",
    [
        (0, False, None),
        (2, False, None),
        (1, True, None),
        pytest.param(0, False, FileNotFoundError, id="reference-document-missing"),
        pytest.param(0, False, OSError, id="reference-document-io-failure"),
        pytest.param(0, False, SQLAlchemyError, id="reference-database-failure"),
        pytest.param(0, False, ValueError, id="reference-value-failure"),
        pytest.param(0, False, KeyError, id="reference-key-failure"),
        pytest.param(0, False, TypeError, id="reference-type-failure"),
        pytest.param(0, False, PendingSettlement, id="reference-awaits-evidence"),
    ],
)
def test_live_bootstrap_builds_complete_plan_from_settings_forecasts_prices_and_measurements(
    tmp_path, count, solar, reference_error, monkeypatch, caplog
):
    """Live settings produce plans despite optional reference faults. Energy charge links create a retained second battery configuration."""
    if reference_error:
        from open_energy_planner.savings import forecast

        original_comparison = forecast.comparison

        def fail_reference(*arguments, **keywords):
            """Emulate a failed reference read without breaking the independently healthy plan archive."""
            if keywords.get("without_battery"):
                return original_comparison(*arguments, **keywords)
            raise reference_error(
                "Reference forecast context is missing"
                if reference_error is PendingSettlement
                else "postgresql://private:SECRET_PASSWORD@private.invalid/archive?token=SECRET_TOKEN"
            )

        monkeypatch.setattr(forecast, "comparison", fail_reference)

    from open_energy_planner.storage.adapters.documents import SqlDocuments

    def seed_market_and_reference():
        """Seed known market prices and a retained reference the fresh plan must not replace."""
        now = datetime.now(UTC)
        stale_reference = {
            "end": (now - timedelta(days=3)).isoformat(),
            "reference_stored": {f"bat{index}": 0 for index in range(count)},
            "actual_stored": {f"bat{index}": 1 for index in range(count)},
            "capacities": {f"bat{index}": 2 for index in range(count)},
        }
        with closing(SqlPlanRepository(tmp_path)) as archive:
            SqlDocuments(archive.engine, "savings").write(
                "physical-reference.json", stale_reference
            )
        start = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0) - timedelta(
            minutes=15
        )
        price = PriceSeries(
            "fixture",
            "NL",
            "EUR",
            now,
            now,
            None,
            tuple(
                PricePoint(
                    start + timedelta(minutes=15 * index),
                    start + timedelta(minutes=15 * (index + 1)),
                    0.2,
                    PriceKind.PUBLISHED,
                    15,
                )
                # Include one elapsed quarter and leave room for a boundary during setup.
                for index in range(194)
            ),
        )
        store = make_store(tmp_path, PriceStore)
        store.save((price,))
        return store, stale_reference

    async def configure_site(session, url):
        """Write the actual contract, demand and installation settings through their normal endpoints."""
        for path, body in (("contracts", settings()), ("demand", definition())):
            if path == "demand" and count == 0:
                body["terms"] = []
            async with session.put(url + "/v1/" + path, json=body) as response:
                assert response.status == 200, await response.text()
        solar_definition = {"sources": [], "inverters": []}
        physical = installation(count)
        if count:
            physical["batteries"][0].update(minimum_soc=60, recover_reserve=True)
        if solar:
            solar_definition = {
                "sources": [
                    {
                        "source_id": "roof",
                        "entity_id": "sensor.roof",
                        "inverter_id": "inv0",
                        "capacity_w": 1000,
                        "orientation": "south",
                        "can_curtail": True,
                    },
                    {
                        "source_id": "shed",
                        "entity_id": "sensor.shed",
                        "inverter_id": "shed_inv",
                        "capacity_w": 500,
                        "orientation": "west",
                    },
                ],
                "inverters": [
                    {
                        "inverter_id": "inv0",
                        "ac_limit_w": 2000,
                        "efficiency": 0.96,
                        "hybrid": True,
                    },
                    {"inverter_id": "shed_inv", "ac_limit_w": 500, "efficiency": 0.95},
                ],
            }
            physical["inverters"][0]["hybrid"] = True
        async with session.put(url + "/v1/installation", json=physical) as response:
            assert response.status == 200, await response.text()
            state = await response.json()
        return physical, solar_definition, state

    async def bind_observations(session, url, installation_setup):
        """Register catalogue and source evidence, then admit observations for the resulting revision."""
        physical, solar_definition, state = installation_setup
        from tests.ha_contract.support.metadata import setup_metadata

        metadata = setup_metadata()
        terms = [{"entity_id": "sensor.house", "sign": 1}]
        terms.extend(
            {"entity_id": source["entity_id"], "sign": 1} for source in solar_definition["sources"]
        )
        for battery in physical["batteries"]:
            terms.extend(
                [
                    {"entity_id": battery["energy_entity"], "sign": 1},
                    {"entity_id": "sensor.charge_" + battery["device_id"], "sign": -1},
                ]
            )
        if count or solar:
            terms.append({"entity_id": "sensor.export", "sign": -1})
        async with session.put(
            url + "/v1/demand",
            json=definition(
                terms=terms, expected_version=state["demand"]["configuration"]["version"]
            ),
        ) as response:
            assert response.status == 200, await response.text()
        metadata["suggestions"].update(
            terms=terms,
            solar=bool(solar),
            solar_sources=[source_item["entity_id"] for source_item in solar_definition["sources"]],
            solar_configurations=[
                {
                    "entity_id": source_item["entity_id"],
                    "providers": [],
                    "issue": "solar_configuration_not_available",
                }
                for source_item in solar_definition["sources"]
            ],
            batteries=[
                {
                    "energy_entity": battery_item["energy_entity"],
                    "soc_entity": battery_item["soc_entity"],
                    "power_entity": battery_item["power_entity"],
                    "capacity_kwh": battery_item["capacity_kwh"],
                    "charge_energy_entity": "sensor.charge_" + battery_item["device_id"],
                }
                for battery_item in physical["batteries"]
            ],
        )
        async with session.post(url + "/v1/ha/catalogue", json=metadata) as response:
            assert response.status == 200, await response.text()
        async with session.put(url + "/v1/solar", json=solar_definition) as response:
            assert response.status == 200, await response.text()
        previous_revision = state["measurement_config"]["revision"]
        async with session.get(url + "/v1/snapshot") as response:
            state = await response.json()
        config = state["measurement_config"]
        assert (config["revision"] != previous_revision) is bool(count)
        assert len(config["bindings"]) == 1 + 2 * count
        await observe(session, url, config)
        return previous_revision, config, metadata

    def assert_reference_is_preserved(plan, stale_reference):
        """Read the retained reference and prove the current publication did not overwrite it."""
        archived = read_plan(tmp_path, plan["plan_id"])
        reference = archived["reference_forecast"]
        assert archived["reference_policy"] == "unoptimized-loads-v1"
        assert reference["reference_policy"] == "unoptimized-loads-v1"
        assert reference["reference_start"] == {
            "stored": None,
            "counters": {},
            "status": "measured_common_start",
            "estimated": False,
        }
        assert "reference_forecast_issue" not in archived
        with closing(SqlPlanRepository(tmp_path)) as archive:
            assert (
                SqlDocuments(archive.engine, "savings").read("physical-reference.json")
                == stale_reference
            )

    async def assert_reference_failure(session, url, plan):
        """Keep a valid plan available while its optional reference is independently unavailable."""
        archived = read_plan(tmp_path, plan["plan_id"])
        expected_issue = (
            "Reference forecast context is missing"
            if reference_error is PendingSettlement
            else "Reference forecast is unavailable. Plan publication continues. Inspect application diagnostics."
        )
        assert archived["reference_forecast_issue"] == expected_issue
        assert "reference_forecast" not in archived
        async with session.get(url + "/v1/plans/" + plan["plan_id"] + "/comparison") as response:
            assert response.status == 200
            comparison = await response.json()
            assert comparison["comparison_issue"] == expected_issue
            assert comparison["plan"]["reference_forecast_issue"] == expected_issue
        async with session.get(url + "/v1/plans/" + plan["plan_id"]) as response:
            assert response.status == 200
            assert (await response.json())["reference_forecast_issue"] == expected_issue
        if reference_error is not PendingSettlement:
            assert any(
                record.name == "open_energy_planner.app"
                and record.levelno == logging.ERROR
                and reference_error.__name__ in record.message
                and "fail_reference" in record.message
                for record in caplog.records
            )
        assert "SECRET_PASSWORD" not in caplog.text
        assert "SECRET_TOKEN" not in caplog.text
        assert "private.invalid" not in caplog.text
        if reference_error is ValueError:
            retained = {
                **archived,
                "plan_id": plan["plan_id"] + "-retained",
                "reference_forecast_issue": (
                    "postgresql://private:SECRET_PASSWORD@private.invalid/archive?token=SECRET_TOKEN"
                ),
            }
            await assert_stored_reference_redaction(session, url, retained, expected_issue)

    async def assert_stored_reference_redaction(session, url, retained, expected_issue):
        """Check both actual readers omit private archive text while the original is preserved."""
        with closing(SqlPlanRepository(tmp_path)) as archive:
            archive.state["plan"] = retained
            archive.save()
            for suffix in ("", "/comparison"):
                async with session.get(
                    url + "/v1/plans/" + retained["plan_id"] + suffix
                ) as response:
                    assert response.status == 200
                    text = await response.text()
                    assert "SECRET_PASSWORD" not in text
                    assert "SECRET_TOKEN" not in text
                    assert "private.invalid" not in text
                    result = await response.json()
                    if suffix:
                        assert result["comparison_issue"] == expected_issue
                        result = result["plan"]
                    assert result["reference_forecast_issue"] == expected_issue
            assert archive.get_plan(retained["plan_id"]) == retained

    def assert_plan_physics(plan):
        """Compare the accepted battery dimensions, valuation and device commands with the configured inputs."""
        assert len(plan["steps"]) >= MINIMUM_HORIZON_STEPS
        assert len(plan["input_snapshot"]["problem"]["batteries"]) == count
        values = plan["input_snapshot"]["problem"]["terminal_valuations"]
        assert len(values) == count
        assert all(value["method"] == "bounded-average-v1" for value in values)
        final = {
            battery_item["device_id"]: battery_item["end_kwh"]
            for battery_item in plan["expected_flows"][-1]["batteries"]
        }
        inventory = sum(
            min(
                max(0, final[value["device_id"]] - value["reserve_kwh"]),
                value["usable_kwh"],
            )
            * value["rate"]
            for value in values
        )
        assert plan["independent_costs"]["terminal_value"] == pytest.approx(inventory)
        assert len(plan["steps"][0]["devices"]) == count + int(solar)
        assert plan["input_snapshot"]["demand_evidence"]
        assert bool(plan["input_snapshot"]["solar_evidence"]) == solar

    async def assert_live_reserve_and_missing_measurement(session, url, state, config):
        """Observe the accepted reserve recovery before verifying rejection with missing measurements."""
        plan = state["plan"]
        cell = plan["input_snapshot"]["problem"]["batteries"][0]["battery"]
        assert cell["initial_kwh"] == 1
        assert cell["minimum_kwh"] == 1.2
        assert cell["recover_reserve"] is True
        assert plan["expected_flows"][0]["batteries"][0]["charge_kwh"] > 0

        class ProjectionClock(datetime):
            """Read reserve projections at the validated publication instant, before input expiry."""

            @classmethod
            def now(cls, tz=None):
                """Keep API reads in the same valid first interval as the accepted candidate."""
                return datetime.fromisoformat(plan["generated_at"]).astimezone(tz)

        with monkeypatch.context() as projection:
            projection.setattr(installation_api, "datetime", ProjectionClock)
            for path in ("snapshot", "setup", "installation"):
                async with session.get(url + "/v1/" + path) as response:
                    assert response.ok, await response.text()
                    document = await response.json()
                    if path == "snapshot":
                        document = document["installation"]
                    devices = document["devices"]
                    assert (
                        next(device for device in devices if device["id"] == "bat0")[
                            "reserve_status"
                        ]
                        == "recovery_required"
                    )
        state = await observe(session, url, config, unavailable="battery.bat0.soc")
        assert state["plan"] is None
        assert state["planning"]["reason"] == "required_measurement_unavailable"
        return state

    async def assert_stale_writes_are_rejected(session, url, state, admitted):
        """Check stale settings and observation revisions leave the stored definitions intact."""
        previous_revision, config = admitted
        async with session.put(
            url + "/v1/installation",
            json={**state["installation"]["configuration"], "expected_version": "stale"},
        ) as response:
            assert response.status == 409
        async with session.put(
            url + "/v1/sources",
            json={"bindings": config["bindings"], "expected_revision": config["revision"]},
        ) as response:
            assert response.status == 409
        definitions = list_documents(tmp_path, "installation")
        assert len(definitions) == (3 if count else 2)
        assert previous_revision + ".json" in definitions
        assert config["revision"] + ".json" in definitions

    async def scenario():
        """Use real HTTP, physical forecasting and HiGHS. Only external weather and market responses are fixtures."""
        store, stale_reference = seed_market_and_reference()

        @asynccontextmanager
        async def prices(_database_engine):
            """Yield a normalized cached market response without enabling external provider HTTP."""
            yield PriceService("NL", None, None, store)

        runner = web.AppRunner(
            create_app(
                tmp_path,
                TOKEN,
                source="home_assistant",
                solver=Solver(),
                price_factory=prices,
                live_weather_factory=fixture_weather,
            )
        )
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
                installation_setup = await configure_site(session, url)
                previous_revision, config, metadata = await bind_observations(
                    session, url, installation_setup
                )
                state = await _wait_for_live_plan_snapshot(
                    session, url, config, minimum_steps=MINIMUM_HORIZON_STEPS
                )
                plan = state["plan"]
                WirePlan.parse(execution_document(plan), config["revision"])
                assert plan["device_commands"] is True
                assert plan["reference_policy"] == "unoptimized-loads-v1"
                if reference_error:
                    await assert_reference_failure(session, url, plan)
                else:
                    assert_reference_is_preserved(plan, stale_reference)
                assert_plan_physics(plan)
                if count:
                    state = await assert_live_reserve_and_missing_measurement(
                        session, url, state, config
                    )
                await assert_stale_writes_are_rejected(
                    session, url, state, (previous_revision, config)
                )
                if count == 2:
                    await _assert_rebound_battery_plan(session, url, metadata, plan)
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("elapsed_ms", "expected_status"),
    [(0, "recovery_required"), (99, "recovery_required"), (100, "measurement_unavailable")],
)
def test_reserve_projection_rejects_an_ended_first_interval_with_fresh_measurements(
    monkeypatch, elapsed_ms, expected_status
):
    """Report recovery_required before 09:15 and measurement_unavailable at 09:15.

    The first interval ends despite a 0.1-second-old SoC reading. Keep 2 kWh
    capacity and the 60% reserve unchanged.
    """
    measured_at = datetime(2026, 10, 28, 9, 14, 59, 900000, tzinfo=UTC)
    physical = installation(1)
    physical["batteries"][0].update(minimum_soc=60, recover_reserve=True)
    settings = parse_installation(physical)
    battery_definition = settings.batteries[0]
    problem = InstallationProblem(
        (Interval(measured_at, 0.1 / 3600, 0.2, 0.1),),
        settings.inverters,
        (
            BatteryState(
                battery_definition.device_id,
                battery_definition.inverter_id,
                battery_definition.state(50),
            ),
        ),
        (),
        5000,
        5000,
    )
    snapshot = InputSnapshot(
        "reserve-boundary",
        settings.version,
        measured_at,
        "measurement",
        "forecast",
        "prices",
        problem,
        source="home_assistant",
        maximum_input_age_s=300,
    )
    instant = measured_at + timedelta(milliseconds=elapsed_ms)

    class ProjectionClock(datetime):
        """Select instants immediately before and exactly at the first-interval boundary."""

        @classmethod
        def now(cls, tz=None):
            """Return the selected UTC instant without changing measurement or planning policy."""
            return instant.astimezone(tz)

    monkeypatch.setattr(installation_api, "datetime", ProjectionClock)
    devices = installation_api.catalogue(
        SimpleNamespace(current=settings), SimpleNamespace(configuration=None), snapshot
    )
    assert devices[0]["reserve_status"] == expected_status
    assert devices[0]["configuration"]["capacity_kwh"] == 2
    assert devices[0]["configuration"]["minimum_soc"] == 60
    assert problem.batteries[0].battery.initial_kwh == 1
    assert problem.batteries[0].battery.minimum_kwh == 1.2
    assert 0 <= (instant - measured_at).total_seconds() < 300
    assert snapshot.current_at(instant) is (elapsed_ms < 100)
