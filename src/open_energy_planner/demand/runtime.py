"""Cached demand orchestration. Expensive training runs only in an app-owned background executor."""

import logging
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from open_energy_planner.demand.calculation.forecasting import live_forecast_grid, predict
from open_energy_planner.demand.calculation.model import digest, horizon
from open_energy_planner.history.importer import HistoryImport
from open_energy_planner.history.storage import HistoryArchive

from ..planning_policy import FINE_INTERVAL_MINUTES
from .basis import forecast_usable
from .evaluation import compare, evaluation_cutoffs
from .reconstruction import DemandReconstructor
from .training import daily_models
from .wire import configuration_document, forecast_document

HISTORY_RETRY_MINUTES = 15
MODEL_RETRY_MINUTES = 5
_LOGGER = logging.getLogger(__name__)


class DemandRuntime:
    """Own configured demand inputs and cached predictions without fetching HA or weather itself."""

    def __init__(self, store, *, scorer=None, plans=None):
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

        self.history_import = HistoryImport(HistoryArchive(store.documents))
        self.history_retry_after = {}
        self.pending_histories = self.history_import.restore(
            self.configuration.entities if self.configuration else ()
        )
        self.histories = self._restore_cohort()
        self.history_issues.update(self.history_import.issues)
        self.data_versions = {
            entity: digest(asdict(history)) for entity, history in self.histories.items()
        }
        self.consumers = ConsumerForecasts(store.documents)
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
        """Restore accepted evidence or activate fully current source checkpoints for this definition."""
        if self.configuration is None:
            return {}
        pointer = "household-history-cohort-" + self.configuration.version + ".json"
        try:
            entities = self.configuration.entities
            if self.store.documents.exists(pointer):
                references = self.store.documents.read(pointer)
                if set(references) != set(entities):
                    raise ValueError("Invalid household history cohort")
                histories = self.history_import.restore_checkpoint(references)
                if set(histories) != set(entities):
                    raise ValueError("Incomplete household history cohort")
                return histories
            if not entities or not all(entity in self.pending_histories for entity in entities):
                return {}
            now = datetime.now(UTC)
            with self.history_import.transaction():
                if any(
                    entity in self.history_import.issues
                    or self.history_import.request(entity, self.configuration.version, now)
                    is not None
                    for entity in entities
                ):
                    return {}
                self.store.documents.write(pointer, self.history_import.checkpoint(entities))
            return {entity: self.pending_histories[entity] for entity in entities}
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
            self.weather_location,
            self.original_weather_revision,
            self.replay_revision,
        )

    def request(self, now):
        """Discover all available years and resume one bounded source-bound transfer at a time."""
        if self.configuration is None or self.store.issue:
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
            self.histories = {entity: pending_histories[entity] for entity in entities}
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
            complete = all(entity in pending_histories for entity in entities) and all(
                self.history_import.request(entity, self.configuration.version, now) is None
                and entity not in self.history_import.issues
                for entity in entities
            )
            if complete:
                self.store.documents.write(
                    "household-history-cohort-" + self.configuration.version + ".json",
                    self.history_import.checkpoint(entities),
                )
        return pending_histories, complete

    def history_failed(self, pending, error, now):
        """Retain accepted evidence while a failed meter backs off and independent meters proceed."""
        if self.request(now) != pending:
            raise ValueError("Demand history request changed")
        self.history_issues[pending["entity_id"]] = error
        self.history_retry_after[pending["entity_id"]] = now + timedelta(
            minutes=HISTORY_RETRY_MINUTES
        )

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
            self.last_key = key
            self.forecast = replace(
                self.forecast,
                checked_at=now,
                weather_valid_until=(
                    self.live_weather_until
                    if self.forecast.weather_version == self.live_weather_ref(now)
                    else self.forecast.weather_valid_until
                ),
            )
            self.consumers.mark_checked(now, self.live_weather_ref(now), self.live_weather_until)
            return None
        if key == self.failed_key and self.retry_after and now < self.retry_after:
            return None
        return (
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
            self._replay_evidence[1]
            if self._replay_evidence and self._replay_evidence[0] == self.replay_binding()
            else {},
            self.replay_binding(),
        )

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
        previous, forecast = self.last_key, self.forecast
        if (
            previous is None
            or self.scorer is not None
            or key[0] != previous[0]
            or key[2:] != previous[2:]
            or not forecast_usable(self.configuration, forecast, now)
            or not forecast.steps
        ):
            return False
        grid = horizon(now)
        end = grid[-1][0] + timedelta(hours=grid[-1][1])
        return forecast.steps[0].start <= grid[0][0] and (
            forecast.steps[-1].start + timedelta(hours=forecast.steps[-1].duration_h) >= end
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
        publication-history owner receives one bounded local-day query per
        lookback day on each build. This method does not write history.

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

        from open_energy_planner.core.calendar import day_window
        from open_energy_planner.forecast_quality.daily import controlled_consumers
        from open_energy_planner.forecast_selection.calculation.accuracy import (
            MAX_ACCURACY_LOOKBACK_DAYS,
        )

        if self.plans is None:
            return {}
        result = {}
        today = now.astimezone(ZoneInfo(self.configuration.timezone)).date()
        try:
            days = set(historical_days) | {
                today - timedelta(days=offset)
                for offset in range(1, MAX_ACCURACY_LOOKBACK_DAYS + 1)
            }
            for day in sorted(days):
                start, end = day_window(day.isoformat(), self.configuration.timezone)
                for entity in controlled_consumers(self.plans, start, end):
                    result.setdefault(entity, []).append(day.isoformat())
        except (OSError, ValueError, KeyError, TypeError):
            return {row["entity_id"]: ["*"] for row in self.consumers.selected} or {
                "household": ["*"]
            }
        return result

    def build(self, job, replay_jobs=None):
        """Train and archive forecasts off-loop using independently retained daily accuracy.

        Measurement separation is active independently of learned-model admission.
        Each component retains its baseline until daily accuracy admits another
        model. Unavailable components remain inside the household remainder.
        Preserve original whole-house and component forecasts and parameters.

        Returns:
            Eleven values: key, forecast, candidate, status, issue, comparison,
            baseline forecast, feature family, consumer result, history quality
            and daily selection. The injected scorer remains a research seam.
        """
        (
            key,
            configuration,
            histories,
            temperatures,
            now,
            learned_preferred,
            consumers,
            _previous_features,
            weather_reference,
            weather_until,
            original_weather_runs,
            replay_evidence,
            _replay_binding,
        ) = job
        grid = live_forecast_grid(now, temperatures) if weather_reference else None
        projection = {"grid": grid, "weather_version": weather_reference}
        reconstruction, known_weather, fitted = self._fit_household(
            configuration, histories, temperatures, now
        )
        samples, baseline = reconstruction.samples, fitted["baseline"]
        project = partial(
            predict, configuration, samples, now, temperatures=known_weather, **projection
        )
        issue = "demand_boundary_inconsistent" if reconstruction.notification_required else None
        daily_selection = None
        selected, ridge, candidate, status, comparison = self._compare_ridge_candidate(
            fitted, configuration, samples, temperatures, project, learned_preferred
        )
        baseline_forecast = project(baseline)
        composite, consumer_result, controlled_days = self._consumer_forecasts(
            configuration,
            histories,
            known_weather,
            now,
            consumers,
            original_weather_runs,
            replay_jobs,
            replay_evidence,
            projection,
        )
        consumer_features = _consumer_feature_family(consumers[0], consumer_result)
        if consumers[1]:
            candidate = composite
            # Selection validates the complete composition against the incumbent,
            # not each component's in-sample error in isolation.
            status = consumer_result["status"]
            # Separation is an accounting boundary, not a reward for ML. Each
            # component independently retains its baseline until daily proof.
            forecast = composite or baseline_forecast
        else:
            forecast, status, daily_selection = self._household_forecast(
                configuration,
                samples,
                now,
                known_weather,
                baseline,
                selected,
                status,
                controlled_days,
                projection,
            )
        if weather_reference and forecast.weather_version == weather_reference:
            forecast = replace(forecast, weather_valid_until=weather_until)
        self._archive_forecasts(
            forecast,
            baseline_forecast,
            candidate,
            composite,
            consumer_result,
            separated=bool(consumers[1]),
        )
        return (
            key,
            forecast,
            candidate,
            status,
            issue,
            comparison,
            baseline_forecast,
            consumer_features
            if consumers[1]
            else "temperature"
            if ridge and ridge.temperature_enabled
            else "time",
            consumer_result,
            reconstruction.document(),
            daily_selection,
        )

    def _fit_household(self, configuration, histories, temperatures, now):
        """Reconstruct eligible samples and fit against the weather known at issue time."""
        reconstruction = DemandReconstructor().analyze(configuration, histories, before=now)
        known_weather = tuple(
            temperature for temperature in temperatures if temperature.known_at <= now
        )
        fitted = daily_models(
            self.store.documents,
            configuration,
            reconstruction.samples,
            now,
            temperatures=known_weather,
            weather_sensitive=True,
            include_weather=False,
        )
        return reconstruction, known_weather, fitted

    def _compare_ridge_candidate(
        self, fitted, configuration, samples, temperatures, project, learned_preferred
    ):
        """Project the ridge candidate and choose a model using available decision evidence.

        Return the selected model, original ridge model, candidate forecast,
        status and optional research comparison. The injected scorer can change
        the selection when its comparison uses the same temperature features.
        """
        baseline = fitted["baseline"]
        selected, ridge, candidate, comparison = baseline, None, None, None
        status = "insufficient_training_history"
        try:
            ridge = fitted.get("ridge")
            if ridge is None:
                raise ValueError("Demand model needs more completed training history")
            candidate = project(ridge)
            status = "shadow_waiting_for_decision_evidence"
            if learned_preferred:
                selected, status = ridge, "active"
            if self.scorer is not None and samples:
                last = samples[-1].start + timedelta(hours=1)
                cutoffs = evaluation_cutoffs(last)
                comparison = compare(
                    configuration, samples, cutoffs, self.scorer, temperatures=temperatures
                )
                if (
                    comparison.improved
                    and comparison.temperature_enabled == ridge.temperature_enabled
                ):
                    selected, status = ridge, "active"
                else:
                    selected, status = baseline, "shadow_no_consistent_decision_benefit"
        except ValueError:
            if ridge is not None:
                status = "shadow_feature_or_evaluation_coverage_missing"
        return selected, ridge, candidate, status, comparison

    def _household_forecast(
        self,
        configuration,
        samples,
        now,
        known_weather,
        baseline,
        selected,
        status,
        controlled_days,
        projection,
    ):
        """Build the unseparated household forecast after local-day model selection."""
        from open_energy_planner.appliances.forecasting import component_history_ready

        daily_selection = None
        if (
            self.scorer is None
            and baseline.residual_profile
            and component_history_ready(configuration, samples)
        ):
            from open_energy_planner.appliances.forecasting import component

            excluded_dates = sorted({day for days in controlled_days.values() for day in days})
            selected, _forecast, daily_selection, _ = component(
                configuration,
                samples,
                known_weather,
                now,
                True,
                documents=self.store.documents,
                include_weather=False,
                learner="household",
                excluded_dates=excluded_dates,
                **projection,
            )
            status = daily_selection["status"]
        elif self.scorer is None:
            selected, status = baseline, "insufficient_training_history"
        forecast = predict(
            configuration, samples, now, selected, temperatures=known_weather, **projection
        )
        return forecast, status, daily_selection

    def _consumer_forecasts(
        self,
        configuration,
        histories,
        known_weather,
        now,
        consumers,
        original_weather_runs,
        replay_jobs,
        replay_evidence,
        projection,
    ):
        """Build the measured component split with its original replay and control-day evidence."""
        from open_energy_planner.appliances.forecasting import build_components
        from open_energy_planner.forecast_selection.device_history import (
            calendar_replay_days,
            replay_days,
        )

        device_replays = (
            replay_days(now, configuration.timezone, original_weather_runs) if consumers[1] else ()
        )
        calendar_replays = (
            calendar_replay_days(now, configuration.timezone)
            if any(not row["weather_sensitive"] for row in consumers[1])
            else ()
        )
        controlled_days = self.control_days(now)
        composite, consumer_result = build_components(
            configuration,
            histories,
            known_weather,
            now,
            consumers,
            documents=self.store.documents,
            controlled_days=controlled_days,
            replay_windows=device_replays,
            calendar_windows=calendar_replays,
            replay_jobs=replay_jobs,
            replay_evidence=replay_evidence,
            **projection,
        )
        return composite, consumer_result, controlled_days

    def _archive_forecasts(
        self, forecast, baseline_forecast, candidate, composite, consumer_result, *, separated
    ):
        """Retain original forecasts and quality candidates in their respective evidence archives."""
        self.store.archive(baseline_forecast)
        if not separated:
            self.store.archive(forecast)
        if candidate is not None and not separated:
            self.store.archive(candidate)
        self._archive_quality_candidates(forecast, baseline_forecast, candidate, separated)
        if composite is not None:
            self.store.archive_composite(composite, consumer_result)
        if composite is not None or consumer_result and consumer_result.get("devices"):
            self.store.archive_components(forecast, composite, consumer_result)
            self.store.archive_components(baseline_forecast, composite, consumer_result)

    def _archive_quality_candidates(self, forecast, baseline_forecast, candidate, separated):
        """Write a create-once manifest of alternative forecast versions and models.

        Use the original forecast version as the key. Keep the baseline
        reference and omit the ridge candidate when demand is separated.
        """
        candidates_path = "quality-candidates-" + forecast.version + ".json"
        if not self.store.documents.exists(candidates_path):
            self.store.documents.write(
                candidates_path,
                {
                    "forecasts": [
                        {"version": alternative.version, "model": alternative.model}
                        for alternative in (baseline_forecast, candidate)
                        if alternative is not None and not (alternative is candidate and separated)
                    ]
                },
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
        ) = result
        current = self.key(now)
        # New replay evidence schedules the next build without rejecting the current forecast.
        if current is None or key[:-2] != current[:-2]:
            return False
        self.last_key, self.forecast, self.candidate = key, forecast, candidate
        self.failed_key, self.retry_after = None, None
        self.model_status, self.issue = status, issue
        self.comparison = comparison
        self.daily_selection = daily_selection
        self.baseline = baseline_forecast
        if features != self.candidate_features and (
            ":weather:" in features or ":weather:" in self.candidate_features
        ):
            self.learned_preferred = False
        self.candidate_features = features
        self.consumers.result = consumer_result
        self.consumers.mark_checked(now, self.live_weather_ref(now), self.live_weather_until)
        quality_changed = self.history_quality != history_quality
        self.history_quality = history_quality
        if history_quality["usable_hours"] > 0:
            _LOGGER.log(
                logging.INFO if quality_changed else logging.DEBUG,
                "Household energy training history assessed: %d usable hours, %d excluded hours (%.1f%%). "
                "Excluded hours were omitted from training. Recorder data is unchanged.",
                history_quality["usable_hours"],
                history_quality["rejected_hours"],
                history_quality["rejected_percentage"],
            )
        return True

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
            demand_document,
            self.forecast,
            self.candidate,
            self.comparison,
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


def demand_document(forecast, candidate, comparison, now, status):
    """Project immutable demand issues into the visible planning window."""
    return {
        **status,
        "forecast": forecast_document(forecast, now=now),
        "candidate": forecast_document(candidate, now=now),
        "decision_comparison": {
            **asdict(comparison),
            "windows": [stamp.isoformat() for stamp in comparison.windows],
            "improved": comparison.improved,
        }
        if comparison
        else None,
    }
