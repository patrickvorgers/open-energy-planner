"""Native Recorder row limits, original state semantics and physically retained executor admission."""

import asyncio
import json
import logging
from copy import deepcopy
from datetime import datetime, timedelta
from functools import partial
from threading import Event
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant", reason="Native Recorder proof runs in the pinned HA image")

from aiohttp import ClientSession
from homeassistant.components.recorder import get_instance
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import State
from homeassistant.util import dt as dt_util
from sqlalchemy.exc import OperationalError

from custom_components.open_energy_planner import (
    appliance_history,
    appliance_live,
    appliance_raw_history,
)
from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.cycles.raw import analyze
from tests.app.appliance.raw_support import dense_raw_trace, raw_captures
from tests.app.appliance.support import ENTITY, POWER
from tests.custom_component.support.chain import TOKEN, configure_energy, running_chain


def test_identical_native_state_reports_refresh_last_reported_without_changing_last_updated():
    """Native HA identical reports remain fresh despite Recorder retaining the old unchanged state time."""

    async def scenario():
        """Use actual HA state reporting and Recorder capture without force_update or invented changed values."""
        async with running_chain(
            live=True, recorder=True, fixture_devices=False, peer_gateway=True
        ) as (hass, _entry, _url, _extra):
            attributes = {
                "unit_of_measurement": "W",
                "device_class": "power",
                "state_class": "measurement",
            }
            hass.states.async_set(POWER, "383", attributes)
            hass.states.async_set(
                ENTITY,
                "10",
                {
                    "unit_of_measurement": "kWh",
                    "device_class": "energy",
                    "state_class": "total_increasing",
                },
            )
            first = hass.states.get(POWER)
            first_reported = first.last_reported
            await hass.async_block_till_done()
            hass.states.async_set(POWER, "383", attributes)
            second = hass.states.get(POWER)
            assert second.last_changed == first.last_changed
            assert second.last_updated == first.last_updated
            assert second.last_reported > first_reported
            await hass.async_block_till_done()
            await get_instance(hass).async_block_till_done()
            coordinator = SimpleNamespace(
                hass=hass,
                closed=False,
                appliance_raw_history_future=None,
                appliance_observer_session="native-identical-reports",
            )
            body = await appliance_raw_history.capture(coordinator, ENTITY, POWER, False)
            assert body["observer_session"] == "native-identical-reports"
            assert body["power_reported_at"] == second.last_reported.isoformat()
            assert body["power_states"][-1]["at"] == first.last_updated.isoformat()
            assert body["power_states"][-1]["state"] == "383"

    asyncio.run(scenario())


def _native_cycle_states(identity, points, offset):
    """Build original native Recorder states with the fixture's mixed units and timestamps."""
    energy = identity == ENTITY
    device_attributes = {
        "device_class": "energy" if energy else "power",
        "state_class": "total_increasing" if energy else "measurement",
    }
    rows = []
    for point in points:
        at = instant(point["at"]) + offset
        value, unit = point["state"], point["unit"]
        if energy:
            value, unit = str(float(value) * 1000), "Wh"
        elif value == "3000":
            value, unit = "3", "kW"
        rows.append(
            State(
                identity,
                value,
                {**device_attributes, "unit_of_measurement": unit},
                last_updated=at,
                last_changed=at,
            )
        )
    if not energy:
        at = rows[0].last_updated + timedelta(seconds=100.5)
        rows.insert(
            1,
            State(
                identity,
                "0",
                {"unit_of_measurement": "kW"},
                last_updated=at,
                last_changed=rows[0].last_changed,
            ),
        )
    return rows


async def _write_native_cycle(hass):
    """Populate actual Recorder with synthetic original readings and independent units."""
    fixture = dense_raw_trace()
    cycle_start = instant(fixture["end"]) - timedelta(hours=1)
    fixture["power_states"].extend(
        {
            "at": (cycle_start + timedelta(seconds=index)).isoformat(),
            "state": "1000",
            "unit": "W",
        }
        for index in range(1, 143)
    )
    fixture["power_states"].sort(key=lambda row: row["at"])
    offset = dt_util.utcnow() - instant(fixture["end"]) - timedelta(seconds=2)
    original = {}
    for identity, field in ((ENTITY, "energy_states"), (POWER, "power_states")):
        rows = _native_cycle_states(identity, fixture[field], offset)
        previous = None
        for state in rows:
            hass.bus.async_fire(
                EVENT_STATE_CHANGED,
                {"entity_id": identity, "old_state": previous, "new_state": state},
            )
            previous = state
        original[identity] = rows
        hass.states.async_set(identity, rows[-1].state, rows[-1].attributes, force_update=True)
    await hass.async_block_till_done()
    await get_instance(hass).async_block_till_done()
    return original


async def _configure_raw_energy(hass, entry, app_url):
    """Link the measured pair in real Energy settings and admit it through the app."""
    from homeassistant.components.energy.data import async_get_manager

    from custom_components.open_energy_planner.catalogue import setup_catalogue

    hass.states.async_set(
        "sensor.raw_grid_power",
        0,
        {"unit_of_measurement": "W", "device_class": "power", "state_class": "measurement"},
    )
    hass.states.async_set(
        "sensor.raw_grid_import",
        100,
        {
            "unit_of_measurement": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
        },
    )
    await configure_energy(
        hass,
        entry,
        [
            {
                "type": "grid",
                "stat_energy_from": "sensor.raw_grid_import",
                "stat_rate": "sensor.raw_grid_power",
            }
        ],
    )
    manager = await async_get_manager(hass)
    await manager.async_update(
        {"device_consumption": [{"stat_consumption": ENTITY, "stat_rate": POWER}]}
    )
    client = entry.runtime_data.client
    await client.request("POST", "/v1/ha/catalogue", await setup_catalogue(hass))
    consumers = await client.request("GET", "/v1/consumers")
    async with (
        ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as session,
        session.put(
            app_url + "/v1/consumers",
            json={
                "expected_version": consumers["version"],
                "selected": [{"entity_id": ENTITY, "weather_sensitive": False}],
            },
        ) as saved,
    ):
        assert saved.status == 200
    return client


async def _publish_native_frames(client, body, monkeypatch):
    """Send real captured state evidence through the authenticated peer and admission clock."""
    from open_energy_planner.appliances.cycles import api as api_module

    clock = [instant(body["end"])]

    class CaptureClock(datetime):
        """Deliver each genuinely captured fixture at its simulated app admission time."""

        @classmethod
        def now(cls, tz=None):
            """Advance HTTP admission without waiting for the entire physical cycle."""
            return clock[0].astimezone(tz)

    monkeypatch.setattr(api_module, "datetime", CaptureClock)
    frames = list(raw_captures(body))
    for frame in frames:
        clock[0] = instant(frame["end"])
        await client.request("POST", "/v1/appliances/raw_history", frame)
    response = await client.request("POST", "/v1/appliances/raw_history", body)
    return response, frames


async def _assert_learned_native_detail(client, response):
    """Require the original measured geometry in the detailed selected-device response."""
    [projected] = response["appliances"]["devices"]
    assert "profile" in projected, {
        key: projected.get(key) for key in ("report_coverage", "raw_history")
    }
    assert len(projected["profile"]["phase_durations_seconds"]) == 145
    assert projected["profile"]["phase_durations_seconds"][-2:] == pytest.approx([20, 1179.7])
    assert projected["raw_history"]["status"] == "complete"
    assert "power_curve" not in projected["raw_history"]
    detail = await client.request("GET", "/v1/appliances?raw_entity=" + ENTITY)
    assert len(detail["devices"]) == 1
    assert detail["devices"][0]["entity_id"] == ENTITY
    assert detail["devices"][0]["power_entity"] == POWER
    assert (
        max(row["power_w"] or 0 for row in detail["devices"][0]["raw_history"]["power_curve"])
        == 3000
    )
    return projected


async def _freeze_task_after_native_capture(entry, client, app_url):
    """Verify HA projects the accepted task with the learned measured profile."""
    from custom_components.open_energy_planner.appliances import receive

    native_coordinator = entry.runtime_data
    native_coordinator.consumer_forecasts = await client.request("GET", "/v1/consumers")
    receive(native_coordinator, await client.request("GET", "/v1/appliances"))
    async with (
        ClientSession(headers={"Authorization": "Bearer " + TOKEN}) as session,
        session.post(
            app_url + "/v1/appliances/device", json={"entity_id": ENTITY, "shiftable": True}
        ) as configured,
    ):
        assert configured.status == 200
    now = dt_util.utcnow()
    await client.request(
        "POST",
        "/v1/appliances/tasks",
        {
            "entity_id": ENTITY,
            "request_id": "raw-peer-frozen",
            "ready_at": now.isoformat(),
            "deadline": (now + timedelta(hours=4)).isoformat(),
        },
    )
    receive(native_coordinator, await client.request("GET", "/v1/appliances"))
    [received] = native_coordinator.appliances["devices"]
    assert len(received["profile"]["power_w"]) == 145
    assert received["task"]["profile"] == received["profile"]
    return received["task"]


def _read_recorder_archive(root, started_at):
    """Decode the persisted cycle record and its original captured frame from fixture storage."""
    from contextlib import closing
    from sqlite3 import connect

    from open_energy_planner.storage.adapters.payloads import unpack_binary_payload

    database = (root / "app" / "archive.sqlite3").as_uri() + "?mode=ro"
    with closing(connect(database, uri=True)) as connection:
        records = [
            json.loads(unpack_binary_payload(encoding, payload))
            for encoding, payload in connection.execute(
                "SELECT encoding, payload FROM oep_documents WHERE namespace=? AND name LIKE ?",
                ("planning", "appliance-raw-%"),
            )
        ]
        [record] = [
            item
            for item in records
            if item["entity_id"] == ENTITY
            and item["started_at"] == started_at
            and item["training_usable"]
        ]
        encoding, payload = connection.execute(
            "SELECT encoding, payload FROM oep_documents WHERE namespace=? AND name=?",
            ("planning", record["history_ref"]),
        ).fetchone()
    return record, json.loads(unpack_binary_payload(encoding, payload))


async def _assert_native_replay(client, body, read_archive, accepted, expected_frame):
    """Require stable original evidence and accepted control inputs after a duplicate upload."""
    projected, task = accepted
    archived, frame = await asyncio.to_thread(read_archive)
    assert archived["power_entity"] == POWER
    assert archived["quality"] == "recorder_state"
    assert frame["end"] == expected_frame["end"]
    for field in ("power_states", "energy_states"):
        assert frame[field] == expected_frame[field]
    replay = await client.request("POST", "/v1/appliances/raw_history", body)
    [replayed] = replay["appliances"]["devices"]
    assert replayed["profile"] == projected["profile"]
    assert replayed["raw_history"]["curve_revision"] == projected["raw_history"]["curve_revision"]
    assert replayed["task"] == task
    assert await asyncio.to_thread(read_archive) == (archived, frame)


def test_native_recorder_retains_original_times_unit_changes_and_explicit_limited_tail(monkeypatch):
    """The native capture, accepted archive, replay and HA task retain the same measured source."""

    async def scenario():
        """Exercise the actual Recorder and pinned write, then re-read the accepted cycle."""
        async with running_chain(
            live=True, recorder=True, fixture_devices=False, peer_gateway=True
        ) as (hass, entry, app_url, root):
            original = await _write_native_cycle(hass)
            coordinator = SimpleNamespace(
                hass=hass,
                closed=False,
                appliance_raw_history_future=None,
                appliance_observer_session="native-fixture",
            )
            body = await appliance_raw_history.capture(coordinator, ENTITY, POWER, True)
            assert body is not None
            assert 256 * 1024 < len(json.dumps(body).encode()) < 512 * 1024
            actual = body["power_states"]
            assert actual[0]["at"] == original[POWER][0].last_updated.isoformat()
            assert any(row["unit"] == "kW" and row["state"] == "0" for row in actual)
            [cycle] = analyze(body)["cycles"]
            assert len(cycle["profile"].power_w) == 145
            assert max(cycle["profile"].power_w) == 3000
            assert cycle["profile"].energy_kwh == pytest.approx(23 / 45)
            assert not body["limited"]
            client = await _configure_raw_energy(hass, entry, app_url)
            response, frames = await _publish_native_frames(client, body, monkeypatch)
            projected = await _assert_learned_native_detail(client, response)
            task = await _freeze_task_after_native_capture(entry, client, app_url)
            read_archive = partial(_read_recorder_archive, root, cycle["started_at"])
            quiet_until = instant(cycle["completed_at"]) + timedelta(minutes=30)
            first_admissible = next(
                frame for frame in frames if instant(frame["end"]) >= quiet_until
            )
            await _assert_native_replay(
                client, body, read_archive, (projected, task), first_admissible
            )
            monkeypatch.setattr(appliance_raw_history, "MAX_RAW_STATES", 3)
            limited = await appliance_raw_history.capture(coordinator, ENTITY, POWER, True)
            assert limited["limited"] is True
            assert len(limited["power_states"]) <= 4
            assert not analyze(limited)["cycles"]

    asyncio.run(scenario())


def test_ha_sensors_preserve_irregular_duration_energy_and_reject_invalid_durations():
    """Native read-only sensor calculations share the app's exact seconds and kWh contract."""
    from custom_components.open_energy_planner.appliances import profile_duration, profile_energy

    value = {"power_w": [1000, 3000, 1000], "phase_durations_seconds": [600.3, 20, 1179.7]}
    assert profile_duration(value) == pytest.approx(1800)
    assert profile_energy(value) == pytest.approx(23 / 45)
    for invalid in ([600.3, -20, 1179.7], [600.3, 20], [600.3, float("nan"), 1179.7]):
        with pytest.raises(ValueError):
            profile_duration({**value, "phase_durations_seconds": invalid})


@pytest.mark.parametrize("long_gap", [False, True])
def test_completed_cycle_capture_falls_back_only_when_state_coverage_is_incomplete(
    monkeypatch, long_gap
):
    """Select fine Recorder statistics only if normalized states cannot cover the complete cycle."""
    from custom_components.open_energy_planner import appliances

    async def scenario():
        """Use the real Recorder executor with controlled native state and statistic rows."""
        async with running_chain(recorder=True, fixture_devices=False) as (hass, _, _, _):
            start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
            end = start + timedelta(minutes=20)
            points = [(start - timedelta(minutes=1), "10000"), (end, "10400")]
            if not long_gap:
                points.append((start + timedelta(minutes=15), "10300"))

            def retained_states(*_args, **_kwargs):
                """Supply a carry-in state and a complete or sparse trace in Wh."""
                return {
                    ENTITY: [
                        State(ENTITY, energy, {"unit_of_measurement": "Wh"}, last_updated=stamp)
                        for stamp, energy in points
                    ]
                }

            def fine_statistics(_hass, first, last, entities, period, units, types):
                """Expose three five-minute statistics in kWh, including a missing state."""
                assert long_gap
                assert (first, last, entities, period, units, types) == (
                    start - timedelta(minutes=5),
                    end,
                    {ENTITY},
                    "5minute",
                    {"energy": "kWh"},
                    {"state"},
                )
                return {
                    ENTITY: [
                        {"start": first.timestamp(), "state": 10},
                        {"start": start.timestamp(), "state": None},
                        {"start": (end - timedelta(minutes=5)).timestamp(), "state": 10.4},
                    ]
                }

            monkeypatch.setattr(appliances, "get_significant_states", retained_states)
            monkeypatch.setattr(appliances, "statistics_during_period", fine_statistics)
            captured, synthetic = await appliances._completed_cycle_evidence(
                hass, ENTITY, {"started_at": start.isoformat(), "completed_at": end.isoformat()}
            )
            expected = [(start, 10), (end, 10.4)]
            if not long_gap:
                expected.insert(1, (start + timedelta(minutes=15), 10.3))
            assert [row["at"] for row in captured] == [stamp.isoformat() for stamp, _ in expected]
            assert [row["kwh"] for row in captured] == pytest.approx([kwh for _, kwh in expected])
            assert not synthetic

    asyncio.run(scenario())


def test_raw_capture_retains_only_the_latest_carry_in_and_in_window_states(monkeypatch):
    """Keep the original carry-in timestamp and reject both future rows and unmatched freshness."""

    async def scenario():
        """Pass a deliberately unsorted bounded tail through the native Recorder executor."""
        async with running_chain(recorder=True, fixture_devices=False) as (hass, _, _, _):
            now = dt_util.utcnow()
            times = [now + timedelta(hours=offset) for offset in (1, -24, -1, -15)]
            rows = [
                State(POWER, str(index), {"unit_of_measurement": "W"}, last_updated=stamp)
                for index, stamp in enumerate(times)
            ]
            calls = []

            def bounded(_hass, count, identity):
                """Return distinct original rows for the power meter and no energy observations."""
                calls.append((count, identity))
                return {POWER: rows} if identity == POWER else {}

            monkeypatch.setattr(appliance_raw_history, "get_last_state_changes", bounded)
            hass.states.async_set(POWER, "2", {"unit_of_measurement": "kW"})
            coordinator = SimpleNamespace(
                hass=hass, closed=False, appliance_observer_session="native-fixture"
            )
            body = await appliance_raw_history.capture(coordinator, ENTITY, POWER, False)

            assert body["energy_states"] == []
            assert body["energy_reported_at"] is None
            assert body["power_states"] == [
                {"at": times[index].isoformat(), "state": str(index), "unit": "W"}
                for index in (3, 2)
            ]
            assert body["power_reported_at"] is None
            assert body["limited"] is False
            assert calls == [
                (appliance_raw_history.MAX_RAW_STATES + 1, key) for key in (ENTITY, POWER)
            ]

    asyncio.run(scenario())


def test_collector_drops_a_row_bounded_frame_above_512_kib(monkeypatch):
    """Even an admitted N+1 native tail must be discarded when its original values exceed the byte budget."""

    async def scenario():
        """Use the native executor lifecycle with maximal synthetic state values and independently measured bytes."""
        async with running_chain(live=True, recorder=True, fixture_devices=False) as (
            hass,
            _,
            _,
            _,
        ):
            first = dt_util.utcnow().replace(microsecond=123456) - timedelta(hours=2)
            originals = {}
            for identity, value, unit in (
                (ENTITY, "10." + "0" * 61, "kWh"),
                (POWER, "0." + "0" * 62, "W"),
            ):
                originals[identity] = [
                    State(
                        identity,
                        value,
                        {"unit_of_measurement": unit},
                        last_updated=first + timedelta(seconds=index),
                    )
                    for index in range(2049)
                ]
            native_bytes = sum(
                len(
                    json.dumps(
                        [
                            {
                                "at": state.last_updated.isoformat(),
                                "state": state.state,
                                "unit": state.attributes["unit_of_measurement"],
                            }
                            for state in rows
                        ]
                    ).encode()
                )
                for rows in originals.values()
            )
            assert native_bytes > 512 * 1024
            calls = []

            def bounded(_hass, count, identity):
                """Return a bounded native tail without changing the production byte admission constant."""
                assert count == 2049
                calls.append(identity)
                return {identity: originals[identity]}

            monkeypatch.setattr(appliance_raw_history, "get_last_state_changes", bounded)
            coordinator = SimpleNamespace(
                hass=hass,
                closed=False,
                appliance_raw_history_future=None,
                appliance_observer_session="native-fixture",
            )
            assert await appliance_raw_history.capture(coordinator, ENTITY, POWER, True) is None
            assert calls == [ENTITY, POWER]
            assert coordinator.appliance_raw_history_future.done()

    asyncio.run(scenario())


@pytest.mark.parametrize("paired_at_boundary", [False, True])
def test_history_discovery_requires_paired_coverage_before_hourly_target(
    monkeypatch, paired_at_boundary
):
    """Do not admit an older scan without paired data strictly before its target."""
    now = datetime.fromisoformat("2026-11-29T12:15:00+00:00")
    target = datetime.fromisoformat("2026-11-29T11:00:00+00:00")
    statuses = []

    async def capture(hass, pair, window, *, timeout_seconds):
        """Provide only unpaired history or one paired observation at the excluded boundary."""
        assert (pair, window.end, window.period) == ((ENTITY, POWER), target, "day")
        return [
            {
                "at": (target if paired_at_boundary else target - timedelta(days=1)).isoformat(),
                "power_w": 100,
                "kwh": 2 if paired_at_boundary else None,
            }
        ]

    async def request(method, path, body):
        """Collect source-bound status transitions before any historical transfer."""
        assert (method, path) == ("POST", "/v1/appliances/history_scan")
        assert (body["entity_id"], body["power_entity"]) == (ENTITY, POWER)
        statuses.append((body["phase"], body["resolution"]))
        return {}

    monkeypatch.setattr(appliance_history, "capture_range", capture)
    coordinator = SimpleNamespace(hass=None, client=SimpleNamespace(request=request), closed=False)

    source = appliance_history.HistorySource((ENTITY, POWER), False, now.replace(minute=0))
    assert asyncio.run(appliance_history.historical(coordinator, {}, source)) is False
    assert statuses == [("discovering", "hour"), ("unavailable", "hour")]


def test_recorder_sql_failure_keeps_statistics_scan_and_next_appliance(monkeypatch, caplog):
    """An actual Recorder executor SQL failure stays local to raw capture and never leaks its private values."""
    caplog.set_level(
        logging.DEBUG, logger="custom_components.open_energy_planner.appliance_raw_history"
    )

    async def scenario():
        """Run the real worker and Recorder executor with one failing native raw query among two appliances."""
        async with running_chain(live=True, recorder=True, fixture_devices=False) as (
            hass,
            _,
            _,
            _,
        ):
            other = "sensor.next_energy"
            charging = "sensor.charging_energy"
            stale = "sensor.stale_energy"
            deferred = "sensor.deferred_energy"
            selected = (ENTITY, charging, stale, deferred, other)
            steps, raw_reads = [], []
            native = appliance_raw_history.get_last_state_changes

            def failing(hass, count, identity):
                """Raise the SQL adapter's genuine exception type from inside the physical executor."""
                raw_reads.append(identity)
                if identity != POWER:
                    steps.append((identity, "raw"))
                if identity == ENTITY:
                    raise OperationalError(
                        "private-sql-sentinel", {}, RuntimeError("private-driver-sentinel")
                    )
                return native(hass, count, identity)

            async def request(method, path, body=None):
                """Supply selected source ownership and retain each real worker upload for fairness assertions."""
                if path.startswith("/v1/consumers"):
                    return {
                        "charging_meters": [charging],
                        "options": [
                            {"entity_id": entity, "power_entity": POWER} for entity in selected
                        ],
                        "selected": [{"entity_id": entity} for entity in selected],
                    }
                if path == "/v1/appliances":
                    return {"devices": [{"entity_id": stale, "power_entity": "sensor.old_power"}]}
                if path == "/v1/appliances/history":
                    steps.append((body["entity_id"], body["resolution"]))
                return {}

            async def historical(coordinator, _device, source, *, daily=False):
                """Observe that raw degradation cannot bypass the existing bounded statistical scan owner."""
                entity, _ = source.pair
                steps.append((entity, "historical"))
                if entity == ENTITY:
                    coordinator.appliance_history_attempts[(deferred, POWER)] = (
                        dt_util.utcnow() + timedelta(minutes=15)
                    )
                return False

            monkeypatch.setattr(appliance_raw_history, "get_last_state_changes", failing)
            monkeypatch.setattr(appliance_history, "historical", historical)
            coordinator = SimpleNamespace(
                hass=hass,
                closed=False,
                client=SimpleNamespace(request=request),
                appliance_history_attempts={},
                appliance_raw_history_future=None,
                appliance_observer_session="native-fixture",
            )
            reports = appliance_live.ApplianceLiveReports(coordinator)
            reports._bind({(ENTITY, POWER), (other, POWER)})
            await reports._recover([reports.sources[(entity, POWER)] for entity in (ENTITY, other)])
            retrying = reports.sources[(ENTITY, POWER)]
            assert retrying.recover and retrying.recovery_after > dt_util.utcnow()
            assert not reports.sources[(other, POWER)].recover
            await reports.close()
            assert steps == [(ENTITY, "raw"), (other, "raw")]
            steps.clear()
            await appliance_history.process(coordinator)
            assert steps == [
                (entity, phase)
                for entity in (ENTITY, other)
                for phase in ("hour", "5minute", "historical")
            ]
            assert raw_reads == [ENTITY, other, POWER]
            assert (charging, POWER) not in coordinator.appliance_history_attempts
            assert (stale, POWER) not in coordinator.appliance_history_attempts
            assert "private-sql-sentinel" not in caplog.text
            assert "private-driver-sentinel" not in caplog.text

    asyncio.run(scenario())


def _receiver_shape(row, target):
    """Select the native profile affected by the simulated malformed response."""
    return row["profile"] if target == "learned" else row["task"]["profile"]


def _assert_bad_receiver_edits_are_atomic(coordinator, row, target, profile_issue):
    """Require all rejected response shapes to preserve the preceding HA projection."""
    from custom_components.open_energy_planner.appliances import receive

    previous = deepcopy(coordinator.appliances)
    for bad, issue in ((-1, profile_issue), (float("nan"), None), (True, profile_issue)):
        invalid = deepcopy(row)
        _receiver_shape(invalid, target)["power_w"][0] = bad
        with pytest.raises(ValueError, match=issue):
            receive(coordinator, {"devices": [invalid]})
        assert coordinator.appliances == previous
    invalid = deepcopy(row)
    _receiver_shape(invalid, target)["phase_seconds"] = 60
    with pytest.raises(ValueError, match="Invalid cycle phase duration"):
        receive(coordinator, {"devices": [invalid]})
    assert coordinator.appliances == previous


@pytest.mark.parametrize("target", ["learned", "frozen"])
@pytest.mark.parametrize(
    "count,irregular,accepted",
    [(145, True, True), (2048, True, True), (2049, True, False), (145, False, False)],
)
def test_native_receiver_applies_profile_specific_phase_limits(target, count, irregular, accepted):
    """Both learned and accepted task profiles admit irregular traces while retaining legacy and per-profile bounds."""
    from custom_components.open_energy_planner.appliances import profile_energy, receive

    async def scenario():
        """Exercise the actual native receiver and verify failed admission is atomic."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            value = {"power_w": [1000] * count}
            if irregular:
                value["phase_durations_seconds"] = [1] * (count - 1) + [max(1, 1801 - count)]
            row = {"entity_id": ENTITY, "shiftable": True}
            if target == "learned":
                row["profile"] = value
            else:
                row["task"] = {
                    "id": "accepted",
                    "status": "pending",
                    "deadline": (dt_util.utcnow() + timedelta(hours=4)).isoformat(),
                    "profile": value,
                    "attempt": None,
                }
            coordinator = SimpleNamespace(
                hass=hass,
                entry=entry,
                consumer_forecasts={"options": [{"entity_id": ENTITY}]},
                appliances={},
            )
            profile_issue = (
                "Invalid average cycle profile"
                if target == "learned"
                else "Invalid accepted cycle profile"
            )
            if not accepted:
                with pytest.raises(ValueError, match=profile_issue):
                    receive(coordinator, {"devices": [row]})
                assert coordinator.appliances == {}
                return
            receive(coordinator, {"devices": [row]})
            assert coordinator.appliances["devices"] == [row]
            assert profile_energy(value) == pytest.approx(0.5 if count == 145 else 128 / 225)
            _assert_bad_receiver_edits_are_atomic(coordinator, row, target, profile_issue)

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_timed_out_or_cancelled_raw_reader_keeps_underlying_recorder_work_admitted_once(
    monkeypatch, cancel
):
    """Awaiter completion cannot queue another native SQL read before the first physical query ends."""

    async def scenario():
        """Block a real Recorder executor call, exercise worker retry, then release and prove later recovery."""
        async with running_chain(recorder=True, fixture_devices=False) as (_, entry, _, _):
            entered, release, calls = Event(), Event(), []
            native = appliance_raw_history.get_last_state_changes

            def blocked(*arguments):
                """Hold the actual native read in its executor rather than merely holding its async awaiter."""
                calls.append(arguments[2])
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("Synthetic blocked Recorder read")
                return native(*arguments)

            monkeypatch.setattr(appliance_raw_history, "get_last_state_changes", blocked)
            monkeypatch.setattr(
                appliance_raw_history, "RAW_QUERY_TIMEOUT_SECONDS", 0.01 if not cancel else 5
            )
            coordinator = entry.runtime_data
            if coordinator.appliance_history_task:
                await coordinator.appliance_history_task
            coordinator.appliance_history_task = None
            reader = asyncio.create_task(
                appliance_raw_history.capture(coordinator, ENTITY, POWER, True)
            )
            assert await asyncio.to_thread(entered.wait, 2)
            if cancel:
                reader.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await reader
            else:
                assert await reader is None
            physical = coordinator.appliance_raw_history_future
            assert not physical.done()

            async def retry(_coordinator):
                """Use the existing cancellable history worker admission for another refresh pass."""
                assert (
                    await appliance_raw_history.capture(_coordinator, ENTITY, POWER, True) is None
                )

            monkeypatch.setattr(appliance_history, "process", retry)
            for _ in range(3):
                await appliance_history.synchronize(coordinator)
                await coordinator.appliance_history_task
            assert calls == [ENTITY]
            if cancel:
                await coordinator.close()
            release.set()
            await asyncio.wait_for(asyncio.shield(physical), 3)
            assert len(calls) == 2
            if cancel:
                assert await appliance_raw_history.capture(coordinator, ENTITY, POWER, True) is None
                assert len(calls) == 2
            else:
                monkeypatch.setattr(appliance_raw_history, "RAW_QUERY_TIMEOUT_SECONDS", 3)
                assert (
                    await appliance_raw_history.capture(coordinator, ENTITY, POWER, True)
                    is not None
                )
                assert len(calls) == 4

    asyncio.run(scenario())


@pytest.mark.parametrize("pause_after", [0, 1])
def test_initial_history_scan_defers_pending_sources_while_planning(monkeypatch, pause_after):
    """Allow an in-flight source to finish and resume the remaining source on the next pass."""

    async def scenario():
        """Exercise the normal HA scan owner with deterministic source admissions."""
        other = "sensor.second_energy"
        selected = (ENTITY, other)
        processed = []
        paused = True

        async def request(method, path, body=None):
            """Provide selected sources and the active planning gate without Recorder I/O."""
            if path.startswith("/v1/consumers"):
                return {
                    "options": [{"entity_id": value, "power_entity": POWER} for value in selected],
                    "selected": [{"entity_id": value} for value in selected],
                }
            if path == "/v1/appliances/learning_round":
                return {"accepted": True}
            assert path == "/v1/appliances"
            return {"devices": [], "background_paused": paused and len(processed) >= pause_after}

        async def refresh(coordinator, key, device, now):
            """Complete precisely one source and set its normal next refresh deadline."""
            processed.append(key[0])
            coordinator.appliance_history_attempts[key] = now + timedelta(minutes=5)
            return "completed"

        monkeypatch.setattr(appliance_history, "_refresh_source", refresh)
        coordinator = SimpleNamespace(
            closed=False, client=SimpleNamespace(request=request), appliance_history_attempts={}
        )
        await appliance_history.process(coordinator)
        assert processed == list(selected[:pause_after])
        paused = False
        await appliance_history.process(coordinator)
        assert processed == list(selected)

    asyncio.run(scenario())


def test_live_event_upload_does_not_wait_for_three_device_learning_round(monkeypatch):
    """Three selected pairs share a daily round while a real HA state change bypasses its Recorder wait."""

    async def scenario():
        async with running_chain(live=True, recorder=True, fixture_devices=False) as (
            hass,
            _,
            _,
            _,
        ):
            names = ("washer", "dryer", "dishwasher")
            pairs = [(f"sensor.{name}_energy", f"sensor.{name}_power") for name in names]
            started, release = asyncio.Event(), asyncio.Event()
            reported, reads, summaries, recoveries = [], [], [], []
            now = dt_util.utcnow()
            rows = [
                {
                    "entity_id": entity,
                    "power_entity": power,
                    "daily_learning": {
                        "power_entity": power,
                        "300": (now - timedelta(days=1, minutes=5)).isoformat(),
                        "3600": (now - timedelta(days=1, hours=1)).isoformat(),
                    },
                }
                for entity, power in pairs
            ]

            async def request(method, path, body=None):
                """Expose the actual routes used by the two producers without a product token."""
                if path == "/v1/consumers?view=settings":
                    return {"options": rows, "selected": rows}
                if path == "/v1/appliances":
                    return {"devices": rows}
                if path == "/v1/appliances/raw_history":
                    reported.append(body)
                if path == "/v1/appliances/learning_round":
                    summaries.append(body)
                    if len(summaries) == 1:
                        raise OSError("Synthetic lost learning receipt")
                return {}

            native_capture = appliance_history.capture_range

            def failing_metadata(_hass, *, statistic_ids):
                """Raise the storage exception produced by the native Recorder query."""
                assert statistic_ids == set(pairs[1])
                raise OperationalError("read synthetic appliance statistics", {}, OSError())

            monkeypatch.setattr(appliance_history, "get_metadata", failing_metadata)

            async def range_read(_hass, pair, window):
                """Block one Recorder lane, fail the next, then record the third."""
                reads.append((pair, window))
                if pair == pairs[0]:
                    started.set()
                    await release.wait()
                if pair == pairs[1]:
                    return await native_capture(_hass, pair, window)
                return []

            async def lookup(_coordinator, _device, _source, *, daily=False):
                """Leave retained historical checkpoints to the separate Recorder fixtures."""
                assert daily
                return False

            coordinator = SimpleNamespace(
                hass=hass,
                closed=False,
                client=SimpleNamespace(request=request),
                appliance_history_attempts={},
                appliance_observer_session="daily-round-example",
            )
            monkeypatch.setattr(appliance_history, "capture_range", range_read)
            monkeypatch.setattr(appliance_history, "historical", lookup)

            async def recover(_coordinator, entity, power, synthetic):
                """Count bounded recoveries independently of the ordinary state-driven uploader."""
                recoveries.append((entity, power))
                return {"limited": False, "energy_states": [], "power_states": []}

            monkeypatch.setattr(appliance_live, "capture", recover)
            reports = appliance_live.ApplianceLiveReports(coordinator)
            await reports.sync()
            await reports.recovery_task
            assert set(recoveries) == set(pairs)
            reports.debounce.cancel()
            reports.debounce = None
            reports.pending.clear()
            task = asyncio.create_task(appliance_history.process(coordinator))
            try:
                await asyncio.wait_for(started.wait(), 2)
                entity, power = pairs[2]
                hass.states.async_set(entity, "2", {"unit_of_measurement": "kWh"})
                hass.states.async_set(power, "1200", {"unit_of_measurement": "W"})
                await hass.async_block_till_done()
                assert reports.debounce is not None
                reports.debounce.cancel()
                reports._send_pending()
                await asyncio.wait_for(reports.upload_task, 2)
                assert [body["entity_id"] for body in reported] == [entity]
                assert reported[0]["power_states"][-1]["state"] == "1200"
                assert reported[0]["observation_only"] is True
                assert not task.done() and len(reads) == 1
                hass.states.async_set(power, "unavailable", {"unit_of_measurement": "W"})
                hass.states.async_set(power, "1100", {"unit_of_measurement": "W"})
                await hass.async_block_till_done()
                assert reports.sources[pairs[2]].recover
                await reports.sync()
                await reports.recovery_task
                assert recoveries.count(pairs[2]) == 2
                assert all(recoveries.count(pair) == 1 for pair in pairs[:2])
            finally:
                release.set()
                await task
                await reports.close()
            assert len(reads) == 6
            assert all(window.end - window.start < timedelta(days=3) for _, window in reads)
            assert summaries[0]["results"] == {
                pairs[0][0]: "skipped",
                pairs[1][0]: "failed",
                pairs[2][0]: "skipped",
            }
            await appliance_history.process(coordinator)
            assert summaries == [summaries[0], summaries[0]]
            assert len(reads) == 6

    asyncio.run(scenario())


def test_failed_backfill_is_eligible_without_rereading_daily_windows():
    """Keep durable history failures eligible after restart without repeating recent work."""
    now = datetime.fromisoformat("2027-01-01T10:00:00+00:00")
    pair = {"entity_id": ENTITY, "power_entity": POWER}
    device = {
        **pair,
        "daily_learning": {"300": now.isoformat(), "3600": now.isoformat()},
        "history_import": {"phase": "completed"},
        "fine_import": {"phase": "failed"},
    }
    consumers = {"options": [pair], "selected": [pair]}
    coordinator = SimpleNamespace(closed=False, appliance_history_attempts={})
    assert not appliance_history._daily_windows(device, now)
    assert list(
        appliance_history._due_sources(coordinator, consumers, {"devices": [device]}, now)
    ) == [((ENTITY, POWER), device)]


@pytest.mark.parametrize("hour_failed", [False, True])
def test_daily_fine_scan_advances_older_cursor_after_forward_catchup(monkeypatch, hour_failed):
    """Run one round through the native adapter and the app's two real scan cursors."""
    from tests.custom_component.integration.history import recorder_appliance_evidence as fixtures

    async def scenario():
        async with running_chain(live=True, recorder=True, fixture_devices=False) as (
            hass,
            entry,
            _url,
            _root,
        ):
            entity, power = "sensor.backfill_energy", "sensor.backfill_power"
            pair = (entity, power)
            coordinator = entry.runtime_data
            await fixtures.configure_hourly_washer(hass, entry, entity, power)
            await fixtures.select_hourly_washer(hass, coordinator, entity, power)
            now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            previous_end = now - timedelta(days=1, hours=1)
            start = previous_end - timedelta(days=14)
            for resolution in ("hour", "5minute"):
                await appliance_history._report_history_scan(
                    coordinator.client,
                    pair,
                    "processing",
                    start=start.isoformat(),
                    end=previous_end.isoformat(),
                    resolution=resolution,
                )
            reads = []

            async def read(_hass, _pair, window):
                reads.append(window.period)
                if hour_failed and window.period == "hour":
                    raise TimeoutError("Synthetic hourly batch timeout")
                return []

            monkeypatch.setattr(appliance_history, "capture_range", read)
            [device] = (await coordinator.client.request("GET", "/v1/appliances"))["devices"]
            work = appliance_history.historical(
                coordinator, device, appliance_history.HistorySource(pair, False, now), daily=True
            )
            result = await appliance_history._learning_step(work)
            assert (result is None) is hour_failed
            [updated] = (await coordinator.client.request("GET", "/v1/appliances"))["devices"]
            fine = updated["fine_import"]
            assert reads == ["hour", "5minute", "5minute"]
            if hour_failed:
                assert updated["history_import"]["phase"] == "failed"
            assert instant(fine["forward_cursor"]) == now - timedelta(hours=1)
            assert instant(fine["cursor"]) == previous_end - timedelta(days=7)

    asyncio.run(scenario())


def test_completed_source_survives_inter_source_status_error(monkeypatch):
    """Keep the original partial result from a failed round for the next delivery."""
    pair = {"entity_id": ENTITY, "power_entity": POWER}
    second = {"entity_id": "sensor.second_energy", "power_entity": POWER}
    reports = []
    status_reads = 0

    async def request(_method, path, body=None):
        nonlocal status_reads
        if path.startswith("/v1/consumers"):
            return {"options": [pair, second], "selected": [pair, second]}
        if path == "/v1/appliances":
            status_reads += 1
            if status_reads == 2:
                raise OSError("Synthetic inter-source status read failure")
            return {"devices": [], "background_paused": status_reads > 2}
        reports.append(body)
        return {"accepted": True}

    async def complete(_coordinator, source, _device, _now):
        assert source == (ENTITY, POWER)
        return "completed"

    monkeypatch.setattr(appliance_history, "_refresh_source", complete)
    coordinator = SimpleNamespace(
        closed=False, client=SimpleNamespace(request=request), appliance_history_attempts={}
    )
    with pytest.raises(OSError, match="Synthetic inter-source"):
        asyncio.run(appliance_history.process(coordinator))
    pending = coordinator.pending_appliance_learning
    assert pending["results"] == {ENTITY: "completed"}
    asyncio.run(appliance_history.process(coordinator))
    assert reports == [pending]
    assert coordinator.pending_appliance_learning is None


def test_live_frame_byte_limit_includes_observation_flag(monkeypatch):
    """Reject the same payload when the live transport flag would exceed its byte limit."""
    now = datetime.fromisoformat("2027-01-01T10:00:00+00:00")
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(states={}), appliance_observer_session="byte-limit"
    )
    reports = appliance_live.SourceReports((ENTITY, POWER))
    frame = appliance_raw_history._bounded_history(
        coordinator, reports.pair, False, {ENTITY: [], POWER: []}
    )
    monkeypatch.setattr(appliance_raw_history, "MAX_RAW_BYTES", len(json.dumps(frame).encode()))
    assert reports.report(coordinator, False) is None
