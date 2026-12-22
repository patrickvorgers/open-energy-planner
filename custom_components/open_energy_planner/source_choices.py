"""Serve explicit bounded source chooser requests without changing active discovery or forecasts."""

import logging
import re

from aiohttp import ClientError

from .catalogue import (
    SOURCE_CHOICE_DOMAINS,
    SOURCE_CHOICE_SENSOR_KINDS,
    source_choices,
)
from .catalogue_transfer import prepare_catalogue
from .client import AuthenticationError, InstallationMismatchError, ReleaseMismatchError

MAX_SOURCE_CHOICE_REQUESTS = 8
SCOPE_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_LOGGER = logging.getLogger(__name__)


async def _publish_choice(coordinator, request):
    """Capture one scope and send all pages before accepting its final receipt."""
    captured = await source_choices(coordinator.hass, request["domains"], request["sensor_kinds"])
    if coordinator.closed:
        return False
    prepared = await coordinator.hass.async_add_executor_job(prepare_catalogue, captured)
    for page in prepared.pages:
        if coordinator.closed:
            return False
        reply = await coordinator.client.request(
            "POST",
            "/v1/ha/source-choices",
            {"scope": request["scope"], "id": request["id"], "page": page},
        )
    if reply.get("accepted") is not True:
        raise ValueError("Source choice result was not accepted")
    return True


async def _report_choice_failure(coordinator, request):
    """Report a retryable failure while still propagating actionable connection errors."""
    try:
        await coordinator.client.request(
            "POST",
            "/v1/ha/source-choices",
            {"scope": request["scope"], "id": request["id"], "failed": True},
        )
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
        _LOGGER.debug("Source choice failure could not be reported. The app expires the request.")


async def _attempt_choice(coordinator, request):
    """Stop when closed, report retryable failure, and propagate connection identity failures."""
    try:
        return await _publish_choice(coordinator, request)
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
        if coordinator.closed:
            return False
        await _report_choice_failure(coordinator, request)
        return True


async def refresh_choices(coordinator, requests):
    """Attempt each finite request once and report failure without retrying all sources on every poll."""
    try:
        identifiers = _validated_request_ids(requests)
    except ValueError:
        _LOGGER.debug("Invalid source choice request batch. Existing attempts are retained.")
        return
    coordinator.choice_requests.intersection_update(identifiers)
    for request in requests:
        if coordinator.closed:
            return
        if request["id"] in coordinator.choice_requests:
            continue
        coordinator.choice_requests.add(request["id"])
        if not await _attempt_choice(coordinator, request):
            return


def _choice_values(values, allowed):
    """Require a bounded list of unique supported selector values from the app."""
    return (
        isinstance(values, list)
        and len(values) <= len(allowed)
        and all(isinstance(value, str) for value in values)
        and len(set(values)) == len(values)
        and all(value in allowed for value in values)
    )


def _choice_identity(request):
    """Validate the individual envelope before checking duplicates across the request batch."""
    if not isinstance(request, dict) or set(request) != {
        "id",
        "scope",
        "domains",
        "sensor_kinds",
    }:
        raise ValueError("Invalid source choice requests")
    scope, identity = request["scope"], request["id"]
    if not isinstance(scope, str) or SCOPE_PATTERN.fullmatch(scope) is None:
        raise ValueError("Invalid source choice requests")
    if not isinstance(identity, str) or len(identity) != 32:
        raise ValueError("Invalid source choice requests")
    domains, sensor_kinds = request["domains"], request["sensor_kinds"]
    if not _choice_values(domains, SOURCE_CHOICE_DOMAINS) or not domains:
        raise ValueError("Invalid source choice requests")
    if not _choice_values(sensor_kinds, SOURCE_CHOICE_SENSOR_KINDS):
        raise ValueError("Invalid source choice requests")
    if sensor_kinds and "sensor" not in domains:
        raise ValueError("Invalid source choice requests")
    return identity, scope


def _validated_request_ids(requests):
    """Admit one complete set of unique request IDs and supported chooser scopes."""
    if not isinstance(requests, list) or len(requests) > MAX_SOURCE_CHOICE_REQUESTS:
        raise ValueError("Invalid source choice requests")
    admitted = [_choice_identity(request) for request in requests]
    identifiers = {identity for identity, _scope in admitted}
    scopes = {scope for _identity, scope in admitted}
    if len(identifiers) != len(requests) or len(scopes) != len(requests):
        raise ValueError("Duplicate source choice requests")
    return identifiers
