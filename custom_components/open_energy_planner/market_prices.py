"""Read supported HA market-price actions without provider HTTP or private coordinator access."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from http import HTTPStatus

from aiohttp import ClientError, ClientResponseError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

PRICE_RETRY = timedelta(minutes=10)
RATE_LIMIT_RETRY = timedelta(minutes=30)
ACTION_TIMEOUT_SECONDS = 25
UNKNOWN_AVAILABILITY_FETCH_TIME = time(14, 5)
MAX_REQUEST_DAYS = 2
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _PriceRequest:
    """Keep the validated market identity, local clock and request IDs together."""

    area: str
    currency: str
    local: datetime
    days: dict[date, str]


def _market_identity(area, currency):
    """Require the market and currency supported by this bridge."""
    if not isinstance(area, str) or not area or currency != "EUR":
        raise ValueError("Invalid market price identity")
    return area, currency


def _price_request(request, local):
    """Validate requested Nord Pool days in the market's local calendar."""
    if not isinstance(request, dict) or set(request) != {"market_area", "currency", "days"}:
        raise ValueError("Invalid market price request")
    area, currency = _market_identity(request["market_area"], request["currency"])
    days = request["days"]
    if not isinstance(days, list) or len(days) > MAX_REQUEST_DAYS:
        raise ValueError("Invalid market price days")
    requests = _requested_days(days)
    if any(not 0 <= (day - local.date()).days <= 1 for day in requests):
        raise ValueError("Market price days outside the supported window")
    return _PriceRequest(area, currency, local, requests)


def _requested_days(days):
    """Keep one acknowledged request identity per requested delivery date."""
    requests = {}
    for day_request in days:
        if (
            not isinstance(day_request, dict)
            or set(day_request) != {"date", "request_id"}
            or not isinstance(day_request["request_id"], str)
            or len(day_request["request_id"]) != 32
        ):
            raise ValueError("Invalid market price day request")
        requested_day = date.fromisoformat(day_request["date"])
        if requested_day in requests:
            raise ValueError("Duplicate market price day")
        requests[requested_day] = day_request["request_id"]
    return requests


def _waiting_for_publication(day, local, availability):
    """Never guess the next market day is ready over its current diagnostic state."""
    return day > local.date() and (
        availability is not None
        and availability.state != "on"
        or availability is None
        and local.time() < UNKNOWN_AVAILABILITY_FETCH_TIME
    )


class MarketPriceBridge:
    """Translate app day requests to supported public HA actions with bounded retries.

    A registered provider is selected only when loaded and compatible. Nord Pool
    publishes availability through its diagnostic binary sensor. Prefer that
    signal over a publication-time guess. If the diagnostic entity is disabled,
    allow requests after 14:05 local market time, allowing an hourly HA refresh
    after the usual 13:00 publication. This is a fallback, not a publication SLA.
    """

    def __init__(self, hass):
        """Keep action attempts and undelivered replies local to this HA connection."""
        self.hass = hass
        self.attempts = {}
        self.replies = {}
        self.identity = None
        self.task = None
        self.closed = False

    def start(self, request, client):
        """Run optional provider work independently of command publication and polling."""
        if self.closed or request is None:
            return
        if self.task is None or self.task.done():
            self.task = self.hass.async_create_background_task(
                self.transfer(request, client), "OEP market prices"
            )

    async def transfer(self, request, client):
        """Keep retryable replies and retire acknowledged or permanently rejected payloads."""
        try:
            report = await self.capture(request, datetime.now(UTC))
            await client.request("POST", "/v1/ha/market-prices", report)
            self.replies.clear()
        except ClientResponseError as error:
            if error.status in (
                HTTPStatus.BAD_REQUEST,
                HTTPStatus.CONFLICT,
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            ):
                self.replies.clear()
            _LOGGER.warning("Market price report rejected. Retrying within the provider interval")
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            _LOGGER.warning("Market price transfer failed. Cached prices remain available")

    async def close(self):
        """Cancel and drain owned provider work before unloading the integration."""
        self.closed = True
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def capture(self, request, now):
        """Discover Nord Pool and return an explicit report without unrequested network calls."""
        zone = await dt_util.async_get_time_zone("Europe/Oslo")
        if zone is None:
            raise ValueError("Nord Pool market timezone is unavailable")
        accepted = _price_request(request, now.astimezone(zone))
        entry, reason = self._price_source(accepted.area, accepted.currency)
        identity = (accepted.area, accepted.currency, entry.entry_id if entry is not None else None)
        if identity != self.identity:
            self.attempts, self.replies, self.identity = {}, {}, identity
        self.replies = {
            day: reply
            for day, reply in self.replies.items()
            if day in accepted.days and reply["request_id"] == accepted.days[day]
        }
        self.attempts = {
            day: attempt for day, attempt in self.attempts.items() if day >= accepted.local.date()
        }
        if entry is not None:
            reason = await self._fetch_days(entry, accepted, now)
        return {
            "market_area": accepted.area,
            "currency": accepted.currency,
            "available": entry is not None,
            "reason": reason,
            "responses": list(self.replies.values()),
        }

    def _price_source(self, area, currency):
        """Resolve one loaded official entry, or the reason it cannot be used."""
        entries = self.hass.config_entries.async_entries("nordpool")
        compatible = [
            entry
            for entry in entries
            if (area in entry.data.get("areas", ()) and entry.data.get("currency") == currency)
        ]
        loaded = [entry for entry in compatible if entry.state == ConfigEntryState.LOADED]
        if len(loaded) == 1 and self.hass.services.has_service("nordpool", "get_prices_for_date"):
            return loaded[0], "ready"
        if not entries:
            return None, "not_configured"
        if not compatible:
            return None, "incompatible"
        if len(loaded) > 1:
            return None, "ambiguous"
        return None, "not_loaded"

    async def _fetch_days(self, entry, request, now):
        """Fetch eligible days in request order and retain the last outstanding reason."""
        reason = "ready"
        registry = er.async_get(self.hass)
        sensor = registry.async_get_entity_id(
            "binary_sensor", "nordpool", f"{request.area}-tomorrow_price_available"
        )
        availability = self.hass.states.get(sensor) if sensor else None
        for day in request.days:
            if day in self.replies:
                continue
            if _waiting_for_publication(day, request.local, availability):
                reason = "waiting_for_publication"
                continue
            pending_reason = await self._capture_day(entry, request, day, now)
            if pending_reason is not None:
                reason = pending_reason
        return reason

    async def _capture_day(self, entry, request, day, now):
        """Keep a successful day response or return its retry or publication reason."""
        if now < self.attempts.get(day, now):
            return "request_failed"
        self.attempts[day] = now + PRICE_RETRY
        try:
            response = await self._fetch_day(entry, request.area, request.currency, day)
            if not isinstance(response, dict) or not response.get(request.area):
                return "waiting_for_publication"
            self.replies[day] = {
                "date": day.isoformat(),
                "request_id": request.days[day],
                "data": response,
            }
        except (HomeAssistantError, ClientError, TimeoutError) as error:
            self.attempts[day] = _action_retry_at(error, now)
            return "request_failed"
        return None

    async def _fetch_day(self, entry, area, currency, day):
        """Use the loaded integration's public day action within its existing deadline."""
        async with asyncio.timeout(ACTION_TIMEOUT_SECONDS):
            return await self.hass.services.async_call(
                "nordpool",
                "get_prices_for_date",
                {
                    "config_entry": entry.entry_id,
                    "date": day.isoformat(),
                    "areas": [area],
                    "currency": currency,
                },
                blocking=True,
                return_response=True,
            )


def _action_retry_at(error, now):
    """Distinguish a provider rate limit from an ordinary failed HA action."""
    response = error if isinstance(error, ClientResponseError) else error.__cause__
    if (
        isinstance(response, ClientResponseError)
        and response.status == HTTPStatus.TOO_MANY_REQUESTS
    ):
        return _rate_limit_deadline(response, now)
    return now + PRICE_RETRY


def _rate_limit_deadline(response, now):
    """Honor retry hints surfaced by the Nord Pool service without exposing the response."""
    earliest = now + RATE_LIMIT_RETRY
    value = response.headers.get("Retry-After") if response.headers else None
    if not value:
        return earliest
    try:
        retry_at = (
            now + timedelta(seconds=int(value))
            if value.isascii() and value.isdecimal()
            else parsedate_to_datetime(value)
        )
        return max(earliest, retry_at)
    except (ValueError, TypeError, OverflowError):
        return earliest
