"""Independent household balances, fallback forecasts and chronological model decisions."""

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.demand.calculation.forecasting import (
    RidgeDemandModel,
    WeekdayProfile,
    predict,
)
from open_energy_planner.demand.calculation.model import (
    DemandConfiguration,
    DemandHour,
    EnergyTerm,
    ExcludedLoad,
)
from open_energy_planner.demand.evaluation import compare
from open_energy_planner.demand.reconstruction import DemandReconstructor, ReconstructionResult
from open_energy_planner.demand.runtime import DemandRuntime
from open_energy_planner.demand.storage import DemandStore
from open_energy_planner.demand.wire import configuration_document, parse_configuration
from open_energy_planner.history.model import EnergyHistory, EnergyHour
from open_energy_planner.weather.model import TemperatureHour
from tests.database.support.archive import corrupt_document, make_store

START = datetime(2026, 1, 1, tzinfo=UTC)


def config():
    """Define one directly measured household AC channel and a 3650 kWh/year startup estimate."""
    return DemandConfiguration("Europe/Amsterdam", 3650, (EnergyTerm("sensor.house", 1),))


def channel(entity, deltas):
    """Create a statistics anchor and independently supplied hourly increments."""
    rows, total = [EnergyHour(START - timedelta(hours=1), 100, 100)], 100
    for index, delta in enumerate(deltas):
        total += delta
        rows.append(EnergyHour(START + timedelta(hours=index), total, total))
    return EnergyHistory(entity, tuple(rows))


def test_demand_configuration_round_trip_keeps_channel_order_and_identity():
    """Store accepted typed channels in input order and leave caller-owned lists untouched."""
    raw = {
        "timezone": "Europe/Amsterdam",
        "annual_kwh": 3650,
        "terms": [
            {"entity_id": "sensor.export", "sign": -1},
            {"entity_id": "sensor.import", "sign": 1},
        ],
        "exclusions": [{"entity_id": "sensor.ev", "device_id": "ev"}],
        "expected_version": "previous",
    }
    original_terms = raw["terms"].copy()
    parsed = parse_configuration(raw)
    serialized = configuration_document(parsed)
    assert serialized["version"] == parsed.version
    assert serialized["annual_kwh"] == 3650.0
    assert [term.entity_id for term in parsed.terms] == ["sensor.export", "sensor.import"]
    assert parsed.entities == ("sensor.export", "sensor.import", "sensor.ev")
    assert raw["terms"] == original_terms
    restored = parse_configuration(
        {
            **raw,
            "terms": list(serialized["terms"]),
            "exclusions": list(serialized["exclusions"]),
        }
    )
    assert restored == parsed
    assert restored.version == parsed.version


@pytest.mark.parametrize(
    ("terms", "exclusions", "error", "message"),
    [
        ([], "invalid", TypeError, "Invalid demand channel list"),
        ([{"entity_id": "sensor.house"}], [{}], ValueError, "Invalid AC energy term"),
        ([{"entity_id": "sensor.house", "sign": -1}], [], ValueError, "incoming energy channel"),
        (
            [],
            [{"entity_id": "sensor.ev", "device_id": "ev"}],
            ValueError,
            "household energy boundary",
        ),
        (
            [{"entity_id": "sensor.house", "sign": 1}],
            [{}],
            ValueError,
            "separately planned consumer",
        ),
        (
            [{"entity_id": "sensor.house", "sign": 1}],
            [
                {"entity_id": "sensor.ev_one", "device_id": "ev"},
                {"entity_id": "sensor.ev_two", "device_id": "ev"},
            ],
            ValueError,
            "overlapping demand channels",
        ),
    ],
)
def test_demand_configuration_rejects_ambiguous_channel_evidence(terms, exclusions, error, message):
    """Preserve ordered wire checks before applying typed ownership rules."""
    with pytest.raises(error, match=message):
        parse_configuration(
            {
                "timezone": "Europe/Amsterdam",
                "annual_kwh": 3650,
                "terms": terms,
                "exclusions": exclusions,
            }
        )


@pytest.mark.parametrize(("cutoff_hours", "expected"), [(1, (0,)), (2, ()), (3, (2,))])
def test_training_ignores_counter_corrections_until_their_hour_has_completed(
    cutoff_hours, expected
):
    """Use completed evidence only. A later decrease invalidates its prior difference once visible."""
    history = channel("sensor.house", [1, -0.025, 2])
    result = DemandReconstructor().analyze(
        config(), (history,), before=START + timedelta(hours=cutoff_hours)
    )
    assert tuple(sample.start for sample in result.samples) == tuple(
        START + timedelta(hours=offset) for offset in expected
    )
    assert result.corrected_hours == result.rejected_hours == 0


@pytest.mark.parametrize(
    "usable,rejected,expected,percentage",
    [
        (0, 0, False, None),
        (0, 23, False, 100),
        (0, 24, True, 100),
        (19, 4, False, 400 / 23),
        (19, 5, True, 500 / 24),
        (81, 19, False, 19),
        (80, 20, True, 20),
        (79, 21, True, 21),
        (1000, 24, False, 2400 / 1024),
    ],
)
def test_notification_requires_twenty_percent_and_a_complete_day(
    usable, rejected, expected, percentage
):
    """Use complete accepted plus rejected hours, with exact inclusive 20-percent and 24-hour boundaries."""
    accepted = tuple(DemandHour(START + timedelta(hours=index), 1, 1) for index in range(usable))
    result = ReconstructionResult(accepted, 0, rejected)
    assert result.notification_required is expected
    assert result.rejected_percentage == (None if percentage is None else pytest.approx(percentage))
    assert result.document()["rejected_percentage"] == result.rejected_percentage


def test_training_summary_is_logged_only_after_current_result_acceptance(tmp_path, caplog):
    """Accepted results log one fixed assessment message without training counts or repeated INFO."""
    definition = replace(
        config(), terms=(EnergyTerm("sensor.house", 1), EnergyTerm("sensor.export", -1))
    )
    store = make_store(tmp_path, DemandStore)
    store.save(definition)
    runtime = DemandRuntime(store)
    runtime.histories = {
        "sensor.house": channel("sensor.house", [1] * 10),
        "sensor.export": channel("sensor.export", [2] * 2 + [0.2] * 8),
    }
    now = START + timedelta(hours=10)
    caplog.set_level(logging.DEBUG, logger="open_energy_planner.demand.runtime")
    result = runtime.build(runtime.job(now))
    assert "Household energy training history assessed" not in caplog.text
    assert not runtime.install(result, now + timedelta(minutes=15))
    assert "Household energy training history assessed" not in caplog.text
    assert runtime.install(result, now)
    assert runtime.issue is None
    assert runtime.forecast.model == "startup-v2"
    summaries = [
        record
        for record in caplog.records
        if "Household energy training history assessed" in record.message
    ]
    assert len(summaries) == 1
    assert summaries[0].levelno == logging.INFO
    assert (
        "Household energy training history assessed. Recorder data is unchanged."
        == summaries[0].message
    )
    assert "training accepted" not in summaries[0].message
    caplog.clear()
    later = now + timedelta(minutes=15)
    assert runtime.install(runtime.build(runtime.job(later)), later)
    summaries = [
        record
        for record in caplog.records
        if "Household energy training history assessed" in record.message
    ]
    assert len(summaries) == 1
    assert summaries[0].levelno == logging.DEBUG
    caplog.clear()
    runtime.histories["sensor.export"] = channel("sensor.export", [0.2] * 10)
    runtime.data_versions["sensor.export"] = "recovered"
    assert runtime.install(runtime.build(runtime.job(later)), later)
    assert "Household energy training history assessed. Recorder data is unchanged." in caplog.text
    assert any(record.levelno == logging.INFO for record in caplog.records)


@pytest.mark.parametrize("assessed_hours", [0, 24])
def test_no_usable_hours_never_logs_successful_training(tmp_path, caplog, assessed_hours):
    """Retain empty or fully rejected history diagnostics without an accepted assessment log."""
    definition = replace(
        config(), terms=(EnergyTerm("sensor.house", 1), EnergyTerm("sensor.export", -1))
    )
    store = make_store(tmp_path, DemandStore)
    store.save(definition)
    runtime = DemandRuntime(store)
    runtime.histories = {
        "sensor.house": channel("sensor.house", [1] * assessed_hours),
        "sensor.export": channel("sensor.export", [2] * assessed_hours),
    }
    caplog.set_level(logging.DEBUG, logger="open_energy_planner.demand.runtime")
    now = START + timedelta(hours=24)
    assert runtime.install(runtime.build(runtime.job(now)), now)
    assert runtime.history_quality == {
        "usable_hours": 0,
        "corrected_hours": 0,
        "rejected_hours": assessed_hours,
        "rejected_percentage": 100 if assessed_hours else None,
    }
    assert runtime.forecast.model == "startup-v2"
    assert runtime.issue == ("demand_boundary_inconsistent" if assessed_hours else None)
    assert "Household energy training history assessed" not in caplog.text


def test_failed_training_never_logs_an_accepted_quality_summary(tmp_path, monkeypatch, caplog):
    """An archive failure cannot announce an accepted assessment or install new diagnostic counts."""
    store = make_store(tmp_path, DemandStore)
    store.save(config())
    runtime = DemandRuntime(store)
    runtime.histories = {"sensor.house": channel("sensor.house", [1] * 24)}

    def fail_archive(*_arguments):
        """Fail at the actual persistence boundary before a worker result can be accepted."""
        raise OSError("synthetic archive failure")

    monkeypatch.setattr(store, "archive", fail_archive)
    caplog.set_level(logging.DEBUG, logger="open_energy_planner.demand.runtime")
    with pytest.raises(OSError, match="synthetic archive failure"):
        runtime.build(runtime.job(START + timedelta(hours=24)))
    assert runtime.history_quality is None
    assert "Household energy training history assessed" not in caplog.text


def samples(days=70, *, trend=False):
    """Provide a known 0.4 kWh/h household or a slowly rising daily level, without any excluded load."""
    return tuple(
        DemandHour(
            START + timedelta(hours=index_item),
            0.4 + (index_item // 24) * 0.02 if trend else 0.4,
            0.4 + (index_item // 24) * 0.02 if trend else 0.4,
        )
        for index_item in range(days * 24)
    )


@pytest.mark.parametrize("topology", ["no_battery", "separate_ac", "hybrid_ac"])
def test_known_ac_household_balance_and_measured_exclusion(topology):
    """Net 3-1 plus AC supply 3 gives 5 kWh home demand. Measured EV 2 leaves residual 3, independent of inverter arrangement."""
    values = {"sensor.import": 3, "sensor.export": 1, "sensor.ev": 2}
    terms = [EnergyTerm("sensor.import", 1), EnergyTerm("sensor.export", -1)]
    if topology == "separate_ac":
        values.update({"sensor.pv": 4, "sensor.discharge": 1, "sensor.charge": 2})
        terms.extend(
            (
                EnergyTerm("sensor.pv", 1),
                EnergyTerm("sensor.discharge", 1),
                EnergyTerm("sensor.charge", -1),
            )
        )
    else:
        supply = "sensor.hybrid_ac" if topology == "hybrid_ac" else "sensor.pv"
        values[supply] = 3
        terms.append(EnergyTerm(supply, 1))
    definition = replace(
        config(), terms=tuple(terms), exclusions=(ExcludedLoad("ev", "sensor.ev"),)
    )
    histories = tuple(channel(entity, [value]) for entity, value in values.items())
    result = DemandReconstructor().reconstruct(
        definition, histories, before=START + timedelta(hours=1)
    )
    assert result == (DemandHour(START, 5, 3),)


def test_missing_hours_and_exclusion_never_become_zero():
    """A missing cumulative sample invalidates both adjacent differences. Missing EV history cannot masquerade as no EV use."""
    data = channel("sensor.house", [1, 2, 3])
    broken = replace(data, hours=(data.hours[0], data.hours[1], data.hours[3]))
    result = DemandReconstructor().reconstruct(
        config(), (broken,), before=START + timedelta(hours=3)
    )
    assert result == (DemandHour(START, 1, 1),)
    definition = replace(config(), exclusions=(ExcludedLoad("ev", "sensor.ev"),))
    assert (
        DemandReconstructor().reconstruct(definition, (data,), before=START + timedelta(hours=3))
        == ()
    )


def test_impossible_subtraction_and_duplicate_channels_are_rejected():
    """Excluding 2 kWh from a 1 kWh house is inconsistent. The same source cannot be counted twice."""
    definition = replace(config(), exclusions=(ExcludedLoad("ev", "sensor.ev"),))
    assert (
        DemandReconstructor().reconstruct(
            definition,
            (channel("sensor.house", [1]), channel("sensor.ev", [2])),
            before=START + timedelta(hours=1),
        )
        == ()
    )
    with pytest.raises(ValueError, match="Duplicated"):
        replace(config(), terms=(EnergyTerm("sensor.house", 1), EnergyTerm("sensor.house", -1)))


@pytest.mark.parametrize("corrected_entity", ["sensor.house", "sensor.ev"])
@pytest.mark.parametrize("correction_after_gap", [False, True])
def test_counter_correction_withholds_both_adjacent_differences(
    corrected_entity, correction_after_gap
):
    """A later decrease invalidates the preceding spike even across a gap. Other complete hours retain their measured balance."""
    definition = replace(config(), exclusions=(ExcludedLoad("ev", "sensor.ev"),))
    histories = {
        "sensor.house": channel("sensor.house", [1, 1, 1, 1]),
        "sensor.ev": channel("sensor.ev", [0.2, 0.2, 0.2, 0.2]),
    }
    corrected = histories[corrected_entity]
    histories[corrected_entity] = replace(
        corrected,
        hours=tuple(
            replace(hour, total_kwh=hour.total_kwh + 10) if index == 2 else hour
            for index, hour in enumerate(corrected.hours)
            if not (correction_after_gap and index == 3)
        ),
    )
    reconstructed = DemandReconstructor().reconstruct(
        definition, tuple(histories.values()), before=START + timedelta(hours=4)
    )
    expected_starts = [START] if correction_after_gap else [START, START + timedelta(hours=3)]
    assert [hour.start for hour in reconstructed] == expected_starts
    assert [hour.total_kwh for hour in reconstructed] == [1] * len(expected_starts)
    assert [hour.residual_kwh for hour in reconstructed] == pytest.approx(
        [0.8] * len(expected_starts)
    )


def test_meter_reset_uses_statistics_sum_without_negative_household_load():
    """A physical meter falls from 100 to 1 while its normalized sum increases 2. Demand stays 2 kWh."""
    data = channel("sensor.house", [2])
    data = replace(data, hours=(data.hours[0], replace(data.hours[1], meter_kwh=1)))
    assert (
        DemandReconstructor()
        .reconstruct(config(), (data,), before=START + timedelta(hours=1))[0]
        .residual_kwh
        == 2
    )


@pytest.mark.parametrize("negative_kwh", [0.001, 0.002, 0.002001])
@pytest.mark.parametrize("boundary", ["household", "residual"])
def test_rounding_budget_and_rejection_are_per_complete_hour(negative_kwh, boundary):
    """Two meters allow 2 Wh of rounding, not 2.001 Wh. Neighboring valid hours remain measured."""
    if boundary == "household":
        definition = replace(
            config(), terms=(EnergyTerm("sensor.house", 1), EnergyTerm("sensor.export", -1))
        )
        histories = (
            channel("sensor.house", [1, 1, 1]),
            channel("sensor.export", [0.2, 1 + negative_kwh, 0.2]),
        )
    else:
        definition = replace(config(), exclusions=(ExcludedLoad("ev", "sensor.ev"),))
        histories = (
            channel("sensor.house", [1, 1, 1]),
            channel("sensor.ev", [0.2, 1 + negative_kwh, 0.2]),
        )
    original = repr(histories)
    result = DemandReconstructor().analyze(definition, histories, before=START + timedelta(hours=3))
    assert repr(histories) == original
    assert result.samples[0].residual_kwh == pytest.approx(0.8)
    assert result.samples[-1].residual_kwh == pytest.approx(0.8)
    if negative_kwh <= 0.002:
        assert len(result.samples) == 3
        assert result.samples[1].residual_kwh == 0
        assert result.samples[1].total_kwh == (0 if boundary == "household" else 1)
        assert result.document() == {
            "usable_hours": 3,
            "corrected_hours": 1,
            "rejected_hours": 0,
            "rejected_percentage": 0,
        }
    else:
        assert [hour.start for hour in result.samples] == [START, START + timedelta(hours=2)]
        assert result.document() == {
            "usable_hours": 2,
            "corrected_hours": 0,
            "rejected_hours": 1,
            "rejected_percentage": pytest.approx(100 / 3),
        }
    assert (
        DemandReconstructor().reconstruct(definition, histories, before=START + timedelta(hours=3))
        == result.samples
    )


def test_household_budget_cannot_borrow_rounding_allowance_from_exclusions():
    """A 2.5 Wh negative two-meter household balance is rejected even with a third exclusion meter."""
    definition = replace(
        config(),
        terms=(EnergyTerm("sensor.house", 1), EnergyTerm("sensor.export", -1)),
        exclusions=(ExcludedLoad("ev", "sensor.ev"),),
    )
    result = DemandReconstructor().analyze(
        definition,
        (
            channel("sensor.house", [1]),
            channel("sensor.export", [1.0025]),
            channel("sensor.ev", [0]),
        ),
        before=START + timedelta(hours=1),
    )
    assert result.samples == ()
    assert result.rejected_hours == 1


def test_small_decreasing_source_sum_is_not_treated_as_balance_rounding():
    """Even a 0.1 Wh source decrease invalidates both adjacent differences rather than learning zeros."""
    history = channel("sensor.house", [1, -0.0001, 1])
    result = DemandReconstructor().analyze(config(), (history,), before=START + timedelta(hours=3))
    assert result.samples == (DemandHour(START + timedelta(hours=2), 1, 1),)
    assert result.corrected_hours == result.rejected_hours == 0


@pytest.mark.parametrize("rejected_hours", [0, 1, 23, 24])
@pytest.mark.parametrize("history_hours", [24, 120, 168, 169, 240])
def test_runtime_retains_usable_training_and_reports_substantial_loss(
    tmp_path, rejected_hours, history_hours
):
    """Retain valid hours and notify only for a fifth of the complete cohort, regardless of startup readiness."""
    definition = replace(config(), exclusions=(ExcludedLoad("ev", "sensor.ev"),))
    store = make_store(tmp_path, DemandStore)
    store.save(definition)
    runtime = DemandRuntime(store)
    runtime.histories = {
        "sensor.house": channel("sensor.house", [1] * history_hours),
        "sensor.ev": channel(
            "sensor.ev", [2] * rejected_hours + [0.2] * (history_hours - rejected_hours)
        ),
    }
    now = START + timedelta(hours=history_hours)
    assert runtime.install(runtime.build(runtime.job(now)), now)
    assert runtime.forecast.model == (
        "weekday-hour-v2" if history_hours - rejected_hours >= 168 else "startup-v2"
    )
    assert runtime.issue == (
        "demand_boundary_inconsistent" if rejected_hours * 100 >= history_hours * 20 else None
    )
    assert runtime.document(now)["history_quality"] == {
        "usable_hours": history_hours - rejected_hours,
        "corrected_hours": 0,
        "rejected_hours": rejected_hours,
        "rejected_percentage": pytest.approx(100 * rejected_hours / history_hours),
    }
    old_forecast = runtime.forecast
    old_archive = store.documents.read("forecast-" + old_forecast.version + ".json")
    runtime.histories["sensor.ev"] = channel("sensor.ev", [0.2] * history_hours)
    runtime.data_versions["sensor.ev"] = "recovered"
    assert runtime.install(runtime.build(runtime.job(now)), now)
    assert runtime.issue is None
    assert runtime.history_quality["rejected_hours"] == 0
    assert store.documents.read("forecast-" + old_forecast.version + ".json") == old_archive
    runtime.configure(definition)
    assert runtime.history_quality is None


def test_rounding_noise_does_not_raise_a_runtime_problem(tmp_path):
    """Repeated 1 Wh residual noise becomes training-only zeros without a persistent fault."""
    definition = replace(config(), exclusions=(ExcludedLoad("ev", "sensor.ev"),))
    store = make_store(tmp_path, DemandStore)
    store.save(definition)
    runtime = DemandRuntime(store)
    runtime.histories = {
        "sensor.house": channel("sensor.house", [1] * 240),
        "sensor.ev": channel("sensor.ev", [1.001] * 240),
    }
    now = START + timedelta(hours=240)
    assert runtime.install(runtime.build(runtime.job(now)), now)
    assert runtime.issue is None
    assert runtime.forecast.model == "weekday-hour-v2"
    assert runtime.history_quality == {
        "usable_hours": 240,
        "corrected_hours": 240,
        "rejected_hours": 0,
        "rejected_percentage": 0,
    }


def test_no_history_always_has_startup_prediction_on_the_quarter_hour_horizon():
    """3650 kWh/year gives 10 kWh per normal day, split into 192 quarters over 48 hours."""
    forecast = predict(config(), (), START, WeekdayProfile.fit(config(), ()))
    assert forecast.model == "startup-v2"
    assert forecast.quality == "provisional"
    assert len(forecast.steps) == 192
    assert all(step.duration_h == 0.25 for step in forecast.steps)
    assert sum(step.kwh for step in forecast.steps[:96]) == pytest.approx(10)
    assert sum(step.kwh for step in forecast.steps[96:]) == pytest.approx(10)


@pytest.mark.parametrize(
    "start", [datetime(2026, 3, 29, tzinfo=UTC), datetime(2026, 10, 25, tzinfo=UTC)]
)
def test_horizon_remains_48_absolute_hours_across_dst(start):
    """Local clock changes alter feature hours, never the elapsed 48-hour horizon or interval continuity."""
    forecast = predict(config(), (), start, WeekdayProfile.fit(config(), ()))
    assert forecast.steps[-1].start + timedelta(minutes=15) == start + timedelta(hours=48)
    for left, right in zip(forecast.steps, forecast.steps[1:]):
        assert left.start + timedelta(hours=left.duration_h) == right.start


@pytest.mark.parametrize("training_days", [27, 28])
def test_ridge_requires_twenty_eight_actual_days(training_days):
    """A setup estimate cannot substitute for the ridge model's minimum 672 real hourly samples."""
    if training_days == 27:
        with pytest.raises(ValueError, match="Insufficient history"):
            RidgeDemandModel.fit(config(), samples(training_days))
    else:
        model = RidgeDemandModel.fit(config(), samples(training_days))
        assert model.trained_until == START + timedelta(days=28)


def test_learned_profile_and_ridge_recover_constant_residual_demand():
    """Constant measured residual 0.4 kWh/h gives 0.1 kWh/quarter for both models. No invented offset is needed."""
    data = samples(35)
    now = data[-1].start + timedelta(hours=1)
    for model in (WeekdayProfile.fit(config(), data), RidgeDemandModel.fit(config(), data)):
        forecast = predict(config(), data, now, model)
        assert forecast.steps[0].kwh == pytest.approx(0.1, abs=1e-8)
        assert sum(step_item.kwh for step_item in forecast.steps) == pytest.approx(19.2, abs=1e-6)


def test_temperature_features_learn_heating_without_future_weather_leakage():
    """Fit known heating demand. Colder forecasts increase demand, while weather received after issue is unavailable."""
    data, weather = [], []
    for index_item in range(35 * 24):
        instant = START + timedelta(hours=index_item)
        temperature = -5 + (index_item // 24) % 30
        energy = 0.3 + 0.05 * max(0, 18 - temperature)
        data.append(DemandHour(instant, energy, energy))
        weather.append(TemperatureHour(instant, temperature, instant + timedelta(hours=1)))
    model = RidgeDemandModel.fit(config(), tuple(data), temperatures=tuple(weather), alpha=0.1)
    assert model.temperature_enabled
    now = START + timedelta(days=35)
    assert model.predict(now, temperature=-5) > model.predict(now, temperature=20) + 0.5
    future = tuple(
        TemperatureHour(now + timedelta(hours=index_item_entry), 5, now + timedelta(minutes=1))
        for index_item_entry in range(49)
    )
    with pytest.raises(ValueError, match="coverage"):
        predict(config(), tuple(data), now, model, temperatures=future)


class PlanningScorer:
    """Plan identical two-hour battery cases and settle against actual load, with fixed prices and limits."""

    def cost(self, forecast, actual):
        """Charge at 0.1 to cover the predicted 1.0-price hour. Settle actual shortage and leftover energy independently."""
        from open_energy_planner.installation.validation import validate
        from open_energy_planner.installation.valuation import TerminalValuation
        from open_energy_planner.optimization.adapters.highs import HighsSolver
        from open_energy_planner.optimization.domain import Battery, Interval
        from tests.app.installation.support.problems import installation_problem

        predicted = sum(step.kwh for step in forecast.steps[4:8])
        problem = installation_problem(
            (
                Interval(forecast.issued_at, 1, 0.1, 0, load_kwh=0),
                Interval(forecast.issued_at + timedelta(hours=1), 1, 1, 0, load_kwh=predicted),
            ),
            battery=Battery(10, 0, charge_limit_w=10000, discharge_limit_w=10000),
            grid_import_limit_w=100000,
            grid_export_limit_w=4000,
        )
        end = forecast.issued_at + timedelta(hours=2)
        problem = replace(
            problem,
            terminal_valuations=(
                TerminalValuation(
                    "battery", 0, 10, 0.05, end, end + timedelta(hours=24), "trailing_window_proxy"
                ),
            ),
        )
        plan = HighsSolver().solve(problem).plan
        validate(problem, plan)
        charge = plan.flows[0].batteries[0].charge_kwh
        realized = actual[1].residual_kwh
        return (
            0.1 * (actual[0].residual_kwh + charge)
            + max(0, realized - charge)
            - 0.05 * max(0, charge - realized)
        )


def test_chronological_real_planning_comparison_requires_consistent_financial_gain():
    """A steadily rising load makes the old weekday mean undercharge. Ridge must reduce actual expensive-hour purchases in all three windows."""
    data = samples(70, trend=True)
    cutoffs = tuple(START + timedelta(days=day) for day in (60, 62, 64))
    result = compare(config(), data, cutoffs, PlanningScorer())
    assert result.improved
    assert all(
        old > new for old, new in zip(result.baseline_costs, result.ridge_costs, strict=True)
    )
    unchanged = compare(config(), samples(70), cutoffs, PlanningScorer())
    assert not unchanged.improved
    with pytest.raises(ValueError, match="disjoint"):
        compare(config(), data, (cutoffs[0], cutoffs[0], cutoffs[2]), PlanningScorer())


def test_runtime_always_forecasts_and_keeps_unvalidated_ridge_in_shadow(tmp_path):
    """Startup works without history. Sufficient data produces a Ridge candidate without authorizing its use from accuracy alone."""
    store = make_store(tmp_path, DemandStore)
    store.save(config())
    runtime = DemandRuntime(store)
    now = START + timedelta(days=70)
    result = runtime.build(runtime.job(now))
    assert runtime.install(result, now)
    assert runtime.forecast.model == "startup-v2"
    runtime.histories["sensor.house"] = channel("sensor.house", [0.4] * (70 * 24))
    runtime.data_versions["sensor.house"] = "new-history"
    result = runtime.build(runtime.job(now))
    assert runtime.install(result, now)
    assert runtime.forecast.model == "weekday-hour-v2"
    assert runtime.candidate.model == "ridge-v2"
    assert runtime.model_status == "collecting_forward_accuracy"
    baseline = result[6]
    originals = store.documents.read("quality-candidates-" + runtime.forecast.version + ".json")
    assert originals["forecasts"] == [
        {"version": baseline.version, "model": "weekday-hour-v2"},
        {"version": runtime.candidate.version, "model": "ridge-v2"},
    ]
    assert store.documents.exists("forecast-" + runtime.candidate.version + ".json")
    runtime.configure(replace(config(), annual_kwh=4000))
    assert not runtime.install(result, now)
    assert not runtime.failed(result[0], now)
    assert runtime.failed(runtime.job(now)[0], now)
    assert runtime.job(now + timedelta(minutes=1)) is None
    assert runtime.job(now + timedelta(minutes=6)) is not None


def test_live_demand_reuses_the_stored_issue_across_quarters(tmp_path):
    """A complete shared run covers moving plans until weather or the completed training day changes."""
    from open_energy_planner.demand.basis import forecast_usable
    from open_energy_planner.installation.forecast_policy import forecast_refresh_due
    from tests.database.support.archive import list_documents

    store = make_store(tmp_path, DemandStore)
    store.save(config())
    runtime = DemandRuntime(store)
    now = START + timedelta(hours=10)
    temperatures = tuple(
        TemperatureHour(now + timedelta(hours=index), 5, now) for index in range(72)
    )
    runtime.set_live_weather(temperatures, "a" * 64, now + timedelta(hours=6))
    assert runtime.install(runtime.build(runtime.job(now)), now)
    original = runtime.forecast
    assert not forecast_refresh_due(original, now + timedelta(minutes=19, seconds=59))
    refresh_at = now + timedelta(minutes=20)
    assert forecast_refresh_due(original, refresh_at)
    assert forecast_usable(runtime.configuration, original, refresh_at)
    assert not forecast_usable(runtime.configuration, original, now + timedelta(minutes=30))
    path = "forecast-" + original.version + ".json"
    archive = store.documents.read(path)
    assert len(original.steps) == 72 * 4
    assert len(runtime.document(now)["forecast"]["steps"]) == 192
    for offset in (15, 30, 45, 60, 75, 90):
        later = now + timedelta(minutes=offset)
        assert runtime.job(later) is None
        assert runtime.forecast.version == original.version
        assert runtime.forecast.freshness_at == later
        assert forecast_usable(runtime.configuration, runtime.forecast, later)
        visible = runtime.document(later)["forecast"]
        assert datetime.fromisoformat(visible["steps"][0]["start"]) == later
    assert {
        name for name in list_documents(tmp_path, "demand") if name.startswith("forecast-")
    } == {path}
    assert store.documents.read(path) == archive

    runtime.set_live_weather(temperatures, "b" * 64, now + timedelta(hours=6))
    later += timedelta(minutes=15)
    assert runtime.install(runtime.build(runtime.job(later)), later)
    assert runtime.forecast.version != original.version
    assert runtime.job(now + timedelta(hours=6)) is not None


def test_sparse_night_history_does_not_turn_unknown_daytime_into_zero_demand():
    """A single measured zero night hour is insufficient for a whole-day learned profile. Annual startup remains active."""
    data = (DemandHour(START, 0, 0),)
    definition = replace(config(), exclusions=(ExcludedLoad("ev", "sensor.ev"),))
    forecast = predict(
        definition, data, START + timedelta(days=1), WeekdayProfile.fit(definition, data)
    )
    assert forecast.model == "startup-v2"
    assert forecast.scope == "total_household"
    assert forecast.excluded_devices == ()
    assert sum(step.kwh for step in forecast.steps) > 0


def test_ridge_promotion_uses_consistent_realized_solver_decisions(tmp_path):
    """A winning Ridge model is promoted while its issued prediction is kept as historical evidence."""
    store = make_store(tmp_path, DemandStore)
    store.save(config())
    runtime = DemandRuntime(store, scorer=PlanningScorer())
    runtime.histories["sensor.house"] = channel(
        "sensor.house", [source_item.residual_kwh for source_item in samples(70, trend=True)]
    )
    runtime.data_versions["sensor.house"] = "measured-trend"
    now = START + timedelta(days=70)
    assert runtime.install(runtime.build(runtime.job(now)), now)
    assert runtime.model_status == "active"
    assert runtime.forecast.model == "ridge-v2"
    assert runtime.comparison.improved
    original = store.documents.read("forecast-" + runtime.forecast.version + ".json")
    assert set(original) == {"forecast"}
    assert original["forecast"]["steps"][0]["kwh"] == runtime.forecast.steps[0].kwh


def test_source_histories_commit_as_one_cohort_and_stale_requests_cannot_change_it(tmp_path):
    """Receive household and EV history sequentially. Only the complete matching range becomes training input."""
    from tests.app.demand.history_support import receive_source

    store = make_store(tmp_path, DemandStore)
    definition = replace(config(), exclusions=(ExcludedLoad("ev", "sensor.ev"),))
    store.save(definition)
    runtime = DemandRuntime(store)
    now = START + timedelta(days=3)
    first = runtime.request(now)
    receive_source(runtime, channel("sensor.house", [1, 1]), now)
    assert not runtime.histories
    second = runtime.request(now)
    assert second["entity_id"] == "sensor.ev"
    with pytest.raises(ValueError, match="changed"):
        runtime.receive(first["version"], channel("sensor.house", [1, 1]), now)
    receive_source(runtime, channel("sensor.ev", [0.2, 0.2]), now)
    assert set(runtime.histories) == {"sensor.house", "sensor.ev"}
    assert runtime.request(now) is None
    assert runtime.install(runtime.build(runtime.job(now)), now)
    assert runtime.history_quality == {
        "usable_hours": 2,
        "corrected_hours": 0,
        "rejected_hours": 0,
        "rejected_percentage": 0,
    }
    previous_quality = runtime.history_quality
    later = now + timedelta(days=1)
    first = runtime.request(later)
    receive_source(runtime, channel("sensor.house", [1, 1, 1]), later)
    assert runtime.history_quality == previous_quality
    second = runtime.request(later)
    receive_source(runtime, channel("sensor.ev", [0.2, 0.2, 0.2]), later)
    assert runtime.document(later)["history_quality"] is None
    job = runtime.job(later)
    assert runtime.failed(job[0], later)
    assert runtime.document(later)["history_quality"] is None
    assert runtime.install(runtime.build(job), later)
    assert runtime.history_quality == {
        "usable_hours": 3,
        "corrected_hours": 0,
        "rejected_hours": 0,
        "rejected_percentage": 0,
    }


@pytest.mark.parametrize("minute", [0, 15, 30, 45])
def test_forecast_projection_uses_the_model_contract_without_concrete_type_checks(minute):
    """A 1 kWh/hour model provides 48 kWh in full quarters at all four start offsets."""

    @dataclass(frozen=True)
    class AlternativeModel:
        """Represent another local forecasting adapter through the shared narrow protocol."""

        model_id: str = "alternative-test-v1"
        residual_profile: bool = True

        def predict(self, instant, *, temperature=None, recent=None):
            """Return the independently specified 1 kWh/hour rate."""
            return 1.0

    start = START.replace(minute=minute)
    forecast = predict(config(), (), start, AlternativeModel())
    assert forecast.steps[-1].duration_h == 0.25
    assert forecast.steps[-1].kwh == 0.25
    assert forecast.steps[-1].start + timedelta(minutes=15) == start + timedelta(hours=48)
    assert forecast.model == "alternative-test-v1"
    assert forecast.steps[0].kwh == 0.25
    assert sum(step.kwh for step in forecast.steps) == 48


def test_forecast_integrates_across_hours_without_borrowing_later_weather():
    """Keep original hourly means and use only weather known when the issue was created."""
    received = START + timedelta(minutes=45)
    hours = tuple(START + timedelta(hours=index) for index in range(3))
    calls = []

    class Ramp:
        """Supply known hourly means and record each request's evidence."""

        model_id = "ramp"
        residual_profile = True
        temperature_enabled = True

        def predict(self, instant, *, temperature=None, recent=None):
            """Return 2, 4 or 6 kWh/hour for the three independently specified hours."""
            calls.append((instant, temperature, recent))
            return (2, 4, 6)[hours.index(instant)]

    grid = ((received, 0.5), (START + timedelta(hours=1, minutes=15), 0.75), (hours[2], 1))
    forecast = predict(
        config(),
        (),
        received,
        Ramp(),
        grid=grid,
        temperatures=(
            TemperatureHour(hours[0], 9, received),
            TemperatureHour(hours[1], 11, received + timedelta(seconds=1)),
            TemperatureHour(hours[2], 10, received),
        ),
        weather_version="original-run",
        recent=3,
    )
    assert calls == [(hours[0], 9, 3), (hours[1], None, 3), (hours[2], 10, 3)]
    assert tuple((step.start, step.duration_h) for step in forecast.steps) == grid
    assert tuple(step.kwh for step in forecast.steps) == (1.3125, 3.1875, 6)
    assert forecast.issued_at == received
    assert forecast.weather_version == "original-run"


def test_legacy_demand_save_is_recoverable_after_a_history_read_failure(tmp_path, monkeypatch):
    """Keep the saved definition and suspend old forecast work until history can be restored."""
    store = make_store(tmp_path, DemandStore)
    store.save(config())
    runtime = DemandRuntime(store)
    candidate = replace(config(), annual_kwh=4200)

    def fail_restore(_entities):
        """Simulate a transient read failure after the new configuration is durable."""
        raise OSError("Injected history read failure")

    with monkeypatch.context() as failure:
        failure.setattr(runtime.history_import, "restore", fail_restore)
        with pytest.raises(OSError, match="Injected history read failure"):
            runtime.save_configuration(candidate)
        assert store.current == candidate
        assert store.issue == "demand_configuration_unreadable"
        assert runtime.job(START) is None
        assert runtime.request(START) is None

    runtime.restore_committed_configuration()
    assert store.issue is None
    assert runtime.configuration == candidate
    assert runtime.job(START) is not None


def test_unreadable_demand_configuration_cannot_silently_restore_upstream_load(tmp_path):
    """A corrupt saved demand pointer blocks current installation planning rather than replacing household load."""
    from types import SimpleNamespace

    from open_energy_planner.home_assistant.observations import InputsUnavailable
    from open_energy_planner.solar.calculation.model import SolarConfiguration
    from tests.app.forecast.support.basis import forecast_basis

    store = make_store(tmp_path, DemandStore)
    store.save(config())
    corrupt_document(tmp_path, "demand", "current.json", '"invalid-reference"')
    restored = make_store(tmp_path, DemandStore)
    assert restored.issue == "demand_configuration_unreadable"
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    source, configuration, report = forecast_basis(START, solar, demand=DemandRuntime(restored))
    with pytest.raises(InputsUnavailable, match="demand_forecast_pending"):
        source.current(configuration, START, report=report)


@pytest.mark.parametrize("rejected_hours", [24, 240])
def test_training_quality_warning_preserves_honest_household_planning(tmp_path, rejected_hours):
    """Plan from retained 0.8 kWh hours or a declared 10 kWh/day startup estimate, never fabricated zeros."""
    from types import SimpleNamespace

    from open_energy_planner.solar.calculation.model import SolarConfiguration
    from tests.app.forecast.support.basis import forecast_basis

    definition = replace(
        config(), terms=(EnergyTerm("sensor.house", 1), EnergyTerm("sensor.export", -1))
    )
    store = make_store(tmp_path, DemandStore)
    store.save(definition)
    runtime = DemandRuntime(store)
    runtime.histories = {
        "sensor.house": channel("sensor.house", [1] * 240),
        "sensor.export": channel(
            "sensor.export", [2] * rejected_hours + [0.2] * (240 - rejected_hours)
        ),
    }
    now = START + timedelta(hours=240)
    assert runtime.install(runtime.build(runtime.job(now)), now)
    assert runtime.issue == (None if rejected_hours == 24 else "demand_boundary_inconsistent")
    assert runtime.forecast.model == ("weekday-hour-v2" if rejected_hours == 24 else "startup-v2")
    assert runtime.forecast.quality == ("estimated" if rejected_hours == 24 else "provisional")
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    source, configuration, report = forecast_basis(now, solar, demand=runtime)
    result = source.current(configuration, now, report=report)
    assert result.demand_evidence[0].forecast_version == runtime.forecast.version
    assert sum(interval.load_kwh for interval in result.problem.intervals) == pytest.approx(
        38.4 if rejected_hours == 24 else 20
    )


@pytest.mark.parametrize("fault", ["expired", "future", "wrong_configuration"])
def test_installation_rejects_unusable_demand_forecast_without_rewriting_it(tmp_path, fault):
    """A forecast must match the current demand definition and be known within the last 30 minutes."""
    from types import SimpleNamespace

    from open_energy_planner.home_assistant.observations import InputsUnavailable
    from open_energy_planner.solar.calculation.model import SolarConfiguration
    from tests.app.forecast.support.basis import forecast_basis

    store = make_store(tmp_path, DemandStore)
    store.save(config())
    runtime = DemandRuntime(store)
    assert runtime.install(runtime.build(runtime.job(START)), START)
    if fault == "wrong_configuration":
        runtime.forecast = replace(runtime.forecast, configuration_version="other-configuration")
    else:
        runtime.forecast = replace(
            runtime.forecast,
            issued_at=START - timedelta(minutes=30)
            if fault == "expired"
            else START + timedelta(seconds=1),
        )
    original = runtime.forecast
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None), configuration=SolarConfiguration((), ()), forecast=None
    )
    source, configuration, report = forecast_basis(START, solar, demand=runtime)
    with pytest.raises(InputsUnavailable, match="demand_forecast_expired") as rejected:
        source.current(configuration, START, report=report)
    assert rejected.value.retains_commands is (fault == "expired")
    if fault == "expired":
        assert rejected.value.block_text.expired_at == START
        assert rejected.value.block_text.title == "Household demand forecast expired"
    else:
        assert rejected.value.block_text is None
    assert runtime.forecast == original


@pytest.mark.parametrize("gap", [False, True])
def test_demand_projection_crosses_quarter_without_requiring_past_forecast(tmp_path, gap):
    """One elapsed UTC-quarter second clips cached 0.4-kW demand and 2-kW PV. An interior gap blocks planning."""
    from types import SimpleNamespace

    from open_energy_planner.demand.calculation.model import ForecastStep
    from open_energy_planner.home_assistant.observations import InputsUnavailable
    from open_energy_planner.installation.location import SiteLocation
    from open_energy_planner.solar.calculation.model import (
        SolarConfiguration,
        SolarEnergy,
        SolarForecast,
        SolarInverter,
        SolarSource,
    )
    from tests.app.forecast.support.basis import forecast_basis

    now = START + timedelta(days=1, minutes=15, seconds=1)
    quarter = now.replace(second=0, microsecond=0)
    definition = config()
    store = make_store(tmp_path, DemandStore)
    store.save(definition)
    runtime = DemandRuntime(store)
    assert runtime.install(runtime.build(runtime.job(now)), now)
    rows = tuple(
        ForecastStep(quarter + timedelta(minutes=15 * index_item), 0.25, 0.1)
        for index_item in range(3)
    )
    runtime.forecast = replace(runtime.forecast, steps=(rows[0], rows[2]) if gap else rows)
    solar_definition = SolarConfiguration(
        (SolarSource("pv", "sensor.pv", "pv_inv", 2000, "south"),),
        (SolarInverter("pv_inv", 4000, 1),),
    )
    solar = SimpleNamespace(
        store=SimpleNamespace(issue=None),
        configuration=solar_definition,
        forecast=SolarForecast(
            solar_definition.version,
            SiteLocation(52, 6, "Europe/Amsterdam"),
            now,
            "independent-two-kW-profile",
            tuple(SolarEnergy("pv", row.start, row.duration_h, 0.5, 0.5) for row in rows),
        ),
    )
    original = runtime.forecast, solar.forecast
    source, configuration, report = forecast_basis(now, solar, demand=runtime)
    if gap:
        with pytest.raises(InputsUnavailable, match="installation_forecast_coverage_missing"):
            source.current(configuration, now, report=report)
    else:
        result = source.current(configuration, now, report=report)
        assert result.problem.intervals[0].start == now
        assert result.problem.intervals[0].duration_h == pytest.approx(0.25 - 1 / 3600)
        for step in result.problem.intervals:
            assert step.load_kwh == pytest.approx(0.4 * step.duration_h)
            assert step.pv_kwh == pytest.approx(2 * step.duration_h)
        assert result.demand_evidence[0].forecast_version == runtime.forecast.version
    assert (runtime.forecast, solar.forecast) == original


def test_bounded_quarter_projection_preserves_independent_hour_energy():
    """Means 1, 2, 3 kWh/h give a limited unit slope: second-hour quarters sum to 2 kWh without flat replication."""
    profile = WeekdayProfile(3650, "UTC", tuple((3, hour, float(hour + 1)) for hour in range(24)))
    forecast = predict(config(), (), START, profile)
    second = forecast.steps[4:8]
    assert [row.kwh for row in second] == pytest.approx([0.40625, 0.46875, 0.53125, 0.59375])
    assert sum(row.kwh for row in second) == pytest.approx(2)
    assert all(row.kwh >= 0 for row in forecast.steps)


@pytest.mark.parametrize(
    "instant", [START, datetime(2026, 3, 29, tzinfo=UTC), datetime(2026, 10, 25, tzinfo=UTC)]
)
def test_estimated_quarters_recombine_into_the_same_hourly_means(instant):
    """Normal and DST UTC hours preserve every model mean and total. Flat and zero hours remain honest."""
    profile = WeekdayProfile(
        3650,
        "Europe/Amsterdam",
        tuple((day, hour, float(hour % 4)) for day in range(7) for hour in range(24)),
    )
    forecast = predict(config(), (), instant, profile)
    for offset in range(0, 96, 4):
        rows = forecast.steps[offset : offset + 4]
        assert sum(row.kwh for row in rows) == pytest.approx(profile.predict(rows[0].start))
        assert all(row.kwh >= 0 for row in rows)
    assert sum(row.kwh for row in forecast.steps) == pytest.approx(
        sum(profile.predict(instant + timedelta(hours=hour)) for hour in range(48))
    )


@pytest.mark.parametrize("duration", [0, -0.25, 0.1, 1.25, True, float("nan"), float("inf")])
def test_forecast_step_rejects_durations_outside_quarter_multiples(duration):
    """Final partial hours do not admit non-quarter, nonfinite, boolean, zero or oversized demand intervals."""
    from open_energy_planner.demand.calculation.model import ForecastStep

    with pytest.raises(ValueError, match="Unsupported demand resolution"):
        ForecastStep(START, duration, 0.1)
