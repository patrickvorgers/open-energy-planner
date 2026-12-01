"""Project bounded reports from the same readers used by the OEP screens."""

import asyncio
from datetime import UTC, datetime, timedelta

from ..activities.api import ACTIVITY_DAY
from ..forecast_quality.api import DAILY_FORECAST_EVIDENCE
from ..prices.api import CURRENT_PRICE_INPUTS
from ..savings.api import DAILY_SAVINGS
from ..savings.runtime import quarter
from .execution import execution_status
from .live import live_energy
from .planning import PlanningToolError, _instant

_SAVINGS_FIELDS = (
    "actual_cost",
    "without_battery_cost",
    "savings",
    "coverage_seconds",
    "estimated_seconds",
)
_PRICE_FIELDS = (
    "start",
    "end",
    "buy_price",
    "sell_price",
    "total_export_price",
    "price_kind",
    "source_id",
)
_ACTIVITY_FIELDS = ("owner", "kind", "title", "state", "started_at", "finished_at")
_QUALITY_FIELDS = (
    "id",
    "title",
    "scope",
    "model",
    "model_label",
    "coverage",
    "daily",
    "metrics",
    "measurement_boundary",
)
_DATE = "Calendar day in YYYY-MM-DD in the installation timezone."
_INSTANT = "ISO 8601 timestamp with an explicit UTC offset."
_MAX_SAVINGS_PERIOD = timedelta(days=32)
_MAX_PRICE_PERIOD = timedelta(hours=6)
_MAX_RECENT_ACTIVITIES = 20
_MAX_QUALITY_SOURCES = 16


def _tool(name, description, properties=None, *, required=()):
    """Describe the exact bounded input shape for one allowed read."""
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {
                key: {"type": "string", "description": value}
                for key, value in (properties or {}).items()
            },
            "required": list(required),
            "additionalProperties": False,
        },
    }


REPORT_TOOLS = (
    _tool(
        "get_savings",
        "Read measured Savings against the without-battery reference over up to 32 days.",
        {"start": _INSTANT, "end": _INSTANT},
        required=("start", "end"),
    ),
    _tool(
        "get_forecast_quality",
        "Read frozen daily forecast accuracy. Supply a solar source ID for an hourly production and irradiance comparison. Defaults to yesterday.",
        {
            "day": _DATE,
            "source_id": "Solar ID from the daily summary. Returns hourly details for this source.",
        },
    ),
    _tool(
        "get_energy_prices",
        "Read current cached import and export tariffs for a window of at most six hours.",
        {"start": _INSTANT, "end": _INSTANT},
    ),
    _tool(
        "get_recent_activity",
        "Read up to 20 retained OEP activities on one day. Defaults to today.",
        {"day": _DATE},
    ),
    _tool(
        "get_execution_status",
        "Compare current battery and EV commands, Home Assistant receipt and accepted measurements.",
        {
            "device_id": "Optional battery or EV charge-point ID. Omit to list observed or planned devices."
        },
    ),
    _tool(
        "get_live_energy",
        "Read current battery and EV observations and the latest measured solar hour per source.",
    ),
)


def _fields(document, names):
    """Allowlist summary fields rather than exposing full browser evidence."""
    return {key: document[key] for key in names if key in document}


def _period(start, end, maximum):
    """Validate increasing aware bounds before entering an evidence reader."""
    try:
        left, right = _instant(start), _instant(end)
        if not timedelta() < right - left <= maximum:
            raise ValueError
        return left, right
    except (ValueError, OverflowError):
        raise PlanningToolError(
            f"Choose increasing timestamps with UTC offsets within {maximum.total_seconds() / 3600:g} hours."
        ) from None


def _quality_source(source):
    """Retain frozen scores and alternatives with their individual coverage."""
    return {
        **_fields(source, _QUALITY_FIELDS),
        "alternatives": [
            _fields(candidate, _QUALITY_FIELDS) for candidate in source.get("alternatives", ())[:4]
        ],
    }


def _hour_key(row):
    """Pair only exactly matching aware hour boundaries, including repeated local hours."""
    return _instant(row["start"]), _instant(row["end"])


def _solar_hourly_source(source):
    """Merge each production hour with matching independent irradiance evidence."""
    radiation = source.get("radiation") or {}
    irradiance = {_hour_key(row): row for row in radiation.get("rows", ())}
    rows = []
    for row in source["rows"]:
        evidence = irradiance.get(_hour_key(row), {})
        rows.append(
            {
                **_fields(
                    row, ("start", "end", "predicted_kwh", "measured_kwh", "evaluation_issue")
                ),
                "forecast_w_m2": evidence.get("forecast_w_m2"),
                "satellite_w_m2": evidence.get("satellite_w_m2"),
            }
        )
    return {
        **_quality_source(source),
        "irradiance": _fields(
            radiation, ("source", "unit", "received_at", "observed_hours", "issue")
        ),
        "hours": rows,
    }


class ReportTools:
    """Read the app's registered owners without creating a second API or provider."""

    def __init__(self, app, planning):
        """Keep service ownership in the existing application composition."""
        self.app = app
        self.planning = planning

    def _result(self, document):
        """Label each answer with the originating OEP installation."""
        return {"installation_id": self.planning.installation_id, **document}

    async def get_savings(self, *, start, end):
        """Report comparable costs, coverage and existing daily or monthly chart totals."""
        left, right = _period(start, end, _MAX_SAVINGS_PERIOD)
        if left != quarter(left) or right != quarter(right):
            raise PlanningToolError("Align the Savings period to quarter-hour boundaries.")
        try:
            result = await asyncio.to_thread(self.app[DAILY_SAVINGS], left, right)
        except OSError:
            raise PlanningToolError("Settlement archive unavailable.") from None
        except ValueError:
            raise PlanningToolError(
                "Choose a Savings period with one historical currency."
            ) from None
        cash = result["cash"]
        return self._result(
            {
                **_fields(result, ("start", "end", "currency", "issue")),
                **_fields(cash, (*_SAVINGS_FIELDS, "expected_seconds", "aggregation", "breakdown")),
                "periods": [_fields(row, ("period", *_SAVINGS_FIELDS)) for row in cash["chart"]],
            }
        )

    async def get_forecast_quality(self, *, day=None, source_id=None):
        """Return one completed local day, preserving missing or incomplete comparisons."""
        result = await self.app[DAILY_FORECAST_EVIDENCE](day, solar_source_id=source_id)
        sources = result["series"]
        project = _solar_hourly_source if source_id is not None else _quality_source
        return self._result(
            {
                **_fields(result, ("day", "timezone", "start", "end", "captured_at")),
                "issues": result["issues"][:_MAX_QUALITY_SOURCES],
                "sources": [project(source) for source in sources[:_MAX_QUALITY_SOURCES]],
                "truncated": max(len(sources), len(result["issues"])) > _MAX_QUALITY_SOURCES,
            }
        )

    async def get_energy_prices(self, *, start=None, end=None):
        """Return cached tariffs that overlap the requested window without repricing a plan."""
        if start is None and end is None:
            left = datetime.now(UTC)
            right = left + _MAX_PRICE_PERIOD
        else:
            left, right = _period(start, end, _MAX_PRICE_PERIOD)
        result = await self.app[CURRENT_PRICE_INPUTS]()
        return self._result(
            {
                **_fields(result, ("as_of", "currency", "coverage", "issue")),
                "start": left.isoformat(),
                "end": right.isoformat(),
                "intervals": [
                    _fields(row, _PRICE_FIELDS)
                    for row in result["intervals"]
                    if _instant(row["start"]) < right and _instant(row["end"]) > left
                ],
            }
        )

    async def get_recent_activity(self, *, day=None):
        """Return recent retained executions without flushing the activity writer."""
        result = await self.app[ACTIVITY_DAY](day=day, limit=_MAX_RECENT_ACTIVITIES)
        return self._result(
            {
                **_fields(result, ("day", "timezone")),
                "has_more": result["next"] is not None,
                "activities": [_fields(row, _ACTIVITY_FIELDS) for row in result["activities"]],
            }
        )

    def get_execution_status(self, *, device_id=None):
        """Return the committed control step, plan receipt and device observations together."""
        return execution_status(self.planning, device_id=device_id)

    def get_live_energy(self):
        """Keep recent battery and EV evidence distinct from hourly Recorder data."""
        return self._result(live_energy(self.app, self.planning.live, self.planning.ev))
