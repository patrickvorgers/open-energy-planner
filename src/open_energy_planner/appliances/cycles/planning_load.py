"""Compose appliance planning load from complete, source-bound forecast evidence."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.demand.calculation.composition import (
    LoadComponent,
    LoadStep,
    integrals,
    replace_cycle,
    scale_window,
)
from open_energy_planner.demand.calculation.model import digest

COMPONENT_FORECAST_MAX_AGE_MINUTES = 30


def current_forecasts(result, entities, consumers):
    """Require matching consumer configuration and every controlled meter's forecast."""
    forecasts = {row["entity_id"]: row["forecast"] for row in result.get("devices", [])}
    if not forecasts or not entities <= forecasts.keys():
        return None
    if "separated_entities" in result and set(result["separated_entities"]) != forecasts.keys():
        return None
    if "configuration_version" in result and result["configuration_version"] != consumers.version:
        return None
    return forecasts


def use_live_components(demand):
    """Match selected device evidence to the household forecast's active model."""
    forecast = getattr(demand, "forecast", None)
    return getattr(forecast, "model", None) == "consumer-composite-v1"


def _clip(energy, start, end):
    """Clip at the publication horizon without changing the source interval's energy rate."""
    for step in energy:
        left = max(start, step.start)
        right = min(end, step.start + timedelta(hours=step.duration_h))
        if left < right:
            duration = (right - left) / timedelta(hours=1)
            yield LoadStep(left, duration, step.kwh * duration / step.duration_h)


@dataclass(frozen=True)
class ForecastBoundary:
    """The horizon and evidence freshness shared by all forecast components."""

    windows: tuple[tuple[datetime, datetime], ...]
    now: datetime
    checked_at: datetime | None

    @classmethod
    def from_intervals(cls, intervals, now, checked_at):
        """Require coverage at every original interval boundary."""
        windows = tuple(
            (step.start, step.start + timedelta(hours=step.duration_h)) for step in intervals
        )
        return cls(windows, now, checked_at)

    @property
    def horizon(self):
        """Return the complete span used for default service replacement."""
        return self.windows[0][0], self.windows[-1][1]

    def covered(self, forecast):
        """Require fresh complete evidence, then clip after integration validates coverage."""
        issued_at = instant(forecast["issued_at"])
        checked_at = self.checked_at or issued_at
        expires_at = checked_at + timedelta(minutes=COMPONENT_FORECAST_MAX_AGE_MINUTES)
        if not issued_at <= checked_at <= self.now < expires_at:
            raise ValueError("Appliance forecast expired")
        energy = tuple(
            LoadStep(instant(row["start"]), row["duration_h"], row["kwh"])
            for row in forecast["steps"]
        )
        integrals(energy, self.windows)
        return tuple(_clip(energy, *self.horizon))


@dataclass(frozen=True)
class Replacement:
    """Admitted device work and exact replacement windows inside the shared horizon."""

    entities: set[str]
    work_by_entity: dict
    windows: dict

    @classmethod
    def from_work(cls, entities, works, replacement_windows):
        """Index retained work and excluded service windows by owned meter."""
        return cls(
            entities,
            {work.entity_id: work for work in works},
            {entity: (left, right) for entity, left, right in replacement_windows},
        )

    def remaining(self, entity, expected, boundary):
        """Remove only forecast energy replaced by an admitted service."""
        if entity in self.work_by_entity:
            return replace_cycle(expected, self.work_by_entity[entity], *boundary.horizon)
        if entity in self.entities:
            return scale_window(expected, *self.windows.get(entity, boundary.horizon), 1)
        return expected


def _device_component(row, boundary, replacement, live):
    """Validate both boundaries whenever another service supplies this meter's load."""
    entity = row["entity_id"]
    if entity in replacement.entities:
        boundary.covered(row["forecast"])
        boundary.covered(row["baseline_forecast"])
    forecast = row["forecast" if live else "baseline_forecast"]
    expected = boundary.covered(forecast)
    remaining = replacement.remaining(entity, expected, boundary)
    component = LoadComponent(
        entity, forecast.get("version") or digest(forecast), expected, remaining
    )
    return component, forecast


def components(result, boundary, replacement, *, live, unseparated_entities):
    """Compose retained expectation alongside original frozen forecast inputs."""
    residual = result["residual" if live else "residual_baseline"]
    baseline = [residual]
    base = boundary.covered(residual)
    parts = [
        LoadComponent(
            None, residual.get("version") or digest(residual), base, base, unseparated_entities
        )
    ]
    for row in result["devices"]:
        part, forecast = _device_component(row, boundary, replacement, live)
        if part.entity_id not in replacement.entities:
            baseline.append(forecast)
        parts.append(part)
    return parts, baseline
