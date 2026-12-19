"""Fit and recover per-source Solar candidates from admitted worker inputs."""

import logging
from dataclasses import dataclass, replace

from open_energy_planner.runtime.diagnostics.logging import failure_trace

from .boosting import BoostedModelRequest, TrainingResult, TrainingStatus, TrainingSummary
from .calculation.model import version
from .curtailment import archive_feedback
from .training import EvidenceRevisions, SolarTrainingContext, TrainingEvidence
from .wire import document

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class LearningInputs:
    """Keep the original forecast, meter and cleaning evidence with the admitted generations."""

    configuration: object
    location: object
    histories: dict
    hourly: tuple
    weather: tuple
    now: object
    forecast_runs: tuple
    feedback: dict | None
    evidence_revisions: dict | None
    run_evidence_revision: int | None
    awaiting_history: frozenset[str] = frozenset()


class SolarCandidateLearning:
    """Fit independent Solar sources and commit or recover their exact training results."""

    def __init__(self, store, training, learning_log, fit_model):
        """Use the runtime's existing storage, diagnostics and fitting adapter."""
        self.store = store
        self.training = training
        self.learning_log = learning_log
        self.fit_model = fit_model

    def candidates(self, inputs):
        """Fit each source with completed measurement evidence using the same weather baseline."""
        from .backtest import validation_baselines

        inverters = {row.inverter_id: row for row in inputs.configuration.inverters}
        forecast_physical = validation_baselines(
            inputs.configuration, inputs.location, inputs.forecast_runs, inputs.now
        )
        learning, failed = {}, False
        for source in inputs.configuration.sources:
            if (
                source.entity_id not in inputs.histories
                and source.entity_id not in inputs.awaiting_history
            ):
                continue
            result, errored = self._learn_source(
                inputs, source, inverters[source.inverter_id], forecast_physical
            )
            if result is not None:
                learning[source.source_id] = result
            failed = failed or errored
        if learning and not failed:
            self.learning_log.success(
                "Training checks completed. Candidate activation still requires matched forecast evidence."
            )
        return learning

    def _learn_source(self, inputs, source, inverter, forecast_physical):
        """Keep a failed attempt's admission token for same-binding recovery."""
        token = {}
        history = inputs.histories.get(source.entity_id)
        feedback = (inputs.feedback or {}).get(source.curtailment_entity_id)
        try:
            revisions = EvidenceRevisions(
                meter=(inputs.evidence_revisions or {}).get(source.entity_id),
                weather_runs=inputs.run_evidence_revision,
            )
            if source.entity_id in inputs.awaiting_history:
                return self.training.recover(
                    SolarTrainingContext(source, inverter, inputs.location, revisions, inputs.now)
                ), False
            evidence = TrainingEvidence(
                history, inputs.weather, inputs.forecast_runs, feedback, revisions
            )
            cached, token = self.training.prepare(
                source, inverter, inputs.location, evidence, inputs.now
            )
            if cached is not None:
                return cached, False
            result = self.fit_model(
                BoostedModelRequest(
                    source,
                    inverter,
                    inputs.location,
                    history,
                    inputs.hourly,
                    inputs.weather,
                    inputs.now,
                    forecast_runs=inputs.forecast_runs,
                    forecast_physical=forecast_physical,
                    feedback=feedback,
                )
            )
            result = self._attach_historical_assessment(result, inputs, source)
            record = self._training_record(result, inputs, source, feedback)
            return self.training.save(token, result, record), False
        except (ImportError, ValueError, RuntimeError, OSError) as error:
            return self._learning_failure(token, history, error), True

    def _training_record(self, result, inputs, source, feedback):
        """Keep the same immutable provenance for the original fitting attempt."""
        metadata = self.store.archive_model(result.model) if result.model else None
        return {
            "source_id": source.source_id,
            "configuration_version": inputs.configuration.version,
            "location": document(inputs.location),
            "history_version": version(document(inputs.histories[source.entity_id])),
            "weather_version": version([document(row) for row in inputs.weather]),
            "forecast_run_references": [run.version for run in inputs.forecast_runs],
            "model": metadata,
            "summary": document(result.summary),
            "curtailment_feedback_reference": archive_feedback(self.store, feedback)
            if feedback is not None
            else None,
        }

    def _attach_historical_assessment(self, result, inputs, source):
        """Bind original forecast replay evidence to the candidate before archiving it."""
        from .backtest import assess_forecasts

        if not result.model:
            return result
        assessment = assess_forecasts(
            inputs.configuration,
            source,
            inputs.location,
            inputs.histories[source.entity_id],
            inputs.forecast_runs,
            inputs.now,
            result.model.policy_version,
            self.store,
            histories=inputs.histories,
            feedback=inputs.feedback,
        )
        return replace(result, summary=replace(result.summary, historical_assessment=assessment))

    def _learning_failure(self, token, history, error):
        """Record a failed fit and keep a previously usable model under the same evidence binding."""
        self.learning_log.exception(
            "PVWatts remains available. Retrying with the next usable solar forecast update.",
            expected=True,
            reason=type(error).__name__,
        )
        _LOGGER.debug(
            "Solar ML candidate learning failure (%s).\n%s",
            type(error).__name__,
            failure_trace(error),
        )
        return self.training.fallback(token) or TrainingResult(
            None,
            TrainingSummary(
                TrainingStatus.FAILED,
                len(history.hours) - 1 if history else 0,
                0,
                0,
                {},
                (),
                issue="The ML candidate could not be updated. Simpler forecasts remain usable.",
            ),
        )
