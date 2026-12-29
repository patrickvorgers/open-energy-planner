"""Project bounded reports from the same readers used by the OEP screens."""

import asyncio
from datetime import UTC, datetime, timedelta

from ..activities.api import ACTIVITY_DAY, EVENTS
from ..forecast_quality.api import DAILY_FORECAST_EVIDENCE
from ..prices.api import CACHED_PRICE_STATUS, CURRENT_PRICE_INPUTS
from ..prices.model import PriceCoverage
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
    "market_price",
    "bonus_issue",
)
_ACTIVITY_FIELDS = (
    "owner",
    "kind",
    "title",
    "state",
    "started_at",
    "finished_at",
    "detail",
    "usable",
)
_MAX_SAVINGS_GAPS = 12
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
                key: {
                    "type": "string",
                    **(value if isinstance(value, dict) else {"description": value}),
                }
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
        "Read frozen daily forecast accuracy. Supply a source ID for hourly actuals and forecasts, including irradiance for solar. Defaults to yesterday.",
        {
            "day": _DATE,
            "source_id": {
                "description": "ID from the daily summary. Returns hourly details for this source.",
                "maxLength": 255,
            },
        },
    ),
    _tool(
        "get_energy_prices",
        "Read current cached import and export tariffs for a window of at most six hours.",
        {"start": _INSTANT, "end": _INSTANT},
    ),
    _tool(
        "get_recent_activity",
        "Read retained OEP activity with an optional filter and cursor, plus current and upcoming work.",
        {
            "day": _DATE,
            "kind": "Activity type from a history row.",
            "before": {
                "description": "Use the next cursor returned in this result.",
                "maxLength": 96,
            },
        },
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


def _price_window(result, left, right):
    """Trim the ordered cache to overlapping rows and classify this window's usable coverage."""
    rows = []
    covered_until = left
    for row in result["intervals"]:
        start, end = _instant(row["start"]), _instant(row["end"])
        if start >= right:
            break
        if end <= left:
            continue
        rows.append(_fields(row, _PRICE_FIELDS))
        if start <= covered_until:
            covered_until = max(covered_until, end)
    if covered_until >= right:
        return rows, PriceCoverage.READY, None
    if rows:
        return rows, PriceCoverage.SHORTENED_HORIZON, "price_window_incomplete"
    return rows, PriceCoverage.UNAVAILABLE, result.get("issue") or "price_window_unavailable"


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


def _hourly_source(source):
    """Include one source's hourly actuals, prediction and optional solar irradiance."""
    radiation = source.get("radiation") or {}
    irradiance = {_hour_key(row): row for row in radiation.get("rows", ())}
    rows = []
    for row in source["rows"]:
        evidence = irradiance.get(_hour_key(row), {})
        rows.append(
            {
                **_fields(
                    row,
                    (
                        "start",
                        "end",
                        "predicted_kwh",
                        "measured_kwh",
                        "measurement_basis",
                        "evaluation_issue",
                    ),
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


def _savings_day(report, left, right, detail):
    """Describe gaps in the requested period without dropping the finalized date."""
    missing = {}
    truncated = False
    for kind, scenario in report["scenarios"].items():
        ranges = [
            entry
            for entry in scenario.get("missing", ())
            if _instant(entry["start"]) < right and _instant(entry["end"]) > left
        ]
        if ranges:
            truncated |= detail and len(ranges) > _MAX_SAVINGS_GAPS
            missing[kind] = (
                [_fields(entry, ("start", "end", "reason")) for entry in ranges[:_MAX_SAVINGS_GAPS]]
                if detail
                else sorted({entry["reason"] for entry in ranges})
            )
    return {
        **_fields(report, ("day", "finalized_at", "evaluated_at")),
        "missing": missing,
        "missing_ranges_truncated": truncated,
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
                "days": [
                    _savings_day(report, left, right, len(result["days"]) <= 2)
                    for report in result["days"]
                ],
                "details_truncated": result["details_truncated"],
            }
        )

    async def get_forecast_quality(self, *, day=None, source_id=None):
        """Return one completed local day, preserving missing or incomplete comparisons."""
        result = await self.app[DAILY_FORECAST_EVIDENCE](day, source_id=source_id)
        sources = result["series"]
        project = _hourly_source if source_id is not None else _quality_source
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
        window = None if start is None and end is None else _period(start, end, _MAX_PRICE_PERIOD)
        result = await self.app[CURRENT_PRICE_INPUTS]()
        if window is None:
            as_of = result.get("as_of")
            left = _instant(as_of) if as_of else datetime.now(UTC)
            window = left, left + _MAX_PRICE_PERIOD
        left, right = window
        rows, coverage, issue = _price_window(result, left, right)
        source_status = self.app[CACHED_PRICE_STATUS]()
        return self._result(
            {
                **_fields(result, ("as_of", "currency", "contract_version")),
                "coverage": coverage,
                "issue": issue,
                "source_status": _fields(
                    source_status,
                    (
                        "status",
                        "market_area",
                        "requested_until",
                        "covered_until",
                        "source_status",
                        "source_preferences",
                        "forecast_selection",
                        "published_source",
                    ),
                ),
                "start": left.isoformat(),
                "end": right.isoformat(),
                "intervals": rows,
            }
        )

    async def get_recent_activity(self, *, day=None, kind=None, before=None):
        """Read a history page and snapshot current work without flushing or scheduling tasks."""
        result = await self.app[ACTIVITY_DAY](
            day=day, kind=kind, before=before, limit=_MAX_RECENT_ACTIVITIES
        )
        current = self.app[EVENTS].snapshot()
        return self._result(
            {
                **_fields(result, ("day", "timezone", "next")),
                "has_more": result["next"] is not None,
                "activities": [_fields(row, _ACTIVITY_FIELDS) for row in result["activities"]],
                "current": {
                    **_fields(current, ("history_available", "lost_updates")),
                    "health": [
                        _fields(row, ("owner", "state", "detail"))
                        for row in current["health"][:_MAX_RECENT_ACTIVITIES]
                    ],
                    "running": [
                        _fields(row, _ACTIVITY_FIELDS)
                        for row in current["running"][:_MAX_RECENT_ACTIVITIES]
                    ],
                    "scheduled": [
                        _fields(row, ("owner", "kind", "title", "due_at"))
                        for row in sorted(current["scheduled"], key=lambda row: row["due_at"])[
                            :_MAX_RECENT_ACTIVITIES
                        ]
                    ],
                },
            }
        )

    def get_execution_status(self, *, device_id=None):
        """Return the committed control step, plan receipt and device observations together."""
        return execution_status(self.planning, device_id=device_id)

    def get_live_energy(self):
        """Keep recent battery and EV evidence distinct from hourly Recorder data."""
        return self._result(live_energy(self.app, self.planning.live, self.planning.ev))
