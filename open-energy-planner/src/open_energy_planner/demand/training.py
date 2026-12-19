"""Persist one checked daily demand fit independently of live forecast refreshes."""

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from math import isfinite
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

from open_energy_planner.core.units import DAYS_PER_WEEK, HOURS_PER_DAY
from open_energy_planner.demand.calculation.forecasting import (
    RidgeDemandModel,
    WeekdayProfile,
    features,
)
from open_energy_planner.demand.calculation.model import digest, quantity
from open_energy_planner.prices.model import aware
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog

DAILY_TRAINING_POLICY = "completed-hours-daily-demand-v2"
MODEL_DOCUMENT_SCHEMA = 1
MODEL_DOCUMENT_FIELDS = frozenset(
    {"schema", "binding", "day", "input_version", "models", "checksum", "complete"}
)
PROJECTION_BINDING = "projection_binding"
MAX_PROFILE_CELLS = DAYS_PER_WEEK * HOURS_PER_DAY
_LOGGER = logging.getLogger(__name__)
_TRAINING_LOGS = WeakKeyDictionary()


@dataclass(frozen=True)
class ProjectionRequest:
    """Inputs for restoring a retained daily projection without fitting."""

    documents: object
    target: str
    binding: str
    configuration: object
    now: datetime


@dataclass(frozen=True)
class DailyFitReceipt:
    """Identity and admitted inputs for one durable daily training receipt."""

    target: str
    binding: str
    projection_binding: str
    day: str
    input_version: str
    models: dict
    complete: bool


@dataclass(frozen=True)
class DailyTrainingContext:
    """Identity, retained state and inputs for one daily training update."""

    documents: object
    configuration: object
    target: str
    binding: str
    projection_binding: str
    day: str
    previous: dict
    complete: bool
    use_weather_model: bool
    learner: str
    on_complete: object
    now: datetime
    samples: object
    raise_on_transient_failure: bool


def _training_log(documents, binding, kind):
    """Keep independent learners' retry diagnostics for only their archive owner's lifetime."""
    logs = _TRAINING_LOGS.setdefault(documents, {}) if documents is not None else {}
    return logs.setdefault((binding, kind), BackgroundLog(_LOGGER, f"Daily demand {kind} training"))


def _parameters(model):
    """Detach scalar metadata and optional native JSON using the archive's ISO clock representation."""
    return json.loads(json.dumps(asdict(model), default=lambda value: value.isoformat()))


def _restore(kind, body, configuration, now):
    """Validate persisted scalar models before allowing them to produce a new prediction."""
    if not isinstance(body, dict) or body.get("timezone") != configuration.timezone:
        raise ValueError("Demand training configuration changed")
    if kind == "baseline":
        return _restore_baseline(body, configuration)
    if kind == "ridge":
        return _restore_ridge(body, configuration, now)
    if kind == "weather":
        from open_energy_planner.appliances.weather_model import WeatherDemandModel

        model = WeatherDemandModel.restore(body, configuration.version)
        if model.trained_until > now:
            raise ValueError("Invalid weather model training boundary")
        return model
    raise ValueError("Unknown daily demand model")


def _restore_baseline(body, configuration):
    """Restore complete, chronologically ordered weekday and hour cells."""
    model = WeekdayProfile(**{**body, "cells": tuple(tuple(cell) for cell in body["cells"])})
    quantity(model.annual_kwh)
    if model.annual_kwh != configuration.annual_kwh or len(model.cells) > MAX_PROFILE_CELLS:
        raise ValueError("Invalid demand profile archive")
    _validate_profile_cells(model.cells)
    if model.fallback_kwh is not None:
        quantity(model.fallback_kwh)
    if bool(model.cells) != (model.fallback_kwh is not None):
        raise ValueError("Incomplete demand profile archive")
    return model


def _validate_profile_cells(cells):
    """Validate cell bounds before checking their order and the full hourly coverage."""
    identities = [_profile_identity(cell) for cell in cells]
    if (
        identities != sorted(set(identities))
        or cells
        and {hour for _, hour in identities} != set(range(HOURS_PER_DAY))
    ):
        raise ValueError("Invalid demand profile cells")


def _profile_identity(cell):
    """Validate a stored weekday, local hour and energy value before using its key."""
    weekday, hour, energy = cell
    if type(weekday) is not int or not 0 <= weekday < DAYS_PER_WEEK:
        raise ValueError("Invalid demand profile weekday")
    if type(hour) is not int or not 0 <= hour < HOURS_PER_DAY:
        raise ValueError("Invalid demand profile hour")
    quantity(energy)
    return weekday, hour


def _restore_ridge(body, configuration, now):
    """Restore the feature vectors and the completed UTC boundary of the fitted model."""
    if type(body.get("temperature_enabled")) is not bool:
        raise ValueError("Invalid demand regression feature policy")
    model = RidgeDemandModel(
        **{
            **body,
            "coefficients": tuple(body["coefficients"]),
            "means": tuple(body["means"]),
            "scales": tuple(body["scales"]),
            "trained_until": aware(datetime.fromisoformat(body["trained_until"])),
        }
    )
    _validate_ridge_vectors(model, configuration.timezone, now)
    _validate_ridge_boundary(model, now)
    quantity(model.recent_kwh)
    return model


def _validate_ridge_vectors(model, timezone, now):
    """Require each stored feature vector to match the active regression inputs."""
    expected = len(features(now, timezone, temperature=0 if model.temperature_enabled else None))
    for values in (model.coefficients, model.means, model.scales):
        if len(values) != expected or any(
            type(value) not in (int, float) or not isfinite(value) for value in values
        ):
            raise ValueError("Invalid demand regression coefficients")


def _validate_ridge_boundary(model, now):
    """Require positive feature scales and a completed training hour."""
    if (
        any(value <= 0 for value in model.scales)
        or model.trained_until > now
        or model.trained_until.minute
        or model.trained_until.second
        or model.trained_until.microsecond
    ):
        raise ValueError("Invalid demand regression training boundary")


def _has_training_document_header(state):
    """Identify the active receipt format before reading or hashing its contents."""
    return (
        isinstance(state, dict)
        and state.keys() - {PROJECTION_BINDING} == MODEL_DOCUMENT_FIELDS
        and type(state["schema"]) is int
        and state["schema"] == MODEL_DOCUMENT_SCHEMA
        and type(state["complete"]) is bool
    )


def _validate_training_document(state):
    """Require the active fit schema and checksum before checking its learner binding."""
    message = "Invalid active demand training checksum or schema"
    if not _has_training_document_header(state):
        raise ValueError(message)
    body = {key: value for key, value in state.items() if key != "checksum"}
    if digest(body) != state["checksum"]:
        raise ValueError(message)
    if not isinstance(state["models"], dict) or "baseline" not in state["models"]:
        raise ValueError(message)


def _read(documents, target, binding, *, binding_field="binding"):
    """Read the checked active training receipt for the learner's current binding."""
    if documents is None:
        return {}
    try:
        state = documents.read(target)
    except FileNotFoundError:
        return {}
    _validate_training_document(state)
    return state if state.get(binding_field) == binding else {}


def needs_retained_fit(entities, histories, blocked_sources):
    """Restore only while a live source cohort is missing and still trusted."""
    return (
        blocked_sources is not None
        and bool(entities)
        and not blocked_sources.intersection(entities)
        and not set(entities).issubset(history.entity_id for history in histories)
    )


def _restore_projection(request):
    """Use a retained fit only if it can prove its current measurement boundary."""
    try:
        state = _read(
            request.documents,
            request.target,
            request.binding,
            binding_field=PROJECTION_BINDING,
        )
        return _restore_accepted_models(
            request.documents, state, request.configuration, request.now
        )
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return {}


def _restore_optional_weather(documents, state, configuration, now):
    """Allow scalar forecasts to continue after a transient native archive failure."""
    try:
        model = _restore("weather", state["models"]["weather"], configuration, now)
    except (ImportError, OSError):
        _training_log(documents, state["binding"], "weather restoration").exception(
            "Stored weather model loading is unavailable. Baseline and regression models remain usable. Retrying on the next forecast update.",
            expected=True,
        )
        return None
    restore_log = _training_log(documents, state["binding"], "weather restoration")
    if restore_log.failure_key is not None:
        restore_log.success("The stored weather model is available for forecasts.")
    return model


def _restore_accepted_models(documents, state, configuration, now):
    """Load persisted models after establishing the receipt's calendar boundary."""
    if not state:
        return {}
    if date.fromisoformat(state["day"]) > now.astimezone(ZoneInfo(configuration.timezone)).date():
        raise ValueError("Daily demand training is from the future")
    models = {}
    for kind, parameters in state["models"].items():
        if kind == "weather":
            model = _restore_optional_weather(documents, state, configuration, now)
            if model is not None:
                models[kind] = model
        else:
            models[kind] = _restore(kind, parameters, configuration, now)
    return models


def _available_training_rows(
    samples, temperatures, now, cutoff, *, retain_daily_fit, weather_sensitive
):
    """Select completed fit hours and the weather already known for those hours.

    Historical replay supplies a pre-cut prefix. Only retained daily fits apply
    the current UTC completion cutoff to their input measurements here.
    """
    training = (
        tuple(sample for sample in samples if sample.start + timedelta(hours=1) <= cutoff)
        if retain_daily_fit
        else tuple(samples)
    )
    instants = {sample.start for sample in training}
    weather = (
        tuple(
            temperature
            for temperature in temperatures
            if temperature.start in instants and temperature.known_at <= now
        )
        if weather_sensitive
        else ()
    )
    return training, weather


def daily_models(
    documents,
    configuration,
    samples,
    now,
    *,
    temperatures=(),
    weather_sensitive=False,
    include_weather=True,
    boundary=None,
    learner="household",
    raise_on_transient_failure=False,
    recorder_version=None,
    reuse_accepted=False,
    retained_only=False,
    on_complete=None,
):
    """Reuse daily baseline and learned models while new weather still refreshes predictions.

    Persisted fits use only outcomes completed before the actual training time. Historical
    weather received before the actual fit remains admissible. A successful fit
    freezes its input cohort for the day. Missing-history outcomes can improve
    when imports arrive. A new day with unchanged eligible data reuses the exact
    existing coefficients. Successful fits replace the learner's latest row.
    Transient fitting failures leave that row and its usable models intact.
    Historical replay can request the error so it never archives a failed fit.
    """
    now = aware(now)
    local = now.astimezone(ZoneInfo(configuration.timezone))
    day = local.date().isoformat()
    use_weather_model = weather_sensitive and include_weather
    binding_inputs = [
        DAILY_TRAINING_POLICY,
        configuration.version,
        boundary,
        weather_sensitive,
        use_weather_model,
    ]
    projection_binding = digest(binding_inputs)
    target = "active-training-" + digest(learner) + ".json"
    if retained_only:
        return _restore_projection(
            ProjectionRequest(documents, target, projection_binding, configuration, now)
        )
    binding = (
        digest([*binding_inputs, recorder_version])
        if recorder_version is not None
        else projection_binding
    )
    state = _read(documents, target, binding)
    previous = _restore_accepted_models(documents, state, configuration, now)
    complete = state.get("complete", False)
    request = DailyTrainingContext(
        documents,
        configuration,
        target,
        binding,
        projection_binding,
        day,
        previous,
        complete,
        use_weather_model,
        learner,
        on_complete,
        now,
        samples,
        raise_on_transient_failure,
    )
    reused = _reuse_daily_fit(request, state, reuse_accepted)
    if reused is not None:
        return reused
    training, weather = _available_training_rows(
        samples,
        temperatures,
        now,
        now.astimezone(UTC),
        retain_daily_fit=documents is not None,
        weather_sensitive=weather_sensitive,
    )
    input_version = digest(
        [
            [(sample.start, sample.residual_kwh) for sample in training],
            [(temperature.start, temperature.celsius) for temperature in weather],
        ]
    )
    if state.get("input_version") == input_version:
        return _notify_complete(previous, complete, on_complete, learner)
    return _fit_daily_models(request, training, weather, input_version)


def _reuse_daily_fit(request, state, reuse_accepted):
    """Return retained daily models when reuse is requested or today's fit is complete."""
    if reuse_accepted:
        return request.previous or {
            "baseline": _baseline_fit(request.configuration, request.samples, request.previous)
        }
    if state.get("day") == request.day and request.complete:
        return _notify_complete(
            request.previous, request.complete, request.on_complete, request.learner
        )
    return None


def _fit_daily_models(request, training, weather, input_version):
    """Fit and store updated models, retaining accepted rows after transient failure."""
    baseline = _baseline_fit(request.configuration, training, request.previous)
    models, complete, failed = _fit_models(
        partial(_training_log, request.documents, request.binding),
        request.previous,
        _learned_fits(
            request.configuration,
            training,
            weather,
            weather_known_at=request.now if request.use_weather_model else None,
        ),
        raise_on_transient_failure=request.raise_on_transient_failure,
    )
    models = {"baseline": baseline, **models}
    if failed:
        return {**request.previous, **models}
    if request.documents is not None:
        _store_daily_fit(
            request.documents,
            DailyFitReceipt(
                request.target,
                request.binding,
                request.projection_binding,
                request.day,
                input_version,
                models,
                complete,
            ),
        )
        return _notify_complete(models, complete, request.on_complete, request.learner)
    return models


def _notify_complete(models, complete, on_complete, learner):
    """Report when the worker can release the raw inputs used by an admitted fit."""
    if complete and on_complete is not None:
        on_complete(learner)
    return models


def _store_daily_fit(documents, receipt):
    """Publish the fit receipt atomically with the parameters it admits."""
    body = {
        "schema": MODEL_DOCUMENT_SCHEMA,
        "binding": receipt.binding,
        PROJECTION_BINDING: receipt.projection_binding,
        "day": receipt.day,
        "input_version": receipt.input_version,
        "models": {kind: _parameters(model) for kind, model in receipt.models.items()},
        "complete": receipt.complete,
    }
    documents.write(receipt.target, {**body, "checksum": digest(body)})


def _learned_fits(configuration, training, weather, *, weather_known_at):
    """Schedule Ridge first and import the optional weather learner only when needed."""
    yield "ridge", partial(RidgeDemandModel.fit, configuration, training, temperatures=weather)
    if weather_known_at is not None:
        from open_energy_planner.appliances.weather_model import WeatherDemandModel

        yield (
            "weather",
            partial(
                WeatherDemandModel.fit,
                configuration,
                training,
                temperatures=weather,
                known_at=weather_known_at,
            ),
        )


def _baseline_fit(configuration, training, previous):
    """Keep the accepted baseline until completed history can produce its replacement."""
    baseline = WeekdayProfile.fit(configuration, training)
    if not baseline.residual_profile and previous.get("baseline") is not None:
        return previous["baseline"]
    return baseline


def _fit_models(log_for, previous, learned_fits, *, raise_on_transient_failure):
    """Fit available families and retain accepted models when a family has insufficient input."""
    models = {}
    complete, failed = True, False
    for kind, fit in learned_fits:
        log = log_for(kind)
        try:
            models[kind] = fit()
            log.success("Updated coefficients are available for forecasts.")
        except ValueError:
            complete = False
            if kind in previous:
                models[kind] = previous[kind]
        except (ImportError, OSError, RuntimeError):
            if raise_on_transient_failure:
                raise
            log.exception(
                "Retaining usable models. Retrying on the next forecast update.", expected=True
            )
            failed = True
    return models, complete, failed
