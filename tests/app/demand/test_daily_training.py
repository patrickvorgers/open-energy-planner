"""Prove daily demand fitting is durable while forecasts and recovery remain responsive."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp import web

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Events
from open_energy_planner.appliances.forecasting import (
    ComponentPolicy,
    ForecastIssue,
    ReplayCohorts,
    component,
)
from open_energy_planner.appliances.weather_model import WeatherDemandModel
from open_energy_planner.background_work import BackgroundWork
from open_energy_planner.demand.calculation.forecasting import (
    RidgeDemandModel,
    WeekdayProfile,
    predict,
)
from open_energy_planner.demand.calculation.model import (
    DemandConfiguration,
    DemandHour,
    EnergyTerm,
    digest,
)
from open_energy_planner.demand.evaluation import evaluation_cutoffs
from open_energy_planner.demand.runtime import DemandRuntime
from open_energy_planner.demand.storage import DemandStore
from open_energy_planner.demand.training import daily_models
from open_energy_planner.history.model import EnergyHistory, EnergyHour
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.storage.adapters.activities import ActivityStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.weather import service as weather_service
from tests.app.demand.daily_training_support import NOW, samples_before, temperatures_for
from tests.database.support.archive import list_documents, make_store


@pytest.fixture
def demand_store(tmp_path):
    """Keep the real SQLite owner alive while tests reopen only the borrowed document reader."""
    return make_store(tmp_path, DemandStore)


@pytest.fixture
def configuration():
    """Bind the fit to one measured household source in the HA installation timezone."""
    return DemandConfiguration("Europe/Amsterdam", 3000, (EnergyTerm("sensor.house", 1),))


@pytest.fixture
def fit_counts():
    """Observe actual statistical learners rather than replacing their fitted coefficients."""
    with (
        patch.object(WeekdayProfile, "fit", wraps=WeekdayProfile.fit) as baseline,
        patch.object(RidgeDemandModel, "fit", wraps=RidgeDemandModel.fit) as ridge,
        patch.object(WeatherDemandModel, "fit", wraps=WeatherDemandModel.fit) as weather,
    ):
        yield baseline, ridge, weather


def pointer(documents):
    """Read the only fit family's durable outcome without depending on its hash construction."""
    pointers = list(documents.iter_prefix("active-training-"))
    assert len(pointers) == 1
    return pointers[0]


def test_retained_projection_requires_original_measurement_and_model_policy(
    demand_store, configuration, fit_counts
):
    """A retained model can predict without raw rows but cannot follow a changed input binding."""
    documents = demand_store.documents
    expected = daily_models(
        documents, configuration, samples_before(NOW), NOW, recorder_version="original-recorder"
    )
    reopened = SqlDocuments(documents.engine, "demand")
    assert daily_models(reopened, configuration, (), NOW, retained_only=True) == expected

    changed_meter = replace(configuration, terms=(EnergyTerm("sensor.changed", 1),))
    assert daily_models(reopened, changed_meter, (), NOW, retained_only=True) == {}
    assert (
        daily_models(reopened, configuration, (), NOW, retained_only=True, boundary="other") == {}
    )
    assert (
        daily_models(reopened, configuration, (), NOW, retained_only=True, learner="missing") == {}
    )
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]


def test_same_day_weather_and_quarters_refresh_predictions_without_fitting(
    demand_store, configuration, fit_counts
):
    """Historical coefficients stay fixed while current weather changes the issued prediction."""
    samples = samples_before(NOW)
    weather = temperatures_for(samples, NOW)
    first = daily_models(
        demand_store.documents,
        configuration,
        samples,
        NOW,
        temperatures=weather,
        weather_sensitive=True,
        include_weather=False,
    )
    changed_weather = tuple(
        replace(row, celsius=row.celsius + 2) if row.start >= NOW else row for row in weather
    )
    repeated = daily_models(
        demand_store.documents,
        configuration,
        samples,
        NOW + timedelta(minutes=15),
        temperatures=changed_weather,
        weather_sensitive=True,
        include_weather=False,
    )
    assert first == repeated
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]
    original = predict(configuration, samples, NOW, first["ridge"], temperatures=weather)
    updated = predict(configuration, samples, NOW, repeated["ridge"], temperatures=changed_weather)
    assert original.weather_version != updated.weather_version
    assert original.steps != updated.steps


def test_new_device_measurement_refreshes_recent_input_without_refitting(
    demand_store, configuration, fit_counts
):
    """Hourly meter input updates a selected device prediction using the same fitted coefficients."""
    earlier = samples_before(NOW, hours=55 * 24)
    samples = tuple(
        DemandHour(row.start, 0.15 + index * 0.001, 0.15 + index * 0.001)
        for index, row in enumerate(earlier)
    )
    replay_day = (NOW - timedelta(days=5)).date()
    replays = ((replay_day, NOW - timedelta(days=6), None),)
    issue = ForecastIssue((), NOW, documents=demand_store.documents)
    policy = ComponentPolicy(False, learner="sensor.house")
    jobs = []
    component(
        configuration, samples, issue, policy, replay_cohorts=ReplayCohorts(replays, jobs=jobs)
    )
    family, _, evaluate = jobs[0]
    replay_cohorts = ReplayCohorts(replays, evidence={family: evaluate()})
    original_model, original, original_selection, _ = component(
        configuration, samples, issue, policy, replay_cohorts=replay_cohorts
    )
    assert original_selection["selected"] == "ridge"
    original_calls = [learner.call_count for learner in fit_counts]
    latest = samples + (DemandHour(NOW, 5.0, 5.0),)
    updated_model, updated, selection, _ = component(
        configuration,
        latest,
        replace(issue, now=NOW + timedelta(hours=1)),
        policy,
        replay_cohorts=replay_cohorts,
    )
    assert selection["selected"] == "ridge"
    assert original_model == updated_model
    assert [learner.call_count for learner in fit_counts] == original_calls
    original_steps = {step.start: step.kwh for step in original.steps}
    assert updated.steps[0].kwh != pytest.approx(original_steps[updated.steps[0].start])


def test_component_hashes_one_measurement_cohort_for_every_variant(demand_store, configuration):
    """All three actual device predictions share one exact history identity per issue."""
    from open_energy_planner.demand.calculation import forecasting as projection

    samples = samples_before(NOW, hours=65 * 24)
    weather = temperatures_for(samples, NOW)
    documents = demand_store.documents
    versions = []

    for measured in (
        samples,
        (*samples[:-1], replace(samples[-1], residual_kwh=samples[-1].residual_kwh - 0.01)),
    ):
        evidence = [(sample.start, sample.total_kwh, sample.residual_kwh) for sample in measured]
        evidence_reads = []

        def observe(value, *, bound_evidence=evidence, digest_calls=evidence_reads):
            """Record history fingerprint work while running the real hash operation."""
            result = digest(value)
            if value == bound_evidence:
                digest_calls.append(result)
            return result

        with patch.object(projection, "digest", side_effect=observe):
            component(
                configuration,
                measured,
                ForecastIssue(weather, NOW, documents=documents),
                ComponentPolicy(True),
            )

        envelope = next(documents.iter_prefix("accuracy-pending-"))
        variants = envelope["capture"]["forecasts"]
        assert set(variants) == {"baseline", "ridge", "weather"}
        expected = digest(evidence)
        assert {variant["training_version"] for variant in variants.values()} == {expected}
        assert evidence_reads == [expected]
        versions.append(expected)

    assert versions[0] != versions[1]


def test_component_uses_baseline_when_a_fitted_candidate_cannot_predict(configuration):
    """A learned prediction failure omits that model and retains the measured forecast."""
    samples = samples_before(NOW)

    with patch.object(
        RidgeDemandModel, "predict", side_effect=OSError("Synthetic native prediction failure")
    ) as prediction:
        model, forecast, selection, baseline = component(
            configuration, samples, ForecastIssue((), NOW), ComponentPolicy(False)
        )

    assert prediction.called
    assert isinstance(model, WeekdayProfile)
    assert selection["selected"] == "baseline"
    assert forecast == baseline


def test_restart_restores_all_three_native_free_model_archives(
    demand_store, configuration, fit_counts
):
    """A newly borrowed reader reconstructs baseline, Ridge and native weather predictions without fitting."""
    samples = samples_before(NOW)
    weather = temperatures_for(samples, NOW)
    first = daily_models(
        demand_store.documents,
        configuration,
        samples,
        NOW,
        temperatures=weather,
        weather_sensitive=True,
    )
    assert set(first) == {"baseline", "ridge", "weather"}
    reopened = SqlDocuments(demand_store.documents.engine, "demand")
    restored = daily_models(
        reopened,
        configuration,
        samples,
        NOW + timedelta(minutes=15),
        temperatures=weather,
        weather_sensitive=True,
    )
    assert restored == first
    assert [learner.call_count for learner in fit_counts] == [1, 1, 1]
    assert restored["weather"].predict(NOW, temperature=14) == pytest.approx(
        first["weather"].predict(NOW, temperature=14)
    )


def test_complete_daily_fit_skips_preparing_an_unused_cohort(demand_store, configuration):
    """Forecast rebuilds read the durable fit without scanning hours it cannot train on again."""
    samples = samples_before(NOW, hours=55 * 24)
    weather = temperatures_for(samples, NOW)
    options = {"weather_sensitive": True, "include_weather": False}
    original = daily_models(
        demand_store.documents, configuration, samples, NOW, temperatures=weather, **options
    )
    archived = pointer(demand_store.documents)
    assert archived["complete"] is True
    visits = {"samples": 0, "weather": 0}

    def observed(rows, name):
        """Count actual input iteration without replacing validation or fitting."""
        for row in rows:
            visits[name] += 1
            yield row

    later = NOW + timedelta(hours=1)
    updated = daily_models(
        demand_store.documents,
        configuration,
        observed((*samples, DemandHour(NOW, 1, 1)), "samples"),
        later,
        temperatures=observed(weather, "weather"),
        **options,
    )
    assert updated == original
    assert pointer(demand_store.documents) == archived
    assert visits == {"samples": 0, "weather": 0}


def test_new_day_reuses_unchanged_data_and_refits_only_new_completed_data(
    demand_store, configuration, fit_counts
):
    """A calendar change alone creates no new weights, while a new complete measurement cohort does."""
    samples = samples_before(NOW)
    original = daily_models(demand_store.documents, configuration, samples, NOW)
    assert (
        daily_models(demand_store.documents, configuration, samples, NOW + timedelta(days=1))
        == original
    )
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]
    extended = samples + tuple(
        DemandHour(NOW + timedelta(hours=offset), 0.5, 0.5) for offset in range(24)
    )
    renewed = daily_models(demand_store.documents, configuration, extended, NOW + timedelta(days=1))
    assert [learner.call_count for learner in fit_counts] == [2, 2, 0]
    assert renewed["ridge"].trained_until == NOW + timedelta(days=1)
    assert original["ridge"].trained_until == NOW


@pytest.mark.parametrize("changed", ["source", "configuration", "boundary"])
def test_configuration_or_measurement_boundary_changes_fit_immediately(
    demand_store, configuration, fit_counts, changed
):
    """Another source, declared household or residual composition cannot borrow the previous fit."""
    samples = samples_before(NOW)
    daily_models(demand_store.documents, configuration, samples, NOW, boundary="original")
    altered = (
        replace(configuration, terms=(EnergyTerm("sensor.other", 1),))
        if changed == "source"
        else replace(configuration, annual_kwh=3500)
        if changed == "configuration"
        else configuration
    )
    daily_models(
        demand_store.documents,
        altered,
        samples,
        NOW + timedelta(minutes=15),
        boundary="changed" if changed == "boundary" else "original",
    )
    assert [learner.call_count for learner in fit_counts] == [2, 2, 0]
    assert len(list(demand_store.documents.iter_prefix("active-training-"))) == 1


def test_completed_current_day_samples_are_available_but_future_labels_are_not(
    demand_store, configuration, fit_counts
):
    """Bootstrap uses today's already completed hours and ignores changes to future measurements."""
    samples = samples_before(NOW, hours=7 * 24)
    future = DemandHour(NOW + timedelta(hours=1), 99, 99)
    first = daily_models(demand_store.documents, configuration, samples + (future,), NOW)
    assert first["baseline"].residual_profile
    assert fit_counts[0].call_args.args[1] == samples
    second = daily_models(
        demand_store.documents,
        configuration,
        samples + (replace(future, total_kwh=88, residual_kwh=88),),
        NOW + timedelta(minutes=15),
    )
    assert first == second
    assert fit_counts[0].call_count == 1


def test_insufficient_new_day_fit_retains_model_and_recovers_on_repaired_input(
    demand_store, configuration, monkeypatch
):
    """An older valid fit remains usable and does not falsely close the new day's recovery gate."""
    samples = samples_before(NOW)
    previous = daily_models(demand_store.documents, configuration, samples, NOW)
    next_day = NOW + timedelta(days=1)
    extended = samples + samples_before(next_day, hours=24)
    original_fit = RidgeDemandModel.fit
    with patch.object(RidgeDemandModel, "fit", side_effect=ValueError("Synthetic missing rows")):
        fallback = daily_models(demand_store.documents, configuration, extended, next_day)
    assert fallback["ridge"] == previous["ridge"]
    assert pointer(demand_store.documents)["complete"] is False
    with patch.object(RidgeDemandModel, "fit", wraps=original_fit) as fitting:
        daily_models(demand_store.documents, configuration, extended, next_day)
        assert fitting.call_count == 0
        repaired = (replace(extended[0], total_kwh=1, residual_kwh=1),) + extended[1:]
        recovered = daily_models(demand_store.documents, configuration, repaired, next_day)
        assert fitting.call_count == 1
    assert recovered["ridge"].trained_until == next_day
    assert pointer(demand_store.documents)["complete"] is True


def test_transient_failure_does_not_publish_or_replace_the_previous_pointer(
    demand_store, configuration
):
    """Native failure leaves the durable fit untouched and the following update can retry it."""
    samples = samples_before(NOW)
    previous = daily_models(demand_store.documents, configuration, samples, NOW)
    before = pointer(demand_store.documents)
    next_day = NOW + timedelta(days=1)
    extended = samples + samples_before(next_day, hours=24)
    with patch.object(
        RidgeDemandModel, "fit", side_effect=RuntimeError("Synthetic unavailable fit")
    ):
        fallback = daily_models(demand_store.documents, configuration, extended, next_day)
    assert fallback["ridge"] == previous["ridge"]
    assert pointer(demand_store.documents) == before
    restored = daily_models(demand_store.documents, configuration, extended, next_day)
    assert restored["ridge"].trained_until == next_day
    assert pointer(demand_store.documents) != before


def test_native_training_failure_keeps_new_scalar_fit_during_retry(demand_store, configuration):
    """A baseline-only row permits a new Ridge fit when the optional weather trainer fails."""
    short_history = samples_before(NOW, hours=7 * 24)
    documents = demand_store.documents
    first = daily_models(documents, configuration, short_history, NOW, weather_sensitive=True)
    assert set(first) == {"baseline"}
    before = pointer(documents)
    later = NOW + timedelta(days=1)
    samples = samples_before(later)
    with patch.object(
        WeatherDemandModel, "fit", side_effect=RuntimeError("Native learner unavailable")
    ):
        usable = daily_models(
            documents,
            configuration,
            samples,
            later,
            temperatures=temperatures_for(samples, later),
            weather_sensitive=True,
        )
    assert set(usable) == {"baseline", "ridge"}
    assert usable["ridge"].trained_until == later
    assert pointer(documents) == before


def test_daily_recovery_publishes_weather_with_the_retained_regression(
    demand_store, configuration, fit_counts
):
    """A corrected same-day cohort may add a learned family while reusing another's archived fit."""
    samples = samples_before(NOW)
    documents = demand_store.documents
    with patch.object(
        WeatherDemandModel, "fit", side_effect=ValueError("Synthetic missing weather")
    ):
        original = daily_models(
            documents,
            configuration,
            samples,
            NOW,
            temperatures=temperatures_for(samples, NOW),
            weather_sensitive=True,
        )
    assert set(original) == {"baseline", "ridge"}
    before = pointer(documents)
    assert before["complete"] is False

    later = NOW + timedelta(hours=1)
    extended = samples + samples_before(later, hours=1)
    options = {"temperatures": temperatures_for(extended, later), "weather_sensitive": True}
    reopened = SqlDocuments(documents.engine, "demand")
    with patch.object(
        RidgeDemandModel, "fit", side_effect=ValueError("Synthetic incomplete meter")
    ):
        recovered = daily_models(reopened, configuration, extended, later, **options)

    after = pointer(reopened)
    assert after["day"] == before["day"] and after["binding"] == before["binding"]
    assert after["input_version"] != before["input_version"]
    assert after["complete"] is False
    assert recovered["ridge"] == original["ridge"]
    assert after["models"]["ridge"] == before["models"]["ridge"]
    assert recovered["weather"].trained_until == later
    restored = daily_models(documents, configuration, extended, later, **options)
    assert restored == recovered
    assert pointer(documents) == after
    assert [learner.call_count for learner in fit_counts] == [2, 1, 1]


@pytest.mark.parametrize("learner", [RidgeDemandModel, WeatherDemandModel])
def test_transient_training_diagnostics_deduplicate_and_recover_without_private_payload(
    demand_store, configuration, caplog, learner
):
    """An independent learner warns once, retries quietly and reports actual recovery safely."""
    samples = samples_before(NOW)
    weather = temperatures_for(samples, NOW)
    arguments = {"temperatures": weather, "weather_sensitive": True}
    daily_models(demand_store.documents, configuration, samples, NOW, **arguments)
    next_day = NOW + timedelta(days=1)
    extended = samples + samples_before(next_day, hours=24)
    arguments["temperatures"] = temperatures_for(extended, next_day)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="open_energy_planner.demand.training"):
        with patch.object(learner, "fit", side_effect=RuntimeError("PRIVATE_TRAINING_PAYLOAD")):
            for _ in range(2):
                daily_models(demand_store.documents, configuration, extended, next_day, **arguments)
        daily_models(demand_store.documents, configuration, extended, next_day, **arguments)
    kind = "ridge" if learner is RidgeDemandModel else "weather"
    records = [
        record for record in caplog.records if f"Daily demand {kind} training" in record.message
    ]
    assert [record.levelno for record in records] == [logging.WARNING, logging.DEBUG, logging.INFO]
    assert "recovered" in records[-1].message
    assert "PRIVATE_TRAINING_PAYLOAD" not in caplog.text
    assert all(record.exc_info is None for record in records)


def test_interrupted_publication_rolls_back_new_weights_and_pointer(
    demand_store, configuration, monkeypatch
):
    """A failed write leaves the previous active models intact."""
    samples = samples_before(NOW)
    daily_models(demand_store.documents, configuration, samples, NOW)
    before = pointer(demand_store.documents)
    original_write = demand_store.documents.write

    def interrupt(name, value):
        """Interrupt publication after the candidate models have been fitted and validated."""
        if name.startswith("active-training-"):
            raise OSError("Synthetic interrupted daily model publication")
        original_write(name, value)

    monkeypatch.setattr(demand_store.documents, "write", interrupt)
    next_day = NOW + timedelta(days=1)
    with pytest.raises(OSError):
        daily_models(
            demand_store.documents,
            configuration,
            samples + samples_before(next_day, hours=24),
            next_day,
        )
    assert pointer(demand_store.documents) == before


def _duplicate_weather_exclusion(weather):
    """Repeat half of one exclusion so the total stays correct while chronology becomes invalid."""
    warmup, *remaining = weather["excluded_periods"]
    start, end, reason = warmup
    assert remaining
    first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
    midpoint = first + (last - first) / 2
    same_half = [start, midpoint.isoformat(), reason]
    weather["excluded_periods"] = [same_half, same_half, *remaining]


def _change_weather_objective(weather):
    """Keep a valid inner digest while making the saved native model incompatible."""
    document = json.loads(weather["model_json"])
    document["learner"]["objective"]["name"] = "unsupported"
    weather["model_json"] = json.dumps(document)
    weather["model_digest"] = digest(weather["model_json"])


@pytest.mark.parametrize(
    ("alter_weather", "error"),
    [
        (_duplicate_weather_exclusion, "Invalid weather model training exclusion"),
        (_change_weather_objective, "Unsupported weather model structure"),
    ],
)
def test_component_rejects_invalid_restored_weather_model(
    tmp_path, demand_store, configuration, fit_counts, alter_weather, error
):
    """Restore a valid daily fit on restart and reject changed archive evidence without refitting."""
    samples = samples_before(NOW, hours=42 * 24)
    temperatures = temperatures_for(samples, NOW)
    missing = samples[48].start
    temperatures = tuple(hour for hour in temperatures if hour.start != missing)
    forecast = component(
        configuration,
        samples,
        ForecastIssue(temperatures, NOW, documents=demand_store.documents),
        ComponentPolicy(True),
    )

    reopened = SqlDocuments(demand_store.documents.engine, "demand")
    restored = component(
        configuration,
        samples,
        ForecastIssue(temperatures, NOW, documents=reopened),
        ComponentPolicy(True),
    )
    assert restored == forecast
    assert [learner.call_count for learner in fit_counts] == [1, 1, 1]

    name = next(
        name for name in list_documents(tmp_path, "demand") if name.startswith("active-training-")
    )
    document = reopened.read(name)
    alter_weather(document["models"]["weather"])
    del document["checksum"]
    document["checksum"] = digest(document)
    reopened.write(name, document)

    with pytest.raises(ValueError, match=error):
        component(
            configuration,
            samples,
            ForecastIssue(temperatures, NOW, documents=reopened),
            ComponentPolicy(True),
        )
    assert [learner.call_count for learner in fit_counts] == [1, 1, 1]
    assert reopened.read(name) == document


def test_future_active_fit_is_rejected_with_a_valid_checksum(
    tmp_path, demand_store, configuration, fit_counts
):
    """A validly checksummed future training date fails before the learner can run."""
    samples = samples_before(NOW)
    daily_models(demand_store.documents, configuration, samples, NOW)
    name = next(
        name for name in list_documents(tmp_path, "demand") if name.startswith("active-training-")
    )
    corrupt = {**demand_store.documents.read(name), "day": "2100-01-01"}
    del corrupt["checksum"]
    corrupt["checksum"] = digest(corrupt)
    demand_store.documents.write(name, corrupt)
    with pytest.raises(ValueError, match="from the future"):
        daily_models(demand_store.documents, configuration, samples, NOW)
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]
    assert demand_store.documents.read(name) == corrupt


@pytest.mark.parametrize(
    "moments",
    [
        ("2026-03-28T22:30:00+00:00", "2026-03-28T23:15:00+00:00", "2026-03-29T22:15:00+00:00"),
        ("2026-10-24T21:30:00+00:00", "2026-10-24T22:15:00+00:00", "2026-10-25T23:15:00+00:00"),
    ],
)
def test_daily_schedule_uses_ha_calendar_across_short_and_long_dst_days(
    demand_store, configuration, fit_counts, moments
):
    """New complete data retrains at HA local midnight, including 23-hour and 25-hour days."""
    times = tuple(datetime.fromisoformat(value) for value in moments)
    initial = samples_before(times[0])
    daily_models(demand_store.documents, configuration, initial, times[0])
    for instant in times[1:]:
        daily_models(demand_store.documents, configuration, samples_before(instant), instant)
    assert [learner.call_count for learner in fit_counts] == [3, 3, 0]
    assert pointer(demand_store.documents)["day"] == (
        "2026-03-30" if moments[0].startswith("2026-03") else "2026-10-26"
    )


def test_repeated_dst_hour_is_one_training_day(demand_store, configuration, fit_counts):
    """The two different UTC instants called 02:30 locally reuse one frozen autumn-day fit."""
    first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    second = first + timedelta(hours=1)
    daily_models(demand_store.documents, configuration, samples_before(first), first)
    daily_models(demand_store.documents, configuration, samples_before(second), second)
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]


def test_cached_component_cannot_replace_missing_current_measurement_coverage(
    demand_store, configuration, fit_counts
):
    """Losing a component's accepted source history still blocks separation after models were saved."""
    component(
        configuration,
        samples_before(NOW),
        ForecastIssue((), NOW, documents=demand_store.documents),
        ComponentPolicy(False),
    )
    with pytest.raises(ValueError):
        component(
            configuration,
            (),
            ForecastIssue((), NOW + timedelta(minutes=15), documents=demand_store.documents),
            ComponentPolicy(False),
        )
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]


def test_component_does_not_separate_with_an_unfinished_training_hour(demand_store, configuration):
    """An unfinished last hour cannot complete the seven days required for a measured baseline."""
    samples = samples_before(NOW + timedelta(hours=1), hours=7 * 24)

    with pytest.raises(ValueError, match="At least seven complete days covering every hour"):
        component(
            configuration,
            samples,
            ForecastIssue((), NOW, documents=demand_store.documents),
            ComponentPolicy(False),
        )


def household_runtime(store, configuration):
    """Provide a real household runtime with forty completed measured days and no selected devices."""
    store.save(configuration)
    runtime = DemandRuntime(store)
    samples = samples_before(NOW)
    total = 100
    rows = [EnergyHour(samples[0].start - timedelta(hours=1), total, total)]
    for sample in samples:
        total += sample.residual_kwh
        rows.append(EnergyHour(sample.start, total, total))
    runtime.histories["sensor.house"] = EnergyHistory("sensor.house", tuple(rows))
    runtime.data_versions["sensor.house"] = "complete"
    return runtime


def test_recovered_provider_history_reaches_the_daily_fit(
    demand_store, configuration, fit_counts, monkeypatch
):
    """The real Weather worker accepts history and the real learner fits with those rows."""
    runtime = household_runtime(demand_store, configuration)
    temperatures = tuple(
        row for row in temperatures_for(samples_before(NOW), NOW) if row.start < NOW
    )
    location = SiteLocation(52, 6, configuration.timezone)

    class Provider:
        """Return a successful cohort after one failed provider attempt."""

        async def read(self, site, _now):
            assert site == location
            result = responses.pop(0)
            if isinstance(result, ValueError):
                raise result
            return result

    responses = [ValueError("Invalid fixture temperature response"), temperatures]

    @asynccontextmanager
    async def factory():
        yield Provider()

    async def scenario():
        waits, resume = asyncio.Queue(), asyncio.Queue()

        async def sleep(seconds):
            waits.put_nowait(seconds)
            await resume.get()

        monkeypatch.setattr(
            weather_service,
            "asyncio",
            SimpleNamespace(
                create_task=asyncio.create_task,
                current_task=asyncio.current_task,
                CancelledError=asyncio.CancelledError,
                sleep=sleep,
            ),
        )
        app = web.Application()
        events = Events(ActivityStore(demand_store.documents.engine))
        app[EVENTS] = events
        live = SimpleNamespace(
            report=SimpleNamespace(location=location), background_work=BackgroundWork()
        )
        weather_service.register_history(
            app,
            live,
            asyncio.Lock(),
            demand_store.documents,
            weather_service.WeatherPolling(factory=factory, oldest_history=None, poll_seconds=1),
            weather_service.TemperatureHistoryRecipient(
                needs_history=lambda: runtime.configuration is not None,
                receive_history=runtime.weather,
            ),
        )
        lifecycle = app.cleanup_ctx[0](app)
        await anext(lifecycle)
        try:
            assert await asyncio.wait_for(waits.get(), 3) == 1800
            assert runtime.temperatures == ()
            resume.put_nowait(None)
            assert await asyncio.wait_for(waits.get(), 3) == 3600
            assert runtime.temperatures == temperatures
        finally:
            await lifecycle.aclose()
            await events.close()

    asyncio.run(scenario())
    assert runtime.install(runtime.build(runtime.job(NOW)), NOW)
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]
    accepted_weather = fit_counts[1].call_args.kwargs["temperatures"]
    assert accepted_weather and set(accepted_weather) <= set(temperatures)
    assert pointer(demand_store.documents)["complete"]


def test_household_runtime_uses_one_daily_binding_without_weather_candidate(
    demand_store, configuration, fit_counts
):
    """Household selection and repeated quarters reuse the same baseline and Ridge fit policy."""
    runtime = household_runtime(demand_store, configuration)
    for instant in (NOW, NOW + timedelta(minutes=15)):
        assert runtime.install(runtime.build(runtime.job(instant)), instant)
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]
    assert len(list(demand_store.documents.iter_prefix("active-training-"))) == 1
    assert runtime.forecast.model == "weekday-hour-v2"


def test_incomplete_decision_window_reverts_to_baseline_and_retains_shadow(
    demand_store, configuration
):
    """A missing realization hour invalidates promotion but keeps the original prediction."""
    runtime = household_runtime(demand_store, configuration)
    runtime.scorer = SimpleNamespace(
        cost=lambda *_args: pytest.fail("Incomplete first window must fail before scoring")
    )
    history = runtime.histories["sensor.house"]
    missing_at = evaluation_cutoffs(NOW)[0] + timedelta(hours=1)
    runtime.histories["sensor.house"] = replace(
        history, hours=tuple(hour for hour in history.hours if hour.start != missing_at)
    )
    runtime.data_versions["sensor.house"] = "gap-in-decision-window"
    runtime.select_learned(True)

    assert runtime.install(runtime.build(runtime.job(NOW)), NOW)
    assert runtime.model_status == "shadow_feature_or_evaluation_coverage_missing"
    assert runtime.comparison is None
    assert runtime.forecast == runtime.baseline
    assert runtime.forecast.model == "weekday-hour-v2"
    assert runtime.candidate.model == "ridge-v2"
    documents = demand_store.documents
    document = documents.read("quality-candidates-" + runtime.forecast.version + ".json")
    assert document["forecasts"] == [
        {"version": runtime.forecast.version, "model": runtime.forecast.model},
        {"version": runtime.candidate.version, "model": runtime.candidate.model},
    ]
    assert documents.exists("forecast-" + runtime.candidate.version + ".json")


@pytest.mark.parametrize("remaining_hours,scorer", [(144, False), (0, False), (0, True)])
def test_household_runtime_keeps_cached_baseline_when_current_history_shrinks(
    demand_store, configuration, fit_counts, remaining_hours, scorer
):
    """Reduced current evidence blocks fresh selection without discarding an existing household model."""
    runtime = household_runtime(demand_store, configuration)
    assert runtime.install(runtime.build(runtime.job(NOW)), NOW)
    original = runtime.forecast
    if remaining_hours:
        history = runtime.histories["sensor.house"]
        runtime.histories["sensor.house"] = replace(
            history, hours=history.hours[-(remaining_hours + 1) :]
        )
    else:
        runtime.histories.clear()
    if scorer:
        runtime.scorer = lambda *_args: pytest.fail(
            "Empty current history must not invoke a scorer"
        )
    else:
        runtime.learned_preferred = True
    later = NOW + timedelta(minutes=15)
    assert runtime.install(runtime.build(runtime.job(later)), later)
    assert runtime.forecast.model == original.model == "weekday-hour-v2"
    assert sum(step.kwh for step in runtime.forecast.steps) == pytest.approx(
        sum(step.kwh for step in original.steps)
    )
    assert runtime.daily_selection is None
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]


@pytest.mark.parametrize(
    "family,field,value,error",
    [
        (None, "complete", 1, "Invalid active demand training checksum or schema"),
        ("baseline", "fallback_kwh", None, "Incomplete demand profile archive"),
        ("ridge", "temperature_enabled", 0, "Invalid demand regression feature policy"),
        ("ridge", "scales", [], "Invalid demand regression coefficients"),
    ],
)
def test_daily_restore_checks_document_and_model_shape_separately(
    demand_store, configuration, fit_counts, family, field, value, error
):
    """A valid receipt hash cannot bless invalid baseline or regression parameters."""
    samples = samples_before(NOW)
    documents = demand_store.documents
    trained = daily_models(documents, configuration, samples, NOW)
    assert set(trained) == {"baseline", "ridge"}
    name = "active-training-" + digest("household") + ".json"
    corrupted = documents.read(name)
    section = corrupted if family is None else corrupted["models"][family]
    section[field] = value
    if family is None:
        corrupted["binding"] = "unrelated learner binding"
    del corrupted["checksum"]
    corrupted["checksum"] = digest(corrupted)
    documents.write(name, corrupted)

    reopened = SqlDocuments(documents.engine, "demand")
    with pytest.raises(ValueError, match=error):
        daily_models(reopened, configuration, samples, NOW)
    assert reopened.read(name) == corrupted
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]


@pytest.mark.parametrize("failure", [ImportError, OSError])
def test_restoration_retries_only_weather_and_keeps_checked_receipt(
    demand_store, configuration, fit_counts, failure
):
    """A temporary native dependency failure still allows both restored scalar models."""
    samples = samples_before(NOW)
    options = {"temperatures": temperatures_for(samples, NOW), "weather_sensitive": True}
    documents = demand_store.documents
    first = daily_models(documents, configuration, samples, NOW, **options)
    assert set(first) == {"baseline", "ridge", "weather"}
    before = pointer(documents)
    reopened = SqlDocuments(documents.engine, "demand")
    with patch.object(WeatherDemandModel, "restore", side_effect=failure("synthetic unavailable")):
        usable = daily_models(reopened, configuration, samples, NOW, **options)
    assert usable == {"baseline": first["baseline"], "ridge": first["ridge"]}
    assert pointer(reopened) == before

    recovered = daily_models(reopened, configuration, samples, NOW, **options)
    assert recovered == first
    assert pointer(reopened) == before
    assert [learner.call_count for learner in fit_counts] == [1, 1, 1]


def test_corrected_recorder_cohort_replaces_same_day_fit(demand_store, configuration, fit_counts):
    """A stable Recorder cohort reuses today's fit, while a corrected cohort refits immediately."""
    documents = demand_store.documents
    samples = samples_before(NOW)
    initial = daily_models(documents, configuration, samples, NOW, recorder_version="original")
    repeated = daily_models(
        documents, configuration, samples, NOW + timedelta(minutes=15), recorder_version="original"
    )
    assert repeated == initial
    assert [learner.call_count for learner in fit_counts] == [1, 1, 0]

    corrected = tuple(
        DemandHour(sample.start, sample.total_kwh + 0.1, sample.residual_kwh + 0.1)
        for sample in samples
    )
    latest = daily_models(
        documents,
        configuration,
        corrected,
        NOW + timedelta(minutes=15),
        recorder_version="corrected",
    )
    assert [learner.call_count for learner in fit_counts] == [2, 2, 0]
    assert latest["baseline"] != initial["baseline"]
