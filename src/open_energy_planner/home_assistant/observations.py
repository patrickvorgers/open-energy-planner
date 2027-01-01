"""Typed measurement inputs and snapshot assembly, independent of HA and HTTP."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Protocol
from uuid import uuid4

from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.installation.model import InstallationProblem, slice_interval
from open_energy_planner.notifications.model import NoticeText
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.runtime.diagnostics.input_expiry import (
    future_input_notice,
    report_expiry_notice,
    required_measurement_notice,
)

MAX_OBSERVATION_AGE_SECONDS = 300


@dataclass(frozen=True)
class SourceSpec:
    """Describe one app-owned sensor role and its measurement interpretation.

    Values arrive normalized as W, kWh or percent according to quantity. A power
    multiplier of -1 reverses the selected sensor's sign. Grid import and battery
    discharge use the positive convention. maximum_age_s bounds integration capture age.
    Original HA report and device sample times remain provenance only for snapshot
    admission. Measured calibration separately requires fresh explicit device samples.
    Required controls whether an unusable source blocks planning readiness.
    """

    key: str
    entity_id: str
    quantity: str
    required: bool
    multiplier: int
    maximum_age_s: float
    timestamp_attribute: str | None


@dataclass(frozen=True)
class SourceConfiguration:
    """Freeze a source revision and its selected sensor bindings."""

    revision: str
    bindings: tuple[SourceSpec, ...]


@dataclass(frozen=True)
class Observation:
    """Record a normalized value with entity identity and distinct sample/report timestamps."""

    key: str
    entity_id: str
    value: float
    unit: str
    observed_at: datetime
    reported_at: datetime
    timestamp_kind: str


@dataclass(frozen=True)
class ObservationIssue:
    """Record an unavailable/unusable source without replacing its measurement with zero."""

    key: str
    entity_id: str
    reason: str


@dataclass(frozen=True)
class ObservationReport:
    """Freeze one complete capture, its source revision and explicit readings/issues."""

    version: str
    config_revision: str
    captured_at: datetime
    readings: tuple[Observation, ...]
    issues: tuple[ObservationIssue, ...]
    location: SiteLocation | None = None
    battery_override_boundary: str | None = None


@dataclass(frozen=True)
class PlanningBasis:
    """Independent versioned forecast/price data and configured physical limits.

    Current measured power is never substituted for future energy or prices.
    A provider must supply a new basis once coverage or source validity expires.
    """

    config_revision: str
    forecast_version: str
    price_version: str
    valid_until: datetime
    problem: InstallationProblem
    contract_version: str | None = None
    tariff_evidence: tuple = ()
    bonus_evidence: tuple = ()
    demand_evidence: tuple = ()
    solar_evidence: tuple = ()
    expiry_source: str | None = None
    avoided_expiring_prices: tuple[str, ...] = ()
    price_cutoff: datetime | None = None

    def __post_init__(self):
        """Require named input versions, aware validity and a validated physical problem."""
        if not all(
            isinstance(value, str) and value.strip()
            for value in (
                self.config_revision,
                self.forecast_version,
                self.price_version,
            )
        ):
            raise ValueError("Explicit configuration, forecast and price versions are required")
        if not isinstance(self.valid_until, datetime) or self.valid_until.utcoffset() is None:
            raise ValueError("Future-input validity requires a timezone")
        if not isinstance(self.problem, InstallationProblem):
            raise TypeError("Future-input basis requires a validated problem")

    def require_fresh(self, now: datetime) -> None:
        """Reject an expired basis with the deadline and source it carries."""
        if self.valid_until <= now:
            raise InputsUnavailable(
                "forecast_or_prices_invalid",
                block_text=future_input_notice(self.expiry_source, self.valid_until),
                retains_commands=True,
            )


class BasisSource(Protocol):
    """Provide a nonblocking view of independently versioned future inputs."""

    def current(
        self,
        configuration: SourceConfiguration,
        now: datetime,
        *,
        report: ObservationReport | None = None,
        island_mode: bool = False,
    ) -> PlanningBasis | None:
        """Return cached forecast/prices for the configuration or None when unavailable."""
        ...


class InputsUnavailable(ValueError):
    """A safe, visible readiness reason rather than fabricated replacement data."""

    def __init__(
        self, reason: str, *, block_text: NoticeText | None = None, retains_commands=False
    ):
        """Carry the rejecting input's evidence when the boundary can identify it."""
        super().__init__(reason)
        self.block_text = block_text
        self.retains_commands = retains_commands


def capture_deadline(spec: SourceSpec, report: ObservationReport):
    """Expire the current integration capture without assigning a heartbeat to sensor timestamps."""
    return min(
        report.captured_at + timedelta(seconds=MAX_OBSERVATION_AGE_SECONDS),
        report.captured_at + timedelta(seconds=spec.maximum_age_s),
    )


def _current_forecast_intervals(basis, revision, now):
    """Require a matching, current forecast horizon and remove its elapsed energy."""
    _require_forecast_basis(basis, revision, now)
    intervals = tuple(
        step
        for step in basis.problem.intervals
        if step.start + timedelta(hours=step.duration_h) > now
    )
    if not intervals or intervals[0].start > now:
        raise InputsUnavailable("forecast_or_prices_have_no_current_coverage")
    first = intervals[0]
    if first.start < now:
        intervals = (
            slice_interval(first, now, first.start + timedelta(hours=first.duration_h)),
            *intervals[1:],
        )
    return intervals


def _require_forecast_basis(basis, revision, now):
    """Keep availability, binding and expiry checks ahead of interval clipping."""
    if basis is None:
        raise InputsUnavailable("forecast_or_prices_unavailable")
    if basis.config_revision != revision or not basis.forecast_version or not basis.price_version:
        raise InputsUnavailable("forecast_or_prices_invalid")
    basis.require_fresh(now)


def required_for_grid_mode(spec, island_mode):
    """An electrically disconnected grid can lack readings while all other requirements persist."""
    return spec.required and not (island_mode and spec.key.startswith("grid."))


def report_capture_is_fresh(captured_at, now):
    """Use the same capture deadline for planning and displayed source status."""
    return 0 <= (now - captured_at).total_seconds() < MAX_OBSERVATION_AGE_SECONDS


class SnapshotAssembler:
    """Combine validated current observations with independent future forecasts and prices."""

    def expiry(self, configuration, report, now, *, island_mode=False):
        """Return the earliest required-source/report deadline or raise InputsUnavailable."""
        if report.config_revision != configuration.revision:
            raise InputsUnavailable("report_configuration_mismatch")
        if not report_capture_is_fresh(report.captured_at, now):
            raise InputsUnavailable(
                "report_expired", block_text=report_expiry_notice(report.captured_at, now)
            )
        readings = {reading.key: reading for reading in report.readings}
        issues = {issue.key for issue in report.issues}
        deadlines = [report.captured_at + timedelta(seconds=MAX_OBSERVATION_AGE_SECONDS)]
        for spec in configuration.bindings:
            if not required_for_grid_mode(spec, island_mode):
                continue
            reading = readings.get(spec.key)
            if spec.key in issues or reading is None:
                raise InputsUnavailable("required_measurement_unavailable")
            deadline = capture_deadline(spec, report)
            if now >= deadline:
                raise InputsUnavailable(
                    "required_measurement_expired",
                    block_text=required_measurement_notice(spec, deadline),
                )
            deadlines.append(deadline)
        return min(deadlines)

    def build(self, configuration, report, basis, now, *, island_mode=False):
        """Create immutable planning input with measured SoC and independently versioned forecasts.

        Clip a partially elapsed forecast interval using its average energy rate. Do
        not extrapolate present power into future load/PV. Bound validity by both source
        ages and future-input validity, retaining the original observation evidence.
        """
        until = self.expiry(configuration, report, now, island_mode=island_mode)
        intervals = _current_forecast_intervals(basis, configuration.revision, now)
        until = min(until, basis.valid_until)
        return InputSnapshot(
            snapshot_id=str(uuid4()),
            config_revision=configuration.revision,
            measured_at=report.captured_at,
            measurement_version=report.version,
            forecast_version=basis.forecast_version,
            price_version=basis.price_version,
            problem=replace(basis.problem, intervals=intervals),
            source="home_assistant",
            maximum_input_age_s=(until - report.captured_at).total_seconds(),
            measurement_evidence=report.readings,
            source_configuration=configuration.bindings,
            measurement_issues=report.issues,
            contract_version=basis.contract_version,
            tariff_evidence=basis.tariff_evidence,
            avoided_expiring_prices=basis.avoided_expiring_prices,
            price_cutoff=basis.price_cutoff,
            bonus_evidence=basis.bonus_evidence,
            demand_evidence=basis.demand_evidence,
            solar_evidence=basis.solar_evidence,
            site_location=report.location,
            battery_override_boundary=report.battery_override_boundary,
            future_valid_until=basis.valid_until,
            future_expiry_source=basis.expiry_source,
        )
