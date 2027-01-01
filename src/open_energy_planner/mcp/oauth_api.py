"""Expose bounded OAuth exchanges to the paired Home Assistant transport."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from aiohttp import web

from ..ingress import INGRESS_PEER, administrator, prefix
from ..runtime.settings_reads import mark_command_free
from ..storage.adapters.lifecycle.files import BootstrapDurabilityError
from ..storage.writes import complete_write
from .access import NO_STORE
from .network_settings import register_network
from .oauth import (
    BRIDGE_PATH,
    CONSENT_PATH,
    OAUTH_PATH,
    READ_SCOPE,
    RESOURCE_METADATA,
    RESOURCE_PATH,
    SECRET_LENGTH,
    OAuthError,
    https_origin,
    public_oauth_error,
)

MAX_FORM_FIELDS = 20
MAX_FORM_VALUE_LENGTH = 2048
SOLVER_SHARING_PATH = "/v1/mcp-oauth/solver-sharing"


MCPReply = tuple[int, object | None]
ExportCheck = tuple[Callable[[], bool], Callable[[], bool]]
MCPHandler = Callable[[object, object, object | None], Awaitable[MCPReply]]
MCPExportHandler = Callable[[object, object, object | None, ExportCheck], Awaitable[MCPReply]]


@dataclass(frozen=True)
class MCPDispatch:
    """Read-only MCP handlers shared by the OAuth bridge and its tools."""

    dispatch: MCPHandler
    export_dispatch: MCPExportHandler


def resource_metadata(origin, proof):
    """Describe the exact resource and the authorization server that issues its tokens."""
    return {
        "resource": origin + RESOURCE_PATH,
        "authorization_servers": [origin + OAUTH_PATH],
        "bearer_methods_supported": ["header"],
        "scopes_supported": [READ_SCOPE],
        "resource_name": "Open Energy Planner",
        "installation_proof": proof,
    }


def server_metadata(origin):
    """Describe the public authorization-code and refresh flows available to MCP clients."""
    return {
        "issuer": origin + OAUTH_PATH,
        "authorization_endpoint": origin + OAUTH_PATH + "/authorize",
        "registration_endpoint": origin + OAUTH_PATH + "/register",
        "token_endpoint": origin + OAUTH_PATH + "/token",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": [READ_SCOPE],
    }


def _string_args(body):
    """Validate form data again at the app's paired request boundary."""
    args = body.get("args")
    if not isinstance(args, dict) or len(args) > MAX_FORM_FIELDS:
        raise OAuthError("invalid_request")
    if not all(
        isinstance(value, str) and len(value) <= MAX_FORM_VALUE_LENGTH for value in args.values()
    ):
        raise OAuthError("invalid_request")
    return args


def _reply(status=200, body=None, *, challenge=None):
    """Return only explicit HTTP results through the locally authenticated bridge."""
    return web.json_response(
        {"status": status, "body": body, "challenge": challenge}, headers=NO_STORE
    )


async def _rpc(oauth, origin, body, dispatch):
    """Enforce OAuth access before invoking the same read-only MCP protocol."""
    authorization = body.get("authorization")
    snapshot = await asyncio.to_thread(oauth.rpc_authorization, origin, authorization)
    if not oauth.current(snapshot):
        metadata = origin + RESOURCE_METADATA
        return _reply(401, challenge=f'Bearer resource_metadata="{metadata}", scope="{READ_SCOPE}"')

    def authorize_export():
        """Revalidate the original bearer and sharing policy before reading raw input."""
        return oauth.authorize_solver_export(origin, authorization)

    def current_export():
        """Check request freshness on the loop after the worker finishes a raw read."""
        return oauth.current(snapshot)

    request = (body.get("method"), body.get("message"), body.get("protocol"))
    if snapshot.export:
        status, payload = await dispatch.export_dispatch(
            *request, (authorize_export, current_export)
        )
    else:
        status, payload = await dispatch.dispatch(*request)
    return _reply(status, payload)


async def _bridge_input(request):
    """Read the paired JSON envelope and normalize its required HTTPS origin."""
    body = await request.json()
    origin = https_origin(body.get("origin")) if isinstance(body, dict) else None
    if origin is None:
        raise OAuthError("invalid_target")
    return origin, body


def register_oauth(app, oauth, dispatch, app_details):
    """Register paired transport and the ingress-only administration surface."""

    lock = asyncio.Lock()

    async def run(operation, *arguments):
        """Serialize stateful OAuth operations until their worker has actually finished."""
        result = []
        async with lock:
            cancellation = await complete_write(lambda: result.append(operation(*arguments)))
            if cancellation:
                raise cancellation
        return result[0]

    async def exchange(origin, body):
        """Dispatch only the explicit HTTPS authorization and resource operations."""
        operation = body.get("operation")
        if operation == "resource":
            return _reply(body=resource_metadata(origin, oauth.proof))
        if operation == "server":
            return _reply(body=server_metadata(origin))
        if operation == "rpc":
            return await _rpc(oauth, origin, body, dispatch)
        if operation == "register":
            args = body.get("args")
            if not isinstance(args, dict):
                raise OAuthError("invalid_client_metadata")
            return _reply(201, await run(oauth.register_client, origin, args))
        if operation == "authorize":
            return await run(_authorize, oauth, origin, _string_args(body), app_details())
        if operation == "token":
            return _reply(body=await run(oauth.token, origin, _string_args(body)))
        raise OAuthError("invalid_request")

    async def bridge(request):
        """Forward a verified Home Assistant request without distributing admin credentials."""
        mark_command_free(request)
        if prefix(request) or request.headers.get("X-OEP-View") != "commands":
            raise web.HTTPForbidden(headers=NO_STORE)
        if not request.app.get(INGRESS_PEER):
            return _reply(404)
        try:
            origin, body = await _bridge_input(request)
            if not await asyncio.to_thread(oauth.network.allows, body.get("source")):
                return _reply(403, {"error": "local_network_required"})
            return await exchange(origin, body)
        except OAuthError as error:
            return _reply(400, {"error": public_oauth_error(error)})
        except (OSError, ValueError, TypeError, KeyError):
            return _reply(503, {"error": "temporarily_unavailable"})

    async def consent(request):
        """Require authenticated Home Assistant ingress before showing or granting access."""
        mark_command_free(request)
        if not prefix(request):
            raise web.HTTPForbidden(headers=NO_STORE)
        try:
            return await _consent(request, oauth, run)
        except OAuthError:
            raise web.HTTPNotFound(headers=NO_STORE) from None
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(headers=NO_STORE) from None
        except OSError:
            raise web.HTTPServiceUnavailable(headers=NO_STORE) from None

    async def sharing(request):
        """Keep the exact-capture policy on the verified administrator surface."""
        return await _solver_sharing(request, oauth, run)

    register_network(app, oauth.network)
    app.router.add_post(BRIDGE_PATH, bridge)
    app.router.add_get(CONSENT_PATH, consent)
    app.router.add_post(CONSENT_PATH, consent)
    app.router.add_delete(CONSENT_PATH, consent)
    app.router.add_get(SOLVER_SHARING_PATH, sharing)
    app.router.add_put(SOLVER_SHARING_PATH, sharing)


async def _solver_sharing(request, oauth, run):
    """Allow only verified Home Assistant administrators to change the export policy."""
    mark_command_free(request)
    if not administrator(request):
        raise web.HTTPForbidden(headers=NO_STORE)
    try:
        settings = (
            await _save_solver_sharing(request, oauth, run)
            if request.method == "PUT"
            else {"enabled": await run(oauth.solver_sharing)}
        )
        return web.json_response(settings, headers=NO_STORE)
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(headers=NO_STORE) from None
    except OSError:
        raise web.HTTPServiceUnavailable(headers=NO_STORE) from None


async def _save_solver_sharing(request, oauth, run):
    """Apply only an exact boolean setting and return the storage result."""
    body = await request.json() if request.content_type == "application/json" else None
    if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
        raise ValueError
    enabled = body["enabled"]
    try:
        await run(oauth.set_solver_sharing, enabled)
    except BootstrapDurabilityError:
        return {"enabled": enabled, "durability_uncertain": True}
    return {"enabled": enabled}


def _authorize(oauth, origin, args, details):
    """Return a consent handoff or a validated OAuth callback redirect."""
    result = oauth.start(origin, args)
    if "redirect" in result:
        return _reply(302, result)
    slug = re.fullmatch(r"/app/([A-Za-z0-9_-]+)", details or "")
    panel = "/" + slug[1] if slug else "/hassio/dashboard"
    return _reply(body={**result, "panel": panel})


async def _consent(request, oauth, run):
    """Display, consume or revoke an OAuth grant through authenticated ingress."""
    if request.method == "GET":
        handle = request.query.get("request", "")
        if handle:
            result = await run(oauth.consent, handle)
        else:
            result = await run(_client_inventory, oauth)
    else:
        if request.content_type != "application/json":
            raise ValueError("Invalid OAuth consent request")
        result = await run(
            _change_consent,
            oauth,
            await request.json(),
            request.method,
            request.headers.get("Origin"),
            administrator(request),
        )
    return web.json_response(result, headers=NO_STORE)


def _client_inventory(oauth):
    """Return client registrations and consent timestamps without any credentials."""
    clients = oauth.authorized_clients()
    return {"has_grants": bool(clients), "clients": clients}


def _disconnect(oauth, body):
    """Keep the existing bulk API and accept an exact public client registration identifier."""
    if body == {}:
        oauth.revoke()
        return {"has_grants": False}
    if not isinstance(body, dict) or set(body) != {"client_id"}:
        raise ValueError("Invalid OAuth disconnect request")
    client_id = body["client_id"]
    if not isinstance(client_id, str) or not re.fullmatch(
        rf"[A-Za-z0-9_-]{{{SECRET_LENGTH}}}", client_id
    ):
        raise ValueError("Invalid OAuth client identifier")
    try:
        oauth.revoke_client(client_id)
    except BootstrapDurabilityError:
        return {**_client_inventory(oauth), "durability_uncertain": True}
    return _client_inventory(oauth)


def _change_consent(oauth, body, method, origin, admin):
    """Admit an explicit revocation or a decision bound to the browser's HTTPS origin."""
    if method == "DELETE":
        return _disconnect(oauth, body)
    if not isinstance(body, dict) or type(body.get("allow")) is not bool:
        raise ValueError("Invalid OAuth consent request")
    handle = body.get("request")
    if not isinstance(handle, str) or len(handle) != SECRET_LENGTH:
        raise ValueError("Invalid OAuth request handle")
    origin = https_origin(origin)
    if origin is None:
        raise web.HTTPForbidden(headers=NO_STORE)
    return {"redirect": oauth.decide(handle, origin, body["allow"], admin=admin)}
