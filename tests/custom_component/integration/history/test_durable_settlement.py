"""Prove the measured Savings path against real HA Recorder and authenticated intake."""

import asyncio
import json
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant", reason="Real HA integration runs in the pinned container")

from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
from homeassistant.auth import auth_manager_from_config
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.monthly_peak import quarter_import
from custom_components.open_energy_planner.settlement import SettlementBridge
from open_energy_planner.app import _create_http_application
from open_energy_planner.demand.calculation.model import EnergyTerm
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.storage.adapters.published import retain
from open_energy_planner.savings import api as savings_api
from open_energy_planner.savings.daily import DailySavings
from open_energy_planner.savings.runtime import SETTLEMENT_RECORDER_DELAY
from open_energy_planner.savings.storage.adapters.sqlalchemy import stamp
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.schema import ACTIVATIONS
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.app.savings.support.scenarios import END, START, contract, problem
from tests.custom_component.support.chain import TOKEN, running_chain, setup_energy
from tests.database.support.plan_identity import plan_key

IMPORT = "sensor.settlement_import"
DISCHARGE = "sensor.settlement_discharge"
SITE = SiteLocation(52, 5, "UTC")


def test_peak_capture_needs_both_quarter_boundaries_for_every_grid_meter():
    """Only cumulative Energy sums spanning the same measured quarter can be added."""
    start = int(START.timestamp())
    first = {start: {"sum": 10}, start + 900: {"sum": 10.75}}
    second = {start: {"sum": 20}, start + 900: {"sum": 20.5}}
    datasets = {IMPORT: first, "sensor.second_import": second}
    assert quarter_import(datasets, tuple(datasets), start) == 1.25
    second.pop(start + 900)
    assert quarter_import(datasets, tuple(datasets), start) is None


async def _seed_recorder(hass):
    """Provide one physical quarter from real hourly Recorder counter brackets."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    assert await setup_energy(hass)
    manager = await async_get_manager(hass)
    await manager.async_update(
        {
            "energy_sources": [
                {"type": "grid", "flow_from": [{"stat_energy_from": IMPORT}], "flow_to": []}
            ],
            "device_consumption": [],
        }
    )
    for entity, hourly_kwh in ((IMPORT, 4), (DISCHARGE, 8)):
        async_import_statistics(
            hass,
            {
                "statistic_id": entity,
                "source": "recorder",
                "name": None,
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "unit_of_measurement": "kWh",
                "unit_class": "energy",
            },
            [
                {
                    "start": START + timedelta(hours=index - 1),
                    "sum": 100 + hourly_kwh * index,
                    "state": 100 + hourly_kwh * index,
                }
                for index in range(2)
            ],
        )
    await get_instance(hass).async_block_till_done()


def _seed_archive(repository):
    """Provide the immutable activation and matching wholesale evidence for the quarter."""
    document = {
        "plan_id": "recorder-settlement",
        "generated_at": START.isoformat(),
        "strategy": "minimize cost",
        "solution_status": "optimal",
        "steps": [],
        "market_area": "NL",
        "currency": "EUR",
        "input_snapshot": {
            "problem": json.loads(
                json.dumps(asdict(problem()), default=lambda item: item.isoformat())
            )
        },
    }
    repository.state["plan"] = document
    repository.save()
    with repository.engine.begin() as connection:
        connection.execute(
            ACTIVATIONS.insert().values(
                id=next_archive_id(connection, ACTIVATIONS),
                activated_at=stamp(START),
                plan_id=plan_key(document["plan_id"]),
            )
        )
        retain(
            connection,
            (
                PriceSeries(
                    "recorder-price",
                    "NL",
                    "EUR",
                    START,
                    None,
                    None,
                    (PricePoint(START, END, 0.1, PriceKind.PUBLISHED, 15),),
                ),
            ),
        )


def _settlement_app(repository):
    """Compose the production HTTP authentication and settlement handler with fixture configuration."""
    lock = asyncio.Lock()

    async def save_state():
        await asyncio.to_thread(repository.save)

    app = _create_http_application(TOKEN, repository, lock, save_state)
    terms = (EnergyTerm(IMPORT, 1), EnergyTerm(DISCHARGE, 1))
    capture, _, runtime = savings_api.register(
        app,
        repository,
        SimpleNamespace(current=contract()),
        SimpleNamespace(current=None),
        SimpleNamespace(current=SimpleNamespace(batteries=())),
        SimpleNamespace(configuration=SimpleNamespace(sources=())),
        SimpleNamespace(configuration=SimpleNamespace(terms=terms)),
        lock,
        SimpleNamespace(value=None),
        lambda: SITE,
        mutation_lock=asyncio.Lock(),
    )
    return app, capture, runtime


async def _capture_and_publish(server, bridge, capture, runtime):
    """Accept the requested frame once, then prove a stale replay leaves the billed day intact."""
    pending = await capture()
    assert pending["start"] == START.isoformat()
    assert pending["end"] == END.isoformat()
    report = await bridge.capture(pending)
    assert report["frames"][0]["channels"] == {DISCHARGE: 2, IMPORT: 1}
    url = server.make_url("/v1/settlement")
    async with ClientSession() as session, session.post(url, json=report) as response:
        assert response.status == 401
    async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
        async with session.post(url, json=report) as response:
            assert response.status == 200, await response.text()
        retained = runtime.store.frames()
        assert len(retained) == 1
        assert retained[0]["frame"] == report["frames"][0]
        async with session.post(url, json=report) as response:
            assert response.status == 409, await response.text()
        assert runtime.store.frames() == retained

        daily = DailySavings(runtime)
        selected_contract = contract()
        # Start recovery on the capture day without relying on the first background round.
        assert daily.process(selected_contract, END + SETTLEMENT_RECORDER_DELAY, SITE) is None
        assert runtime.documents.read("daily-upgrade.json") == {
            "day": START.date().isoformat(),
            "timezone": SITE.timezone,
        }
        day = daily.process(selected_contract, START + timedelta(days=7), SITE)
        assert day["finalizes_after"] == (START.replace(hour=0) + timedelta(days=4)).isoformat()
        assert day["finalized_at"] is not None
        assert day["cash"]["actual_cost"] == pytest.approx(0.30)
        assert day["cash"]["without_battery_cost"] == pytest.approx(0.90)
        assert day["cash"]["savings"] == pytest.approx(0.60)
        assert day["cash"]["coverage_seconds"] == day["cash"]["estimated_seconds"] == 900

        # A stale response cannot rewind the finalized capture boundary or alter the billed day.
        checkpoint = runtime.documents.read("capture.json")
        assert checkpoint["end"] == day["end"]
        async with session.post(url, json=report) as response:
            assert response.status == 409, await response.text()
        assert runtime.documents.read("capture.json") == checkpoint
        assert runtime.store.day(after=START.replace(hour=0)) == day


def test_recorder_receipt_is_billed_once_and_replay_preserves_the_published_day(monkeypatch):
    """One real quarter costs EUR 0.30 instead of EUR 0.90 from the same measured household."""

    class CaptureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = END + SETTLEMENT_RECORDER_DELAY
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(savings_api, "datetime", CaptureClock)
    monkeypatch.setattr(savings_api, "SAVINGS_WORKER_SECONDS", 3600)

    async def scenario():
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, root):
            await _seed_recorder(hass)
            with closing(SqlPlanRepository(root / "settlement")) as repository:
                _seed_archive(repository)
                app, capture, runtime = _settlement_app(repository)
                async with TestServer(app) as server:
                    await _capture_and_publish(server, SettlementBridge(hass), capture, runtime)

    asyncio.run(scenario())


@pytest.mark.parametrize("stale", [False, True])
def test_recorder_battery_timing_keeps_counter_step_and_requires_fresh_power(stale):
    """Split a 1 kWh delayed increment using 6 and 4 minutes near 6 kW, or refuse a power gap."""

    async def scenario():
        """Use timestamped HA updates, the real Recorder executor and the normal settlement bridge."""
        start = (dt_util.utcnow() - timedelta(days=1)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        charge, power = "sensor.synthetic_charge_kwh", "sensor.synthetic_battery_w"
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            hass.auth = await auth_manager_from_config(hass, [], [])
            assert await setup_energy(hass)
            for minute, value in ((9, 99), (19, 100)):
                hass.states.async_set(
                    charge,
                    str(value),
                    {"unit_of_measurement": "kWh"},
                    timestamp=(start + timedelta(minutes=minute)).timestamp(),
                )
            for minute in (9, 19) if stale else (9, 13, 16, 19):
                hass.states.async_set(
                    power,
                    str(-6000 - minute),
                    {"unit_of_measurement": "W"},
                    timestamp=(start + timedelta(minutes=minute)).timestamp(),
                )
            await hass.async_block_till_done()
            await get_instance(hass).async_block_till_done()
            end = (start + timedelta(minutes=30)).isoformat()
            request = {
                "version": "synthetic-timing",
                "start": start.isoformat(),
                "end": end,
                "battery_timing": {charge: [power, False]},
                "bindings": {
                    "terms": [{"entity_id": IMPORT, "sign": 1}, {"entity_id": charge, "sign": -1}],
                    "solar": [],
                    "imports": [IMPORT],
                    "exports": [],
                    "batteries": [
                        {
                            "energy_entity": DISCHARGE,
                            "charge_energy_entity": charge,
                            "power_entity": power,
                        }
                    ],
                },
            }
            report = await SettlementBridge(hass).capture(request)
            assert report["request_version"] == request["version"]
            assert report["frames"] == [] and report["scanned_until"] == end
            if stale:
                assert report["battery_timing"] == []
            else:
                (witness,) = report["battery_timing"]
                assert witness[:5] == [
                    charge,
                    (start + timedelta(minutes=9)).isoformat(),
                    (start + timedelta(minutes=19)).isoformat(),
                    99,
                    100,
                ]
                assert witness[5:] == pytest.approx((0.6, 0.4), abs=0.002)

    asyncio.run(scenario())


def test_inventory_recorder_preserves_the_last_boundary_state():
    """The trusted bridge reads real Recorder state changes and never treats unavailable as zero."""

    from homeassistant.components.recorder.db_schema import RecorderRuns
    from homeassistant.components.recorder.util import session_scope

    async def scenario():
        """Store two sensors around local day edges and read both through the normal bridge."""
        start = (dt_util.utcnow() - timedelta(days=2)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        end = start + timedelta(days=1)
        first, second = "sensor.synthetic_first_soc", "sensor.synthetic_second_soc"
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            first_observation = start - timedelta(hours=4)
            recorder = get_instance(hass)

            def add_historical_runs():
                """Place both boundaries in a real intermediate run before the active run."""
                with session_scope(hass=hass) as session:
                    session.add_all(
                        [
                            RecorderRuns(
                                start=start - timedelta(days=2), end=start - timedelta(days=1)
                            ),
                            RecorderRuns(
                                start=start - timedelta(hours=12), end=end + timedelta(hours=1)
                            ),
                        ]
                    )

            await recorder.async_add_executor_job(add_historical_runs)
            latest_observation = end - timedelta(minutes=2)
            for entity, state, at in (
                (first, "35", first_observation),
                (second, "72", first_observation),
                (first, "58", latest_observation),
                (second, "unavailable", end - timedelta(minutes=1)),
            ):
                hass.states.async_set(
                    entity, state, {"unit_of_measurement": "%"}, timestamp=at.timestamp()
                )
            await hass.async_block_till_done()
            await get_instance(hass).async_block_till_done()
            request = {
                "version": "synthetic",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "battery_inventory": {"batteries": {"one": [first, 20], "two": [second, 12]}},
            }
            assert await SettlementBridge(hass).capture(request) == {
                "request_version": "synthetic",
                "battery_inventory": {
                    first: [
                        [first_observation.isoformat(), 35],
                        [latest_observation.isoformat(), 58],
                    ],
                    second: [[first_observation.isoformat(), 72], None],
                },
            }

            def insert_restart():
                """A more recent run owns the end boundary even with an unclean prior stop."""
                with session_scope(hass=hass) as session:
                    previous = (
                        session.query(RecorderRuns)
                        .filter_by(
                            start=start - timedelta(hours=12),
                        )
                        .one()
                    )
                    previous.closed_incorrect = True
                    previous.end = end - timedelta(minutes=1)
                    session.add(RecorderRuns(start=previous.end, end=end + timedelta(hours=1)))

            await recorder.async_add_executor_job(insert_restart)
            after_gap = await SettlementBridge(hass).capture(request)
            assert after_gap["battery_inventory"] == {first: [None, None], second: [None, None]}

    asyncio.run(scenario())


def test_inventory_recorder_error_stays_an_optional_capture_failure(monkeypatch):
    """Translate a native Recorder database failure before it reaches the peer sync."""
    from sqlalchemy.exc import OperationalError

    from custom_components.open_energy_planner import recorder_evidence
    from custom_components.open_energy_planner.settlement import SettlementCaptureError

    failure = OperationalError("read Recorder runs", {}, RuntimeError("fixture connection lost"))

    def unavailable(**_options):
        """Fail inside Recorder's executor without changing its test database."""
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        raise failure

    async def scenario():
        """Preserve the read failure as the cause and respect the normal retry reservation."""
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            monkeypatch.setattr(recorder_evidence, "session_scope", unavailable)
            bridge = SettlementBridge(hass)
            now = dt_util.utcnow()
            request = {
                "version": "fixture",
                "start": (now - timedelta(days=2)).isoformat(),
                "end": (now - timedelta(days=1)).isoformat(),
                "battery_inventory": {"batteries": {"one": ["sensor.fixture_soc", 10]}},
            }
            with pytest.raises(SettlementCaptureError, match="Battery inventory history") as caught:
                await bridge.capture(request)
            assert caught.value.__cause__ is failure
            assert await bridge.capture(request) is None

    asyncio.run(scenario())


def test_battery_energy_uses_long_term_recorder_sums_outside_raw_history():
    """Capture signed daily flow from real long-term statistics without any retained SoC."""

    async def scenario():
        """Import only long-term hours, then exercise the normal daily bridge offer."""
        start = (dt_util.utcnow() - timedelta(days=40)).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        end = start + timedelta(days=1)
        charging = "sensor.fixture_battery_in"
        missing = "sensor.fixture_second_battery_out"
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            for entity, delta in ((charging, 27.1), (DISCHARGE, 8.9), (missing, None)):
                async_import_statistics(
                    hass,
                    {
                        "statistic_id": entity,
                        "source": "recorder",
                        "name": None,
                        "has_sum": True,
                        "mean_type": StatisticMeanType.NONE,
                        "unit_of_measurement": "kWh",
                        "unit_class": "energy",
                    },
                    [{"start": start - timedelta(hours=1), "sum": 100, "state": 100}]
                    + (
                        []
                        if delta is None
                        else [
                            {
                                "start": end - timedelta(hours=1),
                                "sum": 100 + delta,
                                "state": 100 + delta,
                            },
                        ]
                    ),
                )
            await get_instance(hass).async_block_till_done()
            report = await SettlementBridge(hass).capture(
                {
                    "version": "fixture",
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "battery_inventory": {
                        "batteries": {"one": ["sensor.fixture_soc", 32]},
                        "energy_meters": {"one": [charging, DISCHARGE], "two": [None, missing]},
                    },
                }
            )
            assert report["battery_energy"] == pytest.approx(
                {charging: 27.1, DISCHARGE: 8.9, missing: None}
            )
            assert report["battery_inventory"] == {"sensor.fixture_soc": [None, None]}

    asyncio.run(scenario())


def test_battery_energy_interpolates_only_complete_hourly_brackets():
    """Fractional-hour local day edges require a known nondecreasing counter on both sides."""
    from custom_components.open_energy_planner.settlement import _daily_energy_delta

    hour = 3600
    rows = {
        0: {"sum": 10, "state": 10},
        hour: {"sum": 14, "state": 14},
        24 * hour: {"sum": 20, "state": 20},
        25 * hour: {"sum": 28, "state": 28},
    }
    start, end = hour // 2, 24 * hour + hour // 2
    assert _daily_energy_delta(rows, start, end) == 12
    rows.pop(25 * hour)
    assert _daily_energy_delta(rows, start, end) is None
