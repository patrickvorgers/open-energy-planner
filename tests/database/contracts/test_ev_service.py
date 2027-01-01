"""EV authority, native intent semantics and durable state on all supported database backends."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from open_energy_planner.appliances.ev.service import EVService, departure
from open_energy_planner.home_assistant.observations import PlanningBasis
from tests.app.ev.support.devices import (
    CAR,
    NOW,
    OTHER_CAR,
    OTHER_POINT,
    POINT,
    SESSION,
    catalogue,
    observations,
    settings,
)
from tests.database.support import ev as ev_support

ev_service = ev_support.ev_service


@pytest.mark.parametrize("consumer", ["detection", "acknowledgement", "projection"])
def test_retained_power_report_cannot_confirm_a_deviation_by_wall_clock(service, consumer):
    """One capture at t=0 is still one observation when read at t=60 and t=119."""
    plan = {
        "valid_until": (NOW + timedelta(hours=1)).isoformat(),
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(hours=1)).isoformat(),
                "devices": {POINT: {"power_w": 2300}},
            }
        ],
    }
    service.receive(observations(service), NOW)
    assert not service.execution_deviated(plan, NOW)
    for seconds in (60, 119):
        now = NOW + timedelta(seconds=seconds)
        if consumer == "detection":
            assert not service.execution_deviated(plan, now)
        elif consumer == "acknowledgement":
            service.accept_execution_deviations(now)
            assert not service.power_deviations[POINT]["acknowledged"]
        else:
            assert service.document(now, "Europe/Amsterdam")["points"][0]["execution_issue"] is None


@pytest.mark.parametrize(
    ("connected", "vehicle_id", "soc", "control", "work"),
    [
        pytest.param(False, None, 50, "variable", (), id="disconnected"),
        pytest.param(True, None, 50, "variable", (), id="unknown-identity"),
        pytest.param(True, CAR, None, "variable", (), id="missing-soc"),
        pytest.param(True, CAR, 80, "variable", (), id="at-target"),
        pytest.param(True, CAR, 50, "read_only", (), id="measurement-only"),
        pytest.param(True, CAR, 50, "variable", (18,), id="scheduled"),
    ],
)
def test_charger_history_is_never_a_future_ev_request(
    service, connected, vehicle_id, soc, control, work
):
    """An independent 3-kWh charger expectation disappears for every eligibility state."""
    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot

    service.appliances = ApplianceService(service.documents, service.consumers)
    configuration = settings()
    configuration["points"][0]["control"] = control
    service.configure(configuration, catalogue())
    service.receive(observations(service, connected=connected, soc=soc), NOW)
    if vehicle_id is not None:
        service.assign(POINT, vehicle_id, SESSION, NOW)
    now = NOW
    if soc == 80:
        now += timedelta(seconds=1)
        service.receive(observations(service, now, soc=80), now, "Europe/Amsterdam")
        assert service.document(now, "Europe/Amsterdam")["points"][0]["session_request_status"] == (
            "completed"
        )

    def forecast(kwh):
        """Use independent residual and historical charger energy over a two-hour horizon."""
        return {
            "issued_at": NOW.isoformat(),
            "steps": [{"start": NOW.isoformat(), "duration_h": 2, "kwh": kwh}],
        }

    service.consumers.result = {
        "residual_baseline": forecast(1),
        "devices": [
            {
                "entity_id": "sensor.charger_energy",
                "forecast": forecast(3),
                "baseline_forecast": forecast(3),
            }
        ],
    }
    inputs = InstallationProblem((Interval(NOW, 2, 0.3, 0, load_kwh=4),), (), (), (), 20000, 20000)
    original = InputSnapshot("snapshot", "config", NOW, "measurement", "forecast", "prices", inputs)
    prepared = service.prepare(original, None, now, "Europe/Amsterdam")
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(1)
    charger = next(
        row for row in prepared.load_components if row.entity_id == "sensor.charger_energy"
    )
    assert sum(step.kwh for step in charger.forecast_steps) == 3
    assert sum(step.kwh for step in charger.steps) == 0
    assert original.problem.intervals[0].load_kwh == 4
    assert service.issue is None
    connection = {"point_id": POINT, "vehicle_id": vehicle_id, "soc": soc if vehicle_id else None}
    assert prepared.record()["ev_connections"] == ([connection] if connected else [])
    assert tuple(item.required_kwh for item in prepared.problem.ev_work) == work


def test_charging_request_status_uses_exact_frozen_work(service):
    """Distinguish a saved edit from older, active, published and EV-free work."""
    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.appliances.ev.fallback import uncontrolled_snapshot
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot

    zone = "Europe/Amsterdam"
    service.appliances = ApplianceService(service.documents, service.consumers)
    service.receive(observations(service), NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    forecast = {
        "issued_at": NOW.isoformat(),
        "steps": [{"start": NOW.isoformat(), "duration_h": 2, "kwh": 1}],
    }
    service.consumers.result = {
        "residual_baseline": forecast,
        "devices": [
            {
                "entity_id": "sensor.charger_energy",
                "forecast": forecast,
                "baseline_forecast": forecast,
            }
        ],
    }
    inputs = InstallationProblem((Interval(NOW, 2, 0.3, 0, load_kwh=4),), (), (), (), 30000, 20000)
    original = InputSnapshot("snapshot", "config", NOW, "measurement", "forecast", "prices", inputs)

    def request(**options):
        """Read the exact saved request and its projected lifecycle."""
        return service.document(NOW, zone, **options)["vehicles"][0]["charging_request"]

    def published(snapshot):
        """Use the same typed snapshot serializer as an actual published plan."""
        return {
            "valid_until": (NOW + timedelta(hours=1)).isoformat(),
            "input_snapshot": snapshot.record(),
        }

    first = service.prepare(original, None, NOW, zone)
    previous = request()
    assert previous["planning_status"] == "waiting"
    assert request(calculating=first.ev_evidence)["planning_status"] == "calculating"
    service.save_request(
        {
            "request_id": previous["id"],
            "vehicle_id": CAR,
            "expected_version": previous["version"],
            "target_soc": 75,
            "departure": previous["departure"],
            "repeat_weekdays": [],
        },
        NOW,
        zone,
    )
    assert (
        request(plan=published(first), calculating=first.ev_evidence)["planning_status"]
        == "waiting"
    )
    second = service.prepare(original, None, NOW, zone)
    assert (
        request(plan=published(first), calculating=second.ev_evidence)["planning_status"]
        == "calculating"
    )
    plan = published(second)
    assert request(plan=plan)["planning_status"] == "applied"
    assert request(plan=published(uncontrolled_snapshot(second)))["planning_status"] == "waiting"
    plan["input_snapshot"]["ev_evidence"][0].pop("request_version")
    assert request(plan=plan)["planning_status"] == "waiting"
    assert (
        request(plan={**published(second), "valid_until": NOW.isoformat()})["planning_status"]
        == "waiting"
    )


@pytest.mark.parametrize("expected_power, actual_power", [(0, 2300), (2300, 0), (2300, 1500)])
def test_sustained_charging_deviation_requests_one_round_and_explains_recovery(
    service, expected_power, actual_power
):
    """A masked grid deviation still requests one replan after 60 seconds, without retry loops."""
    plan = {
        "valid_until": (NOW + timedelta(hours=1)).isoformat(),
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(hours=1)).isoformat(),
                "devices": {POINT: {"power_w": expected_power}},
            }
        ],
    }

    def measured(seconds, power):
        """Keep captures current even when SOC stays unchanged."""
        now = NOW + timedelta(seconds=seconds)
        body = observations(service, now)
        body["points"][0]["power_w"] = power
        service.receive(body, now)
        if seconds == 0:
            service.assign(POINT, CAR, SESSION, now)
            plan["ev_context"] = {"revision": service.hard_revision(now, "Europe/Amsterdam")}
        return service.execution_deviated(plan, now)

    assert not measured(0, actual_power)
    service.accept_execution_deviations(NOW)
    assert not measured(59, actual_power)
    assert measured(60, actual_power)
    service.accept_execution_deviations(NOW + timedelta(seconds=60))
    for seconds in (120, 180, 240):
        assert not measured(seconds, actual_power)
    assert not measured(300, actual_power)
    issue = service.document(NOW + timedelta(seconds=300), "Europe/Amsterdam", plan=plan)["points"][
        0
    ]["execution_issue"]
    assert "Check the vehicle charge limit" in issue
    assert not measured(310, expected_power)
    assert (
        service.document(NOW + timedelta(seconds=310), "Europe/Amsterdam")["points"][0][
            "execution_issue"
        ]
        is None
    )
    assert not measured(320, actual_power)
    assert measured(380, actual_power)


@pytest.mark.parametrize("power", [None, 0, 499])
def test_missing_power_and_small_noise_do_not_create_unplanned_charging(service, power):
    """No command means zero planned charging, while missing measurements remain unknown."""
    plan = {
        "valid_until": (NOW + timedelta(hours=1)).isoformat(),
        "steps": [
            {"start": NOW.isoformat(), "end": (NOW + timedelta(hours=1)).isoformat(), "devices": {}}
        ],
    }
    for seconds in (0, 60, 300):
        now = NOW + timedelta(seconds=seconds)
        body = observations(service, now)
        body["points"][0]["power_w"] = power
        service.receive(body, now)
        assert not service.execution_deviated(plan, now)


def test_first_usable_ev_work_waits_for_the_next_boundary(ev_service):
    """First usable work stays pending until the next boundary and uses the current connection."""
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot

    timezone = "Europe/Amsterdam"
    sources, configuration = catalogue(), settings()
    entity = "binary_sensor.car_connected"
    sources["entities"].append({"entity_id": entity, "unit": "", "device_class": "plug"})
    configuration["vehicles"][0]["connected_entity"] = entity
    ev_service.configure(configuration, sources, NOW)
    inputs = InstallationProblem((Interval(NOW, 1, 0.3, 0, load_kwh=0),), (), (), (), 20000, 20000)
    snapshot = InputSnapshot("snapshot", "config", NOW, "measurement", "forecast", "prices", inputs)
    future = PlanningBasis(
        config_revision="config",
        forecast_version="forecast",
        price_version="prices",
        valid_until=NOW + timedelta(hours=1),
        problem=inputs,
    )
    submitted = []
    now = NOW
    planner = SimpleNamespace(submit=submitted.append, busy=False)
    live = LiveInputs(planner, None, clock=lambda: now, ev=ev_service)
    live.assembler = SimpleNamespace(expiry=lambda *_arguments, island_mode=False: None)
    live.report = SimpleNamespace(readings=())

    def capture(
        seconds, *, connected=True, identified=False, session=SESSION, soc=50, hours=1, tick=False
    ):
        """Feed a current HA capture and its typed EV work through normal planning admission."""
        nonlocal now
        now = NOW + timedelta(seconds=seconds)
        body = observations(ev_service, now, connected=connected, session=session, soc=soc)
        if identified:
            body["vehicles"][0]["connected"] = {
                "value": True,
                "reported_at": now.isoformat(),
                "observed_at": now.isoformat(),
                "timestamp_kind": "ha_report",
            }
        ev_service.receive(body, now, timezone)
        work = ev_service.work(now, timezone)
        prepared = replace(
            snapshot,
            problem=replace(
                inputs, intervals=(replace(inputs.intervals[0], duration_h=hours),), ev_work=work
            ),
            ev_revision=ev_service.hard_revision(now, timezone),
        )
        live._install((now, future, prepared), force=False, boundary=now if tick else None)
        return work

    assert capture(0, connected=False) == ()
    assert capture(30) == ()
    assert len(submitted) == 1

    ev_service.save_request(
        {
            "request_id": str(uuid4()),
            "vehicle_id": CAR,
            "departure": (NOW + timedelta(minutes=12)).isoformat(),
            "repeat_weekdays": [0, 2, 4],
        },
        now,
        timezone,
    )
    # Completing the current occurrence leaves the next active, with no charging demand yet.
    assert capture(40, identified=True, soc=80)[0].required_kwh == 0
    assert len(submitted) == 1
    # The remaining demand is 30% of 60 kWh, but this horizon ends before its ready time.
    assert capture(44, identified=True, hours=0.1)[0].required_kwh == 18
    assert len(submitted) == 1

    capture(45, identified=True)
    assert len(submitted) == 1
    work = capture(300, identified=True, tick=True)
    assert len(submitted) == 2
    assert submitted[-1].problem.ev_work == work
    assert work[0].session_id == SESSION
    assert work[0].required_kwh == 18

    assert capture(330, identified=True, soc=60)[0].required_kwh == 12
    assert capture(340, connected=False) == ()
    assert len(submitted) == 2

    next_session = str(uuid4())
    capture(345, identified=True, session=next_session, soc=60)
    assert len(submitted) == 2
    work = capture(600, identified=True, session=next_session, soc=60, tick=True)
    assert len(submitted) == 3
    assert submitted[-1].problem.ev_work == work
    assert work[0].session_id == next_session

    future = replace(future, price_version="new-prices")
    capture(614, identified=True, session=next_session, soc=60)
    assert len(submitted) == 3
    capture(900, identified=True, session=next_session, soc=60, tick=True)
    assert len(submitted) == 4


def test_ev_connection_waits_for_fresh_work_when_a_boundary_is_busy(service):
    """A busy boundary leaves the EV request pending without queuing an ageing snapshot."""
    import asyncio

    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.optimization.domain import Interval, SolveResult, Status
    from open_energy_planner.planning import InputSnapshot, PlanningCoordinator, PlanningService

    async def scenario():
        """Let an active solve overrun the first eligible EV boundary."""
        now = NOW
        started = asyncio.Event()
        release = asyncio.Event()
        solved = []

        class Solver:
            async def solve(self, problem):
                """Hold the initial round so the next snapshot ages before reaching the solver."""
                solved.append(problem.ev_work)
                if not problem.ev_work:
                    started.set()
                    await release.wait()
                return SolveResult(Status.INFEASIBLE, None, "infeasible", 0, 0, None)

        planner = PlanningCoordinator(
            PlanningService(Solver(), clock=lambda: now), None, clock=lambda: now
        )
        live = LiveInputs(planner, None, clock=lambda: now, ev=service)
        live.assembler = SimpleNamespace(expiry=lambda *_arguments, island_mode=False: None)
        live.report = SimpleNamespace(readings=())

        def capture(seconds, *, connected, duration_h=1, tick=False):
            """Admit current observations with one short or long first interval."""
            nonlocal now
            now = NOW + timedelta(seconds=seconds)
            service.receive(observations(service, now, connected=connected), now)
            if connected:
                service.assign(POINT, CAR, SESSION, now)
            problem = InstallationProblem(
                (
                    Interval(now, duration_h, 0.3, 0),
                    Interval(now + timedelta(hours=duration_h), 1, 0.3, 0),
                ),
                (),
                (),
                (),
                20000,
                20000,
                ev_work=service.work(now, "Europe/Amsterdam"),
            )
            snapshot = InputSnapshot(
                str(seconds),
                "config",
                now,
                "measurement",
                "forecast",
                "prices",
                problem,
                source="home_assistant",
            )
            future = PlanningBasis(
                "config", "forecast", "prices", NOW + timedelta(hours=1), problem
            )
            live._install((now, future, snapshot), force=False, boundary=now if tick else None)
            return snapshot

        original = capture(0, connected=False)
        await started.wait()
        capture(30, connected=True, duration_h=1 / 120)
        capture(300, connected=True, duration_h=1 / 120, tick=True)
        assert planner.latest is original
        now = NOW + timedelta(seconds=301)
        release.set()
        await planner.wait()
        assert solved == [()]

        fresh = capture(600, connected=True, tick=True)
        await planner.wait()
        assert solved == [(), fresh.problem.ev_work]
        capture(605, connected=True)
        await planner.wait()
        assert solved == [(), fresh.problem.ev_work]
        await planner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("retained_capture", [False, True])
def test_ev_power_deviation_waits_for_a_boundary_and_does_not_repeat(service, retained_capture):
    """A 2.3-kW unexpected charge hidden at the grid causes one early round, then normal quarters."""
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot

    inputs = InstallationProblem((Interval(NOW, 1, 0.3, 0, load_kwh=0),), (), (), (), 20000, 20000)
    snapshot = InputSnapshot("snapshot", "config", NOW, "measurement", "forecast", "prices", inputs)
    document = {
        "valid_until": (NOW + timedelta(hours=1)).isoformat(),
        "steps": [
            {"start": NOW.isoformat(), "end": (NOW + timedelta(hours=1)).isoformat(), "devices": {}}
        ],
        "expected_flows": [{"batteries": [], "grid_import": 0, "grid_export": 0}],
    }
    submitted = []
    clock = [NOW]
    planner = SimpleNamespace(published=(snapshot, document), submit=submitted.append, busy=False)
    live = LiveInputs(planner, None, clock=lambda: clock[0], ev=service)
    live.assembler = SimpleNamespace(expiry=lambda *_arguments, island_mode=False: None)
    live.report = SimpleNamespace(readings=())
    future = PlanningBasis(
        config_revision="config",
        forecast_version="forecast",
        price_version="prices",
        valid_until=NOW + timedelta(hours=1),
        problem=inputs,
    )

    def assert_round_count(seconds):
        """Keep expected round counts independent for retained and fresh captures."""
        if retained_capture:
            assert len(submitted) == (1 if seconds < 900 else 2)
        else:
            assert len(submitted) == (1 if seconds < 300 else 2 if seconds < 900 else 3)

    for seconds in sorted({*range(0, 901, 30), 59, 299, 899}):
        clock[0] = NOW + timedelta(seconds=seconds)
        body = observations(service, clock[0])
        body["points"][0]["power_w"] = 2300
        if not retained_capture or seconds == 0:
            service.receive(body, clock[0])
        boundary = clock[0] if seconds in (300, 600, 900) else None
        live._install((clock[0], future, snapshot), force=False, boundary=boundary)
        assert_round_count(seconds)


@pytest.mark.parametrize(
    "reset", ["missing_power", "capture_gap", "session", "setpoint", "expired_plan"]
)
def test_power_confirmation_never_spans_unknown_data_or_a_different_command(service, reset):
    """A fresh 60-second episode is required after loss of evidence or a changed physical context."""
    plan = {
        "valid_until": (NOW + timedelta(hours=1)).isoformat(),
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(hours=1)).isoformat(),
                "devices": {POINT: {"power_w": 2300}},
            }
        ],
    }
    service.receive(observations(service), NOW)
    assert not service.execution_deviated(plan, NOW)
    if reset == "missing_power":
        midway = NOW + timedelta(seconds=30)
        body = observations(service, midway)
        body["points"][0]["power_w"] = None
        service.receive(body, midway)
        assert not service.execution_deviated(plan, midway)
    later = NOW + timedelta(seconds=120 if reset == "capture_gap" else 60)
    body = observations(service, later)
    if reset == "session":
        body["points"][0]["session_id"] = str(uuid4())
    elif reset == "setpoint":
        plan["steps"][0]["devices"][POINT]["power_w"] = 3000
    elif reset == "expired_plan":
        plan["valid_until"] = later.isoformat()
    service.receive(body, later)
    assert not service.execution_deviated(plan, later)
    if reset != "expired_plan":
        latest = later + timedelta(seconds=60)
        body["at"] = latest.isoformat()
        service.receive(body, latest)
        assert service.execution_deviated(plan, latest)


@pytest.mark.parametrize("catalogue_state", ["unknown", "linked", "missing"])
def test_missing_charger_separation_blocks_live_planning_instead_of_using_history(
    service, catalogue_state
):
    """Only a confirmed missing link instructs the user to change Energy settings."""
    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.home_assistant.observations import InputsUnavailable
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot

    service.appliances = ApplianceService(service.documents, service.consumers)
    inputs = InstallationProblem((Interval(NOW, 1, 0.3, 0, load_kwh=4),), (), (), (), 20000, 20000)
    original = InputSnapshot("snapshot", "config", NOW, "measurement", "forecast", "prices", inputs)
    live = LiveInputs(None, None, ev=service)
    live.prepare_snapshot = lambda snapshot, now: service.prepare(
        snapshot, None, now, "Europe/Amsterdam"
    )
    if catalogue_state == "unknown":
        service.consumers.catalogue_known = False
    elif catalogue_state == "missing":
        service.consumers.sync({"entities": [], "suggestions": {"consumers": []}})
    unavailable = live._prepare((NOW, None, original))
    assert isinstance(unavailable, InputsUnavailable)
    message = service.document(NOW, "Europe/Amsterdam")["issue"]
    if catalogue_state == "missing":
        assert str(unavailable) == "ev_energy_meter_missing"
        assert "sensor.charger_energy" in message
        assert "Refresh Home Assistant sources" in message
        service.consumers.sync(catalogue())
        capture_issue = InputsUnavailable("waiting_for_measurements")
        assert live._prepare(capture_issue) is capture_issue
        assert service.document(NOW, "Europe/Amsterdam")["issue"] is None
        assert (
            str(live._prepare((NOW, None, original))) == "appliance_forecast_boundary_unavailable"
        )
    else:
        assert str(unavailable) == "appliance_forecast_boundary_unavailable"
        assert "selected consumption devices and remaining household forecast" in message
        assert "check Consumption and cycles for forecast or history issues" in message
        assert "charging can be separated" not in message
    assert original.problem.intervals[0].load_kwh == 4


@pytest.mark.parametrize("other_ready", [False, True])
def test_missing_charger_forecast_keeps_ev_notice_when_shared_composition_is_ready(
    service, other_ready
):
    """A ready shared composition, including residual-only evidence, keeps the charger notice."""
    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot

    service.appliances = ApplianceService(service.documents, service.consumers)
    other = "sensor.other_consumer_energy"
    forecast = {
        "issued_at": NOW.isoformat(),
        "steps": [{"start": NOW.isoformat(), "duration_h": 2, "kwh": 1.0}],
    }
    result = {
        "residual": forecast,
        "residual_baseline": forecast,
        "devices": [],
        "configuration_version": service.consumers.version,
    }
    if other_ready:
        result["devices"] = [
            {
                "entity_id": other,
                "forecast": forecast,
                "baseline_forecast": forecast,
            }
        ]
        result["separated_entities"] = [other]
    service.consumers.result = result
    problem = InstallationProblem((Interval(NOW, 1, 0.3, 0, load_kwh=4),), (), (), (), 20000, 20000)
    original = InputSnapshot(
        "snapshot", "config", NOW, "measurement", "forecast", "prices", problem
    )

    prepared = service.prepare(original, None, NOW, "Europe/Amsterdam")

    assert prepared.appliance_evidence == ()
    assert service.appliances.issue_reason is None
    assert service.issue == "ev_forecast_boundary_unavailable"
    assert "automatic retry" in service.document(NOW, "Europe/Amsterdam")["issue"]


@pytest.mark.parametrize("active_forecast", ["forecast", "baseline_forecast"])
@pytest.mark.parametrize("incomplete_forecast", ["forecast", "baseline_forecast"])
def test_charger_coverage_failure_keeps_the_usable_shared_diagnosis(
    service, active_forecast, incomplete_forecast
):
    """Only an unusable active forecast blocks the shared composition as well."""
    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.home_assistant.observations import InputsUnavailable
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.optimization.domain import Interval
    from open_energy_planner.planning import InputSnapshot

    service.appliances = ApplianceService(service.documents, service.consumers)
    forecast = {
        "issued_at": NOW.isoformat(),
        "steps": [{"start": NOW.isoformat(), "duration_h": 2, "kwh": 1.0}],
    }
    charger = {
        "entity_id": "sensor.charger_energy",
        "forecast": forecast,
        "baseline_forecast": forecast,
    }
    charger[incomplete_forecast] = {**forecast, "steps": []}
    service.consumers.result = {
        "residual": forecast,
        "residual_baseline": forecast,
        "devices": [charger],
        "separated_entities": [charger["entity_id"]],
        "configuration_version": service.consumers.version,
    }
    demand = SimpleNamespace(
        forecast=SimpleNamespace(
            model="consumer-composite-v1" if active_forecast == "forecast" else "household"
        )
    )
    problem = InstallationProblem((Interval(NOW, 1, 0.3, 0, load_kwh=4),), (), (), (), 20000, 20000)
    original = InputSnapshot(
        "snapshot", "config", NOW, "measurement", "forecast", "prices", problem
    )
    live = LiveInputs(None, None, ev=service)
    live.prepare_snapshot = lambda snapshot, now: service.prepare(
        snapshot, demand, now, "Europe/Amsterdam"
    )

    unavailable = live._prepare((NOW, None, original))

    assert isinstance(unavailable, InputsUnavailable)
    message = service.document(NOW, "Europe/Amsterdam")["issue"]
    if active_forecast == incomplete_forecast:
        assert str(unavailable) == "appliance_forecast_boundary_unavailable"
        assert "selected consumption devices and remaining household forecast" in message
    else:
        assert str(unavailable) == "ev_forecast_boundary_unavailable"
        assert "charging can be separated from household consumption" in message
    assert original.problem.intervals[0].load_kwh == 4


@pytest.fixture
def service(ev_service):
    """Explicit fixture requests preserve the existing physical EV safety scenarios."""
    from tests.app.ev.support.devices import planned_requests

    planned_requests(ev_service)
    return ev_service


@pytest.mark.parametrize(
    ("control", "power", "report_age", "lead_seconds"),
    [
        ("on_off", 10501, None, 0),
        ("on_off", 11499, None, 0),
        ("on_off", 10500, None, 155),
        ("on_off", 11500, None, 155),
        ("on_off", 6, None, 155),
        ("on_off", None, None, 155),
        ("on_off", 10400, None, 155),
        ("variable", 7200, 0, 0),
        ("variable", 7200, 299, 0),
        ("variable", 7200, 300, 0),
        ("variable", 7200, None, 155),
        ("variable", 0, 0, 155),
        ("variable", 1399, 0, 155),
        ("variable", 11001, 0, 155),
    ],
)
def test_dispatch_lead_distinguishes_continuing_charge_from_a_new_start(
    service, control, power, report_age, lead_seconds
):
    """Continue a proved session and keep the new-start allowance for unusable power evidence."""
    configuration = settings()
    configuration["points"][0]["control"] = control
    service.configure(configuration, catalogue())
    body = observations(service)
    body["points"][0]["power_w"] = power
    if report_age is not None:
        body["points"][0]["power_reported_at"] = (NOW - timedelta(seconds=report_age)).isoformat()
    service.receive(body, NOW)
    service.assign(POINT, CAR, SESSION, NOW)

    (work,) = service.work(NOW, "Europe/Amsterdam")
    assert work.ready_at == NOW + timedelta(seconds=lead_seconds)
    (evidence,) = service._work_evidence((work,), NOW, 155)
    assert evidence.get("continuation_until") == (
        NOW + timedelta(seconds=155) if lead_seconds == 0 else None
    )
    assert service.work(NOW + timedelta(minutes=5), "Europe/Amsterdam") == ()


def test_startup_does_not_trigger_a_power_deviation_until_its_original_deadline(service):
    """Two low readings inside startup do not leave a pending early calculation."""
    body = observations(service)
    body["points"][0].update(power_w=0, startup={"vehicle_id": CAR, "started_at": NOW.isoformat()})
    service.receive(body, NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    plan = {
        "valid_until": (NOW + timedelta(minutes=5)).isoformat(),
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(minutes=5)).isoformat(),
                "devices": {POINT: {"power_w": 11000, "session_id": SESSION, "vehicle_id": CAR}},
            }
        ],
    }
    assert not service.execution_deviated(plan, NOW)
    for seconds, deviated in ((44, False), (60, False), (120, True)):
        now = NOW + timedelta(seconds=seconds)
        body["at"] = now.isoformat()
        if seconds == 60:
            body["points"][0].pop("startup")
        service.receive(body, now)
        assert service.execution_deviated(plan, now) is deviated
        assert service.startup_grid_allowance(plan, now) == (11000 if seconds < 60 else 0)


@pytest.mark.parametrize("control", ["on_off", "variable"])
def test_scheduled_start_can_overlap_replanning_before_the_first_power_report(service, control):
    """The already authorized start can continue with 59 seconds still unconfirmed."""
    configuration = settings()
    configuration["points"][0]["control"] = control
    service.configure(configuration, catalogue())
    body = observations(service)
    body["points"][0]["power_w"] = 0
    service.receive(body, NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    (initial,) = service.work(NOW, "Europe/Amsterdam")
    assert initial.ready_at == NOW + timedelta(seconds=155)
    plan = {
        "valid_until": (NOW + timedelta(minutes=5)).isoformat(),
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(minutes=5)).isoformat(),
                "devices": {POINT: {"power_w": 11000, "session_id": SESSION, "vehicle_id": CAR}},
            }
        ],
    }
    now = NOW + timedelta(seconds=1)
    (replacement,) = service.work(now, "Europe/Amsterdam", current_plan=plan)
    assert replacement.ready_at == now
    assert replacement.startup_delay_s == 59
    plan["ev_context"] = {
        "work": [
            {"point_id": POINT, "continuation_until": (now + timedelta(seconds=155)).isoformat()}
        ]
    }
    plan["input_snapshot"] = {
        "problem": {
            "ev_work": [
                {
                    "point_id": POINT,
                    "session_id": SESSION,
                    "vehicle_id": CAR,
                    "ready_at": replacement.ready_at.isoformat(),
                    "startup_delay_s": replacement.startup_delay_s,
                }
            ]
        }
    }
    plan["steps"][0]["start"] = now.isoformat()
    second = NOW + timedelta(seconds=44)
    (continued,) = service.work(second, "Europe/Amsterdam", current_plan=plan)
    assert continued.ready_at == second
    assert continued.startup_delay_s == 16
    now = NOW + timedelta(seconds=60)
    (expired,) = service.work(now, "Europe/Amsterdam", current_plan=plan)
    assert expired.ready_at == now + timedelta(seconds=155)


def test_later_positive_run_gets_its_own_startup_after_an_earlier_continuation(service):
    """A later ordinary start keeps its grace even if earlier work was allowed to continue."""
    startup = NOW + timedelta(minutes=15)
    now = startup + timedelta(seconds=1)
    body = observations(service)
    body["at"] = now.isoformat()
    body["points"][0]["power_w"] = 0
    service.receive(body, now)
    service.assign(POINT, CAR, SESSION, now)
    active = {"power_w": 11000, "session_id": SESSION, "vehicle_id": CAR}
    plan_end = (startup + timedelta(minutes=5)).isoformat()
    plan = {
        "valid_until": plan_end,
        "ev_context": {
            "work": [
                {
                    "point_id": POINT,
                    "continuation_until": (NOW + timedelta(seconds=155)).isoformat(),
                }
            ]
        },
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(minutes=5)).isoformat(),
                "devices": {POINT: active},
            },
            {
                "start": (NOW + timedelta(minutes=5)).isoformat(),
                "end": startup.isoformat(),
                "devices": {POINT: {**active, "power_w": 0}},
            },
            {"start": startup.isoformat(), "end": plan_end, "devices": {POINT: active}},
        ],
    }
    (replacement,) = service.work(now, "Europe/Amsterdam", current_plan=plan)
    assert replacement.ready_at == now
    assert replacement.startup_delay_s == 59


@pytest.mark.parametrize(
    ("control", "observed_w", "grid_limit_w", "opening_w"),
    [("on_off", 11000, 15000, 11000), ("variable", 7200, 7200, 7200)],
)
def test_charging_at_replan_can_use_the_opening_interval(
    service, control, observed_w, grid_limit_w, opening_w
):
    """A running session may charge immediately and a tighter grid cap can still stop it."""
    from open_energy_planner.appliances.ev.model import refine
    from open_energy_planner.installation.model import InstallationProblem
    from open_energy_planner.optimization.domain import Interval
    from tests.app.ev.support.solver import solve

    configuration = settings()
    configuration["points"][0]["control"] = control
    service.configure(configuration, catalogue())
    body = observations(service)
    body["points"][0]["power_w"] = observed_w
    body["points"][0]["power_reported_at"] = NOW.isoformat()
    service.receive(body, NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    (active,) = service.work(NOW, "Europe/Amsterdam")
    works = (replace(active, target_soc=active.initial_soc + 10),)
    next_price = NOW + timedelta(minutes=5)
    intervals = (
        Interval(NOW, 5 / 60, 0.05, 0),
        Interval(next_price, 3, 0.35, 0),
    )
    inputs = InstallationProblem(intervals, (), (), (), grid_limit_w, 15000)
    continuing_inputs = refine(inputs, works)
    continued = solve(continuing_inputs)
    delayed = refine(inputs, (replace(works[0], ready_at=NOW + timedelta(seconds=155)),))
    waiting = solve(delayed)
    constrained = solve(
        refine(
            replace(
                inputs,
                intervals=(
                    replace(intervals[0], load_kwh=(grid_limit_w - 1000) / 12000),
                    intervals[1],
                ),
            ),
            works,
        )
    )
    assert continued.flows[0].ev[0].power_w == pytest.approx(opening_w)
    assert sum(
        flow.ev[0].ac_kwh
        for interval, flow in zip(continuing_inputs.intervals, continued.flows, strict=True)
        if interval.start < next_price
    ) == pytest.approx(opening_w / 1000 * 5 / 60)
    assert waiting.flows[0].ev[0].power_w == 0
    assert next(
        step.start - NOW
        for step, flow in zip(delayed.intervals, waiting.flows, strict=True)
        if flow.ev[0].power_w > 0
    ) == timedelta(seconds=155)
    assert constrained.flows[0].ev[0].power_w == 0


def test_unidentified_car_is_never_planned_even_if_only_one_is_allowed(service):
    """A connected sensor proves presence, not identity. No default car is inferred."""
    service.receive(observations(service), NOW)
    assert service.work(NOW, "Europe/Amsterdam") == ()
    assert service.document(NOW, "Europe/Amsterdam")["points"][0]["status"] == "vehicle_unknown"


def test_explicit_car_uses_its_own_soc_capacity_power_and_local_departure(service):
    """Car B needs (70-20)% of 40 kWh = 20 kWh, capped at 7.4 kW and departing at 07:00 UTC."""
    service.receive(observations(service), NOW)
    service.assign(POINT, OTHER_CAR, SESSION, NOW)
    (work,) = service.work(NOW, "Europe/Amsterdam")
    assert work.required_kwh == 20
    assert work.maximum_w == 7400
    assert work.ready_at == NOW + timedelta(seconds=155)
    assert work.deadline == datetime(2026, 10, 27, 7, tzinfo=UTC)
    assert service.consumers.selected == (
        {"entity_id": "sensor.charger_energy", "weather_sensitive": False},
    )


def test_work_excludes_every_eligible_duplicate_vehicle_without_disabling_another_session(service):
    """A retained ambiguous assignment cannot emit two jobs for one vehicle."""
    configuration, sources = settings(), catalogue()
    second = {
        **configuration["points"][0],
        "id": OTHER_POINT,
        "energy_entity": "sensor.second_charger_energy",
        "power_entity": "sensor.second_charger_power",
        "connected_entity": "binary_sensor.second_charger_connected",
    }
    configuration["points"].append(second)
    for field in ("energy_entity", "power_entity", "connected_entity"):
        original = configuration["points"][0][field]
        metadata = next(entry for entry in sources["entities"] if entry["entity_id"] == original)
        sources["entities"].append({**metadata, "entity_id": second[field]})
    sources["suggestions"]["consumers"].append(
        {
            "entity_id": second["energy_entity"],
            "power_entity": second["power_entity"],
            "upstream": None,
        }
    )
    service.consumers.sync(sources)
    service.configure(configuration, sources, NOW)
    other_session = str(uuid4())
    capture = observations(service)
    capture["points"].append(
        {"id": OTHER_POINT, "session_id": other_session, "connected": True, "power_w": 0}
    )
    service.receive(capture, NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    service.assign(OTHER_POINT, OTHER_CAR, other_session, NOW)
    assert [work.vehicle_id for work in service.work(NOW, "Europe/Amsterdam")] == [CAR, OTHER_CAR]

    ambiguous = deepcopy(service.state)
    ambiguous["assignments"][OTHER_POINT]["vehicle_id"] = CAR
    service.commit(ambiguous)
    assert service.work(NOW, "Europe/Amsterdam") == ()

    stale = deepcopy(service.state)
    stale["assignments"][OTHER_POINT]["session_id"] = str(uuid4())
    service.commit(stale)
    (remaining,) = service.work(NOW, "Europe/Amsterdam")
    assert (remaining.point_id, remaining.vehicle_id, remaining.session_id) == (POINT, CAR, SESSION)


@pytest.mark.parametrize("vehicle_id, maximum_w", [(CAR, 11000), (OTHER_CAR, 3680)])
def test_fixed_point_uses_each_assigned_cars_rate_without_minimum_mismatch(
    service, vehicle_id, maximum_w
):
    """One 11-kW on/off point admits both 3x16-A and 1x16-A cars at their own fixed AC rate."""
    data = settings()
    data["vehicles"][1]["maximum_w"] = 3680
    data["points"][0].update(control="on_off", minimum_w=11000, maximum_w=11000)
    service.configure(data, catalogue())
    service.receive(observations(service), NOW)
    service.assign(POINT, vehicle_id, SESSION, NOW)
    (request,) = service.work(NOW, "Europe/Amsterdam")
    assert request.maximum_w == maximum_w
    assert request.minimum_w == maximum_w
    assert request.control == "on_off"


@pytest.mark.parametrize("power_source", [None, "sensor.replacement_power"])
def test_changed_energy_power_link_withdraws_work_until_settings_are_confirmed(
    service, power_source
):
    """Removing or replacing Energy's power link cannot continue scheduling against the old measurement."""
    service.receive(observations(service), NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    assert service.work(NOW, "Europe/Amsterdam")
    changed = catalogue()
    changed["suggestions"]["consumers"][0].pop("power_entity")
    if power_source:
        changed["suggestions"]["consumers"][0]["power_entity"] = power_source
        changed["entities"].append({**changed["entities"][3], "entity_id": power_source})
    service.consumers.sync(changed)
    assert service.work(NOW, "Europe/Amsterdam") == ()
    assert (
        service.document(NOW, "Europe/Amsterdam")["points"][0]["status"]
        == "energy_source_unavailable"
    )


def test_variable_point_still_rejects_a_vehicle_below_its_minimum(service):
    """A real variable-power lower bound remains mandatory and cannot admit a 3.68-kW car at 11 kW."""
    data = settings()
    data["vehicles"][1]["maximum_w"] = 3680
    data["points"][0].update(control="variable", minimum_w=11000, maximum_w=11000)
    service.configure(data, catalogue())
    service.receive(observations(service), NOW)
    service.assign(POINT, OTHER_CAR, SESSION, NOW)
    assert service.work(NOW, "Europe/Amsterdam") == ()


def test_reconnect_and_restart_never_reuse_a_previous_vehicle_assignment(service):
    """A new connection nonce or missing post-restart capture withdraws old car authorization."""
    zone = "Europe/Amsterdam"
    service.receive(observations(service), NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    assert service.work(NOW, zone)[0].vehicle_id == CAR
    assert service.document(NOW, zone)["points"][0]["vehicle_id"] == CAR
    history = service.request_history(catalogue())
    assert {request["vehicle_id"] for request in history["requests"]} == {CAR, OTHER_CAR}
    restored = EVService(service.documents, service.consumers, service.appliances)
    assert restored.work(NOW, zone) == ()
    assert restored.document(NOW, zone)["points"][0]["vehicle_id"] is None

    later = NOW + timedelta(seconds=5)
    new_session = str(uuid4())
    service.receive(observations(service, later, session=new_session), later)
    assert service.work(later, zone) == ()
    point = service.document(later, zone)["points"][0]
    assert point["actual"]["session_id"] == new_session
    assert point["vehicle_id"] is None
    assert point["status"] == "vehicle_unknown"
    assert point["session_request_status"] is None
    assert service.request_history(catalogue()) == history
    with pytest.raises(ValueError, match="fresh connected"):
        service.assign(POINT, CAR, SESSION, later)


def test_soc_updates_and_temporarily_missing_soc_preserve_identified_work(service):
    """Progress updates remaining kWh. Missing SoC retains the real anchor and fresh session requirement."""
    service.receive(observations(service), NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    revision = service.hard_revision(NOW, "Europe/Amsterdam")
    later = NOW + timedelta(seconds=5)
    service.receive(observations(service, later, soc=60), later)
    assert service.hard_revision(later, "Europe/Amsterdam") == revision
    assert service.work(later, "Europe/Amsterdam")[0].required_kwh == 12
    later += timedelta(seconds=5)
    service.receive(observations(service, later, soc=None), later)
    assert service.hard_revision(later, "Europe/Amsterdam") == revision
    assert service.work(later, "Europe/Amsterdam")[0].required_kwh == 12
    assert service.work(later + timedelta(minutes=2), "Europe/Amsterdam") == ()


def test_measurement_only_and_expired_reports_never_authorize_charging(service):
    """Read-only capability remains measured load, while a transport outage withdraws controllable EV eligibility."""
    data = settings()
    data["points"][0]["control"] = "read_only"
    service.configure(data, catalogue())
    service.receive(observations(service), NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    assert service.work(NOW, "Europe/Amsterdam") == ()
    assert service.document(NOW, "Europe/Amsterdam")["points"][0]["status"] == "measurement_only"
    assert service.live(NOW + timedelta(seconds=120)) == []


def test_target_and_one_off_departure_survive_backend_restart(service):
    """A request override survives restart without changing defaults or creating a next-day request."""
    service.intent(CAR, "target_soc", 85, NOW, "Europe/Amsterdam")
    override = NOW + timedelta(hours=2)
    service.intent(CAR, "departure_override", override.isoformat(), NOW, "Europe/Amsterdam")
    restored = EVService(service.documents, service.consumers, service.appliances)
    car = restored.state["vehicles"][0]
    assert car["target_soc"] == 80
    document = restored.document(NOW, "Europe/Amsterdam")
    request = document["vehicles"][0]["charging_request"]
    assert request["target_soc"] == 85
    assert request["departure"] == override.isoformat()
    restored.receive(observations(restored, override), override)
    assert (
        restored.document(override, "Europe/Amsterdam")["vehicles"][0]["charging_request"] is None
    )
    assert restored.state["requests"][request["id"]]["status"] == "expired"
    assert len(restored.state["requests"]) == 2


@pytest.mark.parametrize("change", ["unknown_meter", "duplicate_soc", "overlap", "unbounded_power"])
def test_invalid_configuration_leaves_the_committed_database_unchanged(service, change):
    """Invalid discovery membership or physical limits cannot replace the current EV settings."""
    before = deepcopy(service.state)
    invalid = settings()
    if change == "unknown_meter":
        invalid["points"][0]["energy_entity"] = "sensor.not_in_energy"
    elif change == "duplicate_soc":
        invalid["vehicles"][1]["soc_entity"] = "sensor.car_soc"
    elif change == "overlap":
        invalid["points"].append({**invalid["points"][0], "id": OTHER_POINT})
    else:
        invalid["vehicles"][0]["maximum_w"] = float("inf")
    with pytest.raises(ValueError):
        service.configure(invalid, catalogue())
    assert service.state == before
    assert EVService(service.documents, service.consumers, service.appliances).state == before


@pytest.mark.parametrize("attribute", ["", " sampled_at", "sampled_at\n", "x" * 65, True])
def test_invalid_vehicle_timestamp_attribute_preserves_saved_configuration(service, attribute):
    """Reject malformed source attribute names before writing any typed or Energy settings."""
    before = service.configuration_version
    selected = service.consumers.selected
    data = settings()
    data["vehicles"][0]["soc_timestamp_attribute"] = attribute
    with pytest.raises(ValueError, match="Invalid SoC sample timestamp attribute"):
        service.configure(data, catalogue())
    restored = EVService(service.documents, service.consumers, service.appliances)
    assert service.configuration_version == restored.configuration_version == before
    assert service.consumers.selected == selected


def test_small_ha_clock_skew_is_fresh_but_never_extends_maximum_report_age(service):
    """A HA clock two seconds ahead stays usable. Six seconds ahead and age 120 seconds are rejected/unavailable."""
    ahead = NOW + timedelta(seconds=2)
    service.receive(observations(service, ahead), NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    assert service.work(NOW, "Europe/Amsterdam")
    assert service.vehicle_readings(NOW)
    assert service.live(ahead + timedelta(seconds=119))
    assert service.live(ahead + timedelta(seconds=120)) == []
    assert service.vehicle_readings(ahead + timedelta(seconds=120))[CAR]["soc"] == 50
    assert service.work(ahead + timedelta(seconds=120), "Europe/Amsterdam") == ()
    before = deepcopy(service.report)
    with pytest.raises(ValueError, match="future"):
        service.receive(observations(service, NOW + timedelta(seconds=6)), NOW)
    assert service.report == before


@pytest.mark.parametrize(
    "fault, reason",
    [
        ("future_soc", "SoC provenance is invalid"),
        ("future_reported_soc", "SoC provenance is invalid"),
        ("ha_report_attribute", "SoC provenance is invalid"),
        ("ha_state_attribute", "SoC provenance is invalid"),
        ("field_precedence", "EV report membership mismatch"),
        ("unknown_soc", "Unknown SoC cannot have a claimed measurement timestamp"),
        ("unbound_recognition", "Invalid vehicle recognition evidence"),
    ],
)
def test_invalid_vehicle_evidence_leaves_accepted_report_and_telemetry_intact(
    service, fault, reason
):
    """Reject vehicle evidence before changing a valid report or its retained SoC estimate."""
    service.receive(observations(service), NOW)
    before = deepcopy((service.report, service.telemetry, service.state))
    later = NOW + timedelta(seconds=10)
    invalid = observations(service, later)
    car = invalid["vehicles"][0]
    if fault == "future_soc":
        car["observed_at"] = (later + timedelta(seconds=6)).isoformat()
    elif fault == "future_reported_soc":
        car["reported_at"] = (later + timedelta(seconds=6)).isoformat()
    elif fault == "ha_report_attribute":
        car.update(soc=60, source_timestamp_attribute="sampled_at")
    elif fault == "ha_state_attribute":
        car.update(soc=60, timestamp_kind="ha_state", source_timestamp_attribute={"claimed": True})
    elif fault == "field_precedence":
        car["soc"] = None
        invalid["points"] = []
    elif fault == "unknown_soc":
        car["soc"] = None
    else:
        car["connected"] = {
            "value": True,
            "observed_at": later.isoformat(),
            "reported_at": later.isoformat(),
            "timestamp_kind": "ha_state",
        }
    with pytest.raises(ValueError, match=reason):
        service.receive(invalid, later)
    assert (service.report, service.telemetry, service.state) == before
    reloaded = EVService(service.documents, service.consumers, service.appliances)
    assert (reloaded.telemetry, reloaded.state) == before[1:]


def test_removing_energy_consumer_withdraws_ev_work_without_deleting_history(service):
    """A removed Energy meter revokes current charging eligibility and changes the hard revision, retaining saved intent."""
    service.receive(observations(service), NOW)
    service.assign(POINT, CAR, SESSION, NOW)
    revision = service.hard_revision(NOW, "Europe/Amsterdam")
    before = deepcopy(service.state)
    service.consumers.sync({"entities": [], "suggestions": {"consumers": []}})
    assert service.work(NOW, "Europe/Amsterdam") == ()
    assert service.hard_revision(NOW, "Europe/Amsterdam") != revision
    assert (
        service.document(NOW, "Europe/Amsterdam")["points"][0]["status"]
        == "energy_source_unavailable"
    )
    assert service.state == before


def test_expired_connection_does_not_erase_retained_soc(service):
    """An outage withdraws connection readiness while preserving labelled last-known SoC."""
    service.receive(observations(service), NOW)
    data = service.document(NOW + timedelta(minutes=6), "Europe/Amsterdam")
    assert all(vehicle["actual"]["basis"] == "last_known" for vehicle in data["vehicles"])
    assert data["points"][0]["status"] == "telemetry_unavailable"


def test_unchanged_soc_is_usable_only_while_integration_reports_are_current(service):
    """An eight-hour-old HA SoC supports identified charging, but a two-minute bridge outage still revokes it."""
    body = observations(service)
    old = (NOW - timedelta(hours=8)).isoformat()
    for vehicle in body["vehicles"]:
        vehicle["observed_at"] = vehicle["reported_at"] = old
    service.receive(body, NOW)
    service.assign(POINT, OTHER_CAR, SESSION, NOW)
    assert service.work(NOW, "Europe/Amsterdam")[0].required_kwh == 20
    assert service.vehicle_readings(NOW)[OTHER_CAR]["observed_at"] == old
    assert service.work(NOW + timedelta(minutes=2), "Europe/Amsterdam") == ()


def test_cross_kind_identity_collision_cannot_merge_virtual_car_and_point_devices(service):
    """A vehicle and point sharing an ID would collide in HA. Reject it before committing either record."""
    invalid = settings()
    invalid["points"][0]["id"] = CAR
    with pytest.raises(ValueError, match="distinct identities"):
        service.configure(invalid, catalogue())


def test_current_ev_capture_retains_old_sample_metadata_without_rejecting_available_soc(service):
    """A current capture can carry a two-hour-old unchanged SoC. Preserve its original sample time and value."""
    data = settings()
    data["vehicles"][0]["soc_timestamp_attribute"] = "sampled_at"
    service.configure(data, catalogue())
    report = observations(service)
    report["vehicles"][0].update(
        timestamp_kind="device_sample", observed_at=(NOW - timedelta(hours=2)).isoformat()
    )
    service.receive(report, NOW)
    assert service.report["vehicles"][0]["observed_at"] == (NOW - timedelta(hours=2)).isoformat()
    assert service.vehicle_readings(NOW)
    assert service.vehicle_readings(NOW + timedelta(minutes=2))[CAR]["basis"] == "last_known"


def test_daily_departure_obeys_dst_without_creating_two_fallback_departures():
    """02:30 does not exist in Amsterdam on 29 March 2026. A fallback day's second occurrence is not another departure."""
    car = {"departure_time": "02:30"}
    assert departure(car, datetime(2026, 3, 29, 0, tzinfo=UTC), "Europe/Amsterdam") == datetime(
        2026, 3, 30, 0, 30, tzinfo=UTC
    )
    assert departure(
        car, datetime(2026, 10, 25, 0, 45, tzinfo=UTC), "Europe/Amsterdam"
    ) == datetime(2026, 10, 26, 1, 30, tzinfo=UTC)


def test_consumer_api_preserves_saved_charging_membership_without_timezone(service):
    """Persisted point ownership stays readable when the current HA catalogue loses timezone and meter discovery."""
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.demand.consumer_api import register
    from open_energy_planner.runtime.settings_reads import ApplicationStateLock, mark_command_free

    async def scenario():
        """Read the consumer endpoint without invoking the timezone-dependent EV status document."""
        service.consumers.sync({"entities": [], "suggestions": {"consumers": []}})
        app = web.Application()
        demand = SimpleNamespace(consumers=service.consumers, forecast=None)
        thermal = SimpleNamespace(meters=frozenset({"sensor.boiler_energy"}))
        lock = ApplicationStateLock()
        appliances = ApplianceService(service.documents, service.consumers)
        lock.bind_settings(appliances, demand, service, thermal)
        register(app, demand, lock, service, thermal, mark_command_free=mark_command_free)
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/v1/consumers")
            assert response.status == 200
            body = await response.json()
            assert body["charging_meters"] == ["sensor.charger_energy"]
            assert body["thermal_meters"] == ["sensor.boiler_energy"]
            assert body["options"] == []

    asyncio.run(scenario())


@pytest.mark.parametrize("phases, power, efficiency", [(1, 3680, 85), (3, 4100, 87)])
def test_phase_defaults_persist_and_reach_ev_work(service, phases, power, efficiency):
    """A saved mode materializes the preset, and the configured car supplies it to planning."""
    data = settings()
    data["vehicles"][0]["charging_phases"] = phases
    service.configure(data, catalogue(), NOW)
    restored = EVService(service.documents, service.consumers, service.appliances)
    restored.receive(observations(restored), NOW)
    restored.assign(POINT, CAR, SESSION, NOW)
    (work,) = restored.work(NOW, "Europe/Amsterdam")
    assert (power, efficiency) in work.efficiency_stages
    assert (power, power * efficiency / 100) in work.delivery_points
    recorded = restored.document(NOW, "Europe/Amsterdam")["vehicles"][0]
    assert recorded["charging_phases"] == phases
    assert {"power_w": power, "efficiency_percent": efficiency} in recorded["efficiency_stages"]


@pytest.mark.parametrize(
    "phases, stages",
    [
        (True, [{"power_w": 2300, "efficiency_percent": 80}]),
        (None, [{"power_w": 2300, "efficiency_percent": 80}]),
        (1, []),
        (3, [{"power_w": 4100, "efficiency_percent": 101}]),
        (
            1,
            [
                {"power_w": 2300, "efficiency_percent": 90},
                {"power_w": 2400, "efficiency_percent": 80},
            ],
        ),
    ],
)
def test_invalid_vehicle_efficiency_preserves_configuration(service, phases, stages):
    """Reject impossible or ambiguous curves before committing a replacement."""
    before = service.configuration_version
    data = settings()
    data["vehicles"][0].update(charging_phases=phases, efficiency_stages=stages)
    with pytest.raises(ValueError):
        service.configure(data, catalogue(), NOW)
    assert service.configuration_version == before


def test_vehicle_efficiency_is_detached_from_submitted_configuration(service):
    """A caller cannot mutate the committed curve through its submitted dictionaries or list."""
    data = settings()
    stages = [{"power_w": 3680, "efficiency_percent": 85}]
    data["vehicles"][0].update(charging_phases=1, efficiency_stages=stages)
    service.configure(data, catalogue(), NOW)
    version = service.configuration_version

    stages[0]["efficiency_percent"] = 101
    stages.append({"power_w": 7000, "efficiency_percent": 80})
    assert service.configuration_version == version
    assert service.state["vehicles"][0]["efficiency_stages"] == [
        {"power_w": 3680, "efficiency_percent": 85}
    ]
