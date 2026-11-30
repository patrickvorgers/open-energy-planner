"""Serve explicit bounded source chooser requests without changing active discovery or forecasts."""

import logging

from aiohttp import ClientError

from .catalogue import source_choices
from .catalogue_transfer import prepare_catalogue
from .client import AuthenticationError, InstallationMismatchError, ReleaseMismatchError

SOURCE_CHOICE_SCOPES = ("ev", "thermal")
_LOGGER = logging.getLogger(__name__)


async def _publish_choice(coordinator, request):
    """Capture one scope and send all pages before accepting its final receipt."""
    captured = await source_choices(coordinator.hass, request["scope"])
    if coordinator.closed:
        return False
    prepared = await coordinator.hass.async_add_executor_job(prepare_catalogue, captured)
    for page in prepared.pages:
        if coordinator.closed:
            return False
        reply = await coordinator.client.request(
            "POST", "/v1/ha/source-choices", {**request, "page": page}
        )
    if reply.get("accepted") is not True:
        raise ValueError("Source choice result was not accepted")
    return True


async def _report_choice_failure(coordinator, request):
    """Report a retryable failure while still propagating actionable connection errors."""
    try:
        await coordinator.client.request(
            "POST", "/v1/ha/source-choices", {**request, "failed": True}
        )
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
        # The app expires the request. A fresh explicit request can retry safely.
        pass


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
        try:
            if not await _publish_choice(coordinator, request):
                return
        except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError):
            if coordinator.closed:
                return
            await _report_choice_failure(coordinator, request)


def _validated_request_ids(requests):
    """Admit one complete set of unique request IDs and supported chooser scopes."""
    if not isinstance(requests, list) or len(requests) > len(SOURCE_CHOICE_SCOPES):
        raise ValueError("Invalid source choice requests")
    if any(
        not isinstance(request, dict)
        or set(request) != {"id", "scope"}
        or request["scope"] not in SOURCE_CHOICE_SCOPES
        or not isinstance(request["id"], str)
        or len(request["id"]) != 32
        for request in requests
    ):
        raise ValueError("Invalid source choice requests")
    identifiers = {request["id"] for request in requests}
    if len(identifiers) != len(requests) or len({request["scope"] for request in requests}) != len(
        requests
    ):
        raise ValueError("Duplicate source choice requests")
    return identifiers
