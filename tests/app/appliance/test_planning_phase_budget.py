"""Shared uniform phase grids cannot exhaust planning for unrelated appliances."""

from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from open_energy_planner.appliances.cycles.model import CycleProfile
from open_energy_planner.installation.model import InstallationProblem
from open_energy_planner.optimization.domain import Interval
from open_energy_planner.planning import InputSnapshot
from tests.app.appliance.support import ENTITY, NOW


def _select_cycle_inputs(service, entities):
    """Select the synthetic Energy consumers and their matching power sources."""
    service.consumers.sync(
        {
            "entities": [{"entity_id": entity, "name": entity} for entity in entities],
            "suggestions": {
                "consumers": [
                    {"entity_id": entity, "upstream": None, "power_entity": entity + "_power"}
                    for entity in entities
                ]
            },
        }
    )
    service.consumers.save(
        [{"entity_id": entity, "weather_sensitive": False} for entity in entities],
        service.consumers.version,
    )


def _submit_partial_cycles(service, *, distinct, fixed):
    """Enroll an ordinary cycle and many overlapping partial cycles."""
    count = 60 if fixed else 15
    partials = {
        f"sensor.partial_{index}_energy": index if distinct else 1 for index in range(1, count + 1)
    }
    other = "sensor.ordinary_energy"
    entities = (*partials, other)
    _select_cycle_inputs(service, entities)
    _install_partial_profiles(service, partials, other, fixed=fixed)
    _request_fixture_cycles(service, partials, other, fixed=fixed)
    if fixed:
        _record_started_cycles(service, partials)
    return partials, other


def _install_partial_profiles(service, partials, other, *, fixed):
    """Store the distinct profile lengths and the unaffected ordinary cycle."""
    phase_count, duration_seconds = (144, 42900) if fixed else (4, 900)
    data = deepcopy(service.state)
    for entity, remainder in partials.items():
        data["devices"][entity] = {
            "shiftable": True,
            "profile": asdict(
                CycleProfile(
                    (1000,) * phase_count,
                    measured_duration_seconds=duration_seconds + remainder,
                    phase_seconds=300,
                )
            ),
        }
    data["devices"][other] = {"shiftable": True, "profile": asdict(CycleProfile((1000,)))}
    service.commit(data)


def _request_fixture_cycles(service, partials, other, *, fixed):
    """Accept readiness for the same fixed and flexible tasks and their independent deadlines."""
    for entity in (*partials, other):
        ready = NOW - timedelta(hours=1) if fixed and entity != other else NOW
        service.submit(
            entity,
            "ready-" + entity,
            ready,
            NOW + timedelta(hours=1 if entity == other else 48),
            ready,
        )


def _record_started_cycles(service, partials):
    """Retain independently already-started work at its measured offsets."""
    data = deepcopy(service.state)
    for entity, offset in partials.items():
        # Represent immutable already-started work. No measurement or test plan grants start rights.
        data["tasks"][entity].update(
            status="running",
            attempt={
                "id": "already-started",
                "status": "started",
                "start": (NOW - timedelta(seconds=offset)).isoformat(),
            },
        )
    service.commit(data)


def _uniform_window_snapshot(service, entities):
    """Prepare a 48-hour horizon with independently known household and device energy."""
    residual = {
        "issued_at": NOW.isoformat(),
        "steps": [{"start": NOW.isoformat(), "duration_h": 48, "kwh": 2}],
    }
    forecast = {
        "issued_at": NOW.isoformat(),
        "steps": [{"start": NOW.isoformat(), "duration_h": 48, "kwh": 0.5}],
    }
    service.consumers.result = {
        "residual_baseline": residual,
        "devices": [
            {"entity_id": entity, "forecast": forecast, "baseline_forecast": forecast}
            for entity in entities
        ],
    }
    problem = InstallationProblem(
        tuple(
            Interval(NOW + timedelta(hours=index), 1, 0.2, 0, (2 + len(entities) * 0.5) / 48)
            for index in range(48)
        ),
        (),
        (),
        (),
        100000,
        100000,
    )
    return InputSnapshot(
        "snapshot", "configuration", NOW, "measurement", "forecast", "prices", problem
    )


def _check_uniform_grid(intervals, *, distinct, fixed):
    """Require bounded refinement and preserve a representative exact phase boundary."""
    assert len(intervals) <= 8192
    if not distinct:
        assert len(intervals) < 1200
        # A fixed cycle began one second early; a flexible cycle has a one-second final phase.
        offset = 299 if fixed else 1
        boundary = NOW + timedelta(seconds=offset)
        assert any(interval.start == boundary for interval in intervals)


def _check_retained_energy(prepared, entities, partials, admitted, *, fixed):
    """Verify remaining household energy and unchanged excluded device forecasts."""
    # Every fixed run ends 42,900 seconds into the horizon, replacing .5*42900/(48*3600) kWh of expectation.
    # Short partial tasks replace only their cycle kWh within the full ready/deadline window.
    # The ordinary one-hour window replaces .5/48 kWh in either case.
    expected = (
        2
        + len(entities) * 0.5
        - sum(
            0.5 * 42900 / (48 * 3600) if fixed else (900 + remainder) / 3600
            for entity, remainder in partials.items()
            if entity in admitted
        )
        - 0.5 / 48
    )
    assert sum(interval.load_kwh for interval in prepared.problem.intervals) == pytest.approx(
        expected
    )
    for component in prepared.load_components:
        if component.entity_id in set(entities) - admitted:
            assert component.steps == component.forecast_steps
            assert sum(step.kwh for step in component.steps) == pytest.approx(0.5)


@pytest.mark.parametrize("distinct", [True, False])
@pytest.mark.parametrize("fixed", [False, True])
def test_many_partial_uniform_profiles_keep_other_tasks_and_household_energy(
    service, distinct, fixed
):
    """Partial or fixed shapes share identical grids or limit only excess distinct grids over 48 hours."""
    partials, other = _submit_partial_cycles(service, distinct=distinct, fixed=fixed)
    entities = (*partials, other)
    frozen = {entity: deepcopy(task["profile"]) for entity, task in service.state["tasks"].items()}
    snapshot = _uniform_window_snapshot(service, entities)
    prepared = service.prepare(snapshot, SimpleNamespace(), NOW)
    assert service.issue is None
    admitted_in_order = tuple(work.entity_id for work in prepared.problem.appliances)
    admitted = set(admitted_in_order)
    assert admitted_in_order == tuple(entity for entity in entities if entity in admitted)
    assert other in admitted
    assert (
        (45 if fixed else 13) <= len(admitted) < len(entities)
        if distinct
        else len(admitted) == len(entities)
    )
    _check_uniform_grid(prepared.problem.intervals, distinct=distinct, fixed=fixed)
    _check_retained_energy(prepared, entities, partials, admitted, fixed=fixed)
    assert {entity: task["profile"] for entity, task in service.state["tasks"].items()} == frozen
    service.accept_plan(
        {
            "plan_id": "bounded",
            "appliance_schedule": [
                {"task_id": service.state["tasks"][entity]["id"], "start": NOW.isoformat()}
                for entity in admitted
            ],
        }
    )
    assert service.state["tasks"][other]["status"] == "scheduled"
    assert all(
        service.state["tasks"][entity]["status"] == ("running" if fixed else "forecast_not_ready")
        for entity in set(entities) - admitted
    )


def _replacement_forecasts(service, *, composite, case):
    """Build paired meter forecasts and optionally remove their authority."""
    residual = {
        "version": "residual-composite",
        "issued_at": NOW.isoformat(),
        "steps": [{"start": NOW.isoformat(), "duration_h": 2, "kwh": 0.4}],
    }
    residual_baseline = {
        **residual,
        "version": "residual-baseline",
        "steps": [{"start": NOW.isoformat(), "duration_h": 2, "kwh": 0.6}],
    }
    covering = {
        "version": "meter-composite",
        "issued_at": NOW.isoformat(),
        "steps": [
            {"start": (NOW - timedelta(minutes=30)).isoformat(), "duration_h": 3, "kwh": 0.6}
        ],
    }
    baseline = {
        **covering,
        "version": "meter-baseline",
        "steps": [{**covering["steps"][0], "kwh": 1.2}],
    }
    row = {"entity_id": ENTITY, "forecast": covering, "baseline_forecast": baseline}
    result = {
        "devices": [row],
        "residual": residual,
        "residual_baseline": residual_baseline,
        "separated_entities": [ENTITY],
        "configuration_version": service.consumers.version,
    }
    if case == "other_forecast":
        # Validation must reject stale excluded-meter evidence even for the unused model.
        unchosen = baseline if composite else covering
        unchosen["issued_at"] = (NOW - timedelta(hours=1)).isoformat()
    elif case == "catalogue":
        result["separated_entities"] = []
    return result, residual if composite else residual_baseline


def _submit_phase_limited_cycle(service, monkeypatch):
    """Force an otherwise valid irregular profile to fail phase admission."""
    from open_energy_planner.appliances.cycles import phase_grid

    data = deepcopy(service.state)
    data["devices"][ENTITY] = {
        "shiftable": True,
        "profile": asdict(
            CycleProfile(
                (1000, 3000, 500),
                phase_durations_seconds=(300, 30, 600),
            )
        ),
    }
    service.commit(data)
    service.submit(ENTITY, "phase-limited", NOW, NOW + timedelta(hours=1), NOW)
    monkeypatch.setattr(phase_grid, "MAX_PHASE_BOUNDARY_CHECKS", 0)


def _check_replacement_evidence(prepared, selected_residual, window, *, composite):
    """Verify the exact replacement bounds, provenance and independently specified kWh."""
    assert prepared.appliance_evidence == (selected_residual,)
    component = next(item for item in prepared.load_components if item.entity_id == ENTITY)
    assert component.forecast_version == ("meter-composite" if composite else "meter-baseline")
    assert sum(step.kwh for step in component.forecast_steps) == pytest.approx(
        0.4 if composite else 0.8
    )
    assert sum(step.kwh for step in component.steps) == pytest.approx(0.3 if composite else 0.6)
    assert set(window) <= {step.start for step in prepared.problem.intervals}
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(
        0.7 if composite else 1.2
    )


@pytest.mark.parametrize("composite", [False, True])
@pytest.mark.parametrize("case", ["valid", "other_forecast", "catalogue", "limited_cycle"])
def test_excluded_meter_replacement_uses_selected_forecast_and_validates_both(
    service, composite, case, monkeypatch
):
    """Separate service removes .5 hours of chosen forecast. Invalid evidence retains the full original."""
    intervals = tuple(Interval(NOW + timedelta(hours=index), 1, 0.2, 0, 0.9) for index in range(2))
    problem = InstallationProblem(intervals, (), (), (), 5000, 5000)
    snapshot = InputSnapshot(
        "snapshot", "configuration", NOW, "measurement", "forecast", "prices", problem
    )
    result, selected_residual = _replacement_forecasts(service, composite=composite, case=case)
    if case == "limited_cycle":
        _submit_phase_limited_cycle(service, monkeypatch)
    tasks_before = deepcopy(service.state["tasks"])
    service.consumers.result = result
    demand = SimpleNamespace(
        forecast=SimpleNamespace(model="consumer-composite-v1" if composite else "household")
    )
    left, right = NOW + timedelta(minutes=15), NOW + timedelta(minutes=45)

    prepared = service.prepare(
        snapshot,
        demand,
        NOW,
        excluded_entities={ENTITY},
        replacement_windows=((ENTITY, left, right),),
    )

    assert service.state["tasks"] == tasks_before
    if case in ("other_forecast", "catalogue"):
        assert prepared == replace(snapshot, appliance_revision=service.planning_revision)
        assert service.issue == (
            "Appliance forecast boundary unavailable. Retaining household forecast"
            if case == "other_forecast"
            else "Appliance forecasts not ready. Retaining household forecast"
        )
        return
    assert service.issue is None
    assert prepared.problem.appliances == ()
    assert service._phase_limited_entities == ({ENTITY} if case == "limited_cycle" else set())
    _check_replacement_evidence(prepared, selected_residual, (left, right), composite=composite)


def _joint_services(service):
    """Attach real EV and Thermal services to the same Energy forecast owner."""
    from open_energy_planner.appliances.ev.service import EVService
    from open_energy_planner.appliances.thermal.service import ThermalService
    from tests.app.ev.support.devices import catalogue as vehicle_catalogue
    from tests.app.thermal.test_thermal_api import catalogue as thermal_catalogue

    vehicles, heat = vehicle_catalogue(), thermal_catalogue()
    service.consumers.sync(
        {
            "entities": [
                {"entity_id": ENTITY, "name": "Washer"},
                *vehicles["entities"],
                *heat["entities"],
            ],
            "suggestions": {
                "consumers": [
                    {
                        "entity_id": ENTITY,
                        "upstream": None,
                        "power_entity": "sensor.washer_power",
                    },
                    *vehicles["suggestions"]["consumers"],
                    *heat["suggestions"]["consumers"],
                ]
            },
        }
    )
    ev = EVService(service.documents, service.consumers, service)
    thermal = ThermalService(service.documents, service.consumers, service, ev)
    return ev, thermal, vehicles, heat


def _report_joint_loads(ev, thermal, vehicles, heat):
    """Configure distinct domains and use their ordinary live observation entry points."""
    from tests.app.ev.support.devices import (
        CAR,
        POINT,
        SESSION,
        observations,
        planned_requests,
        settings,
    )
    from tests.app.thermal.test_thermal_api import STORE, configuration

    ev.configure(settings(), vehicles, NOW)
    planned_requests(ev, NOW)
    ev.receive(observations(ev, NOW), NOW, "Europe/Amsterdam")
    ev.assign(POINT, CAR, SESSION, NOW)
    thermal.configure(configuration(), heat)
    thermal.receive(
        {
            "configuration_version": thermal.configuration_version,
            "at": NOW.isoformat(),
            "readings": [
                {
                    "id": STORE,
                    "temperature_c": 55,
                    "power_w": 0,
                    "observed_at": NOW.isoformat(),
                }
            ],
        },
        NOW,
    )


@pytest.mark.parametrize(("budget", "ev_lead", "thermal_lead"), [(None, 130, 180), (240, 250, 300)])
def test_fresh_household_basis_prepares_all_three_loads_before_publication(
    service, budget, ev_lead, thermal_lead
):
    """Prepare EV and heat after the round budget plus their own handover, preserving load ownership."""
    from open_energy_planner.app import _LiveAppliancePreparation, _prepare_live_appliances
    from open_energy_planner.installation.commands import _validate_controlled_components
    from tests.app.ev.support.devices import POINT, SESSION
    from tests.app.thermal.test_thermal_api import STORE

    ev, thermal, vehicles, heat = _joint_services(service)
    _report_joint_loads(ev, thermal, vehicles, heat)
    service.commit(
        {
            "devices": {ENTITY: {"shiftable": True, "profile": asdict(CycleProfile((1000,)))}},
            "tasks": {},
        }
    )
    service.submit(ENTITY, "joint-load", NOW, NOW + timedelta(hours=1), NOW)
    snapshot = _uniform_window_snapshot(
        service, (ENTITY, "sensor.charger_energy", "sensor.boiler_energy")
    )

    snapshot = replace(snapshot, solver_budget_s=budget)
    prepared = _prepare_live_appliances(
        _LiveAppliancePreparation(
            snapshot=snapshot,
            now=NOW,
            thermal=thermal,
            ev=ev,
            demand=None,
            context=(vehicles, None),
        )
    )

    assert service.issue is ev.issue is thermal.issue is None
    [appliance] = prepared.problem.appliances
    [charging] = prepared.problem.ev_work
    [boiler] = prepared.problem.thermal_work
    assert (appliance.entity_id, charging.point_id, charging.session_id, boiler.device_id) == (
        ENTITY,
        POINT,
        SESSION,
        STORE,
    )
    assert charging.ready_at == NOW + timedelta(seconds=ev_lead)
    assert boiler.ready_at == NOW + timedelta(seconds=thermal_lead)
    assert len(boiler.demand_kwh) == len(prepared.problem.intervals)
    assert len(prepared.problem.intervals) > len(snapshot.problem.intervals)
    assert {component.entity_id for component in prepared.load_components} == {
        None,
        ENTITY,
        "sensor.charger_energy",
        "sensor.boiler_energy",
    }
    starts = {appliance.task_id: NOW}
    _validate_controlled_components(prepared, starts)
    for missing in ("ev_evidence", "thermal_evidence"):
        with pytest.raises(ValueError, match="Household component ownership unavailable"):
            _validate_controlled_components(replace(prepared, **{missing: ()}), starts)

    rebuilt = service.prepare(prepared, None, NOW)
    assert rebuilt == prepared
    assert service.issue == "Appliance forecast boundary unavailable. Retaining household forecast"
