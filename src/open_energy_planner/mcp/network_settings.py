"""Manage the HTTPS network policy from authenticated Home Assistant ingress."""

import asyncio
import logging

from aiohttp import web

from ..ingress import prefix
from ..runtime.diagnostics.logging import request_error_message
from ..runtime.settings_reads import mark_command_free
from ..storage.writes import complete_write
from ..supervisor import primary_network_addresses, supervisor_access
from .access import NO_STORE
from .network_access import INVALID_NETWORK_POLICY, network_document, suggested_local_networks

NETWORK_PATH = "/v1/mcp-oauth/network"
_LOGGER = logging.getLogger(__name__)


async def _write(request, network, lock):
    """Report input errors without touching the previously saved policy."""
    if request.content_type != "application/json":
        raise web.HTTPBadRequest(headers=NO_STORE)
    try:
        body = await request.json()
        result = []
        async with lock:
            cancellation = await complete_write(lambda: result.append(network.write(body)))
            if cancellation:
                raise cancellation
        document = result[0]
    except ValueError as error:
        message = request_error_message(
            error,
            logger=_LOGGER,
            operation="Save HTTPS network access",
            safe_messages=(INVALID_NETWORK_POLICY,),
            fallback=INVALID_NETWORK_POLICY,
        )
        return web.json_response({"error": message}, status=400, headers=NO_STORE)
    return web.json_response(document, headers=NO_STORE)


def register_network(app, network):
    """Expose the policy through the Access page only."""

    lock = asyncio.Lock()

    async def settings(request):
        """Read or replace the network policy through trusted ingress."""
        mark_command_free(request)
        if not prefix(request):
            raise web.HTTPForbidden(headers=NO_STORE)
        try:
            if request.method == "PUT":
                return await _write(request, network, lock)
            policy = network_document(await asyncio.to_thread(network.read))
        except (OSError, ValueError):
            raise web.HTTPServiceUnavailable(headers=NO_STORE) from None
        if not policy["networks"] and await asyncio.to_thread(supervisor_access):
            suggestions = suggested_local_networks(await primary_network_addresses())
            if suggestions:
                policy["suggested_networks"] = suggestions
        return web.json_response(policy, headers=NO_STORE)

    app.router.add_get(NETWORK_PATH, settings)
    app.router.add_put(NETWORK_PATH, settings)
