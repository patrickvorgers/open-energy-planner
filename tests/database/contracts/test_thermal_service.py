"""Thermal authority, durable settings and complete forecast admission."""

from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from math import exp
from types import SimpleNamespace
from uuid import uuid4

import pytest

from open_energy_planner.appliances.cycles.service import ApplianceService
from open_energy_planner.appliances.ev.service import EVService
from open_energy_planner.appliances.forecasting import (
    ConsumerForecasts,
    ForecastIssue,
    build_components,
)
from open_energy_planner.appliances.thermal.service import ThermalService
from open_energy_planner.demand.calculation.model import DemandConfiguration, EnergyTerm
from open_energy_planner.history.model import EnergyHistory, EnergyHour
from open_energy_planner.installation.commands import execution_document, plan_document
from open_energy_planner.installation.model import InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.domain import Interval
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.storage.adapters.documents import SqlDocuments
from tests.app.ev.support.devices import planned_requests
from tests.app.thermal.test_room_preheating import METER, ROOM, application, evidence
from tests.database.contracts.test_plan_archive_backends import archive, archive_location
from tests.database.support.thermal import DEVICE, ENERGY, catalogue, settings

__all__ = ["archive", "archive_location"]

NOW = datetime(2026, 10, 26, 12, tzinfo=UTC)


@pytest.fixture
def service(archive):
    """Exercise real SQL transactions in the same namespaces used by app startup."""
    _, engine, _ = archive
    documents = SqlDocuments(engine, "planning")
    consumers = ConsumerForecasts(SqlDocuments(engine, "demand"))
    consumers.sync(catalogue())
    appliances = ApplianceService(documents, consumers)
    ev = EVService(documents, consumers, appliances)
    app = ThermalService(documents, consumers, appliances, ev)
    app.configure(settings(), catalogue())
    return app


def report(service, *, observed=NOW, temperature=55, power=0):
    """Report explicit actuals. Zero electrical power does not imply a zero tank temperature."""
    return {
        "configuration_version": service.configuration_version,
        "at": NOW.isoformat(),
        "readings": [
            {
                "id": DEVICE,
                "temperature_c": temperature,
                "power_w": power,
                "observed_at": observed.isoformat(),
            }
        ],
    }


def test_application_and_mode_history_restore_without_restoring_current_mode(service):
    """Restore both settings and archived mode reports while a restarted app awaits fresh reports."""
    sources = [{"energy_entity": ENERGY, "allow_scheduling": False}]
    applications = [
        {
            "id": str(uuid4()),
            "kind": "hot_water",
            "name": name,
            "area_id": None,
            "climate_entity": None,
            "maximum_preheat_c": None,
            "sources": sources,
        }
        for name in ("Primary tank", "Utility tank")
    ]
    configuration = {**settings(), "applications": applications}
    service.configure(configuration, catalogue())
    identity = applications[0]["id"]
    service.report_mode(ENERGY, identity, NOW)
    assert service.document(NOW)["source_modes"][ENERGY]["application_id"] == identity
    service.configure(configuration, catalogue())
    assert service.document(NOW)["source_modes"][ENERGY]["application_id"] == identity

    restored = ThermalService(service.documents, service.consumers, service.appliances, service.ev)
    assert restored.state == configuration
    assert restored.meters == {ENERGY}
    assert restored.source_mode_history[ENERGY] == [
        {"application_id": identity, "observed_at": NOW.isoformat()}
    ]
    assert restored.document(NOW)["source_modes"] == {}

    unlinked = deepcopy(configuration)
    unlinked["applications"][0]["sources"] = []
    service.configure(unlinked, catalogue())
    service.configure(configuration, catalogue())
    assert service.document(NOW + timedelta(minutes=1))["source_modes"] == {}
    assert service.source_mode_history == restored.source_mode_history


def test_mode_attribution_reports_a_shorter_window_only_at_retention_capacity(service):
    """Exclude earlier hours only when the bounded archive cannot cover the ordinary window."""
    first_hour = NOW - timedelta(days=9)
    hour = timedelta(hours=1)
    service.consumers.histories[ENERGY] = EnergyHistory(
        ENERGY,
        tuple(
            EnergyHour(first_hour + offset * hour, total, total)
            for offset, total in enumerate((0, 2, 5, 9), start=-1)
        ),
    )
    reports = [
        {
            "application_id": "water",
            "observed_at": (first_hour + timedelta(minutes=3 * step)).isoformat(),
        }
        for step in range(1, 4097)
    ]
    service.source_mode_history[ENERGY] = reports
    sources = {ENERGY: {"options": [{"id": "water"}]}}
    assert service.mode_attribution(sources, NOW)[ENERGY] == {
        "applications_kwh": {"water": 7},
        "unknown_kwh": 0,
        "retained_from": (first_hour + hour).isoformat(),
    }

    reports.pop()
    assert service.mode_attribution(sources, NOW)[ENERGY] == {
        "applications_kwh": {"water": 7},
        "unknown_kwh": 2,
    }


def test_thermostat_target_expires_when_current_integration_captures_stop(service):
    """The original thermostat timestamp stays intact as current captures keep the target fresh."""
    identity = str(uuid4())
    thermostat = "climate.room"
    discovery = catalogue()
    discovery["areas"] = [{"id": "room", "name": "Room"}]
    discovery["entities"].append({"entity_id": thermostat})
    configuration = settings()
    configuration["applications"] = [
        {
            "id": identity,
            "kind": "space_heating",
            "area_id": "room",
            "name": "Room",
            "climate_entity": thermostat,
            "maximum_preheat_c": 0.5,
            "sources": [{"energy_entity": ENERGY, "allow_scheduling": True}],
        }
    ]
    service.configure(configuration, discovery)
    observed_at = (NOW - timedelta(minutes=30)).isoformat()
    row = {
        "id": identity,
        "entity_id": thermostat,
        "temperature_c": 19,
        "target_c": 20,
        "observed_at": observed_at,
    }
    capture = {**report(service), "climate": [row]}
    service.receive(capture, NOW)
    saved = service.document(NOW, discovery)["applications"][0]
    assert saved["actual"] == {**row, "captured_at": NOW.isoformat()}
    assert saved["preheat_limit_c"] == 20.5

    expired_at = NOW + timedelta(minutes=5)
    expired = service.document(expired_at, discovery)["applications"][0]
    assert expired["actual"] is None
    assert expired["preheat_limit_c"] is None
    service.receive({**capture, "at": expired_at.isoformat()}, expired_at)
    refreshed = service.document(expired_at, discovery)["applications"][0]
    assert refreshed["actual"] == {**row, "captured_at": expired_at.isoformat()}
    assert refreshed["preheat_limit_c"] == 20.5


def snapshot():
    """Total household demand is 1 kWh, of which the boiler baseline contributes 0.4 kWh."""
    inputs = InstallationProblem((Interval(NOW, 1, 0.3, 0, load_kwh=1),), (), (), (), 5000, 5000)
    return InputSnapshot("snapshot", "config", NOW, "measurement", "forecast", "prices", inputs)


def forecasts(service):
    """Archive independent residual and boiler component forecasts over the whole hour."""

    def forecast(energy):
        """Represent an issued prediction without any knowledge of later measurements."""
        return {
            "issued_at": NOW.isoformat(),
            "steps": [
                {"start": NOW.isoformat(), "duration_h": 1, "kwh": energy},
            ],
        }

    service.consumers.result = {
        "residual_baseline": forecast(0.6),
        "devices": [
            {"entity_id": ENERGY, "forecast": forecast(0.4), "baseline_forecast": forecast(0.4)}
        ],
    }


def prepare(service, now=NOW):
    """Use production preparation and real consumer evidence, without fabricating a residual result."""
    return service.prepare(snapshot(), SimpleNamespace(), now, "Europe/Amsterdam")


def test_room_planning_uses_one_meter_and_withdraws_on_target_changes_or_sharing(service):
    """Admit a calibrated source, retain baseline until dispatch and never authorize shared heat."""
    metadata = catalogue()
    metadata["areas"] = [{"id": "room", "name": "Room"}]
    metadata["entities"].extend(
        [
            {"entity_id": METER, "device_class": "energy", "unit": "kWh"},
            {"entity_id": "climate.room"},
        ]
    )
    metadata["suggestions"]["consumers"].append({"entity_id": METER, "upstream": None})
    service.consumers.sync(metadata)
    config = settings()
    config["stores"][0]["enabled"] = False
    room = application()
    config["applications"] = [room]
    service.configure(config, metadata)
    indoor, outdoor, history = evidence()
    service.room_history[service.room_history_id(room)] = indoor
    service.consumers.histories[METER] = history
    component = {
        "issued_at": NOW.isoformat(),
        "steps": [{"start": NOW.isoformat(), "duration_h": 1, "kwh": 0.2}],
    }
    service.consumers.result = {
        "residual_baseline": {
            "issued_at": NOW.isoformat(),
            "steps": [{"start": NOW.isoformat(), "duration_h": 1, "kwh": 0.6}],
        },
        "devices": [
            {
                "entity_id": entity,
                "forecast": component,
                "baseline_forecast": component,
            }
            for entity in (ENERGY, METER)
        ],
    }
    live = SimpleNamespace(
        temperatures=outdoor,
        live_temperatures=(SimpleNamespace(start=NOW, celsius=8),),
        live_weather_until=NOW + timedelta(hours=2),
    )

    def observe(target, now, plan=None, *, observed_at=None, active_plan_id=None):
        """Send a current room capture with independent thermostat provenance."""
        service.receive(
            {
                "configuration_version": service.configuration_version,
                "at": now.isoformat(),
                "readings": [],
                "climate": [
                    {
                        "id": ROOM,
                        "entity_id": "climate.room",
                        "temperature_c": 20.28,
                        "target_c": target,
                        "heat_mode": True,
                        "observed_at": (observed_at or now).isoformat(),
                        **(
                            {"active_mode": "direct_heating", "active_plan_id": active_plan_id}
                            if active_plan_id
                            else {}
                        ),
                    }
                ],
            },
            now,
            plan,
        )

    observed_at = NOW - timedelta(minutes=30)
    observe(20, NOW, observed_at=observed_at)
    prepared = service.prepare(snapshot(), live, NOW, "Europe/Amsterdam")
    (work,) = prepared.problem.thermal_work
    assert work.device_id == ROOM
    assert work.minimum_c == 20
    assert work.terminal_c == 20
    assert prepared.thermal_evidence[0]["configuration"]["energy_entity"] == METER
    assert prepared.thermal_evidence[0]["reading"]["observed_at"] == observed_at.isoformat()
    assert prepared.thermal_evidence[0]["reading"]["captured_at"] == NOW.isoformat()
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(
        0.8 + 0.2 * (work.ready_at - NOW).total_seconds() / 3600
    )
    _assert_room_continuation(service, live, observe, prepared)
    observe(20.2, NOW + timedelta(seconds=10))
    assert service.revision != prepared.thermal_revision
    observe(
        20.6,
        NOW + timedelta(seconds=20),
        {"thermal_context": {"devices": [prepared.thermal_evidence[0]["configuration"]]}},
    )
    assert service.fresh_climate(ROOM, NOW + timedelta(seconds=20)) is None

    unrated = deepcopy(config)
    unrated["applications"][0]["sources"][0].pop("full_load_power_w")
    service.configure(unrated, metadata)
    unrated_at = NOW + timedelta(seconds=25)
    observe(20, unrated_at)
    forecast_only = service.prepare(snapshot(), live, unrated_at, "Europe/Amsterdam")
    assert forecast_only.problem.thermal_work == ()
    assert sum(step.load_kwh for step in forecast_only.problem.intervals) == pytest.approx(1)
    status = service.document(unrated_at, metadata)["applications"][0]["planning_status"]
    assert "electrical input at full load" in status

    saved = deepcopy(config)
    tank = {
        "id": str(uuid4()),
        "kind": "hot_water",
        "name": "Water",
        "area_id": None,
        "climate_entity": None,
        "maximum_preheat_c": None,
        "sources": [{"energy_entity": METER, "allow_scheduling": False}],
    }
    saved["applications"].append(tank)
    service.configure(saved, metadata)
    observe(20, NOW + timedelta(seconds=30))
    shared = service.prepare(snapshot(), live, NOW + timedelta(seconds=30), "Europe/Amsterdam")
    assert shared.problem.thermal_work == ()
    assert sum(step.load_kwh for step in shared.problem.intervals) == pytest.approx(1)

    next_hour = NOW + timedelta(hours=1)
    observe(20, next_hour, observed_at=observed_at)
    assert next_hour not in service.room_history[service.room_history_id(room)]


def _assert_room_continuation(service, live, observe, prepared):
    """Replan only the accepted active command and replace exactly its forecast window."""
    (work,) = prepared.problem.thermal_work
    observed_at = datetime.fromisoformat(prepared.thermal_evidence[0]["reading"]["observed_at"])
    plan_id = str(uuid4())
    previous = {
        "plan_id": plan_id,
        "valid_until": (NOW + timedelta(minutes=15)).isoformat(),
        "thermal_context": {"devices": [prepared.thermal_evidence[0]["configuration"]]},
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(minutes=15)).isoformat(),
                "devices": {ROOM: {"power_w": work.heater_w}},
            }
        ],
    }
    for target, report, reported_plan, expected_ready in (
        (20, NOW, str(uuid4()), work.ready_at),
        (20, observed_at, plan_id, work.ready_at),
        (20.2, NOW, plan_id, work.ready_at),
        (20, NOW, plan_id, NOW),
    ):
        observe(target, NOW, previous, observed_at=report, active_plan_id=reported_plan)
        replacement = service.prepare(
            snapshot(), live, NOW, "Europe/Amsterdam", current_plan=previous
        )
        (replacement_work,) = replacement.problem.thermal_work
        assert replacement_work.ready_at == expected_ready
        assert replacement_work.initially_heating is (expected_ready == NOW)
        replaced = sum(step.load_kwh for step in replacement.problem.intervals)
        assert replaced == pytest.approx(0.8 + 0.2 * (expected_ready - NOW).total_seconds() / 3600)

    for current in (None, {**previous, "plan_id": str(uuid4())}, {**previous, "steps": []}):
        scoped = service.prepare(snapshot(), live, NOW, "Europe/Amsterdam", current_plan=current)
        (scoped_work,) = scoped.problem.thermal_work
        assert scoped_work.ready_at == work.ready_at
        assert not scoped_work.initially_heating
    assert service.fresh_climate(ROOM, NOW)["active_plan_id"] == plan_id


def test_preparation_does_not_refine_when_no_room_can_be_scheduled(service, monkeypatch):
    """Usable weather alone does not require duplicating planning intervals or changing baseline."""
    from open_energy_planner.appliances.thermal import service as thermal_service

    actual_refine = thermal_service.refine
    refined = []

    def track_refinement(problem, ready):
        refined.append(problem)
        return actual_refine(problem, ready)

    monkeypatch.setattr(thermal_service, "refine", track_refinement)
    current = snapshot()
    demand = SimpleNamespace(
        live_temperatures=(SimpleNamespace(start=NOW, celsius=8),),
        live_weather_until=NOW + timedelta(hours=1),
    )

    prepared = service.prepare(current, demand, NOW, "Europe/Amsterdam")

    assert prepared.problem is current.problem
    assert prepared.thermal_evidence == ()
    assert not refined


def test_real_mixed_preparation_preserves_cycle_ev_thermal_ownership_through_publication(service):
    """The real thermal-to-EV-to-cycle chain separates .7 kWh once and publishes all three owned loads."""
    from open_energy_planner.optimization.adapters.highs import HighsSolver
    from tests.app.ev.support.devices import CAR, POINT, SESSION, observations
    from tests.app.ev.support.devices import catalogue as ev_catalogue
    from tests.app.ev.support.devices import settings as ev_settings

    cycle_entity = "sensor.cycle_energy"
    discovery = catalogue()
    charging = ev_catalogue()
    discovery["entities"].extend(charging["entities"])
    discovery["entities"].append({"entity_id": cycle_entity})
    discovery["suggestions"]["consumers"].extend(charging["suggestions"]["consumers"])
    discovery["suggestions"]["consumers"].append({"entity_id": cycle_entity, "upstream": None})
    service.consumers.sync(discovery)
    charging_settings = ev_settings()
    charging_settings["vehicles"][0].update(target_soc=51, departure_time="14:00")
    service.ev.configure(charging_settings, discovery)
    planned_requests(service.ev, NOW)
    service.ev.receive(observations(service.ev), NOW)
    service.ev.assign(POINT, CAR, SESSION, NOW)
    service.consumers.save(
        (*service.consumers.selected, {"entity_id": cycle_entity, "weather_sensitive": False}),
        service.consumers.version,
    )
    service.appliances.configure(cycle_entity, True)
    service.appliances.set_manual_profile(cycle_entity, 15, 0.25, service.appliances.revision)
    service.appliances.submit(cycle_entity, "ready-cycle", NOW, NOW + timedelta(hours=1), NOW)
    forecasts(service)
    component_result = service.consumers.result
    component_result["residual_baseline"]["steps"][0]["kwh"] = 0.3
    for entity, energy in (("sensor.charger_energy", 0.2), (cycle_entity, 0.1)):
        forecast = deepcopy(component_result["residual_baseline"])
        forecast["steps"][0]["kwh"] = energy
        component_result["devices"].append(
            {"entity_id": entity, "forecast": deepcopy(forecast), "baseline_forecast": forecast}
        )
    service.receive(report(service), NOW)
    prepared = prepare(service)
    assert (
        len(prepared.problem.appliances)
        == len(prepared.problem.ev_work)
        == len(prepared.problem.thermal_work)
        == 1
    )
    assert {component.entity_id for component in prepared.load_components} == {
        None,
        ENERGY,
        cycle_entity,
        "sensor.charger_energy",
    }
    # All historical charger expectation is removed, including before dispatch readiness.
    assert sum(interval.load_kwh for interval in prepared.problem.intervals) == pytest.approx(0.3)
    solved = HighsSolver().solve(prepared.problem)
    assert solved.plan is not None, solved.stop_reason
    costs = validate(prepared.problem, solved.plan)
    published = plan_document(prepared, solved, costs, NOW)
    assert len(published["appliance_schedule"]) == 1
    assert len(published["ev_context"]["work"]) == 1
    assert len(published["thermal_context"]["devices"]) == 1


def test_configuration_is_immutable_and_survives_restart_without_restoring_current_actuals(service):
    """Caller mutation cannot alter durable settings. Restart restores settings but requires fresh telemetry."""
    candidate = settings()
    service.configure(candidate, catalogue())
    version = service.configuration_version
    candidate["stores"][0]["maximum_c"] = 90
    service.receive(report(service), NOW)
    assert service.state["stores"][0]["maximum_c"] == 70
    restored = ThermalService(service.documents, service.consumers, service.appliances, service.ev)
    assert restored.configuration_version == version
    assert restored.document(NOW)["devices"][0]["actual"] is None
    assert restored.eligible(NOW) == []


def test_configuration_rejects_non_energy_meter_without_changing_saved_state(service):
    """A normal sensor outside the Energy catalogue cannot become a controlled heat store."""
    candidate = settings()
    candidate["stores"][0]["energy_entity"] = "sensor.unregistered"
    version = service.configuration_version
    with pytest.raises(ValueError):
        service.configure(candidate, catalogue())
    assert service.configuration_version == version


@pytest.mark.parametrize(
    "field,value",
    [("temperature_c", None), ("power_w", None), ("temperature_c", True), ("power_w", -1)],
)
def test_missing_or_invalid_actuals_never_become_zero(service, field, value):
    """Unavailable physical evidence cannot authorize replacement of the household baseline."""
    body = report(service)
    body["readings"][0][field] = value
    with pytest.raises(ValueError):
        service.receive(body, NOW)
    assert service.document(NOW)["devices"][0]["actual"] is None
    assert prepare(service).problem.thermal_work == ()


def test_stale_and_out_of_order_reports_do_not_replace_newer_temperature(service):
    """An earlier valid report and an expired report must not overwrite the 55-C current reading."""
    service.receive(report(service), NOW)
    for captured in (NOW - timedelta(seconds=1), NOW - timedelta(minutes=6)):
        body = report(service, observed=captured, temperature=10)
        body["at"] = captured.isoformat()
        with pytest.raises(ValueError):
            service.receive(body, NOW)
    assert service.document(NOW)["devices"][0]["actual"]["temperature_c"] == 55
    assert service.document(NOW + timedelta(minutes=5))["devices"][0]["actual"] is None


def test_unchanged_thermal_values_keep_provenance_but_capture_expiry_still_applies(service):
    """A stable tank at 55 C and zero watts remains measurable without an invented recent sensor timestamp."""
    observed = NOW - timedelta(hours=8)
    service.receive(report(service, observed=observed), NOW)
    actual = service.document(NOW)["devices"][0]["actual"]
    assert actual["temperature_c"] == 55
    assert actual["power_w"] == 0
    assert service.readings[DEVICE]["observed_at"] == observed.isoformat()
    assert service.document(NOW + timedelta(minutes=5))["devices"][0]["actual"] is None


def test_old_sensor_timestamp_does_not_override_thermal_capture_order(service):
    """Newer complete captures accept old sensor metadata. An empty newer capture cannot be undone by an older report."""
    service.receive(report(service), NOW)
    later = NOW + timedelta(seconds=5)
    body = report(service, observed=NOW - timedelta(hours=8), temperature=54)
    body["at"] = later.isoformat()
    service.receive(body, later)
    assert service.document(later)["devices"][0]["actual"]["temperature_c"] == 54
    empty = {**body, "at": (later + timedelta(seconds=5)).isoformat(), "readings": []}
    service.receive(empty, later + timedelta(seconds=5))
    with pytest.raises(ValueError, match="capture went backwards"):
        service.receive(body, later + timedelta(seconds=5))
    assert service.readings == {}


def test_complete_components_remove_boiler_baseline_once_and_freeze_provenance(service):
    """Replace the original 1-kWh household boundary with its 0.6-kWh residual, plus modeled heating."""
    forecasts(service)
    service.receive(report(service), NOW)
    prepared = prepare(service)
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(0.6)
    assert len(prepared.problem.thermal_work) == 1
    assert prepared.problem.thermal_work[0].terminal_c == 55
    assert sum(prepared.problem.thermal_work[0].demand_kwh) == pytest.approx(0.2)
    evidence = deepcopy(prepared.thermal_evidence)
    service.receive(report(service, temperature=50), NOW)
    assert prepared.thermal_evidence == evidence
    assert prepared.thermal_evidence[0]["demand_source"] == "configured_heat_draw_profile"
    assert prepared.future_valid_until == snapshot().future_valid_until
    repeated = prepare(service)
    assert sum(step.load_kwh for step in repeated.problem.intervals) == pytest.approx(0.6)


def test_unrelated_short_history_keeps_ready_boiler_and_unmodelled_household_load(service):
    """A 59-hour dryer stays in the 0.6-kWh residual while the measured 0.4-kWh boiler is replaced once."""
    metadata = catalogue()
    metadata["entities"].append({"entity_id": "sensor.dryer", "device_name": "New dryer"})
    metadata["suggestions"]["consumers"].append({"entity_id": "sensor.dryer", "upstream": None})
    consumers = service.consumers
    consumers.sync(metadata)
    consumers.save(
        (*consumers.selected, {"entity_id": "sensor.dryer", "weather_sensitive": False}),
        consumers.version,
    )

    def history(entity, hourly_kwh, hours):
        """Build independent cumulative observations ending one hour before capture."""
        return EnergyHistory(
            entity,
            tuple(
                EnergyHour(
                    NOW - timedelta(hours=hours + 1 - index),
                    100 + index * hourly_kwh,
                    100 + index * hourly_kwh,
                )
                for index in range(hours + 1)
            ),
        )

    consumers.histories = {
        ENERGY: history(ENERGY, 0.4, 35 * 24),
        "sensor.dryer": history("sensor.dryer", 0.1, 59),
    }
    candidate, result = build_components(
        DemandConfiguration("Europe/Amsterdam", 8760, (EnergyTerm("sensor.house", 1),)),
        (history("sensor.house", 1, 35 * 24),),
        ForecastIssue((), NOW),
        consumers.inputs(),
    )
    assert candidate.model == "consumer-composite-v1"
    assert result["status"] == "partial_history"
    assert [row["entity_id"] for row in result["devices"]] == [ENERGY]
    consumers.result = result
    service.receive(report(service), NOW)
    prepared = prepare(service)
    assert len(prepared.problem.thermal_work) == 1
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(0.6)
    assert snapshot().problem.intervals[0].load_kwh == 1


def test_dispatch_lead_is_not_shortened_by_minute_rounding(service):
    """A capture at :59 retains the full solver budget plus a publication minute before heating."""
    now = NOW + timedelta(seconds=59)
    forecasts(service)
    body = report(service, observed=now)
    body["at"] = now.isoformat()
    service.receive(body, now)
    prepared = prepare(service, now)
    work = prepared.problem.thermal_work[0]
    assert work.ready_at == NOW + timedelta(minutes=4)
    assert (work.ready_at - now).total_seconds() == 181
    assert work.state_at == now
    assert sum(work.demand_kwh) == pytest.approx(0.2 * (3600 - 59) / 3600)


@pytest.mark.parametrize("power", [0, 2000])
def test_dispatch_lead_preserves_passive_physics_and_continuous_measured_heating(service, power):
    """New heat waits three minutes. Existing measured heat continues, while draw and losses never pause."""
    from open_energy_planner.optimization.adapters.highs import HighsSolver

    configuration = settings()
    configuration["stores"][0]["minimum_c"] = 60
    service.configure(configuration, catalogue())
    forecasts(service)
    service.receive(report(service, power=power), NOW)
    prepared = prepare(service)
    work = prepared.problem.thermal_work[0]
    assert work.initially_heating is (power == 2000)
    assert work.ready_at == (NOW if power else NOW + timedelta(minutes=3))
    result = HighsSolver().solve(prepared.problem)
    assert result.plan is not None, result.stop_reason
    validate(prepared.problem, result.plan)
    first = result.plan.flows[0].thermal[0]
    capacity = 100 * 4.186 / 3600
    exponent = 0.002 * 0.05 / capacity
    decay = exp(-exponent)
    gain = (1 - decay) / exponent
    expected = 20 + 35 * decay + (power / 1000 * 0.05 - 0.01) * gain / capacity
    assert first.power_w == power
    assert first.end_c == pytest.approx(expected)


@pytest.mark.parametrize(
    "defect",
    [
        "absent",
        "expired_residual",
        "incomplete_residual",
        "incomplete_component",
        "expired_component",
        "incomplete_component_baseline",
        "expired_component_baseline",
        "component_gap",
        "future_component",
    ],
)
def test_incomplete_forecast_retains_household_boundary_and_withdraws_heat_work(service, defect):
    """A meter identity alone cannot prove a complete component prediction for the planning horizon."""
    forecasts(service)
    service.receive(report(service), NOW)
    if defect == "absent":
        service.consumers.result["devices"] = []
    elif defect == "expired_residual":
        service.consumers.result["residual_baseline"]["issued_at"] = (
            NOW - timedelta(hours=1)
        ).isoformat()
    elif defect == "incomplete_residual":
        service.consumers.result["residual_baseline"]["steps"] = []
    elif defect == "incomplete_component":
        service.consumers.result["devices"][0]["forecast"]["steps"] = []
    elif defect == "expired_component":
        service.consumers.result["devices"][0]["forecast"]["issued_at"] = (
            NOW - timedelta(hours=1)
        ).isoformat()
    elif defect == "incomplete_component_baseline":
        service.consumers.result["devices"][0]["baseline_forecast"]["steps"] = []
    elif defect == "expired_component_baseline":
        service.consumers.result["devices"][0]["baseline_forecast"]["issued_at"] = (
            NOW - timedelta(hours=1)
        ).isoformat()
    elif defect == "component_gap":
        service.consumers.result["devices"][0]["forecast"]["steps"][0]["duration_h"] = 0.75
    else:
        service.consumers.result["devices"][0]["forecast"]["issued_at"] = (
            NOW + timedelta(minutes=1)
        ).isoformat()
    prepared = prepare(service)
    assert prepared.problem.thermal_work == ()
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(1)
    assert prepared.thermal_evidence == ()
    assert service.ev.issue is None


def test_enabled_store_requires_declared_heat_demand_instead_of_inventing_draw(service):
    """Electrical consumer history cannot distinguish heat loss from hot-water extraction."""
    candidate = settings()
    candidate["stores"][0]["draw_profile_kwh"] = [0] * 24
    with pytest.raises(ValueError):
        service.configure(candidate, catalogue())


@pytest.mark.parametrize("boiler_forecast", ["absent", "incomplete"])
def test_unavailable_boiler_forecast_preserves_independently_ready_ev(service, boiler_forecast):
    """A failed boiler exclusion retains its 0.4 kWh baseline while removing only the proven 0.2 kWh charger baseline."""
    from tests.app.ev.support.devices import CAR, POINT, SESSION, observations
    from tests.app.ev.support.devices import catalogue as ev_catalogue
    from tests.app.ev.support.devices import settings as ev_settings

    discovery = catalogue()
    charging = ev_catalogue()
    discovery["entities"].extend(charging["entities"])
    discovery["suggestions"]["consumers"].extend(charging["suggestions"]["consumers"])
    service.consumers.sync(discovery)
    service.ev.configure(ev_settings(), discovery)
    planned_requests(service.ev, NOW)
    service.ev.receive(observations(service.ev), NOW)
    service.ev.assign(POINT, CAR, SESSION, NOW)
    forecasts(service)
    result = service.consumers.result
    charger_forecast = deepcopy(result["residual_baseline"])
    charger_forecast["steps"][0]["kwh"] = 0.2
    result["devices"].append(
        {
            "entity_id": "sensor.charger_energy",
            "forecast": deepcopy(charger_forecast),
            "baseline_forecast": charger_forecast,
        }
    )
    if boiler_forecast == "absent":
        result["devices"].pop(0)
        result["residual_baseline"]["steps"][0]["kwh"] = 0.8
    else:
        result["residual_baseline"]["steps"][0]["kwh"] = 0.4
        result["devices"][0]["forecast"]["steps"] = []
    service.receive(report(service), NOW)

    prepared = prepare(service)

    assert prepared.problem.thermal_work == ()
    assert len(prepared.problem.ev_work) == 1
    assert prepared.problem.ev_work[0].point_id == POINT
    assert prepared.problem.ev_work[0].vehicle_id == CAR
    # The failed boiler separation retains its history, while all EV history is removed.
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(0.8)
    assert prepared.ev_evidence and prepared.appliance_evidence
    assert prepared.thermal_evidence == ()
    assert service.ev.issue is None
    assert service.issue == "Thermal component forecast unavailable. Retaining household baseline"


def test_shared_consumer_rebuild_keeps_the_generic_forecast_issue(service):
    """A broader selected-consumer failure is not reported as a boiler-only problem."""
    service.receive(report(service), NOW)
    service.consumers.selected = (
        *service.consumers.selected,
        {"entity_id": "sensor.example_pc_energy", "weather_sensitive": False},
    )
    service.consumers.result = None

    prepared = service.prepare(snapshot(), SimpleNamespace(), NOW, "Europe/Amsterdam")

    assert prepared.problem.thermal_work == ()
    assert service.appliances.issue_reason == "appliance_forecast_boundary_unavailable"
    assert service.issue == "Appliance forecasts not ready. Retaining household forecast"


@pytest.mark.parametrize("ambient,maximum", [(-1, 70), (55, 50)])
def test_unsupported_passive_temperature_cannot_break_the_shared_model(service, ambient, maximum):
    """Freezing or surroundings hotter than the ceiling cannot be represented by this non-freezing tank model."""
    candidate = settings()
    candidate["stores"][0].update(ambient_c=ambient, maximum_c=maximum)
    saved = deepcopy(service.state)
    with pytest.raises(ValueError):
        service.configure(candidate, catalogue())
    assert service.state == saved


def test_expired_observations_change_revision_and_remove_previously_admitted_heat_work(service):
    """A previously planned store loses command authority after five minutes without telemetry."""
    forecasts(service)
    service.receive(report(service), NOW)
    admitted = prepare(service)
    assert admitted.problem.thermal_work
    expired = prepare(service, NOW + timedelta(minutes=5))
    assert expired.problem.thermal_work == ()
    assert expired.thermal_revision != admitted.thermal_revision
    assert sum(step.load_kwh for step in expired.problem.intervals) == pytest.approx(1)


def test_water_heater_temperature_binding_does_not_require_an_invented_thermostat_status(service):
    """A normal HA water_heater temperature and separate electrical power suffice for observation."""
    candidate = settings()
    candidate["stores"][0]["temperature_entity"] = "water_heater.boiler"
    discovery = catalogue()
    discovery["entities"][1]["entity_id"] = "water_heater.boiler"
    service.configure(candidate, discovery)
    service.receive(report(service, temperature=55, power=0), NOW)
    forecasts(service)
    prepared = prepare(service)
    assert prepared.problem.thermal_work[0].initial_c == 55
    assert prepared.thermal_evidence[0]["reading"]["power_w"] == 0
    assert service.document(NOW, discovery)["devices"][0]["name"] == "Boiler"


def test_removed_energy_membership_withdraws_heat_control_without_discarding_settings(service):
    """Changing HA Energy ownership removes permission, while keeping the user's stored configuration."""
    forecasts(service)
    service.receive(report(service), NOW)
    saved = deepcopy(service.state)
    assert prepare(service).problem.thermal_work
    discovery = catalogue()
    discovery["suggestions"]["consumers"] = []
    service.consumers.sync(discovery)
    assert prepare(service).problem.thermal_work == ()
    assert service.state == saved
    assert "Home Assistant Energy" in service.document(NOW)["devices"][0]["issue"]


def test_over_temperature_observation_withdraws_control_instead_of_clamping_actuals(service):
    """Measured 75 C above the configured 70-C ceiling remains 75 C and authorizes no heater plan."""
    forecasts(service)
    service.receive(report(service, temperature=75), NOW)
    assert service.document(NOW)["devices"][0]["actual"]["temperature_c"] == 75
    assert service.document(NOW)["devices"][0]["issue"]
    prepared = prepare(service)
    assert prepared.problem.thermal_work == ()
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(1)


@pytest.mark.parametrize("owner", ["ev", "appliance"])
def test_later_control_ownership_conflict_withdraws_thermal_work_without_losing_settings(
    service, owner
):
    """A meter claimed after boiler setup cannot power two independently planned loads."""
    forecasts(service)
    service.receive(report(service), NOW)
    assert prepare(service).problem.thermal_work
    saved = deepcopy(service.state)
    if owner == "ev":
        service.ev.state["points"].append(
            {"id": "point", "energy_entity": ENERGY, "power_entity": "sensor.boiler_power"}
        )
    else:
        service.appliances.state["devices"][ENERGY] = {"shiftable": True}
    assert service.occupied_meters == {ENERGY}
    withdrawn = prepare(service)
    assert withdrawn.problem.thermal_work == ()
    assert service.document(NOW)["devices"][0]["issue"]
    # EV ownership removes that meter's historical demand even without eligible charging work.
    assert sum(step.load_kwh for step in withdrawn.problem.intervals) == pytest.approx(
        0.6 if owner == "ev" else 1
    )
    assert service.state == saved


def test_unreadable_saved_configuration_cannot_be_overwritten_by_a_new_empty_setup(service):
    """A damaged active document remains recoverable instead of silently becoming an empty valid configuration."""
    damaged = {"stores": "damaged"}
    service.documents.write("thermal-state.json", damaged)
    restored = ThermalService(service.documents, service.consumers, service.appliances, service.ev)
    assert restored.document(NOW)["issue"]
    restored.issue = "A different diagnostic must not unlock the damaged configuration"
    with pytest.raises(ValueError):
        restored.configure({"stores": []}, catalogue())
    assert service.documents.read("thermal-state.json") == damaged


def test_terminal_shortfall_uses_frozen_original_target_instead_of_current_temperature(service):
    """An original 55-C target ending at 50 C lacks 5*C kWh even after a new 60-C observation arrives."""
    forecasts(service)
    service.receive(report(service), NOW)
    prepared = prepare(service)
    current = prepared.problem.thermal_work[0]
    plan = {
        "thermal_context": {"revision": prepared.thermal_revision},
        "input_snapshot": {
            "problem": {
                "thermal_work": [asdict(current)],
                "intervals": [
                    {"start": step.start.isoformat(), "duration_h": step.duration_h}
                    for step in prepared.problem.intervals
                ],
            }
        },
        "expected_flows": [
            {"thermal": [{"device_id": DEVICE, "power_w": 0, "end_c": 50, "shortfall_kwh": 0}]}
            for _step in prepared.problem.intervals
        ],
    }
    service.receive(report(service, temperature=60), NOW)
    device = service.document(NOW, plan=plan)["devices"][0]
    assert device["actual"]["temperature_c"] == 60
    assert device["ending_target_c"] == 55
    assert device["ending_stock_shortfall_kwh"] == pytest.approx(5 * 100 * 4.186 / 3600)
    assert device["comfort_shortfall_kwh"] == 0


def test_matching_plan_without_this_stores_flow_keeps_all_deficits_unknown(service):
    """A withheld store has no prediction, even when another device's plan shares its configuration revision."""
    plan = {
        "thermal_context": {"revision": service.revision},
        "input_snapshot": {"problem": {"intervals": [{"start": NOW.isoformat(), "duration_h": 1}]}},
        "expected_flows": [{"thermal": []}],
    }
    device = service.document(NOW, plan=plan)["devices"][0]
    assert device["unmet_draw_kwh"] is None
    assert device["comfort_shortfall_kwh"] is None
    assert device["ending_stock_shortfall_kwh"] is None
    assert device["planned"] == []


def test_telemetry_admission_window_does_not_become_a_five_minute_plan_lifetime(service):
    """Fresh source checks gate current permission, while accepted plan validity retains its normal future bound."""
    from open_energy_planner.optimization.adapters.highs import HighsSolver
    from open_energy_planner.planning import PlanningCoordinator

    forecasts(service)
    service.receive(report(service), NOW)
    original = replace(
        snapshot(), future_valid_until=NOW + timedelta(hours=1), maximum_input_age_s=600
    )
    prepared = service.prepare(original, SimpleNamespace(), NOW, "Europe/Amsterdam")
    assert prepared.problem.thermal_work
    assert prepared.future_valid_until == NOW + timedelta(hours=1)
    result = HighsSolver().solve(prepared.problem)
    assert result.plan is not None, result.stop_reason
    validate(prepared.problem, result.plan)
    published = plan_document(prepared, result, result.plan.costs, NOW)
    assert datetime.fromisoformat(published["valid_until"]) > NOW + timedelta(minutes=5)
    coordinator = PlanningCoordinator(SimpleNamespace(), None)
    coordinator.active = prepared
    ready = prepared.problem.thermal_work[0].ready_at
    assert (
        coordinator.publication_rejection(published, ready - timedelta(seconds=1), prepared) is None
    )
    assert (
        coordinator.publication_rejection(published, ready, prepared)
        == "thermal_dispatch_window_elapsed"
    )


def _check_fractional_buffer_delivery_at_the_coil_limit(prepared, solved):
    """The shipped command must stay within the physical limit after decimal normalization."""
    from custom_components.open_energy_planner.protocol import Plan

    deliveries = [
        flow.thermal[0].buffer.delivered_kwh * 1000 / interval.duration_h
        for interval, flow in zip(prepared.problem.intervals, solved.plan.flows, strict=True)
        if flow.thermal[0].buffer.mode == "use_buffer"
    ]
    limit = round(max(deliveries), 6) - 0.0000001
    assert limit > 100
    (work,) = prepared.problem.thermal_work
    bounded = replace(work, buffer=replace(work.buffer, delivery_w=limit))
    changed = replace(prepared.problem, thermal_work=(bounded,))
    recorded = deepcopy(prepared.thermal_evidence)
    recorded[0]["configuration"]["buffer"]["delivery_w"] = limit
    scoped = replace(prepared, problem=changed, thermal_evidence=recorded)
    plan = plan_document(scoped, solved, validate(changed, solved.plan), NOW)
    decoded = Plan.parse(execution_document(plan), scoped.config_revision)
    assert (
        max(
            command.buffer_delivery_w
            for step in decoded.steps
            for command in step.command.devices
            if command.device_id == ROOM and command.buffer_mode == "use_buffer"
        )
        == limit
    )


def _assert_published_buffer_plan(prepared, service, metadata):
    """Check that the solver plan publishes matching commands and monitor evidence."""
    from custom_components.open_energy_planner.protocol import Plan
    from open_energy_planner.optimization.adapters.highs import HighsSolver

    solved = HighsSolver().solve(prepared.problem)
    assert solved.plan is not None, solved.stop_reason
    plan = plan_document(prepared, solved, validate(prepared.problem, solved.plan), NOW)
    commands = [step["devices"][ROOM] for step in plan["steps"] if ROOM in step["devices"]]
    assert commands and all(
        command["buffer_mode"]
        in {
            "charge_buffer",
            "use_buffer",
            "direct_heating",
        }
        for command in commands
    )
    decoded = Plan.parse(execution_document(plan), prepared.config_revision)
    assert {
        command.buffer_mode
        for step in decoded.steps
        for command in step.command.devices
        if command.device_id == ROOM
    } == {command["buffer_mode"] for command in commands}
    (published_room,) = service.document(NOW, metadata, plan)["applications"]
    assert published_room["actual"]["buffer_temperature_c"] == 48
    assert {row["mode"] for row in published_room["buffer_plan"]} == {
        command["buffer_mode"] for command in commands
    }
    delivery_targets = [
        command
        for step in decoded.steps
        for command in step.command.devices
        if command.device_id == ROOM and command.buffer_mode == "use_buffer"
    ]
    assert delivery_targets
    assert all(100 <= command.buffer_delivery_w <= 3000 for command in delivery_targets)
    _check_fractional_buffer_delivery_at_the_coil_limit(prepared, solved)


def _configure_buffer_service(service, metadata):
    """Configure one buffered room and reject duplicate temperature bindings."""
    metadata["areas"] = [{"id": "room", "name": "Room"}]
    metadata["entities"].extend(
        [
            {"entity_id": METER, "device_class": "energy", "unit": "kWh"},
            {"entity_id": "climate.room"},
            {"entity_id": "sensor.buffer_water", "device_class": "temperature", "unit": "°C"},
            {"entity_id": "sensor.direct_cop"},
        ]
    )
    metadata["suggestions"]["consumers"].append({"entity_id": METER, "upstream": None})
    service.consumers.sync(metadata)
    config, room = settings(), application()
    config["stores"][0]["enabled"] = False
    room["buffer"] = {
        "enabled": True,
        "temperature_entity": "sensor.buffer_water",
        "direct_cop_entity": "sensor.direct_cop",
        "volume_litres": 500,
        "minimum_c": 35,
        "maximum_c": 55,
        "ambient_c": 18,
        "loss_w_per_c": 3,
        "delivery_w": 3000,
        "direct_cop": 3.5,
        "charge_cop": 2.5,
    }
    config["applications"] = [room]
    duplicate = deepcopy(config)
    duplicate["stores"][0]["enabled"] = True
    duplicate["applications"][0]["buffer"]["temperature_entity"] = duplicate["stores"][0][
        "temperature_entity"
    ]
    with pytest.raises(ValueError, match="measurement bindings must be unique"):
        service.configure(duplicate, metadata)
    service.configure(config, metadata)
    return config, room


def _assert_buffer_replacement(service, current, demand, incoming, prepared):
    """Keep the original buffer mode through native solving and the HA execution contract."""
    from custom_components.open_energy_planner.protocol import Plan
    from open_energy_planner.optimization.adapters.highs import HighsSolver

    plan_id = str(uuid4())
    previous = {
        "plan_id": plan_id,
        "valid_until": (NOW + timedelta(minutes=15)).isoformat(),
        "thermal_context": {"devices": [prepared.thermal_evidence[0]["configuration"]]},
        "steps": [
            {
                "start": NOW.isoformat(),
                "end": (NOW + timedelta(minutes=15)).isoformat(),
                "devices": {ROOM: {"buffer_mode": "use_buffer", "buffer_delivery_w": 1250}},
            }
        ],
    }
    reading = {**incoming["climate"][0], "active_mode": "use_buffer", "active_plan_id": plan_id}
    service.receive({**incoming, "climate": [reading]}, NOW, previous)
    replacement = service.prepare(current, demand, NOW, "Europe/Amsterdam", current_plan=previous)
    (work,) = replacement.problem.thermal_work
    assert work.ready_at == NOW
    assert work.continuation_mode == "use_buffer"
    solved = HighsSolver().solve(replacement.problem)
    assert solved.plan is not None, solved.stop_reason
    validated = validate(replacement.problem, solved.plan)
    plan = plan_document(replacement, solved, validated, NOW)
    decoded = Plan.parse(execution_document(plan), replacement.config_revision)
    assert decoded.steps[0].start == NOW
    command = next(
        target for target in decoded.steps[0].command.devices if target.device_id == ROOM
    )
    assert command.power_w == 0
    if command.buffer_mode != work.continuation_mode:
        assert command.buffer_mode == "direct_heating"
        assert command.buffer_delivery_w is None


def _assert_buffer_observation_and_reload(service, metadata, config, room):
    """Publish buffer evidence, reload it and verify changed heater power."""
    indoor, outdoor, history = evidence()
    service.room_history[service.room_history_id(room)] = indoor
    service.consumers.histories[METER] = history
    forecasts(service)
    boiler = service.consumers.result["devices"][0]
    service.consumers.result["devices"].append({**deepcopy(boiler), "entity_id": METER})
    demand = SimpleNamespace(
        temperatures=outdoor,
        live_temperatures=(SimpleNamespace(start=NOW, celsius=8),),
        live_weather_until=NOW + timedelta(hours=2),
    )
    reading = {
        "id": ROOM,
        "entity_id": "climate.room",
        "temperature_c": 20.25,
        "target_c": 20,
        "heat_mode": True,
        "observed_at": NOW.isoformat(),
        "direct_cop": 4.1,
    }
    incoming = {
        "configuration_version": service.configuration_version,
        "at": NOW.isoformat(),
        "readings": [],
        "climate": [reading],
    }
    current = snapshot()
    service.receive(incoming, NOW)
    baseline = service.prepare(current, demand, NOW, "Europe/Amsterdam").problem
    assert baseline.thermal_work == ()
    assert sum(step.load_kwh for step in baseline.intervals) == pytest.approx(1.4)
    reading["buffer_temperature_c"] = 48
    service.receive(incoming, NOW)
    prepared = service.prepare(current, demand, NOW, "Europe/Amsterdam")
    (work,) = prepared.problem.thermal_work
    assert (work.buffer.direct_cop, work.buffer.charge_cop) == (4.1, 2.5)
    _assert_published_buffer_plan(prepared, service, metadata)
    _assert_buffer_replacement(service, current, demand, incoming, prepared)
    restored = ThermalService(service.documents, service.consumers, service.appliances, service.ev)
    assert restored.state["applications"][0]["buffer"] == room["buffer"]
    assert restored.fresh_climate(ROOM, NOW) is None
    room["sources"][0]["full_load_power_w"] = 1200
    restored.configure(config, metadata)
    restored.receive({**incoming, "configuration_version": restored.configuration_version}, NOW)
    changed = restored.prepare(current, demand, NOW, "Europe/Amsterdam")
    (updated_work,) = changed.problem.thermal_work
    assert (updated_work.heater_w, updated_work.buffer.charge_w) == (1200, 1200)
    binding = restored.room_history_id(room)
    calibration_key = f"buffer-room-{binding}.json"
    return restored, current, demand, incoming, reading, indoor, binding, calibration_key


@pytest.mark.parametrize("remove_buffer", [False, True])
def test_buffer_observation_reaches_published_plan_and_missing_temperature_keeps_baseline(
    service, remove_buffer
):
    """Select the actual COP inputs and archive a guarded command through the real planner."""
    metadata = catalogue()
    config, room = _configure_buffer_service(service, metadata)
    restored, current, demand, incoming, reading, indoor, binding, calibration_key = (
        _assert_buffer_observation_and_reload(service, metadata, config, room)
    )
    archived = restored.documents.read(calibration_key)
    if remove_buffer:
        archived["direct_heating_model"]["gain_c_per_kwh"] = 10**400
    else:
        archived["binding"] = "another-room"
    restored.documents.write(calibration_key, archived)
    assert not restored.prepare(current, demand, NOW, "Europe/Amsterdam").problem.thermal_work
    buffer_settings = room["buffer"]
    if remove_buffer:
        del room["buffer"]
    else:
        buffer_settings["enabled"] = False
    room["sources"][0]["full_load_power_w"] = 1000
    restored.configure(config, metadata)
    restored.room_history[binding] = indoor
    ordinary = {
        key: value
        for key, value in reading.items()
        if key not in {"direct_cop", "buffer_temperature_c"}
    }
    restored.receive(
        {
            **incoming,
            "configuration_version": restored.configuration_version,
            "climate": [ordinary],
        },
        NOW,
    )
    (ordinary_work,) = restored.prepare(
        current, demand, NOW, "Europe/Amsterdam"
    ).problem.thermal_work
    assert ordinary_work.buffer is None
    assert restored.documents.read(calibration_key)["binding"] == binding
    room["buffer"] = {**buffer_settings, "enabled": True}
    restored.configure(config, metadata)
    restored.receive({**incoming, "configuration_version": restored.configuration_version}, NOW)
    (recovered_work,) = restored.prepare(
        current, demand, NOW, "Europe/Amsterdam"
    ).problem.thermal_work
    assert recovered_work.buffer is not None


def test_restart_accepts_a_legacy_room_exclusion_ledger(service):
    """Preserve the old binding-specific exclusion without starting a global hold."""
    from open_energy_planner.appliances.thermal.service import ROOM_EXCLUSIONS_KEY

    binding = service.room_history_id(application())
    service.documents.write(ROOM_EXCLUSIONS_KEY, {binding: NOW.isoformat()})
    restored = ThermalService(service.documents, service.consumers, service.appliances, service.ev)
    assert restored.room_exclusions == {binding: NOW}
    assert restored.room_exclusion_recovery_hour is None


@pytest.mark.parametrize(
    "corrupt_ledger",
    [
        {"broken": []},
        {"bindings": {}, "recovery_hour": False},
        {"bindings": {}, "recovery_hour": (NOW + timedelta(minutes=1)).isoformat()},
    ],
)
def test_buffer_transition_excludes_the_overlap_even_after_restart(
    service, monkeypatch, corrupt_ledger
):
    """A buffer used within an hour cannot train the normal room response."""
    from open_energy_planner.appliances.thermal import service as module

    clock = SimpleNamespace(instant=NOW + timedelta(minutes=10))
    monkeypatch.setattr(module, "datetime", SimpleNamespace(now=lambda _tz: clock.instant))
    metadata = catalogue()
    metadata["areas"] = [{"id": "room", "name": "Room"}]
    metadata["entities"].extend(
        [
            {"entity_id": METER, "device_class": "energy", "unit": "kWh"},
            {"entity_id": "climate.room"},
            {"entity_id": "sensor.buffer_water", "device_class": "temperature", "unit": "°C"},
            {"entity_id": "climate.annex"},
        ]
    )
    metadata["suggestions"]["consumers"].append({"entity_id": METER, "upstream": None})
    service.consumers.sync(metadata)
    config, room = settings(), application()
    room["buffer"] = {
        "enabled": False,
        "temperature_entity": "sensor.buffer_water",
        "volume_litres": 500,
        "minimum_c": 35,
        "maximum_c": 55,
        "ambient_c": 18,
        "loss_w_per_c": 3,
        "delivery_w": 3000,
        "direct_cop": 3.5,
        "charge_cop": 2.5,
    }
    config["applications"] = [room]
    service.configure(config, metadata)

    def capture(target, captured):
        """Pass a real hourly direct-heating report through admission and persistence."""
        target.receive(
            {
                "configuration_version": target.configuration_version,
                "at": captured.isoformat(),
                "readings": [],
                "climate": [
                    {
                        "id": ROOM,
                        "entity_id": "climate.room",
                        "temperature_c": 20,
                        "target_c": 20,
                        "heat_mode": True,
                        "observed_at": captured.isoformat(),
                    }
                ],
            },
            captured,
        )

    prior = NOW - timedelta(hours=1)
    capture(service, prior)
    capture(service, NOW)
    binding = service.room_history_id(room)
    assert set(service.room_history[binding]) == {prior, NOW}
    room["buffer"]["enabled"] = True
    service.configure(config, metadata)
    clock.instant = NOW + timedelta(minutes=40)
    room["buffer"]["enabled"] = False
    service.configure(config, metadata)

    restored = ThermalService(service.documents, service.consumers, service.appliances, service.ev)
    capture(restored, NOW + timedelta(minutes=1))
    following = NOW + timedelta(hours=1)
    capture(restored, following)
    assert set(restored.room_history[binding]) == {prior, following}

    room["climate_entity"] = "climate.annex"
    restored.configure(config, metadata)
    restored.documents.write(module.ROOM_EXCLUSIONS_KEY, corrupt_ledger)
    recovered = ThermalService(service.documents, service.consumers, service.appliances, service.ev)
    assert recovered.room_history == restored.room_history
    room["climate_entity"] = "climate.room"
    recovered.configure(config, metadata)
    capture(recovered, NOW + timedelta(minutes=1))
    assert set(recovered.room_history[binding]) == {prior, following}

    room["climate_entity"] = "climate.annex"
    room["buffer"]["enabled"] = True
    recovered.configure(config, metadata)
    room["climate_entity"] = "climate.room"
    room["buffer"]["enabled"] = False
    recovered.configure(config, metadata)
    repaired = ThermalService(service.documents, service.consumers, service.appliances, service.ev)
    capture(repaired, NOW + timedelta(minutes=1))
    assert set(repaired.room_history[binding]) == {prior, following}

    restored.documents.write(module.ROOM_HISTORY_KEY, {})
    first_sample = ThermalService(
        service.documents, service.consumers, service.appliances, service.ev
    )
    capture(first_sample, NOW + timedelta(minutes=1))
    assert not first_sample.room_history
    capture(first_sample, following)
    assert set(first_sample.room_history[binding]) == {following}
