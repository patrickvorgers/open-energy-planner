"""Validate effective Home Assistant tariffs and track bounded peer requests."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from re import fullmatch
from uuid import uuid4

from open_energy_planner.notifications.model import NoticeText
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES, PLANNING_HORIZON_HOURS
from open_energy_planner.prices.model import PriceBasis, PriceKind, PricePoint, PriceSeries

STEP = timedelta(minutes=FINE_INTERVAL_MINUTES)
COVERAGE_BUFFER = timedelta(minutes=15)
REFRESH_INTERVAL = timedelta(minutes=5)
RATE_LIFETIME = timedelta(minutes=15)
# One HA poll may serially transfer discovery, a test and a runtime action.
REQUEST_TIMEOUT = timedelta(seconds=75)
MAX_PRICE = 1_000_000


def script_entity(value):
    """Require a Home Assistant script entity identifier."""
    if not isinstance(value, str) or not fullmatch(r"script\.[a-z0-9_]{1,120}", value):
        raise ValueError("Choose a Home Assistant script")
    return value


def requested_slots(start, end):
    """Use UTC quarter boundaries even across a repeated local clock hour."""
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Script slots require explicit UTC offsets")
    start = start.astimezone(UTC)
    start = start.replace(
        minute=start.minute // FINE_INTERVAL_MINUTES * FINE_INTERVAL_MINUTES,
        second=0,
        microsecond=0,
    )
    if not start < end <= start + timedelta(hours=PLANNING_HORIZON_HOURS + 1):
        raise ValueError("Unsupported tariff horizon")
    return tuple(
        (start + index * STEP, start + (index + 1) * STEP)
        for index in range(-((start - end) // STEP))
    )


@dataclass(frozen=True)
class ScriptRate:
    """An effective rate for one requested quarter, in contract currency per kWh."""

    start: datetime
    end: datetime
    import_rate: float
    export_rate: float

    def document(self):
        """Return the preview representation of the accepted interval."""
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "import": self.import_rate,
            "export": self.export_rate,
        }


class ScriptResponseError(ValueError):
    """Owned rate validation guidance suitable for the user interface."""


def _available_slots(slots, available_until):
    """Shorten the request only at a declared, requested quarter boundary."""
    if available_until is None:
        return slots
    if not isinstance(available_until, str):
        raise ScriptResponseError("Script availability must end at a requested quarter boundary")
    limit = datetime.fromisoformat(available_until)
    for count, (_, end) in enumerate(slots, start=1):
        if end == limit:
            return slots[:count]
    raise ScriptResponseError("Script availability must end at a requested quarter boundary")


def _price_row(row):
    """Validate a single interval and both bounded final rates."""
    if not isinstance(row, dict) or set(row) != {"start", "end", "import", "export"}:
        raise ScriptResponseError("Invalid script price interval")
    start, end = (datetime.fromisoformat(row[key]) for key in ("start", "end"))
    values = (row["import"], row["export"])
    if any(type(value) not in (int, float) or not abs(value) <= MAX_PRICE for value in values):
        raise ScriptResponseError(f"Invalid script price at {start.isoformat()}")
    return ScriptRate(start, end, *values)


def script_rates(response, slots, currency):
    """Require exactly one finite signed price pair for each requested interval."""
    if not isinstance(response, dict) or set(response) - {"currency", "available_until"} != {
        "prices"
    }:
        raise ScriptResponseError("Expected prices from the Home Assistant script")
    if response.get("currency", currency) != currency:
        raise ScriptResponseError(f"Expected script prices in {currency}")
    slots = _available_slots(slots, response.get("available_until"))
    rows = response["prices"]
    rates = _index_script_rates(rows, slots)
    for start, end in slots:
        if (start, end) not in rates:
            raise ScriptResponseError(
                f"Missing script prices for {start.isoformat()} to {end.isoformat()}"
            )
    return tuple(rates[slot] for slot in slots)


def _index_script_rates(rows, slots):
    """Validate each row and reject duplicate or unexpected intervals."""
    if not isinstance(rows, list) or len(rows) > len(slots):
        raise ScriptResponseError("Unexpected number of script price intervals")
    expected = frozenset(slots)
    rates = {}
    for row in rows:
        rate = _price_row(row)
        interval = (rate.start, rate.end)
        if interval not in expected or interval in rates:
            raise ScriptResponseError(
                f"Unexpected or overlapping script interval at {rate.start.isoformat()}"
            )
        rates[interval] = rate
    return rates


@dataclass
class ScriptRequest:
    """Correlate a bounded HA action with the original immutable requested slots."""

    entity: str
    currency: str
    slots: tuple
    created_at: datetime
    request_id: str
    rates: tuple = ()
    error: str | None = None

    def pending(self, now):
        """Return whether the action can still produce its first accepted response."""
        return not self.rates and self.error is None and now < self.created_at + REQUEST_TIMEOUT

    def needs_refresh(self, now, end):
        """Refresh expired coverage immediately, with backoff after a failed attempt."""
        if self.pending(now):
            return False
        if self.rates and (not self.available_at(now) or self.slots[-1][1] < end):
            return True
        return now >= self.created_at + REFRESH_INTERVAL

    def available_at(self, now):
        """Only reuse rates that still cover the current instant."""
        return (
            self.slots[0][0] <= now < self.rates[-1].end and now < self.created_at + RATE_LIFETIME
        )

    def receive(self, response):
        """Keep validation errors separate from successfully accepted rates."""
        try:
            if response is None:
                raise ScriptResponseError("The Home Assistant script did not return rates.")
            self.rates = script_rates(response, self.slots, self.currency)
        except ScriptResponseError as error:
            self.error = str(error)
        except (ValueError, TypeError, OverflowError):
            self.error = "The script returned an invalid timestamp. Use ISO 8601 with a UTC offset."

    @property
    def proof_valid_until(self):
        """Return the deadline for using this test to save a script selection."""
        return self.created_at + RATE_LIFETIME

    def test_document(self, now):
        """Return the correlated preview or the state of its bounded action."""
        if self.rates:
            return {
                "prices": [row.document() for row in self.rates],
                "valid_until": self.proof_valid_until.isoformat(),
                "available_until": self.rates[-1].end.isoformat()
                if len(self.rates) < len(self.slots)
                else None,
            }
        if self.pending(now):
            return {"pending": True}
        return {"error": self.error or "Home Assistant script test timed out"}

    def document(self):
        """Send absolute slot bounds and the selected script over the peer channel."""
        return {
            "request_id": self.request_id,
            "entity_id": self.entity,
            "currency": self.currency,
            "start": self.slots[0][0].isoformat(),
            "end": self.slots[-1][1].isoformat(),
        }


class TariffScripts:
    """Keep independent test and runtime mailboxes on the app event loop."""

    def __init__(self):
        """Start without cached rates or a discovered HA script catalogue."""
        self.catalogue = None
        self.catalogue_at = None
        self.currency = None
        self.test = None
        self.test_version = None
        self.runtime = None
        self.accepted = None

    def _new_request(self, entity, currency, slots, now):
        """Create a unique peer work item tied to a known script."""
        return ScriptRequest(script_entity(entity), currency, slots, now, uuid4().hex)

    def start_test(self, entity, currency, now, contract_version):
        """Request a four-quarter preview and bind its proof to the saved contract version."""
        entity = script_entity(entity)
        if self.catalogue is None or entity not in self.catalogue:
            raise ValueError("The selected script is unavailable in Home Assistant")
        if self.test and self.test.pending(now):
            raise ValueError("A script test is already running")
        self.test = self._new_request(entity, currency, requested_slots(now, now + 3 * STEP), now)
        self.test_version = contract_version
        return self.test.request_id

    def proved(self, entity, currency, version, now):
        """Check that the exact new script selection was recently tested."""
        test = self.test
        return bool(
            test
            and test.rates
            and test.entity == entity
            and test.currency == currency
            and self.test_version == version
            and now < test.proof_valid_until
        )

    def _refresh(self, entity, currency, now, end):
        """Schedule one bounded action when cached requests are no longer sufficient."""
        runtime = self.runtime
        same_source = runtime and (runtime.entity, runtime.currency) == (entity, currency)
        if not same_source or runtime.needs_refresh(now, end):
            slots = requested_slots(now, end + COVERAGE_BUFFER)
            self.runtime = self._new_request(entity, currency, slots, now)

    def prices(self, contract, now, end):
        """Schedule fresh script rates and use previously accepted coverage if available."""
        if contract.currency != self.currency:
            return None
        self._refresh(contract.tariff_script, contract.currency, now, end)
        return self.accepted_prices(contract, now)

    def accepted_prices(self, contract, now):
        """Read current script rates without issuing any new work."""
        accepted = self.accepted
        if accepted is None or self.currency != contract.currency:
            return None
        if (accepted.entity, accepted.currency) != (contract.tariff_script, contract.currency):
            return None
        if not accepted.available_at(now):
            return None
        return PriceSeries(
            "home_assistant_script",
            contract.market_area,
            contract.currency,
            accepted.created_at,
            None,
            accepted.created_at + RATE_LIFETIME,
            tuple(
                PricePoint(
                    rate.start,
                    rate.end,
                    rate.import_rate,
                    PriceKind.PUBLISHED,
                    FINE_INTERVAL_MINUTES,
                    export_value=rate.export_rate,
                )
                for rate in accepted.rates
            ),
            basis=PriceBasis.EFFECTIVE,
        )

    def problem(self, contract):
        """Name the script and distinguish missing evidence from rejected rates."""
        detail = "It has not supplied usable rates for the current period."
        job = self.runtime
        if contract.currency != self.currency:
            detail = "The Home Assistant currency is unavailable or has changed."
        elif job and job.entity == contract.tariff_script and job.error:
            detail = job.error
        return NoticeText(
            "Home Assistant script rates are unavailable",
            f"{contract.tariff_script}. {detail} Test the script in Contract settings.",
            "Check tariff source",
            "/contract",
        )

    def request(self, now, entity):
        """Expose current work and request a catalogue refresh over the connected peer."""
        return {
            "discover": self.catalogue_at is None or now >= self.catalogue_at + REFRESH_INTERVAL,
            "jobs": [job.document() for job in self._offered_jobs(now, entity)],
        }

    def _offered_jobs(self, now, entity):
        """Offer tests and active runtime work in bounded dispatch order."""
        if self.test and self.test.pending(now):
            yield self.test
        if self.runtime and self.runtime.entity == entity and self.runtime.pending(now):
            yield self.runtime

    def complete(self, request_id, response, now, entity):
        """Replace accepted runtime rates only after a successful matching response."""
        job = next(
            (job for job in self._offered_jobs(now, entity) if request_id == job.request_id),
            None,
        )
        if job is None:
            return
        job.receive(response)
        if job is self.runtime and job.rates:
            self.accepted = job


def catalogue_document(rows):
    """Accept an installation-local list of script identifiers and display names."""
    if not isinstance(rows, list) or len(rows) > 1024:
        raise ValueError("Invalid script catalogue")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"entity_id", "name"}:
            raise ValueError("Invalid script catalogue entry")
        name = row["name"]
        if not isinstance(name, str) or not 1 <= len(name) <= 200:
            raise ValueError("Invalid script name")
        result[script_entity(row["entity_id"])] = name
    return result
