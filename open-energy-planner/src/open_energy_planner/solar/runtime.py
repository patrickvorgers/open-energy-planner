"""Versioned solar orchestration. Background workers own model calculation and immutable writes."""

import logging
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from importlib.metadata import version as distribution_version
from threading import Lock
from zoneinfo import ZoneInfo

from open_energy_planner.forecast_quality.policy import FORECAST_MODELS
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog, failure_trace
from open_energy_planner.solar.calculation.model import (
    ForecastSource,
    SolarForecast,
    horizon,
    version,
)
from open_energy_planner.weather.run import (
    FORECAST_RUN_RESPONSE_HOURS,
    MAX_LIVE_RUN_AGE_HOURS,
    ForecastWeatherRun,
)

from ..planning_policy import FINE_INTERVAL_MINUTES, PLANNING_HORIZON_HOURS
from .boosting import TrainingStatus, clear_training_rows, fit_boosted_model
from .calculation.projection import (
    forecast_window,
    learned_forecast,
    limit_ac_production,
)
from .curtailment import (
    FEEDBACK_EPOCH,
    FEEDBACK_REFRESH_MINUTES,
    MAX_FEEDBACK_RANGE_DAYS,
    FeedbackRequestError,
    load_feedback,
    parse_feedback,
    save_feedback,
)
from .fit_worker import SolarCandidateLearning
from .forecast_build import ForecastAdapters, ForecastInputs, SolarForecastBuilder
from .ha_forecasts import HA_REFRESH_MAX_AGE
from .source_selection import MIN_ACCURACY_DAYS, SOURCE_POLICY, ha_energies
from .storage.history import (
    HistoryContinuityError,
    HourSignatureCapture,
    SolarHistoryImport,
    remember_hour_signatures,
)
from .training import RETRYABLE_TRAINING, DailySolarTraining
from .wire import configuration_document, document, forecast_document

__all__ = ["SolarRuntime", "TrainingStatus", "learning_document"]

HISTORY_RETRY_MINUTES = 15
HARD_HISTORY_ISSUES = frozenset({"history_continuity_unavailable", "history_cache_unreadable"})
MODEL_RETRY_MINUTES = 5
MIN_HISTORY_MODEL_UPDATE_SECONDS = 60
FEEDBACK_RESTORE_RETRY_SECONDS = 300
SOLAR_COMPARISON_HISTORY_DAYS = 63
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class CommittedHistory:
    """Accepted history response and evidence changes committed with it."""

    accepted: object
    destructive: bool
    revisions: dict
    extended: bool


def _run_learning_fit(request):
    """Keep the runtime's model fitting boundary visible in sanitized diagnostic traces."""
    return fit_boosted_model(request)


def _run_learned_prediction(request):
    """Keep the runtime's learned projection boundary visible in diagnostic traces."""
    return learned_forecast(request)


class SolarRuntime:
    """Cache independent per-source history and physical forecasts without provider access."""

    def __init__(self, store, *, live_history=False):
        """Restore settings while requiring new weather/location before publishing live forecasts."""
        self.store = store
        self.weather_archive = store
        self.training = DailySolarTraining(store)
        self.configuration_lock = Lock()
        self.configuration, self.issue = store.current, store.issue
        self.restore_training_revisions()
        self.location, self.weather = None, ()
        self.weather_received_at = None
        self.run_evidence_revision = None
        self.forecast_runs, self.weather_service = (), {}
        self.forecast_runs_revision, self.last_fit_at = 0, None
        self.forecast_cohort_revision = 0
        self.weather_revision, self.history_revision = 0, 0
        self.histories, self.ranges, self.history_issues = {}, {}, {}
        self.history_retry_after = {}
        self.extended_history = set()
        self.fitting_windows = {}
        self.released_history = {}
        self.feedback = {}
        self.feedback_revision = 0
        self.feedback_logs = {}
        self.feedback_retry_after = {}
        self.restore_feedback()
        self.history_import = SolarHistoryImport(store, live=live_history)
        self.history_import.configure(self.configuration.sources if self.configuration else ())
        self.histories = (
            self.history_import.restore(source.entity_id for source in self.configuration.sources)
            if self.configuration
            else {}
        )
        self.history_issues.update(self.history_import.issues)
        self.forecast, self.candidate, self.calibrations = None, None, ()
        self.baseline = None
        self.last_key, self.failed_key, self.retry_after = None, None, None
        self.ha_predictions, self.source_selection, self.ha_issues = {}, {}, {}
        self.ha_revision = 0
        self.learning = {}
        self.learning_log = BackgroundLog(_LOGGER, "Solar ML candidate update")

    def save_configuration(self, configuration):
        """Persist and restore settings in the caller-owned worker while its application lock is held.

        The Solar configuration lock excludes notification reads of partial state
        without treating unrelated application work as a failed notification source.
        """
        with self.configuration_lock:
            self.store.save(configuration)
            self.store.issue = "solar_configuration_unreadable"
            self.configure(configuration)
            self.store.issue = None

    def restore_committed_configuration(self):
        """Retry active settings restoration while excluding partial notification reads."""
        with self.configuration_lock:
            self.configure(self.store.current)
            self.store.issue = None

    def configure(self, configuration):
        """Reset model state after persistence, retaining validated unchanged meter cohorts.

        Production writes run this method in the storage worker while their caller
        holds the app lock. Geometry,
        control declarations and forecast preferences do not change immutable
        meter history. Only unchanged source/entity/learning-date bindings with
        an accepted importer state may reuse their already validated aggregate.
        New bindings and selected learning cohorts use the full restore path.
        """
        unchanged = self._unchanged_history_bindings(configuration)
        retained = {
            entity: history
            for entity, history in self.histories.items()
            if entity in unchanged and self._accepted_history_binding(entity, unchanged[entity])
        }
        issues = {
            entity: issue for entity, issue in self.history_issues.items() if entity in unchanged
        }
        retries = {
            entity: retry
            for entity, retry in self.history_retry_after.items()
            if entity in unchanged
        }
        self._restore_configured_history(configuration, retained, issues, retries)
        self.forecast, self.candidate, self.calibrations, self.last_key = None, None, (), None
        self.baseline = None
        self.failed_key, self.retry_after = None, None
        self.source_selection = {}
        self.learning = {}

    def _unchanged_history_bindings(self, configuration):
        """Find physical sources still using the same measurement and learning cutoff."""
        previous = (
            {source.source_id: source for source in self.configuration.sources}
            if self.configuration
            else {}
        )
        return {
            source.entity_id: source.learning_start
            for source in configuration.sources
            if source.source_id in previous
            and (previous[source.source_id].entity_id, previous[source.source_id].learning_start)
            == (source.entity_id, source.learning_start)
        }

    def _accepted_history_binding(self, entity, learning_start):
        """Reuse only a cohort previously validated for the same importer binding."""
        state = self.history_import.states.get(entity)
        if not state or state["entity_id"] != entity:
            return False
        return state.get("learning_start") == learning_start and (
            self.history_import.learning_starts.get(entity) == learning_start
        )

    def _restore_configured_history(self, configuration, retained, issues, retries):
        """Install the accepted inputs and restore only sources that need fresh evidence."""
        self.configuration, self.issue = configuration, None
        self.restore_training_revisions()
        self.restore_feedback()
        self.history_revision += 1
        self.ranges, self.history_issues = {}, issues
        self.history_import.configure(configuration.sources)
        self.histories = {
            **retained,
            **self.history_import.restore(
                source.entity_id
                for source in configuration.sources
                if source.entity_id not in retained
            ),
        }
        self.history_issues.update(self.history_import.issues)
        self.history_retry_after = retries
        self.extended_history.clear()
        self.fitting_windows.clear()
        self.released_history.clear()

    def restore_training_revisions(self):
        """Restore compact generations during worker-owned state changes, keeping job snapshots memory-only."""
        self.evidence_revisions = (
            self.training.revisions(source.entity_id for source in self.configuration.sources)
            if self.configuration
            else {}
        )

    def restore_feedback(self):
        """Restore only configured sensor identities without treating unreadable evidence as absent feedback."""
        entities = (
            {
                source.curtailment_entity_id
                for source in self.configuration.sources
                if source.curtailment_entity_id
            }
            if self.configuration
            else set()
        )
        self.feedback_logs = {
            entity: log for entity, log in self.feedback_logs.items() if entity in entities
        }
        now = datetime.now(UTC)
        retained = self._retained_feedback(entities, now)
        restored, self.feedback_issues = self.read_feedback(entities - retained.keys(), now)
        self.feedback = {**retained, **restored}
        self.feedback_retry_after = {
            entity: now + timedelta(seconds=FEEDBACK_RESTORE_RETRY_SECONDS)
            for entity in self.feedback_issues
        }
        self.feedback_revision += 1

    def _retained_feedback(self, entities, now):
        """Keep healthy in-memory histories for the same sensors without archive reads."""
        issues = getattr(self, "feedback_issues", {})
        retained = {}
        for entity, history in self.feedback.items():
            if entity not in entities or entity in issues:
                continue
            if history is None or (history.entity_id == entity and history.checked_until <= now):
                retained[entity] = history
        return retained

    def read_feedback(self, entities, now):
        """Read archives without installing feedback and return restored histories and issues.

        Startup calls this before publication. Configuration calls it in the storage
        worker with the caller's application lock held. Background retries use a
        worker without that lock. Only per-source feedback_logs are created or
        updated here. self.feedback is never changed. Expected read errors become
        sanitized issues and deduplicated logs instead of propagating.
        """
        restored, issues = {}, {}
        for entity in entities:
            log = self.feedback_logs.setdefault(
                entity, BackgroundLog(_LOGGER, "Solar curtailment feedback restore")
            )
            try:
                restored[entity] = load_feedback(self.store.documents, entity, now)
            except (OSError, ValueError, TypeError, KeyError) as error:
                restored[entity] = None
                issues[entity] = (
                    "Curtailment feedback history is unreadable. Check archive storage. Production history is retained."
                )
                log.exception(
                    "Linked production remains excluded until its retained feedback can be read.",
                    retry_seconds=FEEDBACK_RESTORE_RETRY_SECONDS,
                    expected=True,
                    reason=type(error).__name__,
                )
                _LOGGER.debug(
                    "Solar curtailment feedback restore traceback (%s).\n%s",
                    type(error).__name__,
                    failure_trace(error),
                )
            else:
                if restored[entity] is not None and restored[entity].count:
                    log.success("Retained feedback is readable. Background capture can continue.")
                else:
                    log.unavailable(
                        "Background capture can continue.",
                        reason="no retained observations",
                        waiting=True,
                    )
        return restored, issues

    def feedback_restore_job(self, now):
        """Capture a bounded retry cohort without doing archive I/O under the live state lock."""
        entities = tuple(
            entity for entity in self.feedback_issues if now >= self.feedback_retry_after[entity]
        )
        if not entities or self.configuration is None:
            return None
        for entity in entities:
            self.feedback_retry_after[entity] = now + timedelta(
                seconds=FEEDBACK_RESTORE_RETRY_SECONDS
            )
        return self.configuration.version, entities

    def install_feedback_restore(self, job, result):
        """Accept recovery only for the same configured sources, preserving failures and healthy peers."""
        if self.configuration is None or self.configuration.version != job[0]:
            return
        restored, issues = result
        for entity in job[1]:
            if entity not in issues and entity in self.feedback_issues:
                self.feedback[entity] = restored[entity]
                self.feedback_issues.pop(entity)
                self.feedback_retry_after.pop(entity, None)
                self.feedback_revision += 1
                self.last_key = None

    def feedback_requests(self, now):
        """Request independent ranges so one missing sensor cannot starve another source."""
        if self.store.issue:
            return []
        requests = []
        for entity, history in self.feedback.items():
            if entity in self.feedback_issues:
                continue
            if history is None or now - history.checked_until >= timedelta(
                minutes=FEEDBACK_REFRESH_MINUTES
            ):
                start = history.checked_until if history else FEEDBACK_EPOCH
                requests.append(
                    {
                        "entity_id": entity,
                        "configuration_version": self.configuration.version,
                        "start": start.isoformat(),
                        "end": min(
                            now, start + timedelta(days=MAX_FEEDBACK_RANGE_DAYS)
                        ).isoformat(),
                    }
                )
        return requests

    def receive_feedback(self, body, now):
        """Persist sensor-bound feedback with the caller's application lock held.

        The API delegates this call to its cancellation-safe storage worker.
        save_feedback commits before self.feedback changes. A revision change
        invalidates learning, source selection and the forecast. Storage failures
        propagate without installing the rejected response.

        Raises:
            FeedbackRequestError: The response is invalid or its request is stale.
            RuntimeError: The sensor's retained feedback archive is unreadable.
            ValueError: The persisted pointer no longer matches the request.
        """
        try:
            incoming, previous, start = self._admit_feedback_response(body, now)
        except (ValueError, TypeError, KeyError, OverflowError):
            raise FeedbackRequestError("Invalid or outdated solar curtailment feedback") from None
        if incoming.entity_id in self.feedback_issues:
            raise RuntimeError("Solar feedback archive is unreadable")
        accepted, revisions = self._commit_feedback_response(previous, incoming, start, now)
        self.evidence_revisions = revisions
        self.feedback[incoming.entity_id] = accepted
        if self._feedback_changes_forecast(previous, incoming, accepted):
            self.feedback_revision += 1
            self._withdraw_evidence_forecast()

    def _check_feedback_binding(self, body):
        """Reject malformed or superseded feedback envelopes before parsing observations."""
        if not isinstance(body, dict) or set(body) != {
            "configuration_version",
            "start",
            "feedback",
        }:
            raise ValueError("Invalid solar feedback response")
        if (
            self.store.issue
            or self.configuration is None
            or body["configuration_version"] != self.configuration.version
        ):
            raise ValueError("Solar feedback configuration changed")

    def _admit_feedback_response(self, body, now):
        """Match one Recorder response to the currently requested sensor cursor and bounded range."""
        self._check_feedback_binding(body)
        incoming = parse_feedback(body["feedback"], now)
        if incoming.entity_id not in self.feedback:
            raise ValueError("Solar feedback sensor changed")
        previous = self.feedback[incoming.entity_id]
        start = datetime.fromisoformat(body["start"])
        if start != (previous.checked_until if previous else FEEDBACK_EPOCH):
            raise ValueError("Solar feedback request changed")
        if not start < incoming.checked_until <= start + timedelta(days=MAX_FEEDBACK_RANGE_DAYS):
            raise ValueError("Solar feedback range changed")
        if any(at < start for at, _state in incoming.readings):
            raise ValueError("Solar feedback observations precede the request")
        return incoming, previous, start

    def _commit_feedback_response(self, previous, incoming, start, now):
        """Commit feedback and any changed historical training evidence together."""
        boundary = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        with self.store.transaction():
            accepted = save_feedback(self.store, previous, incoming, start)
            if any(at < boundary for at, _state in incoming.readings):
                self.training.invalidate(
                    source.entity_id
                    for source in self.configuration.sources
                    if source.curtailment_entity_id == incoming.entity_id
                )
            revisions = self.training.revisions(
                source.entity_id for source in self.configuration.sources
            )
        return accepted, revisions

    @staticmethod
    def _feedback_changes_forecast(previous, incoming, accepted):
        """An empty update within the same hour can keep the selected forecast."""
        if previous is None or incoming.readings:
            return True
        previous_hour = previous.checked_until.replace(minute=0, second=0, microsecond=0)
        accepted_hour = accepted.checked_until.replace(minute=0, second=0, microsecond=0)
        return previous_hour != accepted_hour

    def save_ha(self, predictions):
        """Retain original cache observations and each real refresh without overwriting earlier receipts."""
        with self.store.transaction():
            for entity, providers in predictions.items():
                for prediction in providers:
                    first = "ha-first-" + prediction.version + ".json"
                    if not self.store.documents.exists(first):
                        self.store.documents.write(first, document(prediction))
                    receipt = {"entity_id": entity, "prediction": document(prediction)}
                    self.store.archive("ha-receipt", version(receipt), receipt)

    def receive_ha(self, predictions):
        """Install only persisted normalized observations, keeping provider refresh distinct from issuance."""
        self.ha_predictions = predictions
        self.ha_revision += 1

    def set_weather(self, location, weather, *, service=None, received_at=None):
        """Install typed source evidence. Changing the site revokes old-site weather and outputs."""
        if self.location != location:
            self.forecast, self.candidate, self.baseline, self.last_key = None, None, None, None
            self.learning = {}
            self.forecast_runs = ()
            self.run_evidence_revision = None
            self.forecast_runs_revision += 1
        incoming = tuple(weather)
        provenance = dict(service) if service is not None else {}
        received = received_at or (incoming[-1].received_at if incoming else None)
        if self._same_live_weather(location, incoming, provenance):
            if received is not None:
                self.weather_received_at = max(received, self.weather_received_at or received)
            return
        self.weather_revision += 1
        self.location, self.weather, self.weather_service = location, incoming, provenance
        self.weather_received_at = received

    def _same_live_weather(self, location, incoming, provenance):
        """Compare the live weather content and provenance independently of the receipt time."""
        return (
            location == self.location
            and len(incoming) == len(self.weather)
            and {key: value for key, value in provenance.items() if key != "received_at"}
            == {key: value for key, value in self.weather_service.items() if key != "received_at"}
            and all(
                original == replace(current, received_at=original.received_at)
                for original, current in zip(self.weather, incoming)
            )
        )

    def set_forecast_runs(self, location, runs, *, authoritative=True):
        """Admit partial loaded runs, or reconcile an authoritative snapshot including explicit withdrawals."""
        if location != self.location:
            return False
        selected = tuple(runs)
        site = version(asdict(location))
        selected = self._original_runs(site, selected)
        destructive, revisions, run_revision = self.training.accept_runs(
            site,
            selected,
            (source.entity_id for source in self.configuration.sources)
            if self.configuration
            else (),
            authoritative=authoritative,
        )
        if not authoritative:
            admitted = {run.initialized_at: run for run in self.forecast_runs}
            admitted.update((run.initialized_at, run) for run in selected)
            selected = tuple(admitted[initialized] for initialized in sorted(admitted))
        return self._install_run_cohort(selected, destructive, revisions, run_revision)

    @staticmethod
    def _original_runs(site, selected):
        """Validate original run identities before accepting or persisting the cohort."""
        if any(not SolarRuntime._complete_original_run(site, run) for run in selected):
            raise ValueError("Invalid original solar forecast run cohort")
        if len({run.initialized_at for run in selected}) != len(selected):
            raise ValueError("Invalid original solar forecast run cohort")
        return tuple(run.as_original() for run in selected)

    @staticmethod
    def _complete_original_run(site, run):
        """Identify a complete original run for the configured location."""
        return (
            isinstance(run, ForecastWeatherRun)
            and run.location_version == site
            and len(run.hours) == FORECAST_RUN_RESPONSE_HOURS - 1
        )

    def _install_run_cohort(self, selected, destructive, revisions, run_revision):
        """Apply committed evidence to memory and revoke only superseded output."""
        destructive = (
            destructive
            or revisions != self.evidence_revisions
            or (
                self.run_evidence_revision is not None
                and run_revision != self.run_evidence_revision
            )
        )
        self.evidence_revisions, self.run_evidence_revision = revisions, run_revision
        if selected == self.forecast_runs and not destructive:
            return False
        incoming = {run.initialized_at: run.version for run in selected}
        if destructive or any(
            incoming.get(run.initialized_at) != run.version for run in self.forecast_runs
        ):
            self.forecast_cohort_revision += 1
            self.last_key = None
            self.forecast, self.candidate, self.calibrations = self.baseline, None, ()
            self.source_selection, self.learning = {}, {}
        self.forecast_runs = selected
        self.forecast_runs_revision += 1
        return True

    def weather_history_start(self):
        """Use oldest eligible meter metadata to schedule original weather imports."""
        if self.history_import.binding_documents is None:
            return min(
                (history.hours[0].start for history in self.histories.values()), default=None
            )
        if self.configuration is None:
            return None
        return min(
            (
                start
                for source in self.configuration.sources
                if (start := self.history_import.available_from(source.entity_id)) is not None
            ),
            default=None,
        )

    @staticmethod
    def _comparison_history_start(day):
        """Keep recent matched and replay outcomes for ordinary source comparison after fitting."""
        return day - timedelta(days=SOLAR_COMPARISON_HISTORY_DAYS)

    def _history_request(self, entity, now):
        """Request the weather-matched fitting window once and reuse recent hours after fitting."""
        version = self.configuration.version
        if self.history_import.binding_documents is None:
            return self.history_import.request(entity, version, now)
        day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        if self.released_history.get(entity) == day.date():
            return None
        start = self._fitting_history_start(entity, day)
        return self.history_import.request(entity, version, now, lookback_days=(day - start).days)

    def _fitting_history_start(self, entity, day):
        """Pin the available original weather span for a complete UTC input cycle."""
        current = self.fitting_windows.get(entity)
        if current and current[0] == day:
            return current[1]
        comparison = self._comparison_history_start(day)
        available_from = self.history_import.available_from(entity)
        if not available_from or not self.forecast_runs or not self.location or not self.weather:
            return comparison
        first_run = self.forecast_runs[0].initialized_at.replace(hour=0, minute=0, second=0)
        first_meter_day = available_from.replace(hour=0, minute=0, second=0, microsecond=0)
        start = min(comparison, max(first_meter_day, first_run))
        self.fitting_windows[entity] = day, start
        return start

    def _awaiting_fitting_history(self, now):
        """Prevent partial or released fitting inputs from replacing a usable archived model."""
        if self.history_import.binding_documents is None:
            return frozenset()
        day = now.astimezone(UTC).date()
        return frozenset(
            source.entity_id
            for source in self.configuration.sources
            if self.history_issues.get(source.entity_id) not in HARD_HISTORY_ISSUES
            and (
                self.released_history.get(source.entity_id) == day
                or self._history_request(source.entity_id, now) is not None
            )
        )

    def initial_history_progress(self, now):
        """Count production meters after their current fitting history is admitted."""
        sources = self.configuration.sources if self.configuration else ()
        day = now.astimezone(UTC).date()
        completed = sum(
            self.released_history.get(source.entity_id) == day
            or self.history_import.initial_source_complete(
                source.entity_id, lambda source=source: self._history_request(source.entity_id, now)
            )
            for source in sources
        )
        return completed, len(sources)

    def request(self, now):
        """Discover available months and resume one bounded source transfer at a time."""
        if self.configuration is None or self.store.issue:
            return None
        for source in self.configuration.sources:
            if now < self.history_retry_after.get(source.entity_id, now):
                continue
            pending = self._history_request(source.entity_id, now)
            if pending is not None:
                return pending
        return None

    def receive(self, ref, history, now, *, error=None, report=None):
        """Persist a source-bound annual transfer before installing a multi-year aggregate.

        Delayed replies cannot cross configuration changes. Recorder failures
        advance to other sources until their bounded retry. Identity changes
        retain the prior accepted cache and the original incoming evidence.
        Overlap conflicts and revised sums exclude affected endpoints from the
        replacement aggregate, removing it when no usable endpoints remain.
        Missing or changed accepted hours invalidate learned outputs.
        """
        pending = self.request(now)
        if pending is None or pending["version"] != ref:
            raise ValueError("Solar history request changed")
        entity = pending["entity_id"]
        if not error:
            try:
                result = self._commit_history_response(pending, report, now)
            except HistoryContinuityError:
                error = "history_continuity_unavailable"
            else:
                if result is not None:
                    self._install_history_response(entity, result)
        if error:
            self._record_history_failure(entity, error, now)
        self.ranges[entity] = pending["start"], pending["end"]

    def _commit_history_response(self, pending, report, now):
        """Commit retained meter hours and withdraw model evidence only for changed prior hours."""
        entity = pending["entity_id"]
        with self.history_import.transaction():
            accepted = self.history_import.receive(pending, report, now)
            if self._history_response_superseded(entity, now):
                return None
            cutoff = (
                datetime.fromisoformat(pending["window_start"])
                if "window_start" in pending
                else None
            )
            destructive = self._has_revised_history(self.histories.get(entity), accepted, cutoff)
            destructive = (
                self._remember_meter_evidence(pending, accepted, cutoff, now) or destructive
            )
            if destructive:
                self.training.invalidate((entity,))
            revisions = self._history_revisions()
        day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        return CommittedHistory(
            accepted,
            destructive,
            revisions,
            self._history_extends_comparison(cutoff, day),
        )

    def _history_response_superseded(self, entity, now):
        """Detect a configuration or request change that cancels install of a report."""
        return (
            self.history_import.binding_documents is not None
            and self._history_request(entity, now) is not None
        )

    def _has_revised_history(self, previous, accepted, cutoff):
        """Check whether accepted hours revise any retained measurement after the cutoff."""
        if not previous:
            return False
        fresh = {hour.start: hour.total_kwh for hour in accepted.hours} if accepted else {}
        return any(
            fresh.get(hour.start) != hour.total_kwh
            for hour in previous.hours
            if cutoff is None or hour.start >= cutoff
        )

    def _history_revisions(self):
        """Capture current evidence generations for every configured Recorder source."""
        return self.training.revisions(source.entity_id for source in self.configuration.sources)

    def _history_extends_comparison(self, cutoff, day):
        """Check whether a refreshed window reaches before the retained comparison period."""
        return cutoff is not None and cutoff < self._comparison_history_start(day) - timedelta(
            hours=1
        )

    def _remember_meter_evidence(self, pending, history, cutoff, now):
        """Check older completed measurements after their raw training rows have been released."""
        if self.history_import.binding_documents is None:
            return False
        entity = pending["entity_id"]
        end = (
            datetime.fromisoformat(pending["refresh_through"])
            if "refresh_through" in pending
            else now
        )
        return remember_hour_signatures(
            HourSignatureCapture(
                self.store.documents,
                entity,
                self.history_import.learning_starts.get(entity),
                history,
                cutoff,
                end,
            )
        )

    def _install_history_response(self, entity, committed):
        """Install the committed history and clear only this Recorder source's retry state."""
        self.evidence_revisions = committed.revisions
        if committed.destructive:
            self._withdraw_evidence_forecast()
        self.extended_history.discard(entity)
        if committed.accepted:
            self.histories[entity] = committed.accepted
            if committed.extended:
                self.extended_history.add(entity)
        else:
            self.histories.pop(entity, None)
        self.history_revision += 1
        self.history_issues.pop(entity, None)
        self.history_retry_after.pop(entity, None)

    def _record_history_failure(self, entity, error, now):
        """Keep a known continuity failure visible until that source can be read again."""
        previous = self.history_issues.get(entity)
        if previous in HARD_HISTORY_ISSUES and error not in HARD_HISTORY_ISSUES:
            error = previous
        if error in HARD_HISTORY_ISSUES and previous != error:
            self.history_revision += 1
            self._withdraw_evidence_forecast()
        self.history_issues[entity] = error
        self.history_retry_after[entity] = now + timedelta(minutes=HISTORY_RETRY_MINUTES)

    def _withdraw_evidence_forecast(self):
        """Fall back to the physical forecast after its learned evidence is superseded."""
        self.last_key = None
        self.forecast, self.candidate, self.calibrations = self.baseline, None, ()
        self.source_selection, self.learning = {}, {}

    def key(self, now):
        """Coalesce input/version changes and quarter boundaries without fitting on every HA poll."""
        return (
            (
                self.configuration.version,
                now.replace(
                    minute=now.minute // FINE_INTERVAL_MINUTES * FINE_INTERVAL_MINUTES,
                    second=0,
                    microsecond=0,
                ),
                self.location,
                now.astimezone(ZoneInfo(self.location.timezone)).date() if self.location else None,
                self.weather_revision,
                self.history_revision,
                self.ha_revision,
                tuple(
                    (entity, tuple(row.fresh(now) for row in providers))
                    for entity, providers in sorted(self.ha_predictions.items())
                ),
                self.forecast_cohort_revision,
                self.feedback_revision,
                self.forecast_runs_revision,
            )
            if self.configuration and not self.store.issue
            else None
        )

    def _weather_expired(self, now):
        """Check source receipt age or the full hourly coverage of a current weather run."""
        if not self.weather_service:
            return (
                self.weather_received_at is not None
                and now - self.weather_received_at > timedelta(hours=2)
            )
        try:
            initialized = datetime.fromisoformat(self.weather_service["initialized_at"])
            available = datetime.fromisoformat(self.weather_service["available_at"])
            expired = not initialized <= available <= now or now - initialized > timedelta(
                hours=MAX_LIVE_RUN_AGE_HOURS
            )
            origin = now.replace(minute=0, second=0, microsecond=0)
            present = {row.start for row in self.weather}
            return expired or any(
                origin + timedelta(hours=index) not in present
                for index in range(PLANNING_HORIZON_HOURS + 1)
            )
        except (TypeError, ValueError, KeyError):
            return True

    def job(self, now):
        """Capture an immutable worker job. Unchanged failures back off for five minutes."""
        if not self._configured_for_prediction():
            return None
        issue, expired = self._job_weather(now)
        if issue:
            self.issue = issue
            return None
        key = self.key(now)
        if key != self.last_key and self._reuse_forecast(key, now, expired):
            self.last_key = key
            self.forecast = replace(self.forecast, checked_at=now)
            self.issue = None
            return None
        if self._recent_run_evidence_fit(key, now):
            return None
        if key == self.last_key or self._waiting_to_retry(key, now):
            return None
        self.issue = "solar_forecast_updating"
        return self._capture_forecast_job(key, now, expired)

    def _configured_for_prediction(self):
        """Require an accepted configuration with at least one source."""
        return (
            self.configuration is not None and not self.store.issue and self.configuration.sources
        )

    def _waiting_to_retry(self, key, now):
        """Back off a repeated failure for the exact same input revision."""
        return key == self.failed_key and self.retry_after and now < self.retry_after

    def _capture_forecast_job(self, key, now, expired):
        """Freeze only in-memory inputs for the background worker."""
        return ForecastInputs(
            key=key,
            configuration=self.configuration,
            location=self.location,
            weather=() if expired else self.weather,
            history_rows=tuple(
                (entity, history)
                for entity, history in self.histories.items()
                if self.history_issues.get(entity) not in HARD_HISTORY_ISSUES
            ),
            now=now,
            ha_predictions=self.ha_predictions,
            forecast_runs=self.forecast_runs,
            weather_service=dict(self.weather_service),
            feedback=dict(self.feedback),
            evidence_revisions=dict(self.evidence_revisions),
            run_evidence_revision=self.run_evidence_revision,
            awaiting_history=self._awaiting_fitting_history(now),
        )

    def _job_weather(self, now):
        """Require live weather unless every configured source explicitly uses Home Assistant."""
        ha_only = all(
            source.forecast_source == ForecastSource.HOME_ASSISTANT
            for source in self.configuration.sources
        )
        if self.location is None or not self.weather and not ha_only:
            return "solar_weather_unavailable", False
        expired = self._weather_expired(now)
        return "solar_weather_expired" if expired and not ha_only else None, expired

    def _recent_run_evidence_fit(self, key, now):
        """Defer another fit when only the archived weather-run cohort has changed."""
        return bool(
            self.last_key
            and key[:-1] == self.last_key[:-1]
            and self.last_fit_at
            and now - self.last_fit_at < timedelta(seconds=MIN_HISTORY_MODEL_UPDATE_SECONDS)
        )

    def _reuse_forecast(self, key, now, weather_expired):
        """Reuse one immutable issue when only the planning quarter advanced."""
        forecast = self.forecast
        if forecast is None or not self._same_forecast_evidence(key):
            return False
        if weather_expired and forecast.weather_version != "none":
            return False
        if forecast.valid_until is not None and now >= forecast.valid_until:
            return False
        if self._training_retry_due(forecast, now):
            return False
        return self._covers_planning_window(forecast, now)

    def _same_forecast_evidence(self, key):
        """Allow the planning quarter to advance while requiring the same substantive evidence."""
        last_key = self.last_key
        return last_key is not None and key[:1] == last_key[:1] and key[2:] == last_key[2:]

    def _covers_planning_window(self, forecast, now):
        """Require full coverage from every selected source before reusing an issue."""
        grid = horizon(now)
        end = grid[-1][0] + timedelta(hours=grid[-1][1])
        ends = {
            row.source_id: row.start + timedelta(hours=row.duration_h) for row in forecast.energies
        }
        return all(ends.get(source.source_id, now) >= end for source in self.configuration.sources)

    def _training_retry_due(self, forecast, now):
        """Reopen an incomplete learning attempt at the next UTC validation day."""
        if now.astimezone(UTC).date() == forecast.freshness_at.astimezone(UTC).date():
            return False
        return any(
            (result.attempt_status or result.summary.status) in RETRYABLE_TRAINING
            for result in self.learning.values()
        )

    def _build_ha_only_forecast(self, configuration, location, now, ha_predictions):
        """Archive an explicit Home Assistant forecast when no weather fallback is available."""
        energies, issues = ha_energies(configuration, None, ha_predictions, now)
        if issues or len(energies) != len(configuration.sources):
            raise ValueError("HA solar forecast unavailable without weather fallback")
        forecast = SolarForecast(
            configuration.version,
            location,
            now,
            "none",
            limit_ac_production(
                configuration, tuple(row for rows in energies.values() for row in rows)
            ),
            model="ha-production-v1",
            quality="provider_estimate",
            valid_until=min(
                prediction.provider_refreshed_at + HA_REFRESH_MAX_AGE
                for source in configuration.sources
                for prediction in ha_predictions[source.entity_id]
            ),
        )
        statuses = {
            source.source_id: {
                "requested": source.forecast_source,
                "active": ForecastSource.HOME_ASSISTANT,
                "model": forecast.model,
                "mae_kwh": {},
                "complete_days": 0,
                "required_days": MIN_ACCURACY_DAYS,
                "policy": SOURCE_POLICY,
                "issue": None,
            }
            for source in configuration.sources
        }
        ha_references = {
            entity: [row.version for row in providers]
            for entity, providers in ha_predictions.items()
        }
        self.store.archive(
            "forecast",
            forecast.version,
            {
                "forecast": forecast_document(forecast),
                "source_selection": statuses,
                "ha_references": ha_references,
            },
        )
        self.store.archive(
            "quality-source-models",
            forecast.version,
            {source.source_id: forecast.model for source in configuration.sources},
        )
        self.store.archive(
            "source-choice",
            forecast.version,
            {
                "sources": statuses,
                "ha_references": ha_references,
            },
        )
        return forecast, statuses

    def build(self, job: ForecastInputs | tuple):
        """Compute forecast output from the captured worker job, without installing it."""
        if not isinstance(job, ForecastInputs):
            job = ForecastInputs(*job)
        if not job.weather:
            forecast, statuses = self._build_ha_only_forecast(
                job.configuration, job.location, job.now, job.ha_predictions
            )
            return job.key, forecast, (), None, None, statuses, {}, {}
        adapters = ForecastAdapters(_run_learned_prediction, distribution_version)
        builder = SolarForecastBuilder(
            self.store,
            self.weather_archive,
            self.learning_log,
            adapters,
            archive_meter_history=self.history_import.binding_documents is None,
        )
        learner = SolarCandidateLearning(
            self.store, self.training, self.learning_log, _run_learning_fit
        )
        try:
            return builder.build(job, learner.candidates)
        finally:
            if self.history_import.binding_documents is not None:
                clear_training_rows()

    def install(self, result, now):
        """Preserve every captured input guard except additive immutable forecast-history imports."""
        current_key = self.key(now)
        if current_key is None or result[0][:-1] != current_key[:-1]:
            return False
        (
            self.last_key,
            self.forecast,
            self.calibrations,
            self.candidate,
            self.baseline,
            self.source_selection,
            self.ha_issues,
            self.learning,
        ) = result
        self.failed_key, self.retry_after, self.issue = None, None, None
        self.last_fit_at = now
        if self.learning and self.extended_history:
            self._release_extended_history(now)
        return True

    def _release_extended_history(self, now):
        """Keep only recent comparison evidence after the worker publishes the fit."""
        fitted = {
            source.entity_id
            for source in self.configuration.sources
            if (result := self.learning.get(source.source_id)) is not None
            if (result.attempt_status or result.summary.status) not in RETRYABLE_TRAINING
        }
        day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        floor = self._comparison_history_start(day) - timedelta(hours=1)
        complete = fitted & self.extended_history - self._awaiting_fitting_history(now)
        for entity in complete:
            history = self.histories[entity]
            self.history_import.discard_hours(entity)
            hours = tuple(hour for hour in history.hours if hour.start >= floor)
            if hours:
                self.histories[entity] = replace(history, hours=hours)
            else:
                del self.histories[entity]
            self.released_history[entity] = now.astimezone(UTC).date()
            self.extended_history.remove(entity)

    def failed(self, job, now):
        """Return whether this failure received backoff, without changing newer-input diagnostics."""
        if job[0] == self.key(now):
            self.failed_key, self.retry_after = job[0], now + timedelta(minutes=MODEL_RETRY_MINUTES)
            self.issue = "solar_forecast_unusable"
            return True
        return False

    def active_model(self, source_id):
        """Name the actual per-source predictor, not a combined forecast's mixed calibration label."""
        return self.source_selection.get(source_id, {}).get(
            "model", self.baseline.model if self.baseline else None
        )

    def history_diagnostics(self):
        """Expose only actionable source and Recorder issues needed by Home Assistant."""
        return {
            "issue": self.issue,
            "history_issues": dict(self.history_issues),
        }

    def ha_history(self, now):
        """Expose requested history and curtailment feedback independently of forecast diagnostics."""
        return {
            **self.history_diagnostics(),
            "feedback_requests": self.feedback_requests(now),
            "request": self.request(now),
        }

    def document(self, now, *, series=False, include_learning=True):
        """Expose active prediction, per-source candidates and actionable status without recomputation."""
        sources = self.configuration.sources if self.configuration else ()
        models = {source.source_id: self.active_model(source.source_id) for source in sources}
        return {
            "configuration": configuration_document(self.configuration),
            **self.ha_history(now),
            "feedback_issues": dict(self.feedback_issues),
            "forecast": self._forecast_view(self.forecast, now, series),
            "candidate": self._forecast_view(self.candidate, now, series),
            "calibrations": self._calibration_view(),
            "calibration_status": self._calibration_statuses(sources),
            "learning": learning_document(self.learning) if include_learning else {},
            "source_selection": self.source_selection,
            "ha_issues": self.ha_issues,
            "source_models": models,
            "source_model_labels": {
                source_id: FORECAST_MODELS.get(model, model) for source_id, model in models.items()
            },
            "weather_service": dict(self.weather_service),
            "history_import": self.history_import.status(
                (source.entity_id for source in sources), self.histories
            ),
        }

    @staticmethod
    def _forecast_view(issue, now, series):
        """Include only the requested forecast window in the diagnostic view."""
        view = forecast_document(issue, series=False)
        if series and issue is not None:
            view["energies"] = [document(row) for row in forecast_window(issue.energies, now)]
        return view

    def _calibration_view(self):
        """Report retained shadow-model identities without reading their archives."""
        return [
            {
                "source_id": model.source_id,
                "trained_until": model.trained_until.isoformat(),
                "training_version": model.training_version,
                "status": "nonlinear_shadow",
            }
            for model in self.calibrations
        ]

    def _calibration_statuses(self, sources):
        """Report measured history and activation readiness independently for each source."""
        fitted = {candidate.source_id for candidate in self.calibrations}
        return {source.source_id: self._calibration_status(source, fitted) for source in sources}

    def _calibration_status(self, source, fitted):
        """Classify the next condition needed to activate a learned model."""
        if source.entity_id not in self.histories:
            return "history_required"
        if source.source_id not in fitted:
            return "insufficient_usable_history"
        if self.source_selection.get(source.source_id, {}).get("active") == ForecastSource.ML:
            return "active"
        return "waiting_for_accuracy_evidence"


def learning_document(learning):
    """Summarize model evidence without traversing archived diagnostic interval series."""
    return {
        source_id: {
            **{
                key: value
                for key, value in document(
                    replace(row.summary, excluded_periods=(), diagnostic_periods=())
                ).items()
                if key not in ("excluded_periods", "diagnostic_periods")
            },
            "candidate_model": row.model.schema if row.model else None,
            "audit_reference": row.archive_reference,
        }
        for source_id, row in learning.items()
    }
