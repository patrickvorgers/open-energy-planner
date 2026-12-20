"""Forecast Energy-owned consumers separately, retaining the total-household safety baseline."""

from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from open_energy_planner.appliances.sources import SOURCE_OWNERSHIP_UNAVAILABLE, validate_membership
from open_energy_planner.core.units import HOURS_PER_DAY
from open_energy_planner.demand.calculation.forecasting import (
    MIN_PROFILE_TRAINING_DAYS,
    RECENT_HISTORY_HOURS,
    prepare_prediction,
)
from open_energy_planner.demand.calculation.model import (
    DemandConfiguration,
    DemandForecast,
    DemandHour,
    EnergyTerm,
    ExcludedLoad,
    ForecastStep,
    digest,
)
from open_energy_planner.demand.reconstruction import DemandReconstructor
from open_energy_planner.demand.training import daily_models, needs_retained_fit
from open_energy_planner.demand.wire import forecast_document, forecast_window
from open_energy_planner.history.importer import HistoryImport
from open_energy_planner.history.model import EnergyHistory
from open_energy_planner.history.storage import HistoryArchive
from open_energy_planner.home_assistant.names import source_name
from open_energy_planner.installation.forecast_policy import FORECAST_MAX_AGE_MINUTES
from open_energy_planner.weather.model import TemperatureHour
from open_energy_planner.weather.run import ForecastWeatherRun

if TYPE_CHECKING:
    from open_energy_planner.storage.adapters.documents import SqlDocuments


CONSUMER_SETTINGS_POINTER = "consumer-settings.json"
COMPOSITE_MODEL_ID = "consumer-composite-v1"
CONSUMER_ID_HEX_LENGTH = 16
COMPONENT_FORECAST_UNAVAILABLE = (
    "Some appliance forecasts are unavailable. Check the energy sensors and usable history."
)


def parse_selection(value):
    """Accept unique Energy meter identities and an explicit weather flag."""
    if not isinstance(value, list):
        raise TypeError("Expected individual consumers")
    selected = []
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"entity_id", "weather_sensitive"}
            or type(item["weather_sensitive"]) is not bool
        ):
            raise ValueError("Select an Energy consumer and its weather sensitivity")
        EnergyTerm(item["entity_id"], 1)
        selected.append(dict(item))
    if len({item["entity_id"] for item in selected}) != len(selected):
        raise ValueError("Duplicate individual consumer")
    return tuple(sorted(selected, key=lambda item: item["entity_id"]))


class ConsumerForecasts:
    """Own durable choices and transient evidence. No device control or HA clients."""

    def __init__(self, documents, *, live_history=False):
        """Restore checked choices without restoring stale forecasts as live predictions."""
        self.documents = documents
        self.selected = ()
        self.options = ()
        self.catalogue_known = False
        self.histories, self.failures = {}, {}
        self.result = None
        self.checked_at = None
        self.weather_reference, self.weather_valid_until = None, None
        self.issue = None
        try:
            if documents.exists(CONSUMER_SETTINGS_POINTER):
                self.selected = parse_selection(documents.read(CONSUMER_SETTINGS_POINTER))
        except (OSError, ValueError, TypeError, KeyError):
            self.issue = "consumer_configuration_unreadable"
        self.history_import = HistoryImport(
            HistoryArchive(documents), live=live_history, protect_projection=True
        )
        self.released_history, self.accepted_versions = {}, {}
        self.history_import.restore(item["entity_id"] for item in self.selected)
        self.histories = self._restore_histories()
        self.failures.update(self.history_import.issues)
        self.retry_after = {}

    def _restore_histories(self):
        """Restore complete accepted meters independently of unfinished yearly source checkpoints."""
        histories = {}
        documents = self.history_import.store.documents
        for item in self.selected:
            entity = item["entity_id"]
            pointer = "consumer-history-cohort-" + digest(entity) + ".json"
            try:
                if documents.exists(pointer):
                    references = documents.read(pointer)
                    if set(references) != {entity}:
                        raise ValueError("Invalid consumer history cohort")
                    histories.update(self.history_import.restore_checkpoint(references))
            except (OSError, ValueError, TypeError, KeyError):
                self.failures[entity] = "history_cache_unreadable"
        return histories

    @property
    def version(self):
        """Version choices independently of their display names."""
        return consumer_version(self.selected, self.options, self.catalogue_known, self.issue)

    def sync(self, catalogue):
        """Use authoritative consumer membership, including upstream links and physical names."""
        previous = self.version
        metadata = {item["entity_id"]: item for item in catalogue["entities"]}
        self.options = tuple(
            {
                **item,
                "name": source_name(metadata.get(item["entity_id"], {}), "Appliance"),
            }
            for item in catalogue["suggestions"].get("consumers", [])
        )
        self.catalogue_known = True
        if self.version != previous:
            self.result = None

    def save(self, selected, expected_version):
        """Save checked choices through the same atomic selection boundary as typed appliances."""
        with self.saving_selection(selected, expected_version):
            pass

    @contextmanager
    def saving_selection(self, selected, expected_version, *related_documents):
        """Persist related appliance settings atomically and install selection only after successful commit."""
        if self.issue == "consumer_configuration_unreadable":
            raise ValueError(SOURCE_OWNERSHIP_UNAVAILABLE)
        if expected_version != self.version:
            raise ValueError("Consumer settings changed. Refresh this page")
        if not self.catalogue_known:
            raise ValueError("Select consumers configured in Home Assistant Energy")
        selected = parse_selection(list(selected))
        validate_membership(selected, self.options)
        changed = selected != self.selected
        with self.documents.transaction(*related_documents) as owns_commit:
            if related_documents and not owns_commit:
                raise ValueError("Related appliance settings must own their commit boundary")
            if changed:
                self.documents.write(
                    "consumer-settings-" + digest(selected) + ".json", list(selected)
                )
                self.documents.write(CONSUMER_SETTINGS_POINTER, list(selected))
            yield
        if changed:
            self._apply_selection(selected)

    def _apply_selection(self, selected):
        """Install the committed choice while retaining usable recent meter coverage."""
        old_weather = {item["entity_id"]: item["weather_sensitive"] for item in self.selected}
        new_weather = {item["entity_id"]: item["weather_sensitive"] for item in selected}
        self.selected, self.issue, self.result = selected, None, None
        entities = tuple(new_weather)
        if self.history_import.binding_documents is not None:
            self.history_import.retain_sources(
                entities,
                ("consumer-history-cohort-" + digest(entity) + ".json" for entity in entities),
            )
        self.history_import.restore(entities)
        retained = {
            entity: self.histories[entity]
            for entity in self.released_history
            if entity in entities and entity in self.histories
        }
        self.released_history = {
            entity: day if old_weather[entity] == new_weather[entity] else day - timedelta(days=1)
            for entity, day in self.released_history.items()
            if entity in retained
        }
        self.accepted_versions = {
            entity: version
            for entity, version in self.accepted_versions.items()
            if entity in entities
        }
        self.failures = {
            item["entity_id"]: self.history_import.issues[item["entity_id"]]
            for item in selected
            if item["entity_id"] in self.history_import.issues
        }
        self.retry_after = {}
        self.histories = {**self._restore_histories(), **retained}

    def initial_history_progress(self, configuration, now):
        """Count completed selected device history imports without repeating daily work."""
        entities = tuple(item["entity_id"] for item in self.selected)
        if configuration is None or not self.catalogue_known:
            return 0, len(entities) if configuration is not None else None
        configuration_version = digest([configuration.version, self.version])
        day = now.astimezone(UTC).date()
        completed = sum(
            self.released_history.get(entity) == day
            or self.history_import.initial_source_complete(
                entity,
                lambda entity=entity: self.history_import.request(
                    entity, configuration_version, now
                ),
            )
            for entity in entities
        )
        return completed, len(entities)

    def request(self, configuration, now):
        """Resume all selected meter years independently, backing off failed transfers."""
        if configuration is None or self.issue or not self.catalogue_known:
            return None
        available = {item["entity_id"] for item in self.options}
        configuration_version = None
        for item in self.selected:
            entity = item["entity_id"]
            if not self._meter_eligible(entity, available, now):
                continue
            if configuration_version is None:
                configuration_version = digest([configuration.version, self.version])
            pending = self.history_import.request(entity, configuration_version, now)
            if pending is not None:
                return pending
        return None

    def _meter_eligible(self, entity, available, now):
        """Check whether one selected meter may request its next history transfer now."""
        return (
            entity in available
            and now >= self.retry_after.get(entity, now)
            and self.released_history.get(entity) != now.astimezone(UTC).date()
        )

    def receive(self, pending, report=None, error=None, *, now):
        """Install complete meter cohorts and retain accepted history during temporary failures."""
        entity = pending["entity_id"]
        if error:
            self._record_transfer_error(entity, error, now)
        else:
            self._receive_report(entity, pending, report, now)

    def _record_transfer_error(self, entity, error, now):
        """Retain a failed transfer and its bounded retry backoff."""
        from open_energy_planner.demand.runtime import HISTORY_RETRY_MINUTES

        if error == "unsupported_statistics":
            self.history_import.set_projection_blocked(entity)
        if entity in self.history_import.projection_blocked and entity not in self.histories:
            self.result = None
        self.failures[entity] = error
        self.retry_after[entity] = now + timedelta(minutes=HISTORY_RETRY_MINUTES)

    def _receive_report(self, entity, pending, report, now):
        """Apply one validated report and install its cohort when the import completes."""
        complete = False
        with self.history_import.transaction():
            history = self.history_import.receive(pending, report, now)
            complete = self._transfer_complete(entity, pending, history, now)
            if complete:
                self._publish_history_cohort(entity, history)
        if complete:
            self._install_cohort(entity, history)
        self.failures.pop(entity, None)
        self.retry_after.pop(entity, None)

    def _transfer_complete(self, entity, pending, history, now):
        """Check that usable evidence arrived and no follow-up transfer is pending."""
        usable = history is not None or self.history_import.binding_documents is not None
        return (
            usable
            and self.history_import.request(entity, pending["configuration_version"], now) is None
        )

    def _install_cohort(self, entity, history):
        """Retain the accepted cohort or forget a series removed from Recorder."""
        self.released_history.pop(entity, None)
        if history is not None:
            self.histories[entity] = history
            self.accepted_versions[entity] = self.history_import.checkpoint((entity,))[entity]
        else:
            self.histories.pop(entity, None)
            self.accepted_versions.pop(entity, None)
            self.result = None

    def _publish_history_cohort(self, entity, history):
        """Retain a usable cohort or forget a series removed from Recorder."""
        documents = self.history_import.store.documents
        pointer = "consumer-history-cohort-" + digest(entity) + ".json"
        if history is not None:
            documents.write(pointer, self.history_import.checkpoint((entity,)))
        else:
            documents.delete(pointer)

    def inputs(self):
        """Capture immutable worker inputs without sharing mutable runtime dictionaries."""
        return (
            self.version,
            tuple(dict(item) for item in self.selected),
            tuple(self.histories.values()),
            self.options,
            self.accepted_versions.copy(),
            frozenset(self.released_history),
        )

    def recorder_version(self):
        """Fingerprint the accepted working cohorts without traversing hourly measurements."""
        return tuple(sorted(self.accepted_versions.items()))

    def release_fitted_history(self, configuration_version, now, floor, completed=None):
        """Release fitted consumer history while keeping recent replay evidence."""
        version = digest([configuration_version, self.version])
        completed = self.histories.keys() if completed is None else completed
        for entity in tuple(completed & self.histories.keys()):
            if entity in self.released_history or self.history_import.request(entity, version, now):
                continue
            pointer = "consumer-history-cohort-" + digest(entity) + ".json"
            history = self.histories[entity]
            trimmed = self.history_import.release_before(history, floor, pointer)
            if trimmed is history:
                continue
            self.released_history[entity] = now.astimezone(UTC).date()
            if trimmed.hours:
                self.histories[entity] = trimmed
            else:
                del self.histories[entity]

    def key(self):
        """Compare borrowed immutable histories without serializing a year of readings on every poll."""
        return self.version, tuple(sorted(self.histories.items())), self.recorder_version()

    def mark_checked(self, now, weather_reference, weather_valid_until):
        """Attach current validity to the installed component issue without changing the archive."""
        self.checked_at = now
        self.weather_reference = weather_reference
        self.weather_valid_until = weather_valid_until

    def read_view(self, *, forecasts=True):
        """Capture accepted inputs for projection without borrowing the mutable service."""
        return ConsumerView(
            self.selected,
            self.options,
            self.catalogue_known,
            self.issue,
            dict(self.failures),
            self.result if forecasts else None,
            self.checked_at,
            self.weather_reference,
            self.weather_valid_until,
        )

    def document(self, *, forecasts=True, now=None):
        """Expose current choices and component issues through the shared read projection."""
        return self.read_view(forecasts=forecasts).document(forecasts=forecasts, now=now)


def consumer_version(selected, options, catalogue_known, issue):
    """Bind settings to choices and Energy source membership independently of display names."""
    return digest(
        [
            selected,
            [{key: value for key, value in row.items() if key != "name"} for row in options],
            catalogue_known,
            issue,
        ]
    )


@dataclass(frozen=True, eq=False)
class ConsumerView:
    """Copy-on-write source choices and forecasts, with a private history-diagnostic copy."""

    selected: tuple
    options: tuple
    catalogue_known: bool
    issue: str | None
    failures: dict
    result: dict | None
    checked_at: datetime | None
    weather_reference: str | None
    weather_valid_until: datetime | None

    def _live_document(self, forecast, now, *, for_ha=False):
        """Project a native issue onto the transport grid with the app-owned validity deadline."""
        issued_at = datetime.fromisoformat(forecast["issued_at"])
        valid_until = (self.checked_at or issued_at) + timedelta(minutes=FORECAST_MAX_AGE_MINUTES)
        if self.weather_valid_until and forecast.get("weather_version") == self.weather_reference:
            valid_until = min(valid_until, self.weather_valid_until)
        steps = tuple(
            ForecastStep(datetime.fromisoformat(step["start"]), step["duration_h"], step["kwh"])
            for step in forecast["steps"]
        )
        return {
            **(
                {key: forecast[key] for key in ("model", "unit", "issued_at")}
                if for_ha
                else forecast
            ),
            "valid_until": valid_until.isoformat(),
            "steps": [
                {"start": step.start.isoformat(), "duration_h": step.duration_h, "kwh": step.kwh}
                for step in forecast_window(steps, now)
            ],
        }

    def ha_projection(self, now):
        """Project only membership and active forecasts consumed by HA virtual devices."""
        result = self.result
        return {
            "options": [
                {key: option[key] for key in ("entity_id", "name", "power_entity") if key in option}
                for option in self.options
            ],
            "selected": [
                {"entity_id": item["entity_id"], "weather_sensitive": item["weather_sensitive"]}
                for item in self.selected
            ],
            "result": {
                "status": result["status"],
                "devices": [
                    {
                        "entity_id": device["entity_id"],
                        "status": device.get("status", result["status"]),
                        "forecast": self._live_document(device["forecast"], now, for_ha=True),
                    }
                    for device in result.get("devices", ())
                ],
            }
            if result is not None
            else None,
        }

    def document(self, *, forecasts=True, now=None):
        """Expose current choices and project live component issues when a request time is supplied."""
        document = {
            "version": consumer_version(
                self.selected, self.options, self.catalogue_known, self.issue
            ),
            "selected": list(self.selected),
            "options": list(self.options),
            "issue": self.issue,
            "history_issues": dict(self.failures),
        }
        if forecasts:
            result = dict(self.result) if self.result is not None else None
            if now is not None and result is not None:
                self._refresh_live_result(result, now)
            document["result"] = result
        return document

    def _refresh_live_result(self, result, now):
        """Refresh live forecasts while retaining saved status and comparison evidence."""
        if "devices" in result:
            result["devices"] = [
                {
                    **device,
                    **{
                        key: self._live_document(device[key], now)
                        for key in ("forecast", "baseline_forecast")
                        if key in device
                    },
                }
                for device in result["devices"]
            ]
        for key in ("residual", "residual_baseline"):
            if result.get(key):
                result[key] = self._live_document(result[key], now)


@dataclass(frozen=True)
class ForecastIssue:
    """Share one cutoff, forecast horizon and archive among the fitted variants."""

    temperatures: Sequence[TemperatureHour]
    now: datetime
    documents: "SqlDocuments | None" = None
    grid: Sequence[tuple[datetime, float]] | None = None
    weather_version: str | None = None
    recorder_version: str | None = None
    reuse_accepted: bool = False
    completed: Callable[[str], None] | None = None
    blocked_retained_sources: frozenset[str] | None = None


@dataclass(frozen=True)
class ComponentPolicy:
    """Describe the meter's model family and days that cannot authorize selection."""

    weather_sensitive: bool
    include_weather: bool = True
    boundary: str | None = None
    learner: str = "component"
    excluded_dates: Collection[str] = ()


@dataclass(frozen=True)
class ReplayCohorts:
    """Keep replay days, matching retained scores and optional queue for this issue."""

    windows: Sequence[tuple[date, datetime, ForecastWeatherRun | None]] = ()
    calendar_windows: Sequence[tuple[date, datetime, ForecastWeatherRun | None]] = ()
    jobs: list[tuple[str, str, Callable[[], tuple]]] | None = None
    evidence: Mapping[str, tuple] | None = None


@dataclass(frozen=True)
class _ComponentBuild:
    """Shared inputs for separating ready consumers and forecasting the residual."""

    configuration: DemandConfiguration
    household_histories: Sequence[EnergyHistory]
    issue: ForecastIssue
    histories: tuple
    versions: Mapping[str, str]
    released: frozenset[str]
    controlled_days: Mapping[str, Collection[str]]
    control_history_unavailable: bool


def build_components(
    configuration: DemandConfiguration,
    household_histories: Sequence[EnergyHistory],
    issue: ForecastIssue,
    inputs: tuple,
    *,
    controlled_days: Mapping[str, Collection[str]] | None = None,
    replay: ReplayCohorts | None = None,
):
    """Build household demand from its remainder and ready disjoint consumers exactly once.

    Each component uses its baseline until original local-day accuracy admits a
    learned alternative. Missing components stay inside the measured remainder.
    Complete residual evidence remains mandatory before changing the boundary.

    Returns:
        A complete or explicitly partial composition and its status document,
        or two None values when no consumers are selected. Individual failures
        do not discard independent ready components. Residual failure retains
        ready records without authorizing household replacement. The preparation
        chain requires coverage for every controlled component.
    """
    settings_version, selected, histories, options = inputs[:4]
    versions, released = inputs[4:] if len(inputs) > 4 else ({}, frozenset())
    if not selected:
        return None, None
    if admission_issue := _component_admission_issue(configuration, selected, options):
        return None, {"status": admission_issue, "devices": []}
    replay = ReplayCohorts() if replay is None else replay
    controlled_days = controlled_days or {}
    scope = _ComponentBuild(
        configuration,
        household_histories,
        issue,
        histories,
        versions,
        released,
        controlled_days,
        any("*" in days for days in controlled_days.values()),
    )
    records, forecasts, separated = _separate_components(scope, selected, replay)
    configuration = _excluded_configuration(configuration, separated)
    try:
        remaining, residual_selection, baseline = _residual_baseline(
            scope, configuration, separated
        )
    except ValueError:
        return None, _unavailable_composition(records)
    return _combine_ready_consumers(
        remaining,
        forecasts,
        issue.weather_version,
        {
            "devices": records,
            "residual_baseline": baseline,
            "residual_selection": residual_selection,
            "configuration_version": settings_version,
        },
        has_unavailable_components=len(records) != len(selected),
    )


def _excluded_configuration(configuration, separated):
    """Bind ready consumer entities to their excluded-load identities for the residual."""
    return replace(
        configuration,
        exclusions=tuple(
            ExcludedLoad(digest(entity)[:CONSUMER_ID_HEX_LENGTH], entity) for entity in separated
        ),
    )


def _separate_components(scope, selected, replay):
    """Forecast ready consumers and return their records, forecasts and entities."""
    issue = scope.issue

    def forecast_selected(single, samples, item):
        """Apply the selected meter's replay and control-history policy."""
        weather_sensitive = item["weather_sensitive"]
        component_replay = (
            replay if weather_sensitive else replace(replay, windows=replay.calendar_windows)
        )
        return component(
            single,
            samples,
            replace(
                issue,
                recorder_version=scope.versions.get(item["entity_id"]),
                reuse_accepted=item["entity_id"] in scope.released,
            ),
            ComponentPolicy(
                weather_sensitive=weather_sensitive,
                learner=item["entity_id"],
                excluded_dates=("*",)
                if scope.control_history_unavailable
                else scope.controlled_days.get(item["entity_id"], ()),
            ),
            replay_cohorts=component_replay,
            retained_only=needs_retained_fit(
                single.entities, scope.histories, issue.blocked_retained_sources
            ),
        )

    reconstruct = DemandReconstructor().reconstruct
    records, forecasts = _separate_ready_consumers(
        scope.configuration.timezone,
        selected,
        partial(reconstruct, histories=scope.histories, before=issue.now),
        forecast_selected,
    )
    return records, forecasts, [item["entity_id"] for item in records]


def _residual_baseline(scope, configuration, separated):
    """Reconstruct the residual household with ready consumers excluded and fit its baseline."""
    issue = scope.issue
    residual = DemandReconstructor().reconstruct(
        configuration, (*scope.household_histories, *scope.histories), before=issue.now
    )
    _, remaining, residual_selection, baseline_forecast = component(
        replace(configuration, exclusions=()),
        residual,
        replace(
            issue,
            recorder_version=digest(
                [
                    issue.recorder_version,
                    sorted((entity, scope.versions.get(entity)) for entity in separated),
                ]
            )
            if issue.recorder_version is not None
            else None,
            reuse_accepted=issue.reuse_accepted or bool(scope.released.intersection(separated)),
        ),
        ComponentPolicy(
            weather_sensitive=True,
            boundary=configuration.version,
            learner="residual",
            excluded_dates=("*",)
            if scope.control_history_unavailable
            else _residual_controlled_dates(scope.controlled_days, separated),
        ),
        retained_only=needs_retained_fit(
            configuration.entities,
            (*scope.household_histories, *scope.histories),
            issue.blocked_retained_sources,
        ),
    )
    return remaining, residual_selection, forecast_document(baseline_forecast)


def _component_admission_issue(configuration, selected, options):
    """Check availability and disjoint ownership in the original admission order."""
    available = {item["entity_id"] for item in options}
    selected_entities = {item["entity_id"] for item in selected}
    if not selected_entities <= available:
        return "energy_consumer_removed"
    if configuration.exclusions:
        return "existing_exclusions_unsupported"
    if not configuration.terms:
        return "household_boundary_missing"
    if selected_entities & set(configuration.entities):
        return "consumer_overlaps_household_boundary"
    try:
        validate_membership(selected, options)
    except ValueError:
        return "energy_consumer_hierarchy_inconsistent"
    return None


def _separate_ready_consumers(timezone, selected, reconstruct_selected, forecast_selected):
    """Forecast each ready meter and produce matching records in selection order."""
    records, forecasts = [], []
    for item in selected:
        try:
            single = DemandConfiguration(timezone, 0, (EnergyTerm(item["entity_id"], 1),))
            samples = reconstruct_selected(single)
            model, forecast, selection, baseline_forecast = forecast_selected(single, samples, item)
        except ValueError:
            continue
        forecasts.append(forecast)
        records.append(
            {
                **item,
                "status": selection["status"],
                "model_selection": selection,
                "weather_features_used": bool(getattr(model, "temperature_enabled", False)),
                "forecast": forecast_document(forecast),
                "baseline_forecast": forecast_document(baseline_forecast),
            }
        )
    return records, forecasts


def _residual_controlled_dates(controlled_days, separated):
    """Exclude controlled dates for meters still represented in the residual."""
    separated_entities = set(separated)
    return sorted(
        {
            day
            for entity, days in controlled_days.items()
            if entity not in separated_entities
            for day in days
        }
    )


def _unavailable_composition(records):
    """Retain ready devices without emitting a replacement household forecast."""
    return {
        "status": "history_or_weather_not_ready",
        "detail": COMPONENT_FORECAST_UNAVAILABLE,
        "devices": records,
    }


def _combine_ready_consumers(
    remaining,
    forecasts,
    weather_version,
    evidence,
    *,
    has_unavailable_components,
):
    """Restore the household total and attach evidence for the same component boundary."""
    records = evidence["devices"]

    def residual_document():
        """Serialize the residual alongside the evidence shared by both outcomes."""
        return {"devices": records, "residual": forecast_document(remaining), **evidence}

    if has_unavailable_components and not records:
        return None, {**_unavailable_composition(records), **residual_document()}
    try:
        total = tuple(
            ForecastStep(
                step.start,
                step.duration_h,
                step.kwh + sum(part.steps[index].kwh for part in forecasts),
            )
            for index, step in enumerate(remaining.steps)
        )
        forecast = DemandForecast(
            # Keep the public household boundary unchanged. Selection family and
            # training identity additionally retain the component configuration.
            remaining.configuration_version,
            digest(
                [
                    evidence["configuration_version"],
                    remaining.training_version,
                    [part.version for part in forecasts],
                ]
            ),
            remaining.issued_at,
            COMPOSITE_MODEL_ID,
            total,
            (),
            next(
                (
                    part.weather_version
                    for part in (remaining, *forecasts)
                    if part.weather_version == weather_version
                ),
                remaining.weather_version,
            ),
            quality="estimated",
        )
        return forecast, {
            "status": "partial_history" if has_unavailable_components else "active",
            "detail": COMPONENT_FORECAST_UNAVAILABLE if has_unavailable_components else None,
            "separated_entities": [record["entity_id"] for record in records],
            **residual_document(),
        }
    except ValueError:
        return None, _unavailable_composition(records)


def component_history_ready(configuration, samples):
    """Require current measured coverage before authorizing component separation or daily selection."""
    return len(samples) >= MIN_PROFILE_TRAINING_DAYS * HOURS_PER_DAY and {
        sample.start.astimezone(ZoneInfo(configuration.timezone)).hour for sample in samples
    } == set(range(HOURS_PER_DAY))


def _recent_component_kwh(samples, now, replay_windows):
    """Read the contiguous completed feature window in mean kWh per hour."""
    if replay_windows is None:
        return None
    # A new measured hour updates a feature without changing the saved fit.
    measured = samples[-RECENT_HISTORY_HOURS:]
    if (
        len(measured) == RECENT_HISTORY_HOURS
        and measured[-1].start - measured[0].start == timedelta(hours=RECENT_HISTORY_HOURS - 1)
        and measured[-1].start + timedelta(hours=1) <= now
    ):
        return sum(sample.residual_kwh for sample in measured) / RECENT_HISTORY_HOURS
    return None


def _predict_component_candidates(predict_model, fitted, weather, recent):
    """Predict the required baseline and retain each independently usable alternative."""
    baseline = fitted["baseline"]
    if not baseline.residual_profile:
        raise ValueError("At least seven complete days covering every hour are required")
    models = {"baseline": baseline}
    forecasts = {"baseline": predict_model(baseline)}
    for kind in ("ridge", "weather"):
        if kind not in fitted:
            continue
        candidate = fitted[kind]
        try:
            prediction = predict_model(candidate, temperatures=weather, recent=recent)
        except (ValueError, ImportError, OSError):
            continue
        models[kind], forecasts[kind] = candidate, prediction
    return models, forecasts


def _replay_exclusions(excluded_dates, windows):
    """Keep original live days out of the next background replay job."""
    original_days = {window["day"] for window in windows if window.get("source") == "live"}
    return (*excluded_dates, *original_days)


def _component_selection_identity(configuration, boundary, models):
    """Keep comparison evidence tied to the measured boundary and fitted feature sets."""
    return [
        configuration.version,
        boundary,
        [
            (
                name,
                model.model_id,
                getattr(model, "temperature_enabled", False),
                getattr(model, "feature_names", ()),
            )
            for name, model in models.items()
        ],
    ]


def _component_selection_result(models, forecasts, selection):
    """Expose the selected forecast and training quality with its original baseline."""
    chosen = selection["selected"]
    selection["selected_model"] = models[chosen].model_id
    if "weather" in models:
        weather_model = models["weather"]
        selection["training_quality"] = {
            "source_hours": weather_model.source_hours,
            "used_hours": weather_model.training_hours,
            "excluded_periods": [
                {"start": start, "end": end, "reason": reason}
                for start, end, reason in weather_model.excluded_periods
            ],
        }
    return models[chosen], forecasts[chosen], selection, forecasts["baseline"]


def _needs_component_replay(jobs, documents, windows, models):
    """Compare fitted alternatives only when a durable archive and original windows are available."""
    return jobs is not None and documents is not None and bool(windows) and len(models) > 1


@dataclass(frozen=True)
class _ComponentRequest:
    """Inputs shared by the component model selection steps."""

    configuration: DemandConfiguration
    samples: Sequence[DemandHour]
    issue: ForecastIssue
    policy: ComponentPolicy
    replay_cohorts: ReplayCohorts | None = None
    retained_only: bool = False


def component(
    configuration: DemandConfiguration,
    samples: Sequence[DemandHour],
    issue: ForecastIssue,
    policy: ComponentPolicy,
    *,
    replay_cohorts: ReplayCohorts | None = None,
    retained_only: bool = False,
):
    """Select suitable models by preserved daily accuracy, retaining a measured weekday baseline.

    Args:
        configuration: Demand configuration with the HA timezone and measurement boundary.
        samples: Completed hourly samples containing nonnegative residual AC kWh.
        issue: Original projection parameters and optional retained demand archive.
        policy: Meter-specific model family and controlled-use exclusions.
        replay_cohorts: Optional historical dates, retained comparisons and replay queue.

    Returns:
        Four values: the selected fitted model, its forecast in AC kWh, daily
        selection evidence and the baseline forecast. Unusable candidate fits are omitted
        while the weekday baseline remains available.

    Raises:
        ValueError: The weekday baseline lacks seven complete days covering every hour,
            or its input/prediction contract is invalid.

    Side Effects:
        With an archive, choose_daily refreshes the pending next-day capture and
        freezes original predictions after midnight. Controlled local dates cannot
        provide promotion evidence. Unreadable comparison evidence keeps the baseline.
    """
    if not retained_only and not component_history_ready(configuration, samples):
        raise ValueError("At least seven complete days covering every hour are required")
    request = _ComponentRequest(
        configuration, samples, issue, policy, replay_cohorts, retained_only
    )
    fitted = _fitted_component_models(request)
    models, forecasts = _component_predictions(request, fitted)
    selection, family = _component_daily_selection(request, models, forecasts)
    _queue_component_replay(request, models, family, selection)
    return _component_selection_result(models, forecasts, selection)


def _fitted_component_models(request):
    """Fit the applicable demand models and require at least one compatible model."""
    issue, policy = request.issue, request.policy
    fitted = daily_models(
        issue.documents,
        request.configuration,
        request.samples,
        issue.now,
        temperatures=issue.temperatures,
        weather_sensitive=policy.weather_sensitive,
        include_weather=policy.include_weather,
        boundary=policy.boundary,
        learner=policy.learner,
        recorder_version=issue.recorder_version,
        reuse_accepted=issue.reuse_accepted,
        retained_only=request.retained_only,
        on_complete=issue.completed,
    )
    if not fitted:
        raise ValueError("No compatible retained demand model is available")
    return fitted


def _component_predictions(request, fitted):
    """Prepare the forecast inputs and predict every fitted candidate model."""
    issue, policy = request.issue, request.policy
    weather = issue.temperatures if policy.weather_sensitive else ()
    predict_model = prepare_prediction(
        request.configuration,
        request.samples,
        issue.now,
        grid=issue.grid,
        weather_version=issue.weather_version,
    )
    replay_cohorts = request.replay_cohorts
    replay_windows = replay_cohorts.windows if replay_cohorts is not None else None
    models, forecasts = _predict_component_candidates(
        predict_model,
        fitted,
        weather,
        _recent_component_kwh(request.samples, issue.now, replay_windows),
    )
    return models, forecasts


def _component_daily_selection(request, models, forecasts):
    """Choose the daily comparison candidate and collect current replay baselines."""
    from open_energy_planner.forecast_selection import device_history as replay
    from open_energy_planner.forecast_selection.accuracy import DailyComparison, choose_daily

    issue, policy = request.issue, request.policy
    replay_cohorts = request.replay_cohorts
    replays = None
    family = None
    if replay_cohorts is not None:
        family = replay.replay_family(request.configuration, models)
        replays = replay.current_replays(replay_cohorts.evidence, family, replay_cohorts.windows)
    selection = choose_daily(
        issue.documents,
        DailyComparison(
            _component_selection_identity(request.configuration, policy.boundary, models),
            request.configuration.timezone,
            {name: forecast_document(forecast) for name, forecast in forecasts.items()},
            {sample.start: sample.residual_kwh for sample in request.samples},
            issue.now,
            excluded_dates=policy.excluded_dates,
            replays=replays,
        ),
    )
    return selection, family


def _queue_component_replay(request, models, family, selection):
    """Queue a daily replay comparison when retained evidence can score every candidate."""
    from open_energy_planner.forecast_selection import device_history as replay

    issue, policy, replay_cohorts = request.issue, request.policy, request.replay_cohorts
    if (
        request.retained_only
        or replay_cohorts is None
        or not _needs_component_replay(
            replay_cohorts.jobs, issue.documents, replay_cohorts.windows, models
        )
    ):
        return
    replay_inputs = replay.DeviceReplayInputs(
        request.configuration,
        request.samples,
        issue.temperatures if policy.weather_sensitive else (),
        replay_cohorts.windows,
        models,
        _replay_exclusions(policy.excluded_dates, selection["windows"]),
        issue.now,
    )
    replay_cohorts.jobs.append(
        (family, policy.learner, partial(replay.evaluate, issue.documents, replay_inputs))
    )
