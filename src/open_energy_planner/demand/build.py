"""Build and retain demand model variants from a single captured worker issue."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property, partial
from typing import NamedTuple

from open_energy_planner.demand.calculation.forecasting import (
    WeekdayProfile,
    live_forecast_grid,
    predict,
)
from open_energy_planner.demand.calculation.model import (
    DemandConfiguration,
    DemandForecast,
    ForecastModel,
    digest,
)
from open_energy_planner.storage.document_reference import quality_candidate_references
from open_energy_planner.weather.model import TemperatureHour

from .evaluation import DecisionComparison, compare, evaluation_cutoffs
from .reconstruction import DemandReconstructor
from .training import daily_models, needs_retained_fit


class DemandWork(NamedTuple):
    """Keep the original worker tuple contract while naming the captured evidence."""

    key: tuple
    configuration: DemandConfiguration
    histories: tuple
    temperatures: tuple[TemperatureHour, ...]
    now: datetime
    learned_preferred: bool
    consumers: tuple
    previous_features: str
    weather_reference: str | None
    weather_until: datetime | None
    original_weather_runs: tuple
    replay_evidence: dict
    replay_binding: tuple
    recorder_version: str | None = None
    reuse_accepted: bool = False
    blocked_retained_sources: frozenset[str] | None = None


@dataclass(frozen=True)
class _RidgeSelection:
    """Hold the candidate separately from the model admitted for projection."""

    selected: ForecastModel
    candidate: DemandForecast | None
    status: str
    comparison: DecisionComparison | None
    feature_family: str


@dataclass(frozen=True)
class _Components:
    """Keep the measured composition together with the evidence that produced it."""

    composite: DemandForecast | None
    result: dict | None
    controlled_days: dict


class DemandBuild:
    """Own reconstruction, projection and archiving for one worker issue."""

    def __init__(self, work, store, scorer):
        """Use the archive and optional historical scorer selected by the application."""
        self.work = work
        self.store = store
        self.scorer = scorer
        self.completed = set()
        grid = live_forecast_grid(work.now, work.temperatures) if work.weather_reference else None
        self.projection = {"grid": grid, "weather_version": work.weather_reference}

    @cached_property
    def known_weather(self):
        """Keep only captured observations known when this issue was computed."""
        work = self.work
        return tuple(row for row in work.temperatures if row.known_at <= work.now)

    def run(self, control_days, replay_jobs):
        """Fit accepted data, select the live result, and retain its original alternatives."""
        work = self.work
        reconstruction, fitted = self._fit_household()
        samples, baseline = reconstruction.samples, fitted["baseline"]
        project = partial(
            predict,
            work.configuration,
            samples,
            work.now,
            temperatures=self.known_weather,
            **self.projection,
        )
        ridge = self._compare_ridge(fitted, samples, project)
        baseline_forecast = project(baseline)
        components = self._consumer_forecasts(control_days, replay_jobs)
        consumer_features = _consumer_feature_family(work.consumers[0], components.result)
        if work.consumers[1]:
            forecast = components.composite or baseline_forecast
            candidate, status = components.composite, components.result["status"]
            features, daily_selection = consumer_features, None
        else:
            forecast, status, daily_selection = self._household_forecast(
                samples, baseline, ridge, components.controlled_days
            )
            candidate, features = ridge.candidate, ridge.feature_family
        if work.weather_reference and forecast.weather_version == work.weather_reference:
            forecast = replace(forecast, weather_valid_until=work.weather_until)
        self._archive(forecast, (baseline_forecast, candidate), components)
        return (
            work.key,
            forecast,
            candidate,
            status,
            "demand_boundary_inconsistent" if reconstruction.notification_required else None,
            ridge.comparison,
            baseline_forecast,
            features,
            components.result,
            reconstruction.document(),
            daily_selection,
            frozenset(self.completed),
        )

    def _fit_household(self):
        """Reconstruct eligible samples and fit against the weather known at issue time."""
        work = self.work
        reconstruction = DemandReconstructor().analyze(
            work.configuration, work.histories, before=work.now
        )
        if self.restore_household:
            fitted = daily_models(
                self.store.documents,
                work.configuration,
                (),
                work.now,
                weather_sensitive=True,
                include_weather=False,
                retained_only=True,
            )
            if fitted:
                return reconstruction, fitted
        if work.blocked_retained_sources is not None and not set(
            work.configuration.entities
        ).issubset(history.entity_id for history in work.histories):
            return reconstruction, {"baseline": WeekdayProfile.fit(work.configuration, ())}
        fitted = daily_models(
            self.store.documents,
            work.configuration,
            reconstruction.samples,
            work.now,
            temperatures=self.known_weather,
            weather_sensitive=True,
            include_weather=False,
            recorder_version=work.recorder_version,
            reuse_accepted=work.reuse_accepted,
            on_complete=self.completed.add,
        )
        return reconstruction, fitted

    @cached_property
    def restore_household(self):
        """Use the accepted fit while the live household cohort is still arriving."""
        work = self.work
        return needs_retained_fit(
            work.configuration.entities, work.histories, work.blocked_retained_sources
        )

    def _compare_ridge(self, fitted, samples, project):
        """Project the shadow model and retain any independent decision comparison."""
        baseline, ridge = fitted["baseline"], fitted.get("ridge")
        if ridge is None:
            return _RidgeSelection(baseline, None, "insufficient_training_history", None, "time")
        selected, candidate, comparison = baseline, None, None
        try:
            candidate = project(ridge)
            selected, status = self._preference(baseline, ridge)
            if self.scorer is not None and samples:
                comparison = self._decision_evidence(samples)
                selected, status = _verified_preference(baseline, ridge, comparison)
        except ValueError:
            selected, status = baseline, "shadow_feature_or_evaluation_coverage_missing"
        family = "temperature" if ridge.temperature_enabled else "time"
        return _RidgeSelection(selected, candidate, status, comparison, family)

    def _preference(self, baseline, ridge):
        """Use the previously installed model preference when independent scoring is unavailable."""
        return (
            (ridge, "active")
            if self.work.learned_preferred
            else (baseline, "shadow_waiting_for_decision_evidence")
        )

    def _decision_evidence(self, samples):
        """Score chronologically disjoint decision windows against the captured weather."""
        last = samples[-1].start + timedelta(hours=1)
        return compare(
            self.work.configuration,
            samples,
            evaluation_cutoffs(last),
            self.scorer,
            temperatures=self.work.temperatures,
        )

    @cached_property
    def component_issue(self):
        """Share the captured weather and projection across household and device selection."""
        from open_energy_planner.appliances.forecasting import ForecastIssue

        return ForecastIssue(
            self.known_weather,
            self.work.now,
            documents=self.store.documents,
            recorder_version=self.work.recorder_version,
            reuse_accepted=self.work.reuse_accepted,
            completed=self.completed.add,
            blocked_retained_sources=self.work.blocked_retained_sources,
            **self.projection,
        )

    def _household_daily_selection_ready(self, samples, baseline):
        """Check whether daily comparison may replace the accepted household model."""
        from open_energy_planner.appliances.forecasting import component_history_ready

        if self.scorer is not None or not baseline.residual_profile:
            return False
        return self.restore_household or component_history_ready(self.work.configuration, samples)

    def _household_forecast(self, samples, baseline, ridge, controlled_days):
        """Select an unseparated forecast using independently retained daily performance."""
        from open_energy_planner.appliances.forecasting import ComponentPolicy, component

        work = self.work
        daily_selection = None
        selected, status = ridge.selected, ridge.status
        if self._household_daily_selection_ready(samples, baseline):
            excluded_dates = sorted({day for days in controlled_days.values() for day in days})
            selected, _forecast, daily_selection, _ = component(
                work.configuration,
                samples,
                self.component_issue,
                ComponentPolicy(
                    weather_sensitive=True,
                    include_weather=False,
                    learner="household",
                    excluded_dates=excluded_dates,
                ),
                retained_only=self.restore_household,
            )
            status = daily_selection["status"]
        elif self.scorer is None:
            selected, status = baseline, "insufficient_training_history"
        forecast = predict(
            work.configuration,
            samples,
            work.now,
            selected,
            temperatures=self.known_weather,
            **self.projection,
        )
        return forecast, status, daily_selection

    def _consumer_forecasts(self, control_days, replay_jobs):
        """Build the measured component split with its original replays and control days."""
        from open_energy_planner.appliances.forecasting import ReplayCohorts, build_components

        work = self.work
        device_replays, calendar_replays = _consumer_replay_windows(work)
        controlled_days = control_days(work.now)
        composite, result = build_components(
            work.configuration,
            work.histories,
            self.component_issue,
            work.consumers,
            controlled_days=controlled_days,
            replay=ReplayCohorts(
                windows=device_replays,
                calendar_windows=calendar_replays,
                jobs=replay_jobs,
                evidence=work.replay_evidence,
            ),
        )
        return _Components(composite, result, controlled_days)

    def _archive(self, forecast, alternatives, components):
        """Retain the original forecast, baseline, and admissible quality alternatives."""
        baseline, candidate = alternatives
        separated = bool(self.work.consumers[1])
        self.store.archive(baseline)
        if not separated:
            self.store.archive(forecast)
            if candidate is not None:
                self.store.archive(candidate)
        _archive_quality_candidates(self.store.documents, forecast, alternatives, separated)
        if components.composite is not None:
            self.store.archive_composite(components.composite, components.result)
        if (
            components.composite is not None
            or components.result
            and components.result.get("devices")
        ):
            self.store.archive_components(forecast, components.composite, components.result)
            self.store.archive_components(baseline, components.composite, components.result)


def _consumer_replay_windows(work):
    """Select the weather and calendar cohorts needed by the measured devices."""
    from open_energy_planner.forecast_selection.device_history import (
        calendar_replay_days,
        replay_days,
    )

    selected = work.consumers[1]
    timezone = work.configuration.timezone
    device = replay_days(work.now, timezone, work.original_weather_runs) if selected else ()
    calendar = (
        calendar_replay_days(work.now, timezone)
        if any(not row["weather_sensitive"] for row in selected)
        else ()
    )
    return device, calendar


def _verified_preference(baseline, ridge, comparison):
    """Require a decision benefit in the same temperature feature family."""
    if comparison.improved and comparison.temperature_enabled == ridge.temperature_enabled:
        return ridge, "active"
    return baseline, "shadow_no_consistent_decision_benefit"


def _archive_quality_candidates(documents, forecast, alternatives, separated):
    """Write the create-once manifest under the original forecast version."""
    baseline, candidate = alternatives
    path = "quality-candidates-" + forecast.version + ".json"
    if not documents.exists(path):
        body = {
            "forecasts": [
                {"version": alternative.version, "model": alternative.model}
                for alternative in (baseline, candidate)
                if alternative is not None and not (alternative is candidate and separated)
            ]
        }
        documents.write(path, body, references=quality_candidate_references("demand", body))


def _consumer_feature_family(consumer_version, consumer_result):
    """Identify the retained algorithm family without combining unrelated shadow evidence."""
    consumer_features = "consumers:" + consumer_version
    weather_models = tuple(
        (record["entity_id"], record["forecast"]["model"])
        for record in (consumer_result or {}).get("devices", ())
        if record.get("weather_sensitive")
    )
    if any(model_id == "xgboost-weather-v1" for _, model_id in weather_models):
        consumer_features += ":weather:" + digest(weather_models)
    return consumer_features
