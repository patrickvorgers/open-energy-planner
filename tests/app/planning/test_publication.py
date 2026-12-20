"""Prove bounded publication progress and independently calculated battery availability gates."""

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from open_energy_planner.appliances.cycles.model import ApplianceWork, CycleProfile
from open_energy_planner.appliances.ev.model import EVWork
from open_energy_planner.appliances.thermal.model import ThermalWork
from open_energy_planner.demand.calculation.composition import LoadComponent
from open_energy_planner.installation.model import BatteryState, InstallationProblem
from open_energy_planner.optimization.domain import Battery, Interval
from open_energy_planner.planning import (
    PlanningCoordinator,
    PlanningOutcome,
    battery_dispatch_available,
)
from open_energy_planner.runtime.diagnostics.planning_notifications import (
    PlanningStatus,
    explain_planning_problem,
    planning_diagnostic,
    planning_notifications,
)
from open_energy_planner.solar.calculation.model import SolarInverter
from open_energy_planner.synthetic import capture
from tests.app.planning.test_planning_pipeline import NOW, ImmediateSolver, service


@pytest.mark.parametrize(
    ("current_soc", "first_charge", "elapsed_minutes", "reason"),
    [
        (51, 0.5, 0, None),
        (99, 0, 0, None),
        (99, 0.5, 0, "ev_capacity_unavailable"),
        (99, 0.5, 4, None),
    ],
)
def test_ev_publication_checks_only_charge_before_command_expiry(
    current_soc, first_charge, elapsed_minutes, reason
):
    """Only one third of the first quarter can execute in five minutes. Later charge is replanned."""
    vehicle = EVWork(
        "session", "point", "car", NOW, NOW + timedelta(hours=1), 10, 50, 100, 0, 4000, "variable"
    )
    original = capture(NOW, 0.5)
    original = replace(
        original,
        maximum_input_age_s=300,
        problem=replace(
            original.problem, intervals=original.problem.intervals[:2], ev_work=(vehicle,)
        ),
    )
    current = replace(
        original,
        measured_at=NOW + timedelta(minutes=elapsed_minutes),
        problem=replace(original.problem, ev_work=(replace(vehicle, initial_soc=current_soc),)),
    )
    document = {
        "input_snapshot_id": original.snapshot_id,
        "valid_until": (NOW + timedelta(minutes=5)).isoformat(),
        "expected_flows": [
            {
                "batteries": [{"device_id": "battery", "end_kwh": 0.5}],
                "ev": [{"session_id": "session", "stored_kwh": first_charge}],
            },
            {
                "batteries": [{"device_id": "battery", "end_kwh": 0.5}],
                "ev": [{"session_id": "session", "stored_kwh": 5 - first_charge}],
            },
        ],
    }
    coordinator = PlanningCoordinator(service(), None)
    coordinator.active = original
    assert coordinator.publication_rejection(document, current.measured_at, current) == reason
    assert (
        coordinator.publication_rejection(
            document, current.measured_at, replace(current, ev_revision="changed-ev-intent")
        )
        == "planning_work_changed"
    )
    assert original.problem.ev_work[0].initial_soc == 50
    assert document["expected_flows"][1]["ev"][0]["stored_kwh"] == 5 - first_charge
    disconnected = replace(current, problem=replace(current.problem, ev_work=()))
    assert (
        coordinator.publication_rejection(document, current.measured_at, disconnected)
        == "ev_session_unavailable"
    )


def test_publication_ignores_ev_revision_for_a_plan_without_ev_work():
    """Keep a checked plan usable when an already excluded EV request expires."""
    original = replace(capture(NOW, 0.5), ev_revision="before-request-expiry")
    current = replace(original, ev_revision="after-request-expiry")
    outcome = asyncio.run(service().calculate(original))
    assert outcome.document is not None
    assert outcome.document["ev_context"]["work"] == []
    coordinator = PlanningCoordinator(service(), None)
    coordinator.active = original
    assert coordinator.publication_rejection(outcome.document, NOW, current) is None


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("config_revision", "configuration_changed"),
        ("strategy", "configuration_changed"),
        ("appliance_revision", "planning_work_changed"),
        ("thermal_revision", "planning_work_changed"),
    ],
)
def test_publication_distinguishes_configuration_and_device_work(field, reason):
    """Only changed configuration or strategy is reported as a settings change."""
    original = capture(NOW, 0.5)
    coordinator = PlanningCoordinator(service(), None)
    coordinator.active = original
    assert (
        coordinator.publication_rejection({}, NOW, replace(original, **{field: "different"}))
        == reason
    )


@pytest.mark.parametrize(
    ("changed_revisions", "expected_details"),
    [
        ({"appliance_revision": "new"}, "appliance scheduling"),
        ({"ev_revision": "new"}, "EV charging"),
        ({"thermal_revision": "new"}, "heating"),
        (
            {"appliance_revision": "new", "ev_revision": "new", "thermal_revision": "new"},
            "appliance scheduling, EV charging and heating",
        ),
        ({}, "scheduling your devices"),
    ],
)
def test_publication_task_change_notice_names_confirmed_categories(
    changed_revisions, expected_details
):
    """Report changed categories without inventing identities when the snapshots show no changed work."""
    original = replace(
        capture(NOW, 0.5),
        ev_power_bounds=(("sensor.private_charge_point", 7000),),
    )
    current = replace(original, **changed_revisions)
    if not changed_revisions:

        class AlternateInstallation(InstallationProblem):
            """Model a change in the accepted installation input type alone."""

        current = replace(current, problem=AlternateInstallation(**vars(current.problem)))
    coordinator = PlanningCoordinator(service(), None)
    coordinator.active = original
    rejection = coordinator.publication_error({}, NOW, current)
    assert str(rejection) == "planning_work_changed"
    coordinator.invalidate(str(rejection), block_text=rejection.block_text)
    state = PlanningStatus(
        coordinator.status,
        coordinator.reason,
        coordinator.blocked_since,
        coordinator.block_reason,
        block_text=coordinator.block_text,
    )
    [notice] = planning_notifications(state, explain_planning_problem)
    assert notice.key == "planning:planning_work_changed"
    assert notice.text.title == "Waiting for an updated energy plan"
    assert notice.text.message == (
        f"Inputs for {expected_details} changed before the new energy plan was ready. "
        "The result was discarded and will be recalculated automatically."
    )


def _changed_work_snapshots():
    """Freeze one synthetic plan and a successor with changed appliance, EV and heating work."""
    original = capture(NOW, 0.5)
    intervals = len(original.problem.intervals)
    appliance = ApplianceWork(
        "task-washer",
        "sensor.washer_energy",
        NOW,
        NOW + timedelta(hours=4),
        CycleProfile((1000,)),
    )
    vehicle = EVWork(
        "session", "point", "car", NOW, NOW + timedelta(hours=1), 10, 50, 100, 0, 4000, "variable"
    )
    boiler = ThermalWork("boiler", NOW, 40, 40, 80, 20, 0.1, 0, 2000, 1, (0,) * intervals, 40)
    ev_evidence = ({"work": {"point_id": "point"}, "energy_entity": "sensor.ev_charger_energy"},)
    thermal_evidence = (
        {"configuration": {"id": "boiler", "energy_entity": "sensor.boiler_energy"}},
    )
    original = replace(
        original,
        appliance_revision="appliance-before",
        ev_revision="ev-before",
        thermal_revision="thermal-before",
        ev_evidence=ev_evidence,
        thermal_evidence=thermal_evidence,
        problem=replace(original.problem, appliances=(appliance,), ev_work=(vehicle,)),
    )
    changed_boiler = replace(boiler, initial_c=45)
    current = replace(
        original,
        appliance_revision="appliance-after",
        ev_revision="ev-after",
        thermal_revision="thermal-after",
        problem=replace(
            original.problem,
            appliances=(replace(appliance, deadline=NOW + timedelta(hours=5)),),
            ev_work=(replace(vehicle, target_soc=90),),
            thermal_work=(changed_boiler,),
        ),
    )
    return original, current


def test_publication_task_change_notice_and_log_name_changed_devices(caplog):
    """Name the concrete tasks and configured devices proven by the compared snapshots."""
    original, current = _changed_work_snapshots()
    coordinator = PlanningCoordinator(service(), None)
    coordinator.active = original
    rejection = coordinator.publication_error({}, NOW, current)
    assert str(rejection) == "planning_work_changed"
    expected = (
        "Inputs for appliance scheduling (sensor.washer_energy), EV charging "
        "(sensor.ev_charger_energy) and heating (sensor.boiler_energy) changed before the new "
        "energy plan was ready. The result was discarded and will be recalculated automatically."
    )
    assert rejection.block_text.message == expected
    assert planning_diagnostic("planning_work_changed", rejection.block_text) == expected
    with caplog.at_level(logging.INFO, logger="open_energy_planner"):
        coordinator.invalidate(str(rejection), block_text=rejection.block_text)
        coordinator._discard_superseded_round(original, rejection)
    assert expected in caplog.text
    assert (
        f"Plan discarded before publication (planning_work_changed). {expected} "
        "No partial plan was activated."
    ) in caplog.text
    state = PlanningStatus(
        coordinator.status,
        coordinator.reason,
        coordinator.blocked_since,
        coordinator.block_reason,
        block_text=coordinator.block_text,
    )
    [notice] = planning_notifications(state, explain_planning_problem)
    assert notice.text.message == expected


def test_publication_task_change_ignores_forecast_only_load_component_changes():
    """Do not name an appliance whose load component only has a refreshed forecast version."""
    original = replace(
        capture(NOW, 0.5),
        appliance_revision="appliance-before",
        load_components=(LoadComponent("sensor.washer_energy", "forecast-before", (), ()),),
    )
    current = replace(
        original,
        appliance_revision="appliance-after",
        load_components=(LoadComponent("sensor.washer_energy", "forecast-after", (), ()),),
    )
    coordinator = PlanningCoordinator(service(), None)
    coordinator.active = original
    rejection = coordinator.publication_error({}, NOW, current)
    assert rejection.block_text.message == (
        "Inputs for appliance scheduling changed before the new energy plan was ready. "
        "The result was discarded and will be recalculated automatically."
    )


def test_superseded_activity_retains_changed_task_details_without_replacing_latest():
    """Record the changed devices in the skipped attempt while a newer snapshot stays authoritative."""
    from open_energy_planner.activities.events import Outcome

    original, current = _changed_work_snapshots()
    expected = (
        "Inputs for appliance scheduling (sensor.washer_energy), EV charging "
        "(sensor.ev_charger_energy) and heating (sensor.boiler_energy) changed before the new "
        "energy plan was ready. The result was discarded and will be recalculated automatically."
    )
    activities = []

    async def start(*args, **kwargs):
        """Return one activity identity for the discarded round."""
        return "attempt"

    async def finish(identity, state, detail, **kwargs):
        """Retain the finished activity outcome and explanation."""
        activities.append((identity, state, detail))

    async def scenario():
        """Discard one calculation when a changed-work snapshot already waits in the queue."""

        async def calculate(snapshot):
            """Return a candidate that will be rejected against the newer frozen inputs."""
            return PlanningOutcome({}, "validated")

        coordinator = PlanningCoordinator(
            SimpleNamespace(calculate=calculate, clock=lambda: NOW), None, clock=lambda: NOW
        )
        coordinator.latest = current
        coordinator.events = SimpleNamespace(start=start, finish=finish)
        await coordinator._run_round(original)
        assert coordinator.latest is current
        assert (coordinator.status, coordinator.reason) == ("calculating", None)

    asyncio.run(scenario())
    assert activities == [
        (
            "attempt",
            Outcome.SKIPPED,
            f"{expected} No plan was activated. Existing commands retain their original validity.",
        )
    ]


def test_publication_task_change_names_charging_limits_and_work_fallback():
    """Name changed charging limits and configured work identities without matching evidence."""
    original = capture(NOW, 0.5)
    intervals = len(original.problem.intervals)
    boiler = ThermalWork("boiler", NOW, 40, 40, 80, 20, 0.1, 0, 2000, 1, (0,) * intervals, 40)
    original = replace(
        original,
        ev_revision="ev-before",
        thermal_revision="thermal-before",
        ev_power_bounds=(("sensor.wallbox", 7000),),
        problem=replace(original.problem, thermal_work=(boiler,)),
    )
    current = replace(
        original,
        ev_revision="ev-after",
        thermal_revision="thermal-after",
        ev_power_bounds=(("sensor.wallbox", 5000),),
        problem=replace(original.problem, thermal_work=(replace(boiler, initial_c=45),)),
    )
    coordinator = PlanningCoordinator(service(), None)
    coordinator.active = original
    rejection = coordinator.publication_error({}, NOW, current)
    assert rejection.block_text.message == (
        "Inputs for EV charging (sensor.wallbox) and heating (boiler) changed before the new "
        "energy plan was ready. The result was discarded and will be recalculated automatically."
    )


def test_ev_capacity_reservation_change_precedes_candidate_input_mismatch():
    """The frozen conservative EV reservation still depends on the original EV intent."""
    original = replace(
        capture(NOW, 0.5),
        ev_revision="original-reservation",
        ev_power_bounds=(("sensor.synthetic_charge_point", 7000),),
    )
    assert not original.problem.ev_work
    document = {"input_snapshot_id": "different-snapshot"}
    coordinator = PlanningCoordinator(service(), None)
    coordinator.active = original

    assert (
        coordinator.publication_rejection(
            document, NOW, replace(original, ev_revision="superseding-reservation")
        )
        == "planning_work_changed"
    )
    assert coordinator.publication_rejection(document, NOW, original) == "candidate_input_mismatch"


def test_planning_activity_captures_the_actual_calculation_horizon(tmp_path):
    """A real successful calculation publishes its captured interval range on every activity update."""
    from open_energy_planner.activities.events import Events
    from open_energy_planner.storage.adapters.activities import ActivityStore
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    async def scenario():
        """Run the coordinator with SQL activities while preserving actual plan publication."""
        repository = SqlPlanRepository(tmp_path)
        events = Events(ActivityStore(repository.engine), lambda: NOW)
        cursor = events.cursor
        published = []

        async def publish(document):
            """Retain the accepted plan independently of its diagnostic activity."""
            published.append(document)

        coordinator = PlanningCoordinator(service(ImmediateSolver()), publish)
        coordinator.events = events
        snapshot = capture(NOW, 0.5)
        try:
            coordinator.submit(snapshot)
            await coordinator.wait()
            assert len(published) == 1
            rows = [
                row["value"]
                for row in events.changes(cursor)["events"]
                if row["topic"] == "activity"
            ]
            assert [row["state"] for row in rows] == ["running", "completed"]
            assert all(
                {
                    field: value
                    for field, value in row["context"].items()
                    if field in ("start", "end")
                }
                == {
                    "start": snapshot.problem.intervals[0].start.isoformat(),
                    "end": (
                        snapshot.problem.intervals[-1].start
                        + timedelta(hours=snapshot.problem.intervals[-1].duration_h)
                    ).isoformat(),
                }
                for row in rows
            )
            assert "plan_id" not in rows[0]["context"]
            assert rows[1]["context"]["plan_id"] == published[0]["plan_id"]
            assert rows[1]["context"]["plan_generated_at"] == published[0]["generated_at"]
            assert rows[1]["context"]["plan_strategy"] == snapshot.strategy
        finally:
            await events.close()
            repository.engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("hard_change", [False, True])
def test_updates_during_every_solve_do_not_starve_publication(hard_change):
    """Ordinary updates permit each valid result. A changed configuration blocks only the old generation."""

    async def scenario():
        """Inject twenty newer captures during each of three independently validated real solves."""
        published = []

        class UpdatingSolver(ImmediateSolver):
            """Deliver a fresh batch during every solve, then stop feeding after the third round."""

            def __init__(self):
                """Track finite test rounds without depending on scheduler timing."""
                self.calls = 0

            async def solve(self, problem):
                """Queue replacements before returning the active calculation's unchanged valid result."""
                self.calls += 1
                if self.calls <= 3:
                    for _ in range(20):
                        snapshot = capture(NOW, 0.5)
                        if hard_change:
                            snapshot = replace(snapshot, config_revision="changed-installation")
                        coordinator.submit(snapshot)
                return await super().solve(problem)

        async def publish(document):
            """Retain the actual generation and round in which publication made progress."""
            published.append((solver.calls, document))

        solver = UpdatingSolver()
        coordinator = PlanningCoordinator(service(solver), publish)
        first = capture(NOW, 0.5)
        coordinator.submit(first)
        await coordinator.wait()
        assert solver.calls == 4
        assert [round_number for round_number, _ in published] == (
            [2, 3, 4] if hard_change else [1, 2, 3, 4]
        )
        if not hard_change:
            assert published[0][1]["input_snapshot_id"] == first.snapshot_id
        assert (coordinator.status, coordinator.reason) == ("ready", "validated")

    asyncio.run(scenario())


@pytest.mark.parametrize("multiple", [False, True])
@pytest.mark.parametrize(
    ("end_kwh", "current_kwh", "allowed"),
    [(0.2, 0.51, True), (0.2, 0.3, True), (0.2, 0.29, False), (1, 0.8, True), (1, 0.84, False)],
)
def test_storage_gate_uses_losses_and_only_the_valid_command_window(
    multiple, end_kwh, current_kwh, allowed
):
    """A 15-minute internal delta of -0.3/+0.5 uses one third in five minutes. Retain 0.2–1 kWh per battery."""
    cell = Battery(1, 0.5, minimum_kwh=0.2)
    original = replace(
        capture(NOW, 0.5),
        problem=replace(
            capture(NOW).problem, batteries=(BatteryState("battery", "battery", cell),)
        ),
    )
    original = replace(
        original, problem=replace(original.problem, intervals=original.problem.intervals[:1])
    )
    document = {
        "valid_until": (NOW + timedelta(minutes=5)).isoformat(),
        "steps": [{"start": NOW.isoformat(), "end": (NOW + timedelta(minutes=15)).isoformat()}],
        "expected_flows": [{"batteries": [{"device_id": "battery", "end_kwh": end_kwh}]}],
    }
    if multiple:
        problem = InstallationProblem(
            (Interval(NOW, 0.25, 0, 0, 0, 0),),
            (SolarInverter("inverter", 4000, 1, True),),
            (BatteryState("one", "inverter", cell), BatteryState("two", "inverter", cell)),
            (),
            4000,
            4000,
        )
        original = replace(original, problem=problem)
        current = replace(
            original,
            problem=replace(
                problem,
                batteries=(
                    replace(problem.batteries[0], battery=replace(cell, initial_kwh=current_kwh)),
                    problem.batteries[1],
                ),
            ),
        )
        document["expected_flows"] = [
            {
                "batteries": [
                    {"device_id": "one", "end_kwh": end_kwh},
                    {"device_id": "two", "end_kwh": 0.5},
                ]
            }
        ]
    else:
        current = replace(
            original,
            problem=replace(
                original.problem,
                batteries=(
                    replace(
                        original.problem.batteries[0],
                        battery=replace(cell, initial_kwh=current_kwh),
                    ),
                ),
            ),
        )
    assert battery_dispatch_available(document, original, current) is allowed


def test_storage_gate_accepts_an_installation_without_batteries():
    """A grid/solar installation has no required battery state or storage dispatch gate."""
    original = capture(NOW)
    original = replace(original, problem=replace(original.problem, batteries=()))
    original = replace(
        original, problem=replace(original.problem, intervals=original.problem.intervals[:1])
    )
    document = {
        "valid_until": (NOW + timedelta(minutes=5)).isoformat(),
        "steps": [{"start": NOW.isoformat(), "end": (NOW + timedelta(minutes=15)).isoformat()}],
        "expected_flows": [{"batteries": []}],
    }
    assert battery_dispatch_available(document, original, original)


@pytest.mark.parametrize("delta,allowed", [(0.3, True), (0, True), (-0.1, False)])
def test_storage_gate_uses_actual_below_reserve_energy_without_clamping(delta, allowed):
    """At 0.1 kWh below a 0.2 reserve, charging or idling remains executable. Any further discharge is rejected."""
    original = capture(NOW, 0.5)
    original = replace(
        original,
        problem=replace(
            original.problem,
            batteries=(
                BatteryState(
                    "battery", "battery", Battery(1, 0.1, minimum_kwh=0.2, recover_reserve=True)
                ),
            ),
            intervals=original.problem.intervals[:1],
        ),
    )
    document = {
        "valid_until": (NOW + timedelta(minutes=5)).isoformat(),
        "steps": [{"start": NOW.isoformat(), "end": (NOW + timedelta(minutes=15)).isoformat()}],
        "expected_flows": [{"batteries": [{"device_id": "battery", "end_kwh": 0.1 + delta}]}],
    }
    assert battery_dispatch_available(document, original, original) is allowed


def test_storage_gate_uses_billing_intervals_when_commands_are_grouped():
    """One merged command can cover multiple billing flows. Integrate each internal delta, not command count."""
    original = capture(NOW, 0.5)
    original = replace(
        original,
        problem=replace(
            original.problem,
            intervals=(
                Interval(NOW, 0.125, 0, 0, 0, 0, control_group="same-quarter"),
                Interval(
                    NOW + timedelta(minutes=7.5), 0.125, 0, 0, 0, 0, control_group="same-quarter"
                ),
            ),
        ),
    )
    document = {
        "valid_until": (NOW + timedelta(minutes=10)).isoformat(),
        "steps": [{"start": NOW.isoformat(), "end": (NOW + timedelta(minutes=15)).isoformat()}],
        "expected_flows": [
            {"batteries": [{"device_id": "battery", "end_kwh": 0.7}]},
            {"batteries": [{"device_id": "battery", "end_kwh": 0.9}]},
        ],
    }
    assert battery_dispatch_available(document, original, original)


@pytest.mark.parametrize(("fresh_kwh", "allowed"), [(7.7, True), (7.8, False)])
def test_battery_dispatch_respects_maximum_soc_with_fresh_measured_energy(fresh_kwh, allowed):
    """One third of the 0.8 kWh charge above 8 kWh rejects remaining plan charging."""
    original = capture(NOW)
    unit = BatteryState(
        "battery",
        "battery",
        Battery(10, 7, maximum_kwh=8),
    )
    problem = replace(original.problem, batteries=(unit,), intervals=original.problem.intervals[:1])
    original = replace(original, problem=problem)
    current = replace(
        original,
        problem=replace(
            problem,
            batteries=(replace(unit, battery=replace(unit.battery, initial_kwh=fresh_kwh)),),
        ),
    )
    document = {
        "valid_until": (NOW + timedelta(minutes=5)).isoformat(),
        "steps": [{"start": NOW.isoformat(), "end": (NOW + timedelta(minutes=15)).isoformat()}],
        "expected_flows": [{"batteries": [{"device_id": "battery", "end_kwh": 7.8}]}],
    }
    assert battery_dispatch_available(document, original, current) is allowed


@pytest.mark.parametrize(
    ("fresh_kwh", "mode", "power_w", "can_follow", "allowed"),
    [
        (8.7, "fixed_power", -800, False, True),
        (9.1, "fixed_power", -800, True, False),
        (9.1, "follow_grid_target", None, True, True),
        (9.1, "follow_grid_target", None, False, False),
        (9.1, "follow_grid_target", -800, True, False),
    ],
)
def test_battery_dispatch_respects_fresh_soc_band_inside_grouped_command(
    fresh_kwh, mode, power_w, can_follow, allowed
):
    """Reject 800 W fixed above the 90% cap. Admit following only with permission and no fixed setpoint."""
    original = capture(NOW)
    interval = replace(original.problem.intervals[0], duration_h=0.125, control_group="quarter")
    unit = BatteryState(
        "battery",
        "battery",
        Battery(10, 8, charge_limit_w=1000),
        can_follow_grid=can_follow,
        charge_soc_limits=({"soc_percent": 90, "power_w": 100},),
    )
    problem = replace(
        original.problem,
        batteries=(unit,),
        intervals=(interval, replace(interval, start=NOW + timedelta(minutes=7.5))),
    )
    original = replace(original, problem=problem)
    current = replace(
        original,
        measured_at=NOW + timedelta(minutes=5),
        problem=replace(
            problem,
            batteries=(replace(unit, battery=replace(unit.battery, initial_kwh=fresh_kwh)),),
        ),
    )
    command = {"kind": "battery", "mode": mode, "power_w": power_w}
    document = {
        "valid_until": (NOW + timedelta(minutes=10)).isoformat(),
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(minutes=15)).isoformat(),
                "devices": {"battery": command},
            }
        ],
        "expected_flows": [
            {"batteries": [{"device_id": "battery", "end_kwh": end}]} for end in (8.1, 8.2)
        ],
    }
    assert battery_dispatch_available(document, original, current) is allowed
