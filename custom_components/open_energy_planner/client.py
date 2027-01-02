"""Only local HTTP and JSON. Never import the app package."""

import json
import logging
from dataclasses import dataclass
from http import HTTPStatus
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4

from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout, Fingerprint

from .const import BUILD_INFO, release_number
from .plan_status_watch import WATCH_PATH, WATCH_TIMEOUT_SECONDS, plan_status_cursor
from .wire_limits import (
    MAX_API_RESPONSE_BYTES,
    MAX_APPLIANCE_RESPONSE_BYTES,
    MAX_SNAPSHOT_RESPONSE_BYTES,
)

RESPONSE_READ_CHUNK_BYTES = 16384

HTTP_TIMEOUT_SECONDS = 5
HA_REQUESTS_PATH = "/v1/ha/requests"
TARIFF_TEST_WATCH_PATH = "/v1/ha/tariff-scripts/test/watch"
FORECAST_HISTORY_PATH = "/v1/forecast-quality/history"
FAILURE_LOG_INTERVAL_SECONDS = 300
OPTIONAL_HISTORY_OPERATIONS = {
    ("POST", FORECAST_HISTORY_PATH),
    ("POST", "/v1/settlement"),
    ("POST", "/v1/ha/monthly-peak"),
}
_LOGGER = logging.getLogger(__name__)


@dataclass
class _ExchangeTiming:
    """Track dispatch through response headers separately from reading the body."""

    started: float
    correlation: str | None
    response_started: float | None = None

    def phase(self):
        """Describe which bound expired without exposing transport data."""
        if self.response_started is None:
            return "waiting for response headers"
        return f"after response headers at {self.response_started - self.started:.3f} s"


class ForecastHistoryStaleError(ValueError):
    """The app replaced the forecast history request while HA was capturing it."""


class _HTTPRejection(ValueError):
    """Preserve a response status when the client raises a domain error."""

    def __init__(self, message, *, status=None):
        """Keep the existing error text along with optional safe HTTP metadata."""
        super().__init__(message)
        self.status = status


class AuthenticationError(_HTTPRejection):
    """An installation token needs user attention."""


class ReleaseMismatchError(_HTTPRejection):
    """The loaded app and integration do not identify the same release build."""

    def __init__(self, message, *, status=None, app_version=None, app_build=None):
        """Retain the reported identity for recovery of a verified paired app."""
        super().__init__(message, status=status)
        self.app_version = app_version if release_number(app_version) else None
        self.app_build = app_build


class InstallationMismatchError(ValueError):
    """The connected app is not the installation recorded by this HA config entry."""


class SupersededInstallationExchangeError(ValueError):
    """A response arrived after the confirmed installation epoch changed."""


def _validate_response_status(response, path):
    """Map status failures and require the paired release before reading a command response."""
    if response.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        raise AuthenticationError("Local API token rejected", status=response.status)
    if response.status == HTTPStatus.CONFLICT:
        _raise_request_conflict(response, path)
    response.raise_for_status()
    received = {
        "version": response.headers.get("X-OEP-Release"),
        "build": response.headers.get("X-OEP-Build") or None,
    }
    if path.startswith("/v1/") and any(received[field] != BUILD_INFO[field] for field in received):
        raise ReleaseMismatchError(
            "App and integration release builds differ",
            status=response.status,
            app_version=received["version"],
            app_build=received["build"],
        )


def _raise_request_conflict(response, path):
    """Distinguish release and forecast revision markers from generic HTTP conflicts."""
    if response.headers.get("X-OEP-Mismatch") == "true":
        raise ReleaseMismatchError(
            "App rejected a different integration release build",
            status=response.status,
            app_version=response.headers.get("X-OEP-Release"),
            app_build=response.headers.get("X-OEP-Build"),
        )
    if (
        path == FORECAST_HISTORY_PATH
        and response.headers.get("X-OEP-Conflict") == "forecast-history-stale"
    ):
        raise ForecastHistoryStaleError("Forecast history request changed")


async def _read_response_object(response, path):
    """Read one object without exceeding the response size allowed for its endpoint."""
    # Bound complete command and metadata projections independently of ordinary receipts.
    snapshot_response = path.partition("?")[0] in (
        "/v1/ha/plan",
        "/v1/ha/requests",
        "/v1/ha/catalogue",
    )
    limit = (
        MAX_APPLIANCE_RESPONSE_BYTES
        if path == "/v1/appliances" or path.startswith("/v1/appliances/")
        else MAX_SNAPSHOT_RESPONSE_BYTES
        if snapshot_response
        else MAX_API_RESPONSE_BYTES
    )
    data = bytearray()
    async for part in response.content.iter_chunked(RESPONSE_READ_CHUNK_BYTES):
        data.extend(part)
        if len(data) > limit:
            raise ValueError("App response exceeds size limit")
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError("Invalid app response")  # noqa: TRY004 - Preserve the existing ValueError validation contract.
    return result


class LocalClient:
    """Exchange bounded JSON with the local app using the existing HA HTTP session."""

    def __init__(
        self,
        session: ClientSession,
        url: str,
        token: str,
        fingerprint=None,
        *,
        expected_instance_id=None,
    ):
        """Bind an installation URL/token without creating a separate HA connection or session."""
        self.session, self.url, self.token = session, url.rstrip("/"), token
        self.fingerprint = Fingerprint(bytes.fromhex(fingerprint)) if fingerprint else True
        self.expected_instance_id = expected_instance_id
        self.instance_confirmed = False
        self.instance_mismatch = False
        self.instance_generation = 0
        self._request_failures: dict[tuple[str, str], tuple[str, bool]] = {}
        self._request_failure_warnings: dict[tuple[tuple[str, str], str], float] = {}

    async def _require_installation(self):
        """Confirm the configured installation before an ordinary exchange can reach the peer."""
        if self.instance_mismatch:
            raise InstallationMismatchError("App installation identity changed")
        if self.expected_instance_id is not None and not self.instance_confirmed:
            await self.plan_status()

    async def request(self, method, path, body=None):
        """Send authenticated HTTP without redirects and require a bounded object response.

        Use a five-second deadline except for the bounded plan status watch.
        Distinguish authentication rejection from other HTTP, transport and
        malformed-response failures for user-facing recovery.
        Whole-plan, complete appliance and catalogue membership replies allow 4 MiB. Other endpoints
        allow 256 KiB.

        Raises:
            ReleaseMismatchError: If a marked 409 response rejects this build or a
                /v1/ response reports a different or missing version/build identity.
            InstallationMismatchError: If plan status identifies a different
                installation than the config entry. Further exchanges are blocked
                until fresh plan status identifies the original installation again.
            SupersededInstallationExchangeError: If a newer exchange already
                changed installation authority. Discard the obsolete response.
        """
        identity_status = (method, path) == ("GET", "/v1/ha/plan-status")
        if not identity_status:
            await self._require_installation()
        operation = (method, path.partition("?")[0])
        timing = _ExchangeTiming(monotonic(), uuid4().hex if path == HA_REQUESTS_PATH else None)
        generation = self.instance_generation
        try:
            result = await self._exchange(method, path, body, timing)
            self._confirm_exchange_identity(result, generation, identity_status)
        except (SupersededInstallationExchangeError, ForecastHistoryStaleError):
            raise
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError) as error:
            if generation != self.instance_generation and not isinstance(
                error, InstallationMismatchError
            ):
                raise SupersededInstallationExchangeError(
                    "Installation exchange was superseded"
                ) from None
            self._log_request_failure(operation, timing, error)
            raise
        self._log_request_recovery(operation, timing)
        return result

    def _log_request_recovery(self, operation, timing):
        """Close the episode once at INFO if Home Assistant warned about its failure."""
        failure = self._request_failures.pop(operation, None)
        if failure is None:
            return
        _, warned = failure
        _LOGGER.log(
            logging.INFO if warned else logging.DEBUG,
            "App request %s %s recovered in %.3f s.",
            *operation,
            monotonic() - timing.started,
        )

    def _confirm_exchange_identity(self, result, generation, identity_status):
        """Accept only current exchanges and re-confirm a revoked installation from status."""
        if generation != self.instance_generation:
            raise SupersededInstallationExchangeError("Installation exchange was superseded")
        if self.expected_instance_id is not None:
            if (identity_status or "instance_id" in result) and result.get(
                "instance_id"
            ) != self.expected_instance_id:
                self.instance_generation += 1
                self.instance_mismatch = True
                self.instance_confirmed = False
                raise InstallationMismatchError("App installation identity changed")
            if identity_status:
                if self.instance_mismatch:
                    self.instance_generation += 1
                self.instance_mismatch = False
                self.instance_confirmed = True

    def _log_request_failure(self, operation, timing, error):
        """Log only the owned method and path, failure type, status and elapsed time."""
        failure = type(error).__name__
        if isinstance(error, (ClientResponseError, _HTTPRejection)) and error.status is not None:
            failure = f"{failure} (HTTP {error.status})"
        now = monotonic()
        level = self._request_failure_level(operation, error, failure, now)
        _, warned = self._request_failures.get(operation, ("", False))
        self._request_failures[operation] = failure, warned or level == logging.WARNING
        _LOGGER.log(
            level,
            "App request %s %s failed after %.3f s (%s, %s, request ID %s).",
            *operation,
            now - timing.started,
            failure,
            timing.phase(),
            timing.correlation or "unavailable",
        )

    def _request_failure_level(self, operation, error, failure, now):
        """Rate-limit transport failures and let the history coordinator own optional warnings."""
        actionable = isinstance(
            error, (AuthenticationError, ReleaseMismatchError, InstallationMismatchError)
        )
        if not actionable and operation in OPTIONAL_HISTORY_OPERATIONS:
            return logging.DEBUG
        previous, _warned = self._request_failures.get(operation, ("", False))
        new_actionable = actionable and previous != failure
        last_warning = self._request_failure_warnings.get((operation, failure), -float("inf"))
        if new_actionable or now - last_warning >= FAILURE_LOG_INTERVAL_SECONDS:
            self._request_failure_warnings[operation, failure] = now
            return logging.WARNING
        return logging.DEBUG

    async def _exchange(self, method, path, body, timing):
        """Perform one HTTP exchange and validate the bounded response and release."""
        timeout = (
            WATCH_TIMEOUT_SECONDS
            if method == "GET"
            and path.startswith((WATCH_PATH + "?cursor=", TARIFF_TEST_WATCH_PATH + "?cursor="))
            else HTTP_TIMEOUT_SECONDS
        )
        async with self.session.request(
            method,
            self.url + path,
            json=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "X-OEP-View": "commands",
                **({"X-OEP-Request-ID": timing.correlation} if timing.correlation else {}),
                "X-OEP-Release": BUILD_INFO["version"],
                "X-OEP-Build": BUILD_INFO["build"] or "",
            },
            timeout=ClientTimeout(total=timeout),
            allow_redirects=False,
            ssl=self.fingerprint,
        ) as response:
            timing.response_started = monotonic()
            _validate_response_status(response, path)
            return await _read_response_object(response, path)

    async def watch_plan_status(self, cursor):
        """Wait for an advisory cursor on the existing paired HTTP connection."""
        suffix = "?" + urlencode({"cursor": cursor}) if cursor is not None else ""
        return plan_status_cursor(await self.request("GET", WATCH_PATH + suffix))

    async def plan_status(self):
        """Read the current app installation and authoritative command identity."""
        return await self.request("GET", "/v1/ha/plan-status")

    async def watch_tariff_test(self, cursor):
        """Wait for a manual tariff test on the authenticated peer connection."""
        suffix = "?" + urlencode({"cursor": cursor}) if cursor is not None else ""
        report = await self.request("GET", TARIFF_TEST_WATCH_PATH + suffix)
        if set(report) != {"cursor", "jobs"} or not isinstance(report["jobs"], list):
            raise ValueError("Invalid tariff test watch response")
        return plan_status_cursor({"cursor": report["cursor"]}), report["jobs"]

    async def plan(self, plan_id):
        """Fetch commands only for the still-current plan identity."""
        options = {"plan_id": plan_id}
        return await self.request("GET", "/v1/ha/plan?" + urlencode(options))

    async def measurement_config(self, revision):
        """Fetch measurement bindings only for the current app configuration revision."""
        return await self.request(
            "GET", "/v1/ha/measurement-config?" + urlencode({"revision": revision})
        )

    async def service_requests(self):
        """Refresh HA configuration and data requests without transferring a plan."""
        return await self.request("GET", "/v1/ha/requests")

    async def configure_sources(self, bindings, revision):
        """Replace selected sources with compare-and-set revision protection."""
        return await self.request(
            "PUT", "/v1/sources", {"bindings": bindings, "expected_revision": revision}
        )

    async def observations(self, body):
        """Forward normalized source readings/issues over the existing authenticated connection."""
        return await self.request("POST", "/v1/observations", body)

    async def history(self, body):
        """Forward normalized historical energy evidence. Calculations remain in the app."""
        return await self.request("POST", "/v1/history", body)

    async def demand_history(self, body):
        """Forward normalized household history separately from bonus-counter evidence."""
        return await self.request("POST", "/v1/demand/history", body)

    async def configure_demand(self, body):
        """Persist the selected household energy boundary and annual estimate in the app."""
        return await self.request("PUT", "/v1/demand", body)

    async def enabled(self, value, request_id):
        """Confirm persisted intent without fetching a plan or historical financial data."""
        receipt = await self.request(
            "PUT", "/v1/enabled", {"enabled": value, "request_id": request_id}
        )
        if (
            receipt.keys() != {"accepted", "enabled", "request_id"}
            or receipt["accepted"] is not True
            or type(receipt["enabled"]) is not bool
            or receipt["enabled"] is not value
            or not isinstance(receipt["request_id"], str)
            or receipt["request_id"] != request_id
        ):
            raise ValueError("Invalid enable acknowledgement")
        return receipt

    async def acknowledge(self, plan_id):
        """Acknowledge local acceptance of the specified current app plan."""
        return await self.request("POST", "/v1/ack", {"plan_id": plan_id})
