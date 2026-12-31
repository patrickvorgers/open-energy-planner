"""Independent source-contract, temporal and physical snapshot expectations."""

import asyncio
import logging
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.open_energy_planner.observation_bridge import ObservationBridge
from open_energy_planner.home_assistant.notifications import explain_live_problem
from open_energy_planner.home_assistant.observation_wire import (
    configuration_document,
    parse_configuration,
    parse_report,
)
from open_energy_planner.home_assistant.observations import (
    InputsUnavailable,
    PlanningBasis,
    SnapshotAssembler,
)
from open_energy_planner.installation.model import Installation, InstalledBattery
from open_energy_planner.live_inputs import LiveInputs
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.planning import PlanningCoordinator, PlanningOutcome, PlanningService
from open_energy_planner.solar.calculation.model import SolarConfiguration, SolarInverter
from open_energy_planner.synthetic import capture
from tests.app.forecast.support.basis import forecast_basis
from tests.app.installation.support.problems import installation_problem

NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


def configuration(*, battery=True, optional=False):
    """Build explicit typed sensor bindings with or without battery measurements."""
    bindings = [{"key": "grid.power", "entity_id": "sensor.grid", "quantity": "power"}]
    if battery:
        bindings.extend(
            [
                {"key": "battery.soc", "entity_id": "sensor.soc", "quantity": "soc"},
                {"key": "battery.power", "entity_id": "sensor.battery", "quantity": "power"},
            ]
        )
    if optional:
        bindings.append(
            {"key": "pv.power", "entity_id": "sensor.pv", "quantity": "power", "required": False}
        )
    return parse_configuration({"bindings": bindings}, revision="sources-1")


def report_body(config=None, *, now=NOW, soc=50):
    """Build normalized observation JSON with explicit source identities and sample/report times."""
    config = config or configuration()
    return {
        "config_revision": config.revision,
        "captured_at": now.isoformat(),
        "issues": [],
        "readings": [
            {
                "key": spec.key,
                "entity_id": spec.entity_id,
                "value": soc if spec.quantity == "soc" else 0,
                "unit": "%" if spec.quantity == "soc" else "W",
                "observed_at": now.isoformat(),
                "reported_at": now.isoformat(),
                "timestamp_kind": "ha_report",
            }
            for spec in config.bindings
        ],
    }


def basis(config=None, *, now=NOW, battery=True):
    """Provide independently versioned future forecasts/prices and configured physical limits for tests."""
    config = config or configuration(battery=battery)
    problem = capture(now).problem
    if not battery:
        problem = replace(problem, batteries=())
    return PlanningBasis(
        config.revision, "forecast-1", "prices-1", now + timedelta(hours=1), problem
    )


@pytest.mark.parametrize(
    "change",
    [
        {"entity_id": "switch.grid"},
        {"quantity": "temperature"},
        {"multiplier": True},
        {"required": "yes"},
        {"maximum_age_s": float("inf")},
        {"maximum_age_s": True},
        {"maximum_age_s": 0},
        {"maximum_age_s": 3601},
        {"timestamp_attribute": []},
        {"key": "battery.soc", "quantity": "power"},
    ],
)
def test_source_configuration_rejects_ambiguous_contracts(change):
    """Corrupt source roles or flags. Require strict configuration rejection instead of ambiguous readiness semantics."""
    raw = configuration_document(configuration(battery=False))
    raw["bindings"][0].update(change)
    with pytest.raises((ValueError, TypeError)):
        parse_configuration(raw)


@pytest.mark.parametrize(
    "role,label",
    [
        ("grid.island_mode", "island mode"),
        ("battery.home.skip", "battery power override"),
    ],
)
@pytest.mark.parametrize(
    "fault",
    [
        {"quantity": "power", "entity_id": "sensor.wrong"},
        {"required": True},
        {"timestamp_attribute": "sample_at"},
    ],
)
def test_binary_binding_errors_name_the_actual_role(role, label, fault):
    """Both the planner and HA reject the same invalid contract with the correct diagnosis."""
    document = configuration_document(configuration(battery=False))
    document["bindings"].append(
        {
            "key": role,
            "entity_id": "binary_sensor.on_off",
            "quantity": "binary",
            "required": False,
            "multiplier": 1,
            "maximum_age_s": 300,
            "timestamp_attribute": None,
            **fault,
        }
    )
    message = f"Invalid {label} source binding"
    with pytest.raises(ValueError, match=message):
        parse_configuration(document)
    with pytest.raises(ValueError, match=message):
        ObservationBridge({}, document)


def test_island_sensor_cannot_also_override_battery_limits():
    """Both components reject the shared island source and permit a shared battery override."""
    document = configuration_document(configuration(battery=False))
    island = {
        "key": "grid.island_mode",
        "entity_id": "binary_sensor.island",
        "quantity": "binary",
        "required": False,
        "multiplier": 1,
        "maximum_age_s": 300,
        "timestamp_attribute": None,
    }
    override = {**island, "key": "battery.home.skip"}
    document["bindings"].extend((island, override))
    message = "Choose different Home Assistant entities"
    with pytest.raises(ValueError, match=message):
        parse_configuration(document)
    with pytest.raises(ValueError, match=message):
        ObservationBridge({}, document)

    override["entity_id"] = "input_boolean.skip_battery_limits"
    document["bindings"].append({**override, "key": "battery.garage.skip"})
    assert len(parse_configuration(document).bindings) == 4
    bridge = ObservationBridge({}, document)
    assert bridge.island_entity == "binary_sensor.island"
    assert bridge.battery_override_sources == {
        "home": "input_boolean.skip_battery_limits",
        "garage": "input_boolean.skip_battery_limits",
    }


@pytest.mark.parametrize("role", ["household.power", "pv.power"])
@pytest.mark.parametrize("quantity", ["soc", "energy"])
def test_named_power_roles_reject_other_quantities(role, quantity):
    """Bind a named power role to percent or energy. Reject incompatible source evidence at the app boundary."""
    raw = configuration_document(configuration(battery=False))
    raw["bindings"].append(
        {"key": role, "entity_id": "sensor.extra", "quantity": quantity, "required": False}
    )
    with pytest.raises(ValueError, match="incompatible quantity"):
        parse_configuration(raw)


@pytest.mark.parametrize(
    ("key", "quantity", "message"),
    [
        ("grid.power.extra", "energy", "Every additional grid power source must be required power"),
        (
            "grid.export_energy.extra",
            "power",
            "Every additional export meter must be required energy",
        ),
    ],
)
def test_additional_grid_sources_enforce_their_role_specific_contract(key, quantity, message):
    """Reject incompatible split-grid sensors with the error owned by their role."""
    raw = configuration_document(configuration(battery=False))
    raw["bindings"].append({"key": key, "entity_id": "sensor.extra", "quantity": quantity})

    with pytest.raises(ValueError, match=message):
        parse_configuration(raw)


@pytest.mark.parametrize("age", [1, 3600])
def test_maximum_source_age_bounds_survive_stored_configuration_round_trip(age):
    """Reload either inclusive age limit along with the original revision and canonical bindings."""
    raw = configuration_document(configuration(battery=False))
    raw["bindings"][0].update(maximum_age_s=age, multiplier=-1, timestamp_attribute="sample_time")

    restored = parse_configuration(raw, revision=raw["revision"])

    assert configuration_document(restored) == raw


@pytest.mark.parametrize(
    "change",
    [
        {"value": True},
        {"value": float("nan")},
        {"unit": "kW"},
        {"entity_id": "sensor.other"},
        {"timestamp_kind": "device_sample"},
        {"observed_at": "2026-10-20T12:00:01+00:00"},
        {"reported_at": "2026-10-20T12:00:00"},
    ],
)
def test_wire_receiver_independently_rejects_invalid_observations(change):
    """Corrupt normalized values, units or timestamps. Require app-side rejection without trusting HA normalization alone."""
    raw = report_body()
    raw["readings"][0].update(change)
    with pytest.raises((ValueError, TypeError)):
        parse_report(raw, configuration(), NOW)


def test_wire_receiver_rejects_unrepresentable_integer_before_reading_units():
    """An overflowing numeric measurement selects the number error before the unit error."""
    raw = report_body()
    raw["readings"][0].update(value=10**400, unit="kW")

    with pytest.raises(ValueError, match="^Invalid finite number$"):
        parse_report(raw, configuration(), NOW)


def test_report_membership_is_validated_before_decoding_readings():
    """A source cannot provide both a reading and an issue, even when its reading is malformed."""
    config = configuration(battery=False)
    raw = report_body(config)
    raw["readings"][0]["value"] = True
    raw["issues"] = [{"key": "grid.power", "entity_id": "sensor.grid", "reason": "unavailable"}]

    with pytest.raises(ValueError, match="^Unexpected, duplicate or mismatched observation$"):
        parse_report(raw, config, NOW)


@pytest.mark.parametrize("age", [timedelta(seconds=29, milliseconds=999), timedelta(seconds=30)])
def test_report_transport_cutoff_and_location_require_canonical_input(age):
    """A capture immediately inside the age limit keeps its location and normalized UTC timestamp."""
    config = configuration(battery=False)
    captured = NOW - age
    raw = report_body(config, now=captured)
    raw["location"] = {"latitude": 51.5, "longitude": 4.5, "timezone": "Europe/Amsterdam"}
    if age == timedelta(seconds=30):
        with pytest.raises(ValueError, match="^Observation report expired$"):
            parse_report(raw, config, NOW)
        return

    report = parse_report(raw, config, NOW)

    assert report.captured_at == captured
    assert asdict(report.location) == raw["location"]


def test_report_requires_every_bound_source_exactly_once():
    """Omit or duplicate a selected source. Reject incomplete or ambiguous capture reports."""
    for mutate in (
        lambda observation_body: observation_body["readings"].pop(),
        lambda observation_body: observation_body["readings"].append(
            deepcopy(observation_body["readings"][0])
        ),
    ):
        body = report_body()
        mutate(body)
        with pytest.raises(ValueError):
            parse_report(body, configuration(), NOW)


def measured_installation():
    """Exercise the real owner of measured per-device state with independent cached forecasts."""
    settings = Installation(
        "sensor.grid",
        4000,
        4000,
        (SolarInverter("inverter", 4000, 1),),
        (InstalledBattery("battery", "inverter", "sensor.soc", "sensor.battery", 1, 4000, 4000),),
    )
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    return forecast_basis(NOW, solar, settings=settings)


def test_forecast_fixture_export_meters_pass_wire_validation_and_reach_snapshot():
    """Configured cumulative meters retain 123.5 and 7.25 kWh beside percent SoC and watt power evidence."""
    source, _, _ = measured_installation()
    settings = replace(
        source.store.current,
        grid_export_entity="sensor.export_total",
        additional_grid_export_entities=("sensor.export_extra",),
    )
    source, config, report = forecast_basis(NOW, source.solar, settings=settings)
    export_meter_kwh = {"grid.export_energy": 123.5, "grid.export_energy.1": 7.25}
    body = {
        "config_revision": config.revision,
        "captured_at": NOW.isoformat(),
        "readings": [
            {
                **asdict(reading),
                "value": export_meter_kwh.get(reading.key, reading.value),
                "observed_at": reading.observed_at.isoformat(),
                "reported_at": reading.reported_at.isoformat(),
                "timestamp_kind": "ha_state",
            }
            for reading in report.readings
        ],
        "issues": [],
        "location": asdict(report.location),
    }
    report = parse_report(body, config, NOW)
    future = source.current(config, NOW, report=report)
    snapshot = SnapshotAssembler().build(config, report, future, NOW)
    evidence = {reading.key: reading for reading in snapshot.measurement_evidence}
    for key, value in export_meter_kwh.items():
        assert (evidence[key].value, evidence[key].unit) == (value, "kWh")
    assert evidence["battery.battery.soc"].unit == "%"
    assert evidence["battery.battery.power"].unit == "W"
    assert evidence["grid.power"].unit == "W"


def test_real_soc_replaces_only_initial_energy_and_retains_independent_versions():
    """Real InstallationBasisSource maps 75% to .75 kWh and preserves independent forecast provenance."""
    source, config, report = measured_installation()
    report = replace(
        report,
        readings=tuple(
            replace(reading, value=75) if reading.key == "battery.battery.soc" else reading
            for reading in report.readings
        ),
    )
    future = source.current(config, NOW, report=report)
    snapshot = SnapshotAssembler().build(config, report, future, NOW)
    assert snapshot.problem.batteries[0].battery.initial_kwh == 0.75
    assert snapshot.problem.intervals == future.problem.intervals
    assert snapshot.measurement_version == report.version
    assert snapshot.forecast_version == future.forecast_version
    assert snapshot.price_version == future.price_version
    assert snapshot.source == "home_assistant"
    assert snapshot.measurement_evidence[0].value == 0
    assert snapshot.record()["measurement_evidence"][1]["entity_id"] == "sensor.soc"


@pytest.mark.parametrize(
    "change",
    ["missing_soc", "missing_power", "optional", "entity", "unit", "power_unit", "invalid_soc"],
)
def test_installation_source_requires_valid_bound_per_device_battery_measurements(change):
    """Reject missing, optional, mismatched and physically invalid battery evidence at its real owner."""
    source, config, report = measured_installation()
    key = (
        "battery.battery.power"
        if change in ("missing_power", "power_unit")
        else "battery.battery.soc"
    )
    if change.startswith("missing"):
        report = replace(report, readings=tuple(row for row in report.readings if row.key != key))
    elif change == "optional":
        config = replace(
            config,
            bindings=tuple(
                replace(row, required=False) if row.key == key else row for row in config.bindings
            ),
        )
    else:
        values = {
            "entity": {"entity_id": "sensor.other"},
            "unit": {"unit": "W"},
            "power_unit": {"unit": "%"},
            "invalid_soc": {"value": 101},
        }[change]
        report = replace(
            report,
            readings=tuple(
                replace(row, **values) if row.key == key else row for row in report.readings
            ),
        )
    reason = (
        "battery_state_outside_configured_bounds"
        if change == "invalid_soc"
        else "battery_sources_required"
    )
    with pytest.raises(InputsUnavailable, match=reason):
        source.current(config, NOW, report=report)


def test_current_power_is_not_replicated_as_a_future_load_forecast():
    """Change present power independently. Retain configured future demand because current measurements are not forecasts."""
    config = configuration()
    body = report_body()
    body["readings"][0]["value"] = 9876
    snapshot = SnapshotAssembler().build(
        config, parse_report(body, config, NOW), basis(config), NOW
    )
    assert all(step.load_kwh == 0 for step in snapshot.problem.intervals)
    with pytest.raises(InputsUnavailable, match="forecast_or_prices_unavailable"):
        SnapshotAssembler().build(config, parse_report(body, config, NOW), None, NOW)


@pytest.mark.parametrize(
    ("future_case", "expected_reason"),
    [
        ("wrong_revision", "forecast_or_prices_invalid"),
        ("expired", "forecast_or_prices_invalid"),
        ("starts_later", "forecast_or_prices_have_no_current_coverage"),
    ],
)
def test_current_capture_requires_matching_future_inputs(future_case, expected_reason):
    """Current and complete observations cannot make mismatched or unavailable forecasts usable."""
    config = configuration()
    report = parse_report(report_body(config), config, NOW)
    future = basis(config)
    if future_case == "wrong_revision":
        future = replace(future, config_revision="sources-2")
    elif future_case == "expired":
        future = replace(future, valid_until=NOW)
    else:
        future = basis(config, now=NOW + timedelta(minutes=15))

    assembler = SnapshotAssembler()
    with pytest.raises(InputsUnavailable, match=expected_reason):
        assembler.build(config, report, future, NOW)
    with pytest.raises(InputsUnavailable, match="report_configuration_mismatch"):
        assembler.build(config, replace(report, config_revision="earlier"), future, NOW)


def test_installation_without_battery_has_no_soc_requirement():
    """Configure a battery-free installation. Assemble valid input without inventing a mandatory SoC source."""
    config = configuration(battery=False)
    report = parse_report(report_body(config), config, NOW)
    snapshot = SnapshotAssembler().build(config, report, basis(config, battery=False), NOW)
    assert snapshot.problem.batteries == ()


def test_battery_free_snapshot_is_accepted_by_the_production_worker():
    """Send a valid battery-free snapshot through the real worker. Accept the candidate without phantom storage."""
    from open_energy_planner.optimization.adapters.process.worker import ProcessSolver

    async def scenario():
        config = configuration(battery=False)
        report = parse_report(report_body(config), config, NOW)
        snapshot = SnapshotAssembler().build(config, report, basis(config, battery=False), NOW)
        snapshot = replace(
            snapshot, problem=replace(capture(NOW).problem, batteries=(), inverters=())
        )
        outcome = await PlanningService(ProcessSolver(), clock=lambda: NOW).calculate(snapshot)
        assert outcome.reason == "validated"
        assert all(step["devices"] == {} for step in outcome.document["steps"])

    asyncio.run(scenario())


def test_report_configuration_mismatch_names_the_measurement_report():
    """A report from another configuration waits for a matching report."""
    config = configuration()
    report = parse_report(report_body(config), config, NOW)
    with pytest.raises(InputsUnavailable, match="report_configuration_mismatch"):
        SnapshotAssembler().expiry(config, replace(report, config_revision="earlier"), NOW)


def test_optional_fault_does_not_block_but_required_fault_does():
    """Report optional then required source faults. Preserve readiness only while all required measurements remain usable."""
    config = configuration(optional=True)
    body = report_body(config)
    raw = body["readings"].pop()
    body["issues"].append(
        {"key": raw["key"], "entity_id": raw["entity_id"], "reason": "unavailable"}
    )
    assembler = SnapshotAssembler()
    assembler.build(config, parse_report(body, config, NOW), basis(config), NOW)
    raw = body["readings"].pop()
    body["issues"].append(
        {"key": raw["key"], "entity_id": raw["entity_id"], "reason": "unavailable"}
    )
    with pytest.raises(InputsUnavailable, match="required_measurement_unavailable"):
        assembler.build(config, parse_report(body, config, NOW), basis(config), NOW)


def test_explicit_sample_metadata_does_not_shorten_current_capture_validity():
    """A sample timestamp at 299 seconds remains provenance. Its current HA capture stays valid for five minutes."""
    config = configuration()
    config = replace(
        config,
        bindings=(
            config.bindings[0],
            replace(config.bindings[1], timestamp_attribute="sampled_at"),
            *config.bindings[2:],
        ),
    )
    body = report_body()
    body["readings"][1]["timestamp_kind"] = "device_sample"
    body["readings"][1]["observed_at"] = (NOW - timedelta(seconds=299)).isoformat()
    report = parse_report(body, config, NOW)
    snapshot = SnapshotAssembler().build(config, report, basis(config), NOW)
    assert snapshot.maximum_input_age_s == 300
    SnapshotAssembler().build(config, report, basis(config), NOW + timedelta(seconds=1))
    with pytest.raises(InputsUnavailable, match="report_expired"):
        SnapshotAssembler().build(config, report, basis(config), NOW + timedelta(minutes=5))


def test_current_capture_of_unchanged_ha_values_expires_when_bridge_stops():
    """Old sensor timestamps survive intact while the new complete capture has exactly five minutes of validity."""
    config = configuration()
    body = report_body()
    for reading in body["readings"]:
        reading["observed_at"] = reading["reported_at"] = (NOW - timedelta(hours=8)).isoformat()
    report = parse_report(body, config, NOW)
    snapshot = SnapshotAssembler().build(config, report, basis(config), NOW)
    assert snapshot.maximum_input_age_s == 300
    assert all(
        reading.observed_at == NOW - timedelta(hours=8) for reading in snapshot.measurement_evidence
    )
    with pytest.raises(InputsUnavailable, match="report_expired"):
        SnapshotAssembler().build(config, report, basis(config), NOW + timedelta(minutes=5))


def test_unchanged_multiple_export_meters_have_a_current_combined_counter_view():
    """Two unchanged export totals sum to 130.75 kWh without altering original HA report timestamps."""
    from open_energy_planner.contracts.export_meter import export_reading

    config = configuration(battery=False)
    config = replace(
        config,
        bindings=(
            *config.bindings,
            *parse_configuration(
                {
                    "bindings": [
                        {"key": "grid.power", "entity_id": "sensor.grid", "quantity": "power"},
                        {
                            "key": "grid.export_energy",
                            "entity_id": "sensor.export_a",
                            "quantity": "energy",
                        },
                        {
                            "key": "grid.export_energy.1",
                            "entity_id": "sensor.export_b",
                            "quantity": "energy",
                        },
                    ]
                }
            ).bindings[1:],
        ),
    )
    body = report_body(config)
    for reading, value in zip(body["readings"][1:], (123.5, 7.25), strict=True):
        reading.update(
            value=value,
            unit="kWh",
            observed_at=(NOW - timedelta(hours=8)).isoformat(),
            reported_at=(NOW - timedelta(hours=8)).isoformat(),
        )
    report = parse_report(body, config, NOW)
    aggregate, components = export_reading(config, report, NOW)
    assert aggregate.value == 130.75
    assert aggregate.observed_at == NOW
    assert aggregate.timestamp_kind == "ha_capture"
    assert all(row.reported_at == NOW - timedelta(hours=8) for row in components)
    with pytest.raises(ValueError, match="bonus_export_measurement_expired"):
        export_reading(config, report, NOW + timedelta(minutes=5))


def test_partial_first_forecast_interval_is_clipped_without_planning_past_energy():
    """Start five minutes into a quarter. Retain two-thirds of its forecast energy because only ten minutes remain."""
    config = configuration()
    now = NOW + timedelta(minutes=5)
    future = basis(config)
    first = replace(future.problem.intervals[0], load_kwh=3, pv_kwh=6)
    future = replace(future, problem=installation_problem((first, *future.problem.intervals[1:])))
    snapshot = SnapshotAssembler().build(
        config, parse_report(report_body(now=now), config, now), future, now
    )
    assert snapshot.problem.intervals[0].start == now
    assert snapshot.problem.intervals[0].duration_h == pytest.approx(1 / 6)
    assert snapshot.problem.intervals[0].load_kwh == 2
    assert snapshot.problem.intervals[0].pv_kwh == 4
    assert snapshot.problem.intervals[0].pv_sources == (("pv", 4),)


def test_stable_ha_report_is_fresh_but_old_device_sample_is_not_retimed():
    """Accept current HA states with either report or old sample provenance without inventing new sensor timestamps."""

    class State:
        last_reported = NOW

        def as_dict(self):
            return {
                "entity_id": "sensor.grid",
                "state": "0",
                "last_updated": (NOW - timedelta(days=1)).isoformat(),
                "attributes": {
                    "unit_of_measurement": "W",
                    "sample_time": (NOW - timedelta(days=1)).isoformat(),
                },
            }

    class States:
        def get(self, _entity_id):
            return State()

    raw = configuration_document(configuration(battery=False))
    ready, document = ObservationBridge(States(), raw).capture(NOW)
    assert ready
    assert document["readings"][0]["timestamp_kind"] == "ha_report"
    assert parse_report(document, configuration(battery=False), NOW).readings[0].observed_at == NOW
    raw["bindings"][0]["timestamp_attribute"] = "sample_time"
    ready, document = ObservationBridge(States(), raw).capture(NOW)
    assert ready
    assert document["readings"][0]["timestamp_kind"] == "device_sample"
    assert document["readings"][0]["observed_at"] == (NOW - timedelta(days=1)).isoformat()


def test_invalidating_during_solve_discards_candidate_and_allows_recovery(tmp_path):
    """Invalidate a delayed calculation. Publish nothing until recovery submits a newly accepted current generation."""

    async def scenario():
        started, finish = asyncio.Event(), asyncio.Event()
        published = []

        class Solver:
            async def solve(self, problem):
                started.set()
                await finish.wait()
                return HighsSolver().solve(problem)

        async def publish(document):
            published.append(document)

        planner = PlanningCoordinator(PlanningService(Solver(), clock=lambda: NOW), publish)
        config = configuration()
        snapshot = SnapshotAssembler().build(
            config, parse_report(report_body(), config, NOW), basis(config), NOW
        )
        snapshot = replace(
            snapshot,
            problem=replace(
                capture(NOW).problem,
                batteries=(
                    replace(
                        capture(NOW).problem.batteries[0],
                        battery=snapshot.problem.batteries[0].battery,
                    ),
                ),
            ),
        )
        planner.submit(snapshot)
        await started.wait()
        planner.invalidate("source_unavailable")
        finish.set()
        await planner.wait()
        assert not published
        assert planner.status == "not_ready"
        planner.submit(snapshot)
        await planner.wait()
        assert len(published) == 1
        assert published[0]["input_snapshot"]["measurement_version"] == snapshot.measurement_version
        assert datetime.fromisoformat(published[0]["valid_until"]) == NOW + timedelta(minutes=20)
        await planner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "changes",
    [
        {"entity_id": "sensor.island"},
        {"required": True},
        {"timestamp_attribute": "sampled_at"},
        {"quantity": "power"},
    ],
)
def test_island_mode_binding_rejects_ambiguous_binary_sensor_metadata(changes):
    """Both the app and integration reject incompatible island source settings."""
    from open_energy_planner.installation.storage import sources

    config = sources(
        Installation("sensor.grid", 5000, 3000, island_mode_entity="binary_sensor.island")
    )
    document = configuration_document(config)
    document["bindings"][-1].update(changes)
    with pytest.raises(ValueError):
        parse_configuration(document)
    with pytest.raises(ValueError):
        ObservationBridge({}, document)


def test_island_mode_transitions_freeze_grid_limits_and_reject_prior_plan():
    """Bridge real HA states into replans, keep the last mode through sensor failure, and fence prior commands."""
    from unittest.mock import Mock

    settings = Installation(
        "sensor.grid", 5000, 3000, (), (), island_mode_entity="binary_sensor.island"
    )
    from open_energy_planner.installation.storage import sources

    config = sources(settings)
    clock = [NOW]
    planner = Mock(published=None, busy=False)
    repository = Mock()
    future = Mock()
    future.current.side_effect = lambda *_args, **_kwargs: replace(
        basis(config),
        problem=replace(basis(config).problem, grid_import_limit_w=5000, grid_export_limit_w=3000),
    )
    live = LiveInputs(planner, repository, future, clock=lambda: clock[0])
    live.configure(config)

    class State:
        def __init__(self, entity_id, value, attributes):
            self.entity_id, self.state, self.attributes = entity_id, value, attributes

        def as_dict(self):
            return {
                "entity_id": self.entity_id,
                "state": self.state,
                "attributes": self.attributes,
                "last_updated": clock[0].isoformat(),
            }

    sensor = State("binary_sensor.island", "unknown", {})
    meter = State("sensor.grid", "0", {"unit_of_measurement": "W"})
    bridge = ObservationBridge(
        {sensor.entity_id: sensor, meter.entity_id: meter}, configuration_document(config)
    )

    def capture_mode(seconds, value):
        clock[0] = NOW + timedelta(seconds=seconds)
        previous = bridge.island_reading
        sensor.state = value
        changed = bridge.source_changed(sensor.entity_id, sensor, clock[0])
        assert changed is (value in ("on", "off") and (previous is None or value != previous[0]))
        ready, wire = bridge.capture(clock[0])
        assert ready
        live.receive(parse_report(wire, config, clock[0]))
        return live.current_snapshot

    assert capture_mode(0, "unknown") is None
    planner.submit.assert_not_called()
    original = capture_mode(1, "off")
    assert original.problem.grid_import_limit_w == 5000
    assert original.problem.grid_export_limit_w == 3000
    assert bridge.admits_grid_mode({"grid_mode_boundary": original.grid_mode_boundary})
    repository.invalidate_plan.reset_mock()

    meter.state = "unavailable"
    island = capture_mode(2, "on")
    repository.invalidate_plan.assert_called_once()
    assert island.island_mode
    assert island.problem.grid_import_limit_w == island.problem.grid_export_limit_w == 0
    assert not bridge.admits_grid_mode({"grid_mode_boundary": original.grid_mode_boundary})
    assert bridge.admits_grid_mode({"grid_mode_boundary": island.grid_mode_boundary})
    assert capture_mode(3, "unavailable").grid_mode_boundary == island.grid_mode_boundary
    assert live.grid_mode_status() == {"confirmed": True, "available": False}
    assert capture_mode(4, "on").grid_mode_boundary == island.grid_mode_boundary
    assert planner.submit.call_count == 2

    meter.state = "0"
    restored = capture_mode(5, "off")
    assert not restored.island_mode
    assert restored.problem.grid_import_limit_w == 5000
    assert restored.problem.grid_export_limit_w == 3000
    assert planner.submit.call_count == 3
    assert not bridge.admits_grid_mode({"grid_mode_boundary": island.grid_mode_boundary})


def test_inverted_island_sensor_maps_on_to_grid_connected_and_off_to_island_mode():
    """An inverted sensor reports island mode as off and grid connection as on through live status and planning."""
    from unittest.mock import Mock

    from open_energy_planner.installation.storage import sources

    settings = Installation(
        "sensor.grid",
        5000,
        3000,
        (),
        (),
        island_mode_entity="binary_sensor.island",
        island_mode_inverted=True,
    )
    config = sources(settings)
    clock = [NOW]
    planner = Mock(published=None, busy=False)
    repository = Mock()
    future = Mock()
    future.current.side_effect = lambda *_args, **_kwargs: replace(
        basis(config),
        problem=replace(basis(config).problem, grid_import_limit_w=5000, grid_export_limit_w=3000),
    )
    live = LiveInputs(planner, repository, future, clock=lambda: clock[0])
    live.configure(config)

    class State:
        def __init__(self, entity_id, value, attributes):
            self.entity_id, self.state, self.attributes = entity_id, value, attributes

        def as_dict(self):
            return {
                "entity_id": self.entity_id,
                "state": self.state,
                "attributes": self.attributes,
                "last_updated": clock[0].isoformat(),
            }

    sensor = State("binary_sensor.island", "unknown", {})
    meter = State("sensor.grid", "0", {"unit_of_measurement": "W"})
    bridge = ObservationBridge(
        {sensor.entity_id: sensor, meter.entity_id: meter}, configuration_document(config)
    )

    def capture_mode(seconds, value):
        clock[0] = NOW + timedelta(seconds=seconds)
        previous = bridge.island_reading
        sensor.state = value
        changed = bridge.source_changed(sensor.entity_id, sensor, clock[0])
        normalized = {"on": "off", "off": "on"}.get(value, value)
        assert changed is (
            value in ("on", "off") and (previous is None or normalized != previous[0])
        )
        ready, wire = bridge.capture(clock[0])
        assert ready
        live.receive(parse_report(wire, config, clock[0]))
        return live.current_snapshot

    connected = capture_mode(1, "on")
    assert not connected.island_mode
    assert connected.problem.grid_import_limit_w == 5000
    assert connected.problem.grid_export_limit_w == 3000
    assert bridge.island_reading[0] == "off"
    assert live.grid_mode_status() == {"confirmed": False, "available": True}

    meter.state = "unavailable"
    island = capture_mode(2, "off")
    assert island.island_mode
    assert island.problem.grid_import_limit_w == island.problem.grid_export_limit_w == 0
    assert bridge.island_reading[0] == "on"
    assert live.grid_mode_status() == {"confirmed": True, "available": True}
    assert capture_mode(3, "unavailable").grid_mode_boundary == island.grid_mode_boundary
    assert live.grid_mode_status() == {"confirmed": True, "available": False}

    meter.state = "0"
    restored = capture_mode(4, "on")
    assert not restored.island_mode
    assert restored.problem.grid_import_limit_w == 5000
    assert restored.problem.grid_export_limit_w == 3000
    assert live.grid_mode_status() == {"confirmed": False, "available": True}


def test_measurement_notice_uses_the_last_confirmed_grid_mode():
    """An islanded grid meter cannot hide the required battery sensor that blocks planning."""
    from unittest.mock import Mock

    bindings = configuration_document(configuration())["bindings"]
    bindings.append(
        {
            "key": "grid.island_mode",
            "entity_id": "binary_sensor.island",
            "quantity": "binary",
            "required": False,
        }
    )
    config = parse_configuration({"bindings": bindings})
    now = NOW
    live = LiveInputs(Mock(published=None, busy=False), Mock(), Mock(), clock=lambda: now)
    live.configure(config)

    cases = ((0, "sensor.grid"), (1, "sensor.soc"), (None, "sensor.soc"), (0, "sensor.grid"))
    for mode, expected in cases:
        now += timedelta(seconds=1)
        report = report_body(config, now=now)
        battery, island = report["readings"][-2:]
        report["readings"] = [battery]
        report["issues"] = [
            {"key": spec.key, "entity_id": spec.entity_id, "reason": "unavailable"}
            for spec in config.bindings
            if spec.key in {"grid.power", "battery.soc"}
        ]
        if mode is not None:
            report["readings"].append(dict(island, value=mode, unit="binary"))
        else:
            report["issues"].append(
                {"key": island["key"], "entity_id": island["entity_id"], "reason": "unavailable"}
            )
        live.receive(parse_report(report, config, now))
        notice = explain_live_problem(live, "required_measurement_unavailable", None)
        assert notice.message.startswith(f"{expected}:")


@pytest.mark.parametrize(("pv_kwh", "feasible"), [(0.5, True), (0, False)])
def test_island_mode_preserves_household_balance_in_highs(pv_kwh, feasible):
    """Match 0.5 kWh household demand with local PV or prove infeasibility without grid power."""
    from unittest.mock import Mock

    from open_energy_planner.installation.storage import sources
    from open_energy_planner.optimization.domain import Interval

    config = sources(
        Installation("sensor.grid", 5000, 3000, island_mode_entity="binary_sensor.island")
    )
    problem = installation_problem((Interval(NOW, 0.25, 0.20, 0.10, 0.5, pv_kwh),))
    report = report_body(config)
    report["readings"][-1].update(value=1, unit="binary")
    live = LiveInputs(Mock(published=None, busy=False), Mock(), Mock(), clock=lambda: NOW)
    live.basis_source.current.return_value = replace(basis(config), problem=problem)
    live.configure(config)
    live.receive(parse_report(report, config, NOW))
    result = HighsSolver().solve(live.current_snapshot.problem)
    if feasible:
        assert result.status.value == "optimal"
        assert result.plan.flows[0].grid_import == result.plan.flows[0].grid_export == 0
    else:
        from open_energy_planner.planning import _planning_failure_reason

        assert result.status.value == "infeasible"
        assert result.plan is None
        outcome = PlanningOutcome(None, result.stop_reason, result)
        assert _planning_failure_reason(live.current_snapshot, outcome) == "island_plan_infeasible"


def test_forwarding_reports_does_not_replan_on_every_poll():
    """Forward fresh captures throughout a quarter. Freshness deadlines must not cause extra solves."""

    class Planner:
        latest = None
        busy = False

        def __init__(self):
            self.submitted = []

        def submit(self, snapshot):
            self.submitted.append(snapshot)

        def invalidate(self, _reason):
            self.latest = None

    class Repository:
        def invalidate_plan(self):
            pass

        def store_sources(self, _configuration):
            pass

    class Future:
        def current(self, config, _now, *, report=None):
            return basis(config)

    clock = [NOW]
    planner = Planner()
    live = LiveInputs(planner, Repository(), Future(), clock=lambda: clock[0])
    config = configuration()
    live.configure(config)
    for seconds in (0, 5, 10, 59, 60, 120, 299, 300, 600, 899, 900):
        clock[0] = NOW + timedelta(seconds=seconds)
        live.receive(parse_report(report_body(now=clock[0]), config, clock[0]))
        if seconds in (300, 600, 900):
            live._install(live._prepare(live._capture()), force=False, boundary=clock[0])
        assert len(planner.submitted) == (2 if seconds == 900 else 1)
        assert live.current_snapshot.measured_at == clock[0]
    assert len(planner.submitted) == 2


def test_pending_sensor_deviation_is_latched_until_latest_inputs_can_be_submitted():
    """A brief grid deviation queues one round at 300 seconds using the latest capture, not the old spike."""
    from unittest.mock import Mock

    clock = [NOW]
    planner = Mock(published=None, busy=False)
    live = LiveInputs(planner, Mock(), Mock(), clock=lambda: clock[0])
    config = configuration()
    live.configure(config)
    planner.submit.reset_mock()
    live.basis_source.current.side_effect = lambda *_arguments, **_keywords: basis(config)
    live.receive(parse_report(report_body(now=NOW), config, NOW))
    original = live.current_snapshot
    planner.published = (
        original,
        {
            "expected_flows": [
                {
                    "batteries": [
                        {
                            "device_id": "battery",
                            "end_kwh": original.problem.batteries[0].battery.initial_kwh,
                        }
                    ],
                    "grid_import": 0,
                    "grid_export": 0,
                }
                for _ in original.problem.intervals
            ]
        },
    )
    for seconds, expected in ((60, 1), (120, 1), (299, 1), (300, 2), (301, 2)):
        clock[0] = NOW + timedelta(seconds=seconds)
        body = report_body(now=clock[0])
        if seconds == 60:
            body["readings"][0]["value"] = 2000
        live.receive(parse_report(body, config, clock[0]))
        if seconds == 300:
            live._install(live._prepare(live._capture()), force=False, boundary=clock[0])
        assert planner.submit.call_count == expected
        assert live.replan_requested is (seconds < 300)
    latest = planner.submit.call_args.args[0]
    assert latest.measured_at == NOW + timedelta(seconds=300)
    assert live.report.readings[0].value == 0


def test_live_candidate_cannot_skip_first_transfer_when_solving_crosses_boundary():
    """Finish a live solve at its first step's end. Reject it because subsequent stock assumes the skipped transfer."""

    async def scenario():
        clock = [NOW + timedelta(minutes=14, seconds=59)]
        config = configuration()
        snapshot = SnapshotAssembler().build(
            config,
            parse_report(report_body(now=clock[0]), config, clock[0]),
            basis(config),
            clock[0],
        )
        assert snapshot.maximum_input_age_s == 300
        assert snapshot.current_at(clock[0])

        class Solver:
            async def solve(self, problem):
                """Return a real solution after advancing the clock beyond the first transfer's usable window."""
                result = HighsSolver().solve(problem)
                clock[0] = NOW + timedelta(minutes=15)
                return result

        published = []

        async def publish(document):
            """Record publication so the test can detect any unsafe candidate admission."""
            published.append(document)

        planner = PlanningCoordinator(PlanningService(Solver(), clock=lambda: clock[0]), publish)
        planner.submit(snapshot)
        await planner.wait()
        assert planner.reason == "input_expired_during_solve"
        assert not published
        await planner.close()

    asyncio.run(scenario())


def test_changing_price_versions_coalesce_at_clock_boundaries(caplog):
    """New prices coalesce at fixed boundaries despite a delayed first submission."""

    class Planner:
        busy = False

        def __init__(self):
            self.submitted = []

        def submit(self, snapshot):
            self.submitted.append(snapshot)

        def invalidate(self, reason):
            pass

    class Repository:
        def invalidate_plan(self):
            pass

        def store_sources(self, value):
            pass

    class Future:
        def current(self, config, now, *, report=None):
            return replace(basis(config, now=now), price_version=str(now))

    clock = [NOW]
    caplog.set_level(logging.INFO, logger="open_energy_planner.live_inputs")
    planner = Planner()
    live = LiveInputs(planner, Repository(), Future(), clock=lambda: clock[0])
    config = configuration()
    live.configure(config)
    for seconds, expected in (
        (12, 1),
        (48, 1),
        (299, 1),
        (300, 2),
        (301, 2),
        (599, 2),
        (600, 3),
        (899, 3),
        (900, 4),
    ):
        clock[0] = NOW + timedelta(seconds=seconds)
        live.receive(parse_report(report_body(now=clock[0]), config, clock[0]))
        if seconds in (300, 600, 900):
            live._install(live._prepare(live._capture()), force=False, boundary=clock[0])
        assert len(planner.submitted) == expected
    requests = [message for message in caplog.messages if message.startswith("Planning requested:")]
    assert len(requests) == 4
    assert "all required inputs are ready" in requests[0]
    assert "updated market prices" in requests[1]
    assert "288 seconds ago" in requests[1]
    assert "a new quarter-hour started" in requests[-1]
    assert "Last submission" not in caplog.text


def _start_clock_controller(calculate, publish, clock, price):
    """Bind the real coordinator and live input receiver to the same simulated clock."""
    config = configuration()
    planner = PlanningCoordinator(SimpleNamespace(calculate=calculate), publish, clock=clock)
    repository = SimpleNamespace(store_sources=lambda _: None, invalidate_plan=lambda: None)
    future = SimpleNamespace(
        current=lambda config, now, report: replace(basis(config, now=now), price_version=price[0])
    )
    live = LiveInputs(planner, repository, future, clock=clock)
    live.configure(config)
    return config, planner, live


async def _assert_quarter_uses_the_latest_capture(tick, planner, starts, overrun):
    """Start the scheduled quarter using the latest observation and accepted price version."""
    await tick(900)
    await planner.wait()
    assert [start[0] for start in starts] == [
        NOW + timedelta(seconds=2),
        NOW + timedelta(minutes=10 if overrun else 5),
        NOW + timedelta(minutes=15),
    ]
    assert starts[-1][2] == "quarter-update"


async def _assert_delayed_tick_retains_the_retry(tick, planner, starts, retry_reason):
    """Skip a missed quarter and retry the pending genuine reason at its next opportunity."""
    await tick(1200)
    assert len(starts) == 3
    # A wake scheduled for 00:25 arrives after the missed 00:30 quarter.
    await tick(1860, next_delay=240)
    assert len(starts) == 3
    await tick(2100)
    await planner.wait()
    assert starts[-1][0] == NOW + timedelta(minutes=35)
    assert planner.reason == retry_reason
    await tick(2400)
    await planner.wait()
    assert starts[-1] == (
        NOW + timedelta(minutes=40),
        NOW + timedelta(seconds=2399),
        "quarter-update",
    )


@pytest.mark.parametrize("overrun", [False, True])
@pytest.mark.parametrize(
    "retry_reason",
    [
        "input_expired_during_solve",
        "ev_service_unproven",
        "ev_service_time_limit",
        "ev_control_deferred",
    ],
)
def test_live_clock_runs_quarters_and_keeps_pending_updates_through_busy_boundaries(
    overrun, retry_reason
):
    """Run the live timer with an independent clock and hold a real coordinator task open."""

    async def scenario():
        clock = [NOW + timedelta(seconds=2)]
        starts = []
        started, release = asyncio.Event(), asyncio.Event()
        sleeps, ticks = asyncio.Queue(), asyncio.Queue()

        async def calculate(snapshot):
            """Retain exact start times and measurement ages, blocking only the first round."""
            starts.append((clock[0], snapshot.measured_at, snapshot.price_version))
            if len(starts) == 1:
                started.set()
                await release.wait()
            reason = retry_reason if clock[0] == NOW + timedelta(minutes=35) else "test_no_plan"
            return PlanningOutcome(document=None, reason=reason)

        async def publish(_document):
            raise AssertionError("No plan was produced")

        async def sleep(delay):
            """Let the test advance the clock while the scheduler is asleep."""
            await sleeps.put(delay)
            await ticks.get()

        price = ["original"]
        config, planner, live = _start_clock_controller(calculate, publish, lambda: clock[0], price)
        schedule = asyncio.create_task(live.run(asyncio.Lock(), sleep=sleep))

        def receive(seconds):
            """Deliver an ordinary HA capture without waking the clock."""
            clock[0] = NOW + timedelta(seconds=seconds)
            live.receive(parse_report(report_body(now=clock[0]), config, clock[0]))

        async def tick(seconds, next_delay=300, *, capture=True):
            """Release one scheduled boundary and wait for the subsequent timer registration."""
            if capture:
                receive(seconds - 1)
            clock[0] = NOW + timedelta(seconds=seconds)
            await ticks.put(None)
            assert await asyncio.wait_for(sleeps.get(), 2) == next_delay

        try:
            assert await asyncio.wait_for(sleeps.get(), 2) == 298
            receive(2)
            await asyncio.wait_for(started.wait(), 2)
            price[0] = "first-update"
            receive(60)
            live.refresh(force=True)
            assert planner.latest.measured_at == NOW + timedelta(seconds=2)
            price[0] = "latest-update"
            receive(299)
            assert len(starts) == 1
            if not overrun:
                release.set()
                await planner.wait()
            await tick(300, capture=False)
            if overrun:
                assert len(starts) == 1
                clock[0] = NOW + timedelta(seconds=301)
                release.set()
                await planner.wait()
                assert len(starts) == 1
            else:
                await planner.wait()
                assert starts[-1] == (
                    NOW + timedelta(minutes=5),
                    NOW + timedelta(seconds=299),
                    "latest-update",
                )
            await tick(600)
            await planner.wait()
            assert len(starts) == 2
            assert starts[-1] == (
                NOW + timedelta(minutes=10 if overrun else 5),
                NOW + timedelta(seconds=599 if overrun else 299),
                "latest-update",
            )
            price[0] = "quarter-update"
            await _assert_quarter_uses_the_latest_capture(tick, planner, starts, overrun)
            await _assert_delayed_tick_retains_the_retry(tick, planner, starts, retry_reason)
        finally:
            release.set()
            schedule.cancel()
            with pytest.raises(asyncio.CancelledError):
                await schedule
            await planner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("soc", "power", "expected"),
    [(62.5, 0, False), (67.49, 0, False), (67.5, 0, True), (62.5, 1000, True)],
)
@pytest.mark.parametrize("split_grid", [False, True])
def test_deviation_uses_planned_stock_not_previous_soc(soc, power, expected, split_grid):
    """Halfway from 50% to 75%, 62.5% is normal. A 5-point error or 1kW grid error is material."""
    from types import SimpleNamespace

    original = capture(NOW, initial_kwh=0.5)
    current_time = NOW + timedelta(minutes=7, seconds=30)
    current = replace(
        original,
        measured_at=current_time,
        problem=replace(
            original.problem,
            batteries=(
                replace(
                    original.problem.batteries[0],
                    battery=replace(original.problem.batteries[0].battery, initial_kwh=soc / 100),
                ),
            ),
        ),
    )
    document = {
        "expected_flows": [
            {
                "batteries": [{"device_id": "battery", "end_kwh": 0.75}],
                "grid_import": 0,
                "grid_export": 0,
            }
        ]
        * len(original.problem.intervals)
    }
    planner = SimpleNamespace(published=(original, document))
    live = LiveInputs(planner, None)
    config = configuration()
    if split_grid:
        config = replace(
            config,
            bindings=(
                *config.bindings,
                replace(config.bindings[0], key="grid.power.1", entity_id="sensor.grid2"),
            ),
        )
    body = report_body(config, now=current_time)
    body["readings"][0]["value"] = power - 2000 if split_grid else power
    if split_grid:
        body["readings"][-1]["value"] = 2000
    live.report = parse_report(body, config, current_time)
    assert live.deviated(current, current_time) is expected


def test_command_grace_cannot_outlive_real_forecast_expiry():
    """Fresh five-minute readings permit next-quarter grace, but actual future-data expiry at minute eight wins."""
    from open_energy_planner.planning import CommandMapper

    config = configuration()
    future = replace(basis(config), valid_until=NOW + timedelta(minutes=8))
    snapshot = SnapshotAssembler().build(
        config, parse_report(report_body(), config, NOW), future, NOW
    )
    assert snapshot.maximum_input_age_s == 300
    snapshot = replace(
        snapshot,
        problem=replace(
            capture(NOW).problem,
            batteries=(
                replace(
                    capture(NOW).problem.batteries[0], battery=snapshot.problem.batteries[0].battery
                ),
            ),
        ),
    )
    result = HighsSolver().solve(snapshot.problem)
    document = CommandMapper().build(snapshot, result, result.plan.costs, NOW)
    assert datetime.fromisoformat(document["valid_until"]) == NOW + timedelta(minutes=8)


@pytest.mark.parametrize(
    ("second_kwh", "grid_w", "startup_allowance", "expected"),
    [
        (6, 1500, 0, False),
        (6.99, 2499, 0, False),
        (7, 1500, 0, True),
        (6, 2500, 0, True),
        (6, 2500, 1100, True),
        (6, 400, 1100, False),
        (6, -600, 1100, True),
        (7, 400, 1100, True),
    ],
)
@pytest.mark.parametrize("legacy_grid_flow", [False, True])
def test_installation_deviation_maps_two_independent_battery_trajectories(
    second_kwh, grid_w, startup_allowance, expected, legacy_grid_flow
):
    """Halfway: 10kWh battery 5 to 7.5 predicts 6.25. 20kWh battery 8 to 4 predicts 6.

    Grid (.5-.125)/.25*1000 is 1500W. Reordered device IDs must preserve these
    trajectories: a 1kWh second-battery error is five points. 1000W grid error is material.
    A pending 1100W EV start explains 1100W less grid demand, never extra demand or a battery error.
    """
    from types import SimpleNamespace

    from open_energy_planner.installation.model import BatteryState, InstallationProblem
    from open_energy_planner.optimization.domain import Battery, Interval
    from open_energy_planner.solar.calculation.model import SolarInverter

    inputs = InstallationProblem(
        (Interval(NOW, 0.25, 0.2, 0.1),),
        (SolarInverter("inv-a", 4000, 1, True), SolarInverter("inv-b", 4000, 1, True)),
        (BatteryState("a", "inv-a", Battery(10, 5)), BatteryState("b", "inv-b", Battery(20, 8))),
        (),
        10000,
        10000,
    )
    original = replace(capture(NOW), problem=inputs)
    halfway = NOW + timedelta(minutes=7, seconds=30)
    measured = tuple(
        replace(
            unit,
            battery=replace(
                unit.battery, initial_kwh=6.25 if unit.device_id == "a" else second_kwh
            ),
        )
        for unit in reversed(inputs.batteries)
    )
    current = replace(original, measured_at=halfway, problem=replace(inputs, batteries=measured))
    grid_flow = (
        {"grid_to_load": 0.25, "grid_to_battery": 0.25, "pv_to_grid": 0.1, "battery_to_grid": 0.025}
        if legacy_grid_flow
        else {"grid_import": 0.5, "grid_export": 0.125}
    )
    document = {
        "expected_flows": [
            {
                **grid_flow,
                "batteries": [{"device_id": "a", "end_kwh": 7.5}, {"device_id": "b", "end_kwh": 4}],
            }
        ]
    }
    live = LiveInputs(
        SimpleNamespace(published=(original, document)),
        None,
        ev=SimpleNamespace(startup_grid_allowance=lambda *_: startup_allowance),
    )
    body = report_body(now=halfway)
    body["readings"][0]["value"] = grid_w
    live.report = parse_report(body, configuration(), halfway)
    assert live.deviated(current, halfway) is expected
