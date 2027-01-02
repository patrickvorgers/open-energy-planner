"""Select published HA prices before direct retrieval without coupling the planner to HA."""

from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..model import MAX_PRICE_POINTS, PriceKind, PricePoint, PriceSeries, PricesUnavailable
from ..policy import PublicationSchedule
from ._parsing import stamp

DISCOVERY_MAX_AGE = timedelta(minutes=2)
MAX_RESPONSE_DAYS = 2


_AVAILABLE_REASONS = frozenset({"ready", "waiting_for_publication", "request_failed"})
_DISCOVERY_REASONS = _AVAILABLE_REASONS | {
    "not_configured",
    "not_loaded",
    "incompatible",
    "ambiguous",
}


def _discovery_responses(body, market_area):
    """Validate the peer discovery envelope before any request state changes."""
    if not isinstance(body, dict) or set(body) != {
        "market_area",
        "currency",
        "available",
        "reason",
        "responses",
    }:
        raise ValueError("Invalid HA price report")
    if body["market_area"] != market_area or body["currency"] != "EUR":
        raise ValueError("HA price area or currency changed")
    _validate_discovery_state(body["available"], body["reason"])
    rows = body["responses"]
    if not isinstance(rows, list) or len(rows) > MAX_RESPONSE_DAYS:
        raise ValueError("Invalid HA price responses")
    return rows


def _validate_discovery_state(available, reason):
    """Admit only recognized availability states with matching boolean evidence."""
    if type(available) is not bool or reason not in _DISCOVERY_REASONS:
        raise ValueError("Invalid HA price discovery")
    if available != (reason in _AVAILABLE_REASONS):
        raise ValueError("Inconsistent HA price discovery")


def _response_day(row):
    """Validate one acknowledgement identity and decode its requested market date."""
    if not isinstance(row, dict) or set(row) != {"date", "request_id", "data"}:
        raise ValueError("Invalid HA price response")
    if not isinstance(row["request_id"], str) or len(row["request_id"]) != 32:
        raise ValueError("Invalid HA price request identity")
    return date.fromisoformat(row["date"])


def _market_point(point):
    """Convert one peer EUR/MWh quote to EUR/kWh and retain its native duration."""
    if type(point["price"]) not in (int, float):
        raise ValueError("Invalid HA market price")
    start, end = stamp(point["start"]), stamp(point["end"])
    return PricePoint(
        start,
        end,
        point["price"] / 1000,
        PriceKind.PUBLISHED,
        int((end - start).total_seconds() / 60),
    )


def _require_complete_day(candidate, day, zone):
    """Reject gaps or partial coverage against the requested Oslo calendar day."""
    left = datetime.combine(day, time(), zone).astimezone(UTC)
    right = datetime.combine(day + timedelta(days=1), time(), zone).astimezone(UTC)
    if (
        candidate.points[0].start != left
        or candidate.points[-1].end != right
        or any(
            first.end != second.start
            for first, second in zip(candidate.points, candidate.points[1:])
        )
    ):
        raise ValueError("Incomplete HA price day")


def _published_day(payload, market_area, now):
    """Normalize one response independently of whether its request is still pending."""
    if not isinstance(payload, dict) or set(payload) != {market_area}:
        raise ValueError("Unexpected HA price area")
    points = payload[market_area]
    if not isinstance(points, list) or not points or len(points) > MAX_PRICE_POINTS:
        raise ValueError("Invalid HA price intervals")
    return PriceSeries(
        "nord_pool",
        market_area,
        "EUR",
        now,
        None,
        None,
        tuple(_market_point(point) for point in points),
    )


class AutomaticPublishedPrices:
    """Own transient HA discovery and pending day requests, retaining durable prices elsewhere.

    The authenticated HA bridge supplies discovery and action responses. Missing
    or incompatible installations select the direct adapter. A selected HA source
    retains its retry boundary during publication delays and service failures.
    """

    SOURCE_ID = "nord_pool"
    PUBLICATION_SCHEDULE = PublicationSchedule()

    def __init__(self, market_area, direct):
        """Bind one contract area and its existing direct published-price adapter."""
        self.market_area = market_area
        self.direct = direct
        self.zone = ZoneInfo("Europe/Oslo")
        self.reported_at = None
        self.available = None
        self.reason = "discovering"
        self.pending = {}
        self.responses = {}
        self.started_at = None
        self.last_transport = None

    def selected(self, now):
        """Return HA eligibility only while its authenticated discovery report is fresh."""
        return (
            self.available
            if self.reported_at and timedelta() <= now - self.reported_at <= DISCOVERY_MAX_AGE
            else None
        )

    async def fetch_day(self, day, now):
        """Delegate absent HA configurations, otherwise request a day through the HA bridge."""
        selected = self.selected(now)
        if day in self.responses:
            self.last_transport = "Home Assistant"
            return self.responses.pop(day)
        if self.started_at is None:
            self.started_at = now
        if self.reported_at is None:
            use_direct = now - self.started_at >= DISCOVERY_MAX_AGE
        else:
            use_direct = selected is not True
        if use_direct:
            self.last_transport = "Direct"
            candidate = await self.direct.fetch_day(day, now)
            self.pending.pop(day, None)
            self.responses.pop(day, None)
            return candidate
        self.pending.setdefault(day, uuid4().hex)
        raise PricesUnavailable("home_assistant_prices_pending")

    def request(self, now):
        """Return wholesale requests, pruning pending and queued days to market today/tomorrow.

        Snapshot reads call this on the event loop without yielding. Expired
        transient work is removed from both dictionaries, never durable prices.
        """
        today = now.astimezone(self.zone).date()
        self.pending = {
            day: token for day, token in self.pending.items() if 0 <= (day - today).days <= 1
        }
        self.responses = {
            day: response
            for day, response in self.responses.items()
            if 0 <= (day - today).days <= 1
        }
        return {
            "market_area": self.market_area,
            "currency": "EUR",
            "days": [
                {"date": day.isoformat(), "request_id": self.pending[day]}
                for day in sorted(self.pending)
            ],
        }

    def receive(self, body, now):
        """Validate the full report before updating discovery and queuing matching responses.

        Returns:
            A tuple of eligibility change and validated matching day/series pairs.
            Obsolete request identities are acknowledged without queuing prices.

        Raises:
            ValueError: If identities, prices or full-day coverage are invalid.
            TypeError: If a payload value has an unsupported type.
            KeyError: If required interval fields are missing.
            OverflowError: If a numeric or date value exceeds supported bounds.
        """
        candidates = self._matching_responses(body, now)
        changed = self.available != body["available"]
        self.available, self.reason, self.reported_at = body["available"], body["reason"], now
        for day, candidate in candidates:
            self.responses[day] = candidate
            self.pending.pop(day, None)
        return changed, candidates

    def _matching_responses(self, body, now):
        """Validate every day before admitting matching requests from the batch."""
        candidates = []
        seen = set()
        for row in _discovery_responses(body, self.market_area):
            day = _response_day(row)
            if not body["available"] or day in seen:
                raise ValueError("Unrequested HA price day")
            seen.add(day)
            candidate = _published_day(row["data"], self.market_area, now)
            _require_complete_day(candidate, day, self.zone)
            if day in self.pending and row["request_id"] == self.pending[day]:
                candidates.append((day, candidate))
        return candidates

    def document(self, now):
        """Expose the selected transport separately from price coverage and forecast preferences."""
        selected = self.selected(now)
        discovery_expired = (
            self.started_at is not None and now - self.started_at >= DISCOVERY_MAX_AGE
        )
        return {
            "mode": "automatic",
            "selected": None
            if self.reported_at is None and not discovery_expired
            else "home_assistant_nord_pool"
            if selected
            else "nord_pool_direct",
            "reason": self.reason
            if selected is not None
            else "discovering"
            if self.reported_at is None and not discovery_expired
            else "connection_stale",
        }


def bridge(prices):
    """Return only an active HA source, excluding retained resources of invalid configuration."""
    if getattr(prices, "configuration_issue", None):
        return None
    service = getattr(prices, "service", prices)
    source = getattr(service, "published", None)
    return source if isinstance(source, AutomaticPublishedPrices) else None
