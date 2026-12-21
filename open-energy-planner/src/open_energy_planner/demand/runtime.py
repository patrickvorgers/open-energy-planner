"""Cached demand orchestration. Expensive training runs only in an app-owned background executor."""

import logging
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from open_energy_planner.demand.calculation.model import DemandForecast, digest, horizon
from open_energy_planner.forecast_selection.device_history import REPLAY_METER_HISTORY_DAYS
from open_energy_planner.history.importer import HistoryImport
from open_energy_planner.history.storage import HistoryArchive

from ..planning_policy import FINE_INTERVAL_MINUTES
from .basis import forecast_usable
from .build import DemandBuild, DemandWork
from .evaluation import DecisionComparison
from .wire import configuration_document, forecast_document

HISTORY_RETRY_MINUTES = 15
MODEL_RETRY_MINUTES = 5
_LOGGER = logging.getLogger(__name__)


class DemandRuntime:
    """Own configured demand inputs and cached predictions without fetching HA or weather itself."""

    def __init__(self, store, *, scorer=None, plans=None, live_history=False):
        """Restore configuration. Never restore stale predictions as live evidence after restart."""
        self.store, self.scorer, self.plans = store, scorer, plans
        self.configuration = store.current
        self.histories, self.data_versions = {}, {}
        self.pending_histories = {}
        self.temperatures = ()
        self.weather_version = "none"
        self.live_temperatures = ()
        self.live_weather_version = None
        self.live_weather_until = None
        self.forecast = self.candidate = self.baseline = None
        self.learned_preferred = False
        self.candidate_features = "time"
        self.last_key = None
        self.failed_key, self.retry_after = None, None
        self.issue = store.issue
        self.model_status = "waiting_for_configuration"
        self.history_issues = {}
        self.history_quality = None
        self.comparison = None
        self.daily_selection = None
        from open_energy_planner.appliances.forecasting import ConsumerForecasts

        self.history_import = HistoryImport(
            HistoryArchive(store.documents),
            live=live_history,
            protect_projection=True,
        )
        self.history_retry_after = {}
        self.released_history_day = None
        self.pending_histories = self.history_import.restore(
            self.configuration.entities if self.configuration else ()
        )
        self.histories = self._restore_cohort()
        self.history_issues.update(self.history_import.issues)
        self.data_versions = {
            entity: digest(asdict(history)) for entity, history in self.histories.items()
        }
        self.consumers = ConsumerForecasts(store.documents, live_history=live_history)
        self.weather_location = None
        self.original_weather_runs = ()
        self.original_weather_revision = 0
        self.replay_revision = 0
        self._replay_evidence = None

    def save_configuration(self, configuration):
        """Persist then restore settings while the caller holds the application lock."""
        self.store.save(configuration)
        self.store.issue = "demand_configuration_unreadable"
        self.restore_committed_configuration()

    def restore_committed_configuration(self):
        """Restore the saved definition before admitting new forecasting work."""
        self.configure(self.store.current)
        self.store.issue = None

    def configure(self, configuration):
        """Invalidate incompatible observations/models after a persisted measurement-definition change."""
        self.configuration = configuration
        if self.history_import.binding_documents is not None:
            self.history_import.retain_sources(
                configuration.entities,
                ("household-history-cohort-" + configuration.version + ".json",),
            )
        self.pending_histories = self.history_import.restore(configuration.entities)
        self.history_issues = {
            entity: self.history_import.issues[entity]
            for entity in configuration.entities
            if entity in self.history_import.issues
        }
        self.histories = self._restore_cohort()
        self.data_versions = {
            entity: digest(asdict(history)) for entity, history in self.histories.items()
        }
        self.history_retry_after = {}
        self.released_history_day = None
        self.forecast = self.candidate = self.baseline = self.last_key = None
        self.learned_preferred = False
        self.candidate_features = "time"
        self.failed_key, self.retry_after = None, None
        self.history_quality = None
        self.comparison = None
        self.daily_selection = None
        self.issue = None
        self.model_status = "waiting_for_refresh"

    def _restore_cohort(self):
        """Restore the accepted household cohort for this measurement definition."""
        if self.configuration is None:
            return {}
        try:
            return _restore_history(
                self.history_import.store.documents,
                self.history_import,
                self.configuration,
                self.pending_histories,
            )
        except (OSError, ValueError, TypeError, KeyError):
            self.history_issues["household"] = "history_cache_unreadable"
            return {}

    def key(self, now):
        """Coalesce quarter boundaries and input-version changes without training on each sensor poll."""
        if self.configuration is None or self.store.issue:
            return None
        quarter = now.replace(
            minute=(now.minute // FINE_INTERVAL_MINUTES) * FINE_INTERVAL_MINUTES,
            second=0,
            microsecond=0,
        )
        return (
            self.configuration.version,
            quarter,
            now.astimezone(ZoneInfo(self.configuration.timezone)).date(),
            tuple(sorted(self.data_versions.items())),
            self.weather_version,
            self.live_weather_ref(now),
            self.learned_preferred,
            self.consumers.key(),
            self._blocked_retained_sources(),
            self.weather_location,
            self.original_weather_revision,
            self.replay_revision,
        )

    def initial_history_progress(self, now):
        """Count meters with complete initial discovery and accepted history."""
        entities = self.configuration.entities if self.configuration else ()
        day = now.astimezone(UTC).date()
        completed = sum(
            self.released_history_day == day
            or self.history_import.initial_source_complete(
                entity,
                lambda entity=entity: self.history_import.request(
                    entity, self.configuration.version, now
                ),
            )
            for entity in entities
        )
        return completed, len(entities)

    def request(self, now):
        """Discover all available years and resume one bounded source-bound transfer at a time."""
        if self.configuration is None or self.store.issue:
            return None
        if self.released_history_day == now.astimezone(UTC).date():
            return None
        for entity in self.configuration.entities:
            if entity in self.history_retry_after and now < self.history_retry_after[entity]:
                continue
            pending = self.history_import.request(entity, self.configuration.version, now)
            if pending is not None:
                return pending
        return None

    def receive(self, request, report, now):
        """Persist an admitted chunk and install only a complete current household source cohort."""
        pending = self.request(now)
        if pending is None or request != pending["version"] or report is None:
            raise ValueError("Demand history request changed")
        entities = self.configuration.entities
        pending_histories, complete = self._commit_history_report(pending, report, now, entities)
        self.pending_histories = pending_histories
        entity = pending["entity_id"]
        self.history_issues.pop(entity, None)
        self.history_retry_after.pop(entity, None)
        if complete:
            self.released_history_day = None
            self.histories = (
                {entity: pending_histories[entity] for entity in entities}
                if all(entity in pending_histories for entity in entities)
                else {}
            )
            if not self.histories:
                self.forecast = self.candidate = self.baseline = None
            self.data_versions = {
                entity: digest(asdict(item)) for entity, item in self.histories.items()
            }
            self.history_quality = None

    def _commit_history_report(self, pending, report, now, entities):
        """Commit the source checkpoint and any complete household cohort in one transaction."""
        pending_histories = self.pending_histories.copy()
        with self.history_import.transaction():
            accepted = self.history_import.receive(pending, report, now)
            entity = pending["entity_id"]
            if accepted is not None:
                pending_histories[entity] = accepted
            else:
                pending_histories.pop(entity, None)
            usable = all(entity in pending_histories for entity in entities)
            complete = (usable or self.history_import.binding_documents is not None) and (
                _all_checkpoints_current(self.history_import, self.configuration, now)
            )
            if complete:
                self._publish_history_cohort(entities, usable)
        return pending_histories, complete

    def _publish_history_cohort(self, entities, usable):
        """Replace accepted evidence or withdraw it after a complete empty refresh."""
        documents = self.history_import.store.documents
        pointer = "household-history-cohort-" + self.configuration.version + ".json"
        if usable:
            documents.write(pointer, self.history_import.checkpoint(entities))
        else:
            documents.delete(pointer)

    def history_failed(self, pending, error, now):
        """Retain accepted evidence while a failed meter backs off and independent meters proceed."""
        if self.request(now) != pending:
            raise ValueError("Demand history request changed")
        entity = pending["entity_id"]
        if error == "unsupported_statistics":
            self.history_import.set_projection_blocked(entity)
        if entity in self.history_import.projection_blocked and entity not in self.histories:
            self.forecast = self.candidate = self.baseline = None
        self.history_issues[entity] = error
        self.history_retry_after[entity] = now + timedelta(minutes=HISTORY_RETRY_MINUTES)

    def weather(self, temperatures):
        """Install typed weather. Source receipt/version interpretation stays in the weather adapter."""
        previous = {row.start: row for row in self.temperatures}
        self.temperatures = tuple(
            previous[row.start]
            if row.start in previous and previous[row.start].celsius == row.celsius
            else row
            for row in temperatures
        )
        self.weather_version = digest([(row.start, row.celsius) for row in self.temperatures])

    def set_weather_location(self, location):
        """Revoke old-site predictions before planning accepts observations from a new site."""
        if self.weather_location is not None and self.weather_location != location:
            self.weather(())
            self.set_original_weather_runs(())
            self.set_live_weather((), None, None)
            self.forecast = self.candidate = self.baseline = self.last_key = None
            self.consumers.result = None
        self.weather_location = location

    def set_original_weather_runs(self, runs, now=None):
        """Publish the new immutable shared cohort for historical device evaluation."""
        from open_energy_planner.forecast_selection.device_history import replay_days

        received = tuple(runs)
        if received == self.original_weather_runs:
            return
        if self.configuration:
            now = now or datetime.now(UTC)
            timezone = self.configuration.timezone
            if replay_days(now, timezone, received) != replay_days(
                now, timezone, self.original_weather_runs
            ):
                self.original_weather_revision += 1
        self.original_weather_runs = received

    def set_live_weather(self, temperatures, version, valid_until):
        """Use the exact shared weather reference and its provider validity deadline."""
        self.live_temperatures = temperatures
        self.live_weather_version = version
        self.live_weather_until = valid_until

    def live_weather_ref(self, now):
        """Expose the shared run while its provider validity still covers now."""
        return (
            self.live_weather_version
            if self.live_weather_until and now < self.live_weather_until
            else None
        )

    def job(self, now):
        """Capture immutable worker inputs under the app lock, or skip an unchanged cached quarter."""
        key = self.key(now)
        if key is None or key == self.last_key:
            return None
        if self.reuse_forecast(key, now):
            self._check_cached_forecast(key, now)
            return None
        if key == self.failed_key and self.retry_after and now < self.retry_after:
            return None
        return self._capture_work(key, now)

    def _check_cached_forecast(self, key, now):
        """Advance the check time without changing the original forecast issue."""
        weather_reference = self.live_weather_ref(now)
        self.last_key = key
        self.forecast = replace(
            self.forecast,
            checked_at=now,
            weather_valid_until=(
                self.live_weather_until
                if self.forecast.weather_version == weather_reference
                else self.forecast.weather_valid_until
            ),
        )
        self.consumers.mark_checked(now, weather_reference, self.live_weather_until)

    def _capture_work(self, key, now):
        """Bind all model inputs to the quarter, weather and replay versions being built."""
        binding = self.replay_binding()
        replay = self._replay_evidence
        return DemandWork(
            key,
            self.configuration,
            tuple(self.histories.values()),
            self.temperatures_for(now),
            now,
            self.learned_preferred,
            self.consumers.inputs(),
            self.candidate_features,
            self.live_weather_ref(now),
            self.live_weather_until,
            self.original_weather_runs,
            replay[1] if replay and replay[0] == binding else {},
            binding,
            self._recorder_model_version(),
            self.released_history_day is not None,
            self._blocked_retained_sources(),
        )

    def _blocked_retained_sources(self):
        """Stop restoring models whose stored Recorder source no longer matches."""
        if self.history_import.binding_documents is None:
            return None
        errors = self.history_issues | self.consumers.failures
        blocked = {
            entity
            for entity, issue in errors.items()
            if issue
            in {
                "history_cache_unreadable",
                "history_continuity_unavailable",
                "unsupported_statistics",
            }
        }
        if "household" in blocked:
            blocked.update(self.configuration.entities)
        return frozenset(
            blocked
            | self.history_import.projection_blocked
            | self.consumers.history_import.projection_blocked
        )

    def _recorder_model_version(self):
        """Use only accepted Recorder evidence to identify a live fit generation."""
        if self.history_import.binding_documents is None:
            return None
        return digest(sorted(self.data_versions.items()))

    def replay_binding(self):
        """Bind scores to the current household, device membership and weather site."""
        return (
            self.configuration.version if self.configuration else None,
            self.consumers.version,
            self.weather_location,
        )

    def install_replays(self, binding, evidence):
        """Make newly scored dates available to the next regular live prediction."""
        if binding == self.replay_binding() and self._replay_evidence != (binding, evidence):
            self._replay_evidence = binding, evidence
            self.replay_revision += 1

    def evaluate_replays(self, binding, jobs, timezone, stop):
        """Evaluate a single historical batch without claiming the live prediction worker."""
        from open_energy_planner.core.calendar import day_window
        from open_energy_planner.forecast_quality.daily import controlled_consumers

        control_cache = {}
        results = {}

        def controlled(day):
            """Share each read-only historical control query across devices in this batch."""
            if self.plans is None:
                return ()
            if day not in control_cache:
                start, end = day_window(day.isoformat(), timezone)
                control_cache[day] = controlled_consumers(self.plans, start, end)
            return control_cache[day]

        for family, learner, evaluate in jobs:
            if stop.is_set():
                break
            try:
                results[family] = evaluate(
                    controlled=lambda day, learner=learner: learner in controlled(day),
                    stopping=stop.is_set,
                )
            except (OSError, ValueError, TypeError, KeyError):
                _LOGGER.warning("Device replay evidence unavailable. Live forecasts remain usable.")
        return binding, results

    def reuse_forecast(self, key, now):
        """Advance the live quarter only when the installed issue still covers the full horizon."""
        previous = self.last_key
        return (
            self.scorer is None
            and previous is not None
            and (key[0], key[2:]) == (previous[0], previous[2:])
            and forecast_usable(self.configuration, self.forecast, now)
            and _covers_horizon(self.forecast, now)
        )

    def temperatures_for(self, now):
        """Join historical and live evidence while preserving each hour's knowledge time."""
        hours = {row.start: row for row in self.temperatures}
        if self.live_weather_ref(now):
            current_hour = now.replace(minute=0, second=0, microsecond=0)
            hours.update(
                (row.start, row) for row in self.live_temperatures if row.start >= current_hour
            )
        return tuple(hours[stamp] for stamp in sorted(hours))

    def failed(self, key, now):
        """Back off a current failed archive/training job. Never attach an old failure to new inputs."""
        current = self.key(now)
        if current is None or key[:-2] != current[:-2]:
            return False
        self.failed_key, self.retry_after = key, now + timedelta(minutes=MODEL_RETRY_MINUTES)
        self.issue = "demand_forecast_update_failed"
        return True

    def control_days(self, now, historical_days=()):
        """Reuse committed publication history instead of maintaining a second intervention archive.

        Reads the current configuration timezone and selected consumers. The
        publication-history owner reads each contiguous group of requested
        lookback days together. This method does not write history.

        Args:
            now: Aware time used to identify completed local days.

        Returns:
            A mapping from controlled consumer entity IDs to lists of local
            YYYY-MM-DD dates. If no plan repository is configured, returns an
            empty mapping.

        Failure Behavior:
            OSError, ValueError, KeyError or TypeError during history lookup
            returns ['*'] for each currently selected consumer, or 'household'
            when none is selected. Daily selection then excludes all days and
            cannot promote a learned model from unavailable control evidence.
        """
        from zoneinfo import ZoneInfo

        from open_energy_planner.forecast_quality.daily import controlled_consumer_days
        from open_energy_planner.forecast_selection.calculation.accuracy import (
            MAX_ACCURACY_LOOKBACK_DAYS,
        )

        if self.plans is None:
            return {}
        timezone = self.configuration.timezone
        today = now.astimezone(ZoneInfo(timezone)).date()
        try:
            days = set(historical_days) | {
                today - timedelta(days=offset)
                for offset in range(1, MAX_ACCURACY_LOOKBACK_DAYS + 1)
            }
            return controlled_consumer_days(self.plans, sorted(days), timezone)
        except (OSError, ValueError, KeyError, TypeError):
            return {row["entity_id"]: ["*"] for row in self.consumers.selected} or {
                "household": ["*"]
            }

    def build(self, job, replay_jobs=None):
        """Fit, project and retain forecasts for the captured work off the application loop."""
        return DemandBuild(DemandWork(*job), self.store, self.scorer).run(
            self.control_days, replay_jobs
        )

    def install(self, result, now):
        """Reject a worker result superseded by configuration, history, weather or a quarter boundary."""
        (
            key,
            forecast,
            candidate,
            status,
            issue,
            comparison,
            baseline_forecast,
            features,
            consumer_result,
            history_quality,
            daily_selection,
            *fit_report,
        ) = result
        if self._install_superseded(key, now):
            return False
        self.last_key, self.forecast, self.candidate = key, forecast, candidate
        self.failed_key, self.retry_after = None, None
        self.model_status, self.issue = status, issue
        self.comparison = comparison
        self.daily_selection = daily_selection
        self.baseline = baseline_forecast
        self._apply_candidate_features(features)
        self.consumers.result = consumer_result
        self.consumers.mark_checked(now, self.live_weather_ref(now), self.live_weather_until)
        self._log_history_quality(history_quality)
        self._release_after_install(now, fit_report)
        return True

    def _install_superseded(self, key, now):
        """Reject a result from changed inputs or an earlier quarter while allowing replay work."""
        # New replay evidence schedules the next build without rejecting the current forecast.
        current = self.key(now)
        return current is None or key[:-2] != current[:-2]

    def _apply_candidate_features(self, features):
        """Reset the learned preference only when weather feature availability changes."""
        if features != self.candidate_features and (
            ":weather:" in features or ":weather:" in self.candidate_features
        ):
            self.learned_preferred = False
        self.candidate_features = features

    def _log_history_quality(self, history_quality):
        """Record usable training history without logging empty quality evidence."""
        quality_changed = self.history_quality != history_quality
        self.history_quality = history_quality
        if history_quality["usable_hours"] > 0:
            _LOGGER.log(
                logging.INFO if quality_changed else logging.DEBUG,
                "Household energy training history assessed. Recorder data is unchanged.",
            )

    def _release_after_install(self, now, fit_report):
        """Release fitted raw history only when imports are active and a fit completed."""
        if self.history_import.binding_documents is not None and fit_report:
            self._release_fitted_history(now, fit_report[0])

    def _release_fitted_history(self, now, completed):
        """Keep replay inputs and release the older raw rows used by the accepted fit."""
        day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        if self._residual_retry_pending(completed, day):
            return
        floor = day - timedelta(days=REPLAY_METER_HISTORY_DAYS, hours=1)
        if self._household_history_release_ready(completed, now):
            self._release_household_history(floor, day)
        self.consumers.release_fitted_history(self.configuration.version, now, floor, completed)

    def _residual_retry_pending(self, completed, day):
        """Keep raw rows while a selected residual component still awaits its own retry."""
        return (
            self.consumers.selected
            and "residual" not in completed
            and self.released_history_day != day.date()
        )

    def _household_history_release_ready(self, completed, now):
        """Check whether the accepted household fit can release its raw rows once."""
        return (
            "household" in completed
            and self.released_history_day is None
            and _all_checkpoints_current(self.history_import, self.configuration, now)
        )

    def _release_household_history(self, floor, day):
        """Trim household history before the replay floor and update the pending cohort."""
        pointer = "household-history-cohort-" + self.configuration.version + ".json"
        trimmed = {
            entity: self.history_import.release_before(history, floor, pointer)
            for entity, history in self.histories.items()
        }
        if trimmed != self.histories:
            self.released_history_day = day.date()
            self.histories = {
                entity: history for entity, history in trimmed.items() if history.hours
            }
            self.pending_histories = self.histories.copy()

    def select_learned(self, enabled):
        """Apply a validated family preference on the next archived forecast worker result."""
        if self.daily_selection is not None or self.consumers.selected:
            self.learned_preferred = False
            return
        enabled = bool(enabled)
        if self.learned_preferred != enabled and self.baseline is not None:
            self.forecast = self.baseline
        self.learned_preferred = enabled

    def history_diagnostics(self):
        """Expose only actionable source and training issues needed by Home Assistant."""
        issue = self.issue or self.store.issue
        return {
            "configuration": configuration_document(self.configuration)
            if issue == "demand_boundary_inconsistent"
            else None,
            "issue": issue,
            "history_issues": dict(self.history_issues),
        }

    def ha_history(self, now):
        """Expose requested historical data and actionable issues without projecting forecasts."""
        return {
            **self.history_diagnostics(),
            "request": self.request(now) or self.consumers.request(self.configuration, now),
        }

    def capture_document(self, now, *, include_consumer_request=False):
        """Capture history requests on their owner and defer forecast projection."""
        pending = self.request(now)
        if include_consumer_request and pending is None:
            pending = self.consumers.request(self.configuration, now)
        return partial(
            _DemandIssue(self.forecast, self.candidate, self.comparison).document,
            now,
            {
                "configuration": configuration_document(self.configuration),
                "ridge_status": self.model_status,
                "issue": self.issue or self.store.issue,
                "history_issues": self.history_issues.copy(),
                "history_quality": self.history_quality,
                "model_selection": self.daily_selection,
                "request": pending,
            },
        )

    def document(self, now):
        """Expose current model, quality and requested history without inventing measurements."""
        return self.capture_document(now)()


def _restore_history(documents, history_import, configuration, pending):
    """Use a persisted cohort or atomically activate a complete current checkpoint."""
    entities = configuration.entities
    pointer = "household-history-cohort-" + configuration.version + ".json"
    if documents.exists(pointer):
        return _read_history_cohort(history_import, documents.read(pointer), entities)
    if not entities or not all(entity in pending for entity in entities):
        return {}
    now = datetime.now(UTC)
    with history_import.transaction():
        if not _all_checkpoints_current(history_import, configuration, now):
            return {}
        documents.write(pointer, history_import.checkpoint(entities))
    return {entity: pending[entity] for entity in entities}


def _read_history_cohort(history_import, references, entities):
    """Verify cohort membership before and after restoring its source slices."""
    if set(references) != set(entities):
        raise ValueError("Invalid household history cohort")
    histories = history_import.restore_checkpoint(references)
    if set(histories) != set(entities):
        raise ValueError("Incomplete household history cohort")
    return histories


def _all_checkpoints_current(history_import, configuration, now):
    """Verify each member has completed its current bounded history request."""
    return all(
        entity not in history_import.issues
        and history_import.request(entity, configuration.version, now) is None
        for entity in configuration.entities
    )


def _covers_horizon(forecast, now):
    """Check that the original issue reaches both ends of the refreshed forecast grid."""
    if not forecast.steps:
        return False
    grid = horizon(now)
    end = grid[-1][0] + timedelta(hours=grid[-1][1])
    last = forecast.steps[-1]
    return forecast.steps[0].start <= grid[0][0] and (
        last.start + timedelta(hours=last.duration_h) >= end
    )


@dataclass(frozen=True)
class _DemandIssue:
    """Capture immutable model results for the deferred status response."""

    forecast: DemandForecast | None
    candidate: DemandForecast | None
    comparison: DecisionComparison | None

    def document(self, now, status):
        """Project the captured demand issues into the visible planning window."""
        comparison = self.comparison
        return {
            **status,
            "forecast": forecast_document(self.forecast, now=now),
            "candidate": forecast_document(self.candidate, now=now),
            "decision_comparison": {
                **asdict(comparison),
                "windows": [stamp.isoformat() for stamp in comparison.windows],
                "improved": comparison.improved,
            }
            if comparison
            else None,
        }
