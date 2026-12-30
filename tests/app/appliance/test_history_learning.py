"""Independent numerical and restart evidence for recency-weighted historical learning."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from open_energy_planner.appliances.cycles import history
from open_energy_planner.appliances.cycles.learning import (
    detect_cycles,
    history_evidence,
    hourly_profile,
    retained_weight,
)
from open_energy_planner.appliances.cycles.model import (
    CycleProfile,
    average_profiles,
    restore_profile,
)
from open_energy_planner.appliances.cycles.service import ApplianceService
from tests.app.appliance.support import ENTITY, NOW, POWER, begin, hourly_rows, readings, upload


def test_ninety_days_halves_prior_weight_without_changing_raw_count_or_energy():
    """A recent 1-kWh run weighs twice a .5-kWh run ninety days older, giving 5/6 kWh."""
    old = CycleProfile((500,) * 4)
    new = CycleProfile((1000,) * 4)
    weight = retained_weight(1, NOW - timedelta(days=90), NOW)
    result = average_profiles(old, new, previous_weight=weight)
    assert weight == pytest.approx(0.5)
    assert result.samples == 2
    assert result.energy_kwh == pytest.approx(5 / 6)
    assert result.duration_seconds == 3600


@pytest.mark.parametrize("weight", [-1, True, float("nan"), float("inf")])
def test_average_rejects_invalid_retained_weights(weight):
    """Invalid weights cannot make a finite accepted profile invalid or reverse recency."""
    with pytest.raises(ValueError):
        average_profiles(CycleProfile((100,)), CycleProfile((200,)), previous_weight=weight)


def test_hourly_estimate_conserves_energy_and_keeps_full_occupied_hours():
    """Two active hourly bins total .75 kWh and conservatively occupy two full hours."""
    rows = hourly_rows(NOW - timedelta(days=800), [0, 0, 500, 250, 0])
    [(started, completed, points)] = detect_cycles(rows, NOW, sample_seconds=3600)
    learned = hourly_profile(points, started, completed)
    assert learned.evidence == "hourly_estimate"
    assert learned.duration_seconds == 7200
    assert learned.power_w == (500,) * 4 + (250,) * 4
    assert learned.energy_kwh == pytest.approx(0.75)


@pytest.mark.parametrize("fault", ["gap", "reset", "missing_power", "unfinished"])
def test_hourly_faults_do_not_invent_a_complete_cycle(fault):
    """Missing bins, counter resets, missing power and absent closing quiet evidence refuse a run."""
    rows = hourly_rows(NOW - timedelta(days=800), [0, 0, 500, 250, 0])
    if fault == "gap":
        rows.pop(3)
    elif fault == "reset":
        rows[3]["kwh"] -= 2
    elif fault == "missing_power":
        rows[3]["power_w"] = None
    else:
        rows.pop()
    assert detect_cycles(rows, NOW, sample_seconds=3600) == []


@pytest.mark.parametrize(
    "fault", [None, "initial_active", "gap", "reset", "missing_power", "missing_energy"]
)
def test_fine_learning_uses_first_measured_quiet_interval(service, fault):
    """Use exactly thirty measured quiet minutes while requiring uninterrupted evidence."""
    rows = readings(cycles=1)[6:33]
    if fault == "initial_active":
        rows[0]["power_w"] = 1000
    elif fault == "gap":
        rows.pop(4)
    elif fault == "reset":
        for row in rows[4:]:
            row["kwh"] -= 2
    elif fault == "missing_power":
        rows[0]["power_w"] = None
    elif fault == "missing_energy":
        rows[0]["kwh"] = None

    service.learn_history(ENTITY, POWER, rows, False, NOW)
    device = service.document()["devices"][0]
    summary = device["learning_history"]
    assert summary["detected_cycles"] == (0 if fault else 1)
    if fault is None:
        assert summary["usable_intervals"] == len(rows) - 1
        (cycle,) = device["recent_cycles"]
        assert cycle["started_at"] == rows[6]["at"]
        assert cycle["completed_at"] == rows[-6]["at"]
        assert cycle["energy_kwh"] == pytest.approx(0.5)
    else:
        assert not list(service.documents.iter_prefix("appliance-detected-"))


def test_hourly_import_uses_first_measured_quiet_interval(service):
    """Admit the first complete Recorder run while excluding its baseline from delta coverage."""
    start = NOW - timedelta(days=20)
    begin(service, start, start + timedelta(hours=3))
    rows = hourly_rows(start, [0, 500, 0])

    upload(service, rows)
    device = service.document()["devices"][0]
    progress = device["history_import"]
    assert progress["phase"] == "complete"
    assert progress["expected_intervals"] == 3
    assert progress["usable_intervals"] == 2
    assert progress["detected_cycles"] == 1
    assert device["profile"]["evidence"] == "hourly_estimate"
    assert device["profile"]["power_w"] == (500,) * 4
    (record,) = service.documents.iter_prefix("appliance-hourly-")
    assert record["started_at"] == rows[1]["at"]
    assert record["completed_at"] == rows[2]["at"]
    assert record["points"] == [
        {"at": rows[1]["at"], "kwh": -50.0},
        {"at": rows[2]["at"], "kwh": -49.5},
    ]


def test_hourly_profile_requires_actual_counter_points_and_exact_boundaries():
    """An isolated helper call still refuses missing, nonfinite and mismatched counter evidence."""
    start, end = NOW - timedelta(hours=2), NOW - timedelta(hours=1)
    for points in (
        [],
        [{"at": start.isoformat(), "kwh": 1}],
        [{"at": start.isoformat(), "kwh": 1}, {"at": end.isoformat(), "kwh": float("nan")}],
        [
            {"at": (start - timedelta(hours=1)).isoformat(), "kwh": 1},
            {"at": end.isoformat(), "kwh": 2},
        ],
    ):
        with pytest.raises(ValueError):
            hourly_profile(points, start, end)


@pytest.mark.parametrize(
    "field,value",
    [
        ("power_w", 20001),
        pytest.param("power_w", 10**400, id="power-huge-int"),
        ("power_w", -1),
        ("power_w", float("inf")),
        ("power_w", float("nan")),
        ("kwh", 1e12 + 1),
        pytest.param("kwh", 10**400, id="energy-huge-int"),
        ("kwh", -1e12 - 1),
        ("kwh", float("inf")),
        ("kwh", float("nan")),
    ],
)
def test_numeric_sensor_faults_do_not_block_later_fine_cycles(service, field, value):
    """An isolated numeric fault breaks its run, excludes unusable deltas and still admits two later .5-kWh cycles."""
    rows = readings(cycles=3)
    rows[13][field] = value
    service.learn_history(ENTITY, POWER, rows, False, NOW)
    row = service.document()["devices"][0]
    assert row["learned_profile"]["samples"] == 2
    assert sum(row["profile"]["power_w"]) / 12000 == pytest.approx(0.5)
    assert row["learning_history"]["expected_intervals"] == 117
    assert row["learning_history"]["usable_intervals"] == (115 if field == "power_w" else 114)
    assert {
        (record["started_at"], record["completed_at"])
        for record in service.documents.iter_prefix("appliance-detected-")
    } == {(rows[51]["at"], rows[66]["at"]), (rows[90]["at"], rows[105]["at"])}
    assert rows[13][field] is value


@pytest.mark.parametrize(
    "field,value",
    [
        ("power_w", 20001),
        pytest.param("power_w", 10**400, id="power-huge-int"),
        ("power_w", -1),
        ("power_w", float("inf")),
        ("power_w", float("nan")),
        ("kwh", 1e12 + 1),
        pytest.param("kwh", 10**400, id="energy-huge-int"),
        ("kwh", -1e12 - 1),
        ("kwh", float("inf")),
        ("kwh", float("nan")),
    ],
)
def test_numeric_sensor_faults_advance_hourly_checkpoint_without_learning_invalid_run(
    service, field, value
):
    """A faulty first hourly run cannot trap its batch. Two later valid runs learn and exact usable coverage excludes the fault."""
    start = NOW - timedelta(days=800)
    begin(service, start, start + timedelta(hours=9))
    rows = hourly_rows(start, [0, 0, 500, 0, 0, 1000, 0, 0, 500, 0])
    rows[2][field] = value
    upload(service, rows)
    row = service.document()["devices"][0]
    assert row["profile"]["samples"] == 2
    assert row["history_import"]["phase"] == "complete"
    assert row["history_import"]["cursor"] == (start + timedelta(hours=9)).isoformat()
    assert row["history_import"]["usable_intervals"] == (7 if field == "power_w" else 6)
    assert row["history_import"]["detected_cycles"] == 2
    assert rows[2][field] is value


@pytest.mark.parametrize("field", ["power_w", "kwh"])
@pytest.mark.parametrize("value", [True, "missing", []])
def test_malformed_quantity_types_remain_errors(field, value):
    """Unknown numerical measurements are distinct from malformed transport types, which still reject the upload."""
    rows = readings()
    rows[13][field] = value
    with pytest.raises(ValueError, match="quantity type"):
        detect_cycles(rows, NOW)


def test_duplicate_interval_rejects_history_before_reporting_activity():
    """Overlapping Recorder rows cannot create a completed cycle or live activity."""
    rows = readings()
    rows[13]["at"] = rows[12]["at"]
    activity = {}
    with pytest.raises(ValueError, match="ordered completed intervals"):
        detect_cycles(rows, NOW, activity=activity)
    assert activity == {}


@pytest.mark.parametrize("delay_minutes,expected_running", [(5, True), (10, False)])
def test_live_cycle_activity_expires_after_one_fine_interval(delay_minutes, expected_running):
    """Current activity is valid for one fine interval and never becomes a completed cycle."""
    from tests.app.appliance.support import running_readings

    activity = {}
    assert (
        detect_cycles(running_readings(), NOW + timedelta(minutes=delay_minutes), activity=activity)
        == []
    )
    assert activity["quiet"] is False
    assert ("running" in activity) is expected_running
    if expected_running:
        assert activity["running"]["observed_until"] == NOW.isoformat()
        assert activity["running"]["energy_kwh"] == pytest.approx(1 / 3)


@pytest.mark.parametrize("tail", ["quiet", "running", "unknown"])
def test_cycle_boundaries_and_live_activity_use_the_same_continuity(tail):
    """An internal pause stays in the completed cycle and a later partial run stays live."""
    powers = [0] * 6 + [120, 0, 120, 120] + [0] * 6
    powers += [180] * 3 if tail == "running" else [0] * 3
    step = timedelta(minutes=5)
    start = NOW - len(powers) * step
    energy = 1.0
    rows = []
    for index, power in enumerate(powers):
        energy += power / 12_000
        rows.append({"at": (start + index * step).isoformat(), "power_w": power, "kwh": energy})
    if tail == "unknown":
        rows[-2]["power_w"] = None

    activity = {}
    [(started, completed, points)] = detect_cycles(rows, NOW, activity=activity)
    assert started == start + 6 * step
    assert completed == start + 10 * step
    assert [point["at"] for point in points] == [row["at"] for row in rows[6:11]]
    assert [point["kwh"] for point in points] == pytest.approx([1, 1.01, 1.01, 1.02, 1.03])
    assert activity["quiet"] is (tail == "quiet")
    if tail == "running":
        assert activity["running"] == {
            "started_at": rows[-3]["at"],
            "observed_until": NOW.isoformat(),
            "energy_kwh": pytest.approx(0.045),
            "status": "observed",
        }
    else:
        assert "running" not in activity


def test_checkpoint_restart_overlap_and_empty_hours_never_duplicate_coverage(service):
    """A boundary-crossing run is admitted once after restart. Empty core hours count as examined, not usable."""
    start = NOW - timedelta(days=900)
    end = start + timedelta(days=8)
    # Completion on the first core boundary requires its closing quiet bin from the lookahead.
    rows = hourly_rows(start - timedelta(hours=1), [0] * 168 + [500, 0, 0, 1000, 0])
    begin(service, start, end)
    revision = service.revision
    pending = upload(service, rows)
    first = deepcopy(service.state)
    assert service.document()["devices"][0]["history_import"]["cursor"] == pending["end"]
    assert service.document()["devices"][0]["hourly_profile"]["samples"] == 1
    assert service.document()["devices"][0]["profile"]["samples"] == 1
    assert service.revision != revision
    history.batch(service, history.SampledRead((ENTITY, POWER), [], False, pending), now=NOW)
    assert service.state == first
    restored = ApplianceService(service.documents, service.consumers)
    upload(restored, rows)
    row = restored.document()["devices"][0]
    assert row["history_import"]["phase"] == "complete"
    assert row["history_import"]["expected_intervals"] == 192
    assert row["history_import"]["usable_intervals"] == 172
    assert row["history_import"]["detected_cycles"] == 2
    assert row["profile"]["samples"] == 2
    assert row["profile"]["evidence"] == "hourly_estimate"
    assert row["profile_kind"] == "Historical estimate"
    assert row["learning_status"] == "provisional"
    assert not row["shiftable"] and row["task"] is None
    assert len(list(service.documents.iter_prefix("appliance-hourly-"))) == 2


@pytest.mark.parametrize("prior", ["manual", "fine", "explicit", "none"])
def test_model_precedence_and_frozen_task_survive_learning(service, prior):
    """Manual/fine models win. An admitted provisional task remains frozen when fine learning replaces its model."""
    if prior == "manual":
        service.set_manual_profile(ENTITY, 90, 0.6, service.revision)
    elif prior == "fine":
        service.learn_history(ENTITY, POWER, readings(), False, NOW)
    elif prior == "explicit":
        [(started, completed, points)] = detect_cycles(readings(cycles=1), NOW)
        service.record_cycle(ENTITY, "confirmed-run", started, completed, points)
    start = NOW - timedelta(days=700)
    rows = hourly_rows(start, [0, 0, 500, 0, 0, 1000, 0])
    begin(service, start, start + timedelta(hours=6))
    upload(service, rows)
    row = service.document()["devices"][0]
    assert (
        row["profile_kind"]
        == {
            "manual": "Manual",
            "fine": "Learned",
            "explicit": "Learned",
            "none": "Historical estimate",
        }[prior]
    )
    service.configure(ENTITY, True)
    task = service.submit(ENTITY, "new-ready", NOW, NOW + timedelta(hours=4), NOW)
    service.learn_history(ENTITY, POWER, readings(), False, NOW)
    assert service.document()["devices"][0]["profile_kind"] == "Learned"
    assert service.document()["devices"][0]["task"]["profile"] == task["profile"]


def test_failed_scan_resumes_without_restarting_and_source_change_withdraws_estimate(service):
    """Restart retains cursor and archives. Relinking the Energy power meter refuses stale uploads."""
    start, end = NOW - timedelta(days=600), NOW - timedelta(days=592)
    begin(service, start, end)
    upload(service, [])
    pending = service.document()["devices"][0]["history_request"]
    history.scan(service, history.ScanUpdate((ENTITY, POWER), "failed", (None, None)), NOW)
    restored = ApplianceService(service.documents, service.consumers)
    assert restored.document()["devices"][0]["history_request"] is None
    begin(restored, start, end)
    assert restored.document()["devices"][0]["history_request"] == pending
    restored.consumers.options = (
        {"entity_id": ENTITY, "name": "Washer", "power_entity": "sensor.new_power"},
    )
    restored.sync_sources()
    assert "history_import" not in restored.document()["devices"][0]
    with pytest.raises(ValueError, match="current Home Assistant"):
        history.batch(restored, history.SampledRead((ENTITY, POWER), [], False, pending), now=NOW)


def test_legacy_automatic_evidence_reconstructs_weights_before_next_run(service):
    """Retained automatic points allow exact conversion of a legacy equal-weight aggregate."""
    service.learn_history(ENTITY, POWER, readings(), False, NOW)
    legacy = deepcopy(service.state)
    legacy["devices"][ENTITY].pop("learning_weight")
    legacy["devices"][ENTITY].pop("first_detected_start")
    service.commit(legacy)
    service.learn_history(ENTITY, POWER, readings(cycles=3), False, NOW)
    row = service.document()["devices"][0]
    assert row["profile"]["samples"] == 3
    assert 2.9 < row["learning_weight"] < 3
    assert sum(row["profile"]["power_w"]) / 12000 == pytest.approx(0.5)


def test_hourly_planning_uses_typical_duration_and_keeps_all_detected_runs(service):
    """One archived cycle is usable. A solitary long run cannot lengthen the typical plan."""
    start = NOW - timedelta(days=10)
    first = [0, 0, 500, 250, 0]
    later = [0, 0, 250, 250, 250, 0, 0, *([100] * 12), 0]
    service.learn_history(ENTITY, POWER, hourly_rows(start, first), False, NOW, sample_seconds=3600)
    initial = service.document()["devices"][0]["profile"]
    assert restore_profile(initial).duration_seconds == 7200
    assert initial["samples"] == 1

    service.configure(ENTITY, True)
    original_task = service.submit(ENTITY, "first-run", NOW, NOW + timedelta(hours=4), NOW)
    service.learn_history(
        ENTITY, POWER, hourly_rows(start, first + later), False, NOW, sample_seconds=3600
    )
    row = service.document()["devices"][0]
    # Three durations (2, 3 and 12 hours) make three hours the observed median.
    estimate = restore_profile(row["profile"])
    assert estimate.duration_seconds == 10800
    assert estimate.energy_kwh == pytest.approx(0.75)
    assert estimate.samples == 2
    assert row["hourly_profile"]["samples"] == len(row["recent_cycles"]) == 3
    assert row["task"]["profile"] == original_task["profile"]

    legacy = deepcopy(service.state)
    settings = legacy["devices"][ENTITY]
    settings["profile"] = settings["hourly_profile"]
    settings.pop("hourly_profile_policy")
    service.commit(legacy)
    restored = ApplianceService(service.documents, service.consumers)
    corrected = restored.document()["devices"][0]
    assert corrected["profile"] == row["profile"]
    assert corrected["recent_cycles"] == row["recent_cycles"]
    assert restore_profile(corrected["task"]["profile"]) == restore_profile(
        original_task["profile"]
    )
    assert ApplianceService(service.documents, service.consumers).revision == restored.revision


def test_even_hourly_median_retimes_curve_without_losing_energy(service):
    """Two observed lengths give the lower middle length and preserve both cycles' energy."""
    start = NOW - timedelta(days=10)
    rows = hourly_rows(start, [0, 0, 500, 250, 0, 0, 250, 250, 250, 0])
    service.learn_history(ENTITY, POWER, rows, False, NOW, sample_seconds=3600)
    estimate = restore_profile(service.document()["devices"][0]["profile"])
    assert estimate.duration_seconds == 7200
    assert estimate.energy_kwh == pytest.approx(0.75)
    assert estimate.samples == 2


def test_usable_coverage_counts_missing_core_hours_and_not_overlap():
    """One missing hour counts against six examined hours. Neither lookback nor lookahead inflates coverage."""
    start = NOW - timedelta(days=1000)
    rows = hourly_rows(start - timedelta(hours=1), [0] * 8)
    rows.pop(3)
    result = history_evidence(
        rows, 0, sample_seconds=3600, start=start, end=start + timedelta(hours=6)
    )
    assert result["expected_intervals"] == 6
    assert result["usable_intervals"] == 4


def test_failed_checkpoint_write_rolls_back_profile_and_archive(service, monkeypatch):
    """A failed checkpoint commit must not publish the new model or leave an orphan cycle archive."""
    start = NOW - timedelta(days=800)
    begin(service, start, start + timedelta(hours=6))
    previous, original = deepcopy(service.state), service.documents.write

    def fail_pointer(name, value, **kwargs):
        """Reject the current pointer after cycle and state-version writes within the transaction."""
        if name == "appliance-state.json":
            raise OSError("Fixture database outage")
        original(name, value, **kwargs)

    monkeypatch.setattr(service.documents, "write", fail_pointer)
    with pytest.raises(OSError):
        upload(service, hourly_rows(start, [0, 0, 500, 0, 0, 1000, 0]))
    assert service.state == previous
    assert list(service.documents.iter_prefix("appliance-hourly-")) == []


def test_progress_only_updates_do_not_archive_models_and_failed_progress_stays_resumable(
    service, monkeypatch
):
    """Fine coverage and empty hourly batches update only durable progress, with rollback and restart preserving the last cursor."""
    start = NOW - timedelta(days=800)
    begin(service, start, start + timedelta(days=8))
    previous = deepcopy(service.state)
    snapshots = list(service.documents.iter_prefix("appliance-state-"))
    stored = service.documents.read("appliance-progress.json")
    original = service.documents.write

    def fail_progress(name, value, **kwargs):
        """Reject a progress-only write before any in-memory checkpoint can advance."""
        if name == "appliance-progress.json":
            raise OSError("Fixture progress outage")
        original(name, value, **kwargs)

    monkeypatch.setattr(service.documents, "write", fail_progress)
    with pytest.raises(OSError):
        upload(service, [])
    assert service.state == previous
    assert service.documents.read("appliance-progress.json") == stored
    assert ApplianceService(service.documents, service.consumers).state == previous
    monkeypatch.setattr(service.documents, "write", original)
    upload(service, [])
    service.learn_history(ENTITY, POWER, [], False, NOW)
    service.learn_history(
        ENTITY,
        POWER,
        [
            {"at": (NOW - timedelta(seconds=offset)).isoformat(), "power_w": 0, "kwh": 1}
            for offset in (600, 300)
        ],
        False,
        NOW,
    )
    assert list(service.documents.iter_prefix("appliance-state-")) == snapshots
    assert ApplianceService(service.documents, service.consumers).state == service.state
    saved = service.documents.read("appliance-state.json")["devices"][ENTITY]
    assert "history_import" not in saved and "learning_history" not in saved
    assert (
        service.state["devices"][ENTITY]["history_import"]["cursor"]
        == (start + timedelta(days=7)).isoformat()
    )
    assert service.state["devices"][ENTITY]["learning_history"]["usable_intervals"] == 1


def test_hourly_api_rejects_forged_progress_and_replans_only_on_effective_profile(service):
    """Exact schemas, source ownership and ordered ranges guard uploads. Progress alone does not trigger planning."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from tests.app.appliance.support import register_appliance_routes

    async def scenario():
        """Exercise real HTTP parsing and SQL commits, without replacing the owning service with a mock."""
        from open_energy_planner.activities.api import EVENTS
        from open_energy_planner.activities.events import Events, Outcome
        from open_energy_planner.storage.adapters.activities import ActivityStore

        app, refreshes = web.Application(), []

        async def refresh_async(**values):
            """Observe awaited replanning while preserving the real history service and storage."""
            refreshes.append(values)

        events = Events(ActivityStore(service.documents.engine))
        app[EVENTS] = events
        service.configure(ENTITY, False)
        register_appliance_routes(app, service, live=SimpleNamespace(refresh_async=refresh_async))
        start = (datetime.now(UTC) - timedelta(days=30)).replace(minute=0, second=0, microsecond=0)
        body = {
            "entity_id": ENTITY,
            "power_entity": POWER,
            "phase": "processing",
            "start": start.isoformat(),
            "end": (start + timedelta(hours=9)).isoformat(),
        }
        async with TestClient(TestServer(app)) as client:
            for changed in (
                {"phase": "complete"},
                {"power_entity": "sensor.wrong"},
                {"end": (datetime.now(UTC) + timedelta(days=1)).isoformat()},
                {"unexpected": True},
            ):
                response = await client.post(
                    "/v1/appliances/history_scan", json={**body, **changed}
                )
                assert response.status == 400
            response = await client.post("/v1/appliances/history_scan", json=body)
            assert response.status == 200
            assert refreshes == []
            pending = (await response.json())["appliances"]["devices"][0]["history_request"]
            data = {
                "entity_id": ENTITY,
                "power_entity": POWER,
                **pending,
                "rows": hourly_rows(start, [0, 0, 500, 0, 0, 1000, 0, 0, 500, 0]),
                "synthetic": False,
            }
            data["rows"][2]["power_w"] = 20001
            response = await client.post(
                "/v1/appliances/hourly_history",
                json={**data, "start": (start + timedelta(hours=1)).isoformat()},
            )
            assert response.status == 400
            response = await client.post("/v1/appliances/hourly_history", json=data)
            assert response.status == 200
            assert (await response.json())["appliances"]["devices"][0][
                "learning_status"
            ] == "provisional"
            assert len(refreshes) == 1
            failed = await events.start("appliances", "history", "Earlier history request")
            await events.finish(failed, Outcome.FAILED, "Synthetic failed request.")
            cursor = events.cursor
            response = await client.post("/v1/appliances/hourly_history", json=data)
            assert response.status == 200 and len(refreshes) == 1
            terminal = [
                row["value"]
                for row in events.changes(cursor)["events"]
                if row["topic"] == "activity" and row["value"]["state"] != "running"
            ]
            assert len(terminal) == 1
            assert terminal[0]["context"] == {"label": "Washer"}
            assert terminal[0]["state"] == "skipped"
            assert not terminal[0]["usable"] and not terminal[0]["recovered"]
            assert ("appliances", "history") in events.failed
        await events.close()

    asyncio.run(scenario())


def test_initial_cycle_backlog_distinguishes_unavailable_from_retryable_history(service):
    """Count both discovery passes, retaining retryable failures until terminal evidence is accepted."""
    assert service.initial_history_progress(set()) == (0, 2)
    assert service.initial_history_progress({ENTITY}) == (0, 0)
    history.scan(service, history.ScanUpdate((ENTITY, POWER), "failed", (None, None)), NOW)
    assert service.initial_history_progress(set()) == (0, 2)
    history.scan(service, history.ScanUpdate((ENTITY, POWER), "unavailable", (None, None)), NOW)
    assert service.initial_history_progress(set()) == (2, 2)
