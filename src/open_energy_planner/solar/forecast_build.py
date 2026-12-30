"""Build and archive a Solar issue from one immutable in-memory worker snapshot."""

import logging
from dataclasses import asdict, dataclass, replace
from typing import NamedTuple

from open_energy_planner.runtime.diagnostics.logging import failure_trace
from open_energy_planner.storage.document_reference import (
    quality_candidate_references,
    solar_forecast_references,
)

from .boosting import TrainingStatus
from .calculation.model import ForecastSource, SolarForecast, version
from .calculation.projection import LearnedForecastRequest, limit_ac_production, live_forecast_grid
from .fit_worker import LearningInputs
from .ha_forecasts import HA_REFRESH_MAX_AGE
from .model_policy import DEFAULT_GROUND_ALBEDO, DEFAULT_TEMPERATURE_COEFFICIENT_MAGNITUDE
from .source_selection import SourceAlternatives, SourceEvidence, choose_sources, ha_energies
from .wire import document, forecast_document

EAST_WEST_ARRAY_SHARE = 0.5
_LOGGER = logging.getLogger(__name__)


class ForecastInputs(NamedTuple):
    """Keep the caller's frozen tuple layout while naming the captured evidence."""

    key: tuple
    configuration: object
    location: object
    weather: tuple
    history_rows: tuple
    now: object
    ha_predictions: dict
    forecast_runs: tuple
    weather_service: dict
    feedback: dict
    evidence_revisions: dict
    run_evidence_revision: int | None
    awaiting_history: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _PhysicalForecasts:
    """Hold fitted shadow candidates and the exact physical baseline used for ranking."""

    baseline: SolarForecast
    candidate: SolarForecast | None
    models: dict
    learning: dict
    weather_provenance: dict

    @property
    def calibrations(self):
        """Return fitted models in their original source order."""
        return tuple(self.models.values())


@dataclass(frozen=True)
class _LiveSelection:
    """Retain the selected issue and the admitted alternatives for later comparison."""

    forecast: SolarForecast
    applied: tuple
    model_names: dict
    statuses: dict
    ha: dict
    ha_issues: dict
    ha_references: dict


class ForecastAdapters(NamedTuple):
    """Keep the caller's prediction and installed-library diagnostics attached to the worker."""

    predict_learned: object
    distribution_version: object


class SolarForecastBuilder:
    """Own the archive side effects of one build without installing runtime state."""

    def __init__(
        self, store, weather_archive, learning_log, adapters, *, archive_meter_history=True
    ):
        """Reuse the active archive and its model diagnostics."""
        self.store = store
        self.weather_archive = weather_archive
        self.learning_log = learning_log
        self.adapters = adapters
        self.archive_meter_history = archive_meter_history

    def build(self, inputs, learn):
        """Build the physical baseline, select sources and archive their provenance in order."""
        histories = dict(inputs.history_rows)
        physical = self._build_physical(inputs, histories, learn)
        selection = self._select_live_forecast(inputs, histories, physical)
        self._archive_live_selection(inputs, physical, selection)
        return (
            inputs.key,
            selection.forecast,
            physical.calibrations,
            physical.candidate,
            physical.baseline,
            selection.statuses,
            selection.ha_issues,
            physical.learning,
        )

    def _build_physical(self, inputs, histories, learn):
        """Archive exact inputs before learning, then retain physical forecast alternatives."""
        from .calculation.predictor import PVWattsPredictor

        predictor = PVWattsPredictor()
        grid = live_forecast_grid(inputs.now, inputs.weather)
        baseline = predictor.forecast(
            inputs.configuration, inputs.location, inputs.weather, inputs.now, grid=grid
        )
        provenance = self._captured_weather_provenance(inputs, baseline.weather_version)
        hourly = predictor.hourly(
            inputs.configuration,
            inputs.location,
            tuple(row for row in inputs.weather if row.received_at <= inputs.now),
        )
        self._archive_forecast_inputs(baseline.weather_version, inputs.weather, histories)
        learning = learn(
            LearningInputs(
                configuration=inputs.configuration,
                location=inputs.location,
                histories=histories,
                hourly=hourly,
                weather=inputs.weather,
                now=inputs.now,
                forecast_runs=inputs.forecast_runs,
                feedback=inputs.feedback,
                evidence_revisions=inputs.evidence_revisions,
                run_evidence_revision=inputs.run_evidence_revision,
                awaiting_history=inputs.awaiting_history,
            )
        )
        candidate, models, learning = self._predict_learned_candidate(inputs, grid, learning)
        self._archive_physical_forecasts(baseline, candidate, provenance)
        return _PhysicalForecasts(baseline, candidate, models, learning, provenance)

    def _select_live_forecast(self, inputs, histories, physical):
        """Select effective sources against the captured physical and provider alternatives."""
        choices, statuses, ha, issues, references = self._live_source_choices(
            inputs, histories, physical
        )
        applied = tuple(
            row for row in physical.calibrations if choices[row.source_id][0] == ForecastSource.ML
        )
        names = {
            ForecastSource.PVWATTS: physical.baseline.model,
            ForecastSource.HOME_ASSISTANT: "ha-production-v1",
        }
        models = {
            source_id: physical.models[source_id].schema
            if choice[0] == ForecastSource.ML
            else names[choice[0]]
            for source_id, choice in choices.items()
        }
        for source_id, status in statuses.items():
            status["model"] = models[source_id]
        selected = self._compose_live_forecast(
            inputs,
            physical.baseline,
            choices,
            tuple(physical.learning[row.source_id].archive_reference for row in applied),
        )
        return _LiveSelection(selected, applied, models, statuses, ha, issues, references)

    def _archive_live_selection(self, inputs, physical, selection):
        """Record effective output, selected model names and alternate comparison references."""
        forecast = selection.forecast
        if forecast is not physical.baseline:
            body = {
                "forecast": forecast_document(forecast),
                **physical.weather_provenance,
                "source_selection": selection.statuses,
                "ha_references": selection.ha_references,
            }
            self.store.archive(
                "forecast",
                forecast.version,
                body,
                references=solar_forecast_references(body),
            )
        self.store.archive(
            "source-choice",
            forecast.version,
            {"sources": selection.statuses, "ha_references": selection.ha_references},
        )
        self._archive_source_models(inputs.configuration, physical, selection)
        self._archive_quality_candidates(inputs, physical, selection)

    def _predict_learned_candidate(self, inputs, grid, learning):
        """Retain the baseline when prediction from otherwise admitted weights fails."""
        models = {
            source_id: result.model
            for source_id, result in learning.items()
            if result.model is not None
        }
        try:
            candidate = self.adapters.predict_learned(
                LearnedForecastRequest(
                    inputs.configuration,
                    inputs.location,
                    inputs.weather,
                    inputs.now,
                    models,
                    grid=grid,
                )
            )
        except (ImportError, ValueError, RuntimeError, OSError) as error:
            self.learning_log.exception(
                "Independent solar prediction is unavailable. PVWatts remains available. Retrying with the next usable solar forecast update.",
                expected=True,
                reason=type(error).__name__,
            )
            _LOGGER.debug(
                "Independent solar prediction failure (%s).\n%s",
                type(error).__name__,
                failure_trace(error),
            )
            return (
                None,
                {},
                {
                    source_id: self._failed_prediction(result)
                    if result.model is not None
                    else result
                    for source_id, result in learning.items()
                },
            )
        return candidate, models, learning

    @staticmethod
    def _failed_prediction(result):
        """Show the failed inference while retaining the admitted training diagnostics."""
        return replace(
            result,
            model=None,
            attempt_status=TrainingStatus.FAILED,
            summary=replace(
                result.summary,
                status=TrainingStatus.FAILED,
                issue="The independent prediction could not be updated. PVWatts remains usable.",
            ),
        )

    def _live_source_choices(self, inputs, histories, physical):
        """Evaluate captured provider projections and retain their original references."""
        ha, issues = ha_energies(
            inputs.configuration, physical.baseline, inputs.ha_predictions, inputs.now
        )
        references = {
            entity: [row.version for row in providers]
            for entity, providers in inputs.ha_predictions.items()
        }
        forecasts = SourceAlternatives(
            physical.baseline, physical.candidate, physical.calibrations, ha
        )
        evidence = SourceEvidence(
            histories,
            inputs.now,
            feedback=inputs.feedback,
            ha_references=references,
            ha_configuration_versions={
                entity: [row.configuration_revision for row in providers]
                for entity, providers in inputs.ha_predictions.items()
            },
            ml_policies={
                source_id: row.policy_version for source_id, row in physical.models.items()
            },
            historical_assessments={
                source_id: row.summary.historical_assessment
                for source_id, row in physical.learning.items()
            },
        )
        choices, statuses = choose_sources(self.store, inputs.configuration, forecasts, evidence)
        return choices, statuses, ha, issues, references

    @staticmethod
    def _compose_live_forecast(inputs, baseline, choices, calibration_versions):
        """Project the selected sources on the original issue with their actual validity."""
        if all(choice[0] == ForecastSource.PVWATTS for choice in choices.values()):
            return baseline
        return replace(
            baseline,
            energies=limit_ac_production(
                inputs.configuration, tuple(row for choice in choices.values() for row in choice[1])
            ),
            model="solar-selected-v1",
            quality="selected",
            calibration_versions=calibration_versions,
            valid_until=min(
                (
                    row.provider_refreshed_at + HA_REFRESH_MAX_AGE
                    for source in inputs.configuration.sources
                    if choices[source.source_id][0] == ForecastSource.HOME_ASSISTANT
                    for row in inputs.ha_predictions[source.entity_id]
                ),
                default=None,
            ),
        )

    @staticmethod
    def _captured_weather_provenance(inputs, weather_version):
        """Describe the exact physical input and upstream run for all projections."""
        location, service = inputs.location, inputs.weather_service
        return {
            "weather_service": service,
            "forecast_weather_source": {
                "model": service["model"],
                "initialized_at": service["initialized_at"],
                "location_version": version(asdict(location)),
                "weather_version": weather_version,
                "policy": service["policy"],
            }
            if service
            else None,
        }

    def _archive_forecast_inputs(self, weather_version, weather, histories):
        """Retain issued weather and archive metered input only for stored-history sources."""
        self.weather_archive.archive_series(
            "weather", weather_version, [document(row) for row in weather]
        )
        if not self.archive_meter_history:
            return
        for history in histories.values():
            body = document(history)
            self.store.archive_series(
                "history", version(body), body["hours"], entity=history.entity_id
            )

    def _archive_physical_forecasts(self, baseline, candidate, weather_provenance):
        """Preserve the model assumptions and shared weather evidence of the original forecasts."""
        if candidate:
            self.store.archive(
                "forecast",
                candidate.version,
                {"forecast": forecast_document(candidate), **weather_provenance},
            )
        self.store.archive(
            "forecast",
            baseline.version,
            {
                "forecast": forecast_document(baseline),
                **weather_provenance,
                "assumptions": {
                    "pvlib": self.adapters.distribution_version("pvlib"),
                    "gamma_pdc": -DEFAULT_TEMPERATURE_COEFFICIENT_MAGNITUDE,
                    "temperature": "faiman",
                    "sky": "isotropic",
                    "albedo": DEFAULT_GROUND_ALBEDO,
                    "east_west_split": [EAST_WEST_ARRAY_SHARE, EAST_WEST_ARRAY_SHARE],
                },
            },
        )

    def _archive_source_models(self, configuration, physical, selection):
        """Retain the actual predictor label for each source available in every projection."""
        projections = (
            (physical.baseline, ()),
            (physical.candidate, physical.calibrations),
            (selection.forecast, selection.applied),
        )
        for forecast, applied in projections:
            if forecast is None:
                continue
            available = {row.source_id for row in forecast.energies}
            names = (
                selection.model_names
                if forecast is selection.forecast
                else self._projected_model_names(applied, physical, available)
            )
            self.store.archive(
                "quality-source-models",
                forecast.version,
                {
                    source.source_id: names[source.source_id]
                    for source in configuration.sources
                    if source.source_id in available
                },
            )

    @staticmethod
    def _projected_model_names(applied, physical, available):
        """Use the physical label unless this alternative applied a learned model."""
        names = dict.fromkeys(available, physical.baseline.model)
        names.update((row.source_id, physical.models[row.source_id].schema) for row in applied)
        return names

    def _archive_quality_candidates(self, inputs, physical, selection):
        """Link the selected output to the archived alternatives used for quality comparisons."""
        alternatives = [physical.baseline]
        if physical.candidate is not None:
            alternatives.append(physical.candidate)
        if selection.ha:
            alternatives.append(self._archive_ha_alternative(inputs, physical.baseline, selection))
        body = {"forecasts": [row.version for row in alternatives], **physical.weather_provenance}
        self.store.archive(
            "quality-candidates",
            selection.forecast.version,
            body,
            references=quality_candidate_references("solar", body),
        )

    def _archive_ha_alternative(self, inputs, baseline, selection):
        """Archive the alternative assembled from original HA provider observations."""
        ha_forecast = replace(
            baseline,
            energies=tuple(row for rows in selection.ha.values() for row in rows),
            model="ha-production-v1",
            quality="provider_estimate",
        )
        self.store.archive(
            "forecast",
            ha_forecast.version,
            {
                "forecast": forecast_document(ha_forecast),
                "ha_references": {
                    entity: [row.version for row in providers]
                    for entity, providers in inputs.ha_predictions.items()
                },
            },
        )
        return ha_forecast
