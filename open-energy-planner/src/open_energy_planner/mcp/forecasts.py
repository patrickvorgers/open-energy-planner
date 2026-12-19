"""Read the current accepted forecast and model selection without refreshing providers."""

from datetime import UTC, datetime, timedelta

from ..demand.api import DEMAND_FORECAST_READ
from ..solar.api import SOLAR_RUNTIME
from ..solar.calculation.projection import forecast_window
from .planning import PlanningToolError
from .reports import _INSTANT, _fields, _period, _tool

_MAX_FORECAST_WINDOW = timedelta(hours=25)
_MAX_FORECAST_SOURCES = 24
_MODEL_FIELDS = ("model", "issued_at", "quality", "scope", "valid_until", "weather_version")

FORECAST_TOOLS = (
    _tool(
        "get_current_forecasts",
        "List current forecast models or read one future household, appliance or solar series for up to 25 hours.",
        {
            "source_id": {
                "description": "Use household, an appliance entity ID or solar:<source ID>.",
                "maxLength": 255,
            },
            "start": _INSTANT,
            "end": _INSTANT,
        },
    ),
)


def _consumer_sources(consumer, series):
    """Report source admission even if there is no prediction yet."""
    result = consumer["result"] or {}
    forecasts = {row["entity_id"]: row for row in result.get("devices", ())}
    options = {row["entity_id"]: row for row in consumer["options"]}
    for selected in consumer["selected"]:
        identity = selected["entity_id"]
        current = forecasts.get(identity, {})
        forecast = current.get("forecast")
        series[identity] = (
            {
                "kind": "consumer",
                "name": options.get(identity, {}).get("name", identity),
                "issue": consumer["history_issues"].get(identity) or current.get("issue"),
                "weather_sensitive": current.get("weather_sensitive"),
                "status": current.get("status"),
            },
            forecast,
        )


def _solar_sources(solar, now, series):
    """Use the accepted per-source model and preserve AC and DC estimates separately."""
    if solar.configuration is None:
        return
    forecast = solar.forecast
    energies = forecast_window(forecast.energies, now) if forecast else ()
    by_source = {}
    for energy in energies:
        by_source.setdefault(energy.source_id, []).append(energy)
    sources = solar.document(now, include_learning=False)
    for source in solar.configuration.sources:
        identity = source.source_id
        series["solar:" + identity] = (
            {
                "kind": "solar",
                "measurement_boundary": source.measurement_boundary,
                "active_model": solar.active_model(identity),
                "calibration_status": sources["calibration_status"].get(identity),
                "source_selection": _fields(
                    solar.source_selection.get(identity, {}), ("active", "preferred", "reason")
                ),
            },
            {
                "issued_at": forecast.issued_at.isoformat(),
                "valid_until": forecast.valid_until.isoformat() if forecast.valid_until else None,
                "quality": forecast.quality,
                "steps": [
                    {
                        "start": row.start.isoformat(),
                        "duration_h": row.duration_h,
                        "dc_kwh": row.dc_kwh,
                        "ac_kwh": row.ac_kwh,
                    }
                    for row in by_source.get(identity, ())
                ],
            }
            if forecast and identity in by_source
            else None,
        )


def _series_response(identity, item, window):
    """Return original forecast intervals overlapping the specified window."""
    description, forecast = item
    document = {"source_id": identity, **description, "available": forecast is not None}
    if forecast is not None:
        document.update(_fields(forecast, _MODEL_FIELDS))
    if window is not None:
        left, right = window
        document["start"], document["end"] = left.isoformat(), right.isoformat()
        document["intervals"] = [
            row for row in (forecast or {}).get("steps", ()) if _overlaps(row, left, right)
        ]
    return document


def _overlaps(row, left, right):
    """Retain the original value and timestamp of each overlapping interval."""
    start = datetime.fromisoformat(row["start"])
    return start < right and start + timedelta(hours=row["duration_h"]) > left


class ForecastTools:
    """Read live forecasts from app-owned demand, consumer and solar evidence."""

    def __init__(self, app, planning):
        """Keep model selection and training in the existing owners."""
        self.app = app
        self.planning = planning

    def get_current_forecasts(self, *, source_id=None, start=None, end=None):
        """Return source status or original intervals for one bounded time window."""
        window = None
        if start is not None or end is not None:
            if source_id is None:
                raise PlanningToolError("Select one forecast source for an interval window.")
            window = _period(start, end, _MAX_FORECAST_WINDOW)
        now = datetime.now(UTC)
        demand, consumer = self.app[DEMAND_FORECAST_READ](now)
        series = {
            "household": (
                {"kind": "household", **_fields(demand, ("issue", "status"))},
                demand["forecast"],
            ),
        }
        _consumer_sources(consumer, series)
        _solar_sources(self.app[SOLAR_RUNTIME], now, series)
        result = {"installation_id": self.planning.installation_id, "as_of": now.isoformat()}
        if source_id is not None:
            if source_id not in series:
                raise PlanningToolError("Forecast source is not configured.")
            return {**result, "forecast": _series_response(source_id, series[source_id], window)}
        return {
            **result,
            "sources": [
                _series_response(identity, series[identity], None)
                for identity in list(series)[:_MAX_FORECAST_SOURCES]
            ],
            "truncated": len(series) > _MAX_FORECAST_SOURCES,
        }
