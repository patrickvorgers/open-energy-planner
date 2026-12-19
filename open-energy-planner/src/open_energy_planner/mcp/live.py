"""Expose live and retained energy readings with explicit source timing."""

from datetime import UTC, datetime, timedelta

from ..home_assistant.observations import capture_deadline
from ..solar.api import SOLAR_RUNTIME
from ..solar.learning import production_hours
from .planning import _ev_report

_MAX_SOURCES = 24


def _battery_readings(live, now):
    """Read fresh battery roles independently of other live energy channels."""
    return _observed_readings(live, now, ("battery.",))


def _observed_readings(live, now, prefixes):
    """Keep accepted normalized values and explicit nulls for stale captures."""
    report = live.report if live else None
    if report is None or live.configuration is None:
        return {"captured_at": None, "readings": []}
    bindings = {binding.key: binding for binding in live.configuration.bindings}
    return {
        "captured_at": report.captured_at.isoformat(),
        "readings": [
            {
                "key": reading.key,
                "value": reading.value
                if capture_deadline(bindings[reading.key], report) > now
                else None,
                "unit": reading.unit,
                "observed_at": reading.observed_at.isoformat(),
            }
            for reading in report.readings
            if reading.key.startswith(prefixes) and reading.key in bindings
        ][:_MAX_SOURCES],
        "issues": [
            {"key": issue.key, "reason": issue.reason}
            for issue in report.issues
            if issue.key.startswith(prefixes)
        ][:_MAX_SOURCES],
    }


def _last_solar_hour(history, now):
    """Use only the last complete measured hour with a valid preceding meter anchor."""
    hours = production_hours(history, now)
    if not hours:
        return None
    start = max(hours)
    end = start + timedelta(hours=1)
    return {"start": start.isoformat(), "end": end.isoformat(), "measured_kwh": hours[start]}


def live_energy(app, live, ev, *, now=None):
    """Read installed battery roles, Recorder production and fresh EV connections."""
    now = datetime.now(UTC) if now is None else now
    solar = app[SOLAR_RUNTIME]
    sources = solar.configuration.sources if solar.configuration else ()
    ev_observation = _ev_report(ev, now, {})
    if ev_observation is not None:
        ev_observation["points"] = [
            {key: value for key, value in point.items() if key != "plan_observed_at"}
            for point in ev_observation["points"][:_MAX_SOURCES]
        ]
    return {
        "as_of": now.isoformat(),
        "battery": _battery_readings(live, now),
        "grid_and_household": _observed_readings(live, now, ("grid.power", "household.power")),
        "solar": [
            {
                "source_id": source.source_id,
                "measurement_boundary": source.measurement_boundary,
                "latest_complete_hour": _last_solar_hour(
                    solar.histories.get(source.entity_id), now
                ),
            }
            for source in sources[:_MAX_SOURCES]
        ],
        "ev": ev_observation,
    }
