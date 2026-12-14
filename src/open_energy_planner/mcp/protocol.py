"""Serve the read-only MCP tools over stateless Streamable HTTP."""

import json
import logging
from functools import partial
from inspect import isawaitable
from pathlib import Path

from aiohttp import web

from ..core.units import BYTES_PER_KIB
from ..pairing import PAIRING_KEY
from ..runtime.diagnostics.capture_sharing import SharedCapture
from ..runtime.diagnostics.logging import request_error_message
from ..runtime.settings_reads import mark_command_free
from .access import MCP_PATH, NO_STORE, MCPAccess, register_settings
from .forecasts import FORECAST_TOOLS, ForecastTools
from .insights import INSIGHT_TOOLS, InsightTools
from .oauth import OAuthAccess
from .oauth_api import register_oauth
from .reports import REPORT_TOOLS, ReportTools
from .schedules import SCHEDULE_TOOLS, ScheduleTools
from .solver_export import EXPORT_TOOLS, export_handlers

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
DEFAULT_PROTOCOL = "2025-03-26"
INPUT_LIMIT_BYTES = 16 * BYTES_PER_KIB
_EMPTY_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}
_PLANNING_TOOLS = (
    {
        "name": "get_active_plan",
        "description": "Read the active energy plan identity, horizon, strategy and economic costs.",
        "inputSchema": _EMPTY_SCHEMA,
    },
    {
        "name": "get_plan_interval",
        "description": "Read planned energy and original prices for one quarter of the active plan.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "at": {"type": "string", "description": "ISO 8601 timestamp with UTC offset."},
                "plan_id": {"type": "string", "description": "Expected active plan ID, if known."},
            },
            "required": ["at"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_planning_status",
        "description": "Read planning status, latest observations and Home Assistant acknowledgement.",
        "inputSchema": _EMPTY_SCHEMA,
    },
)
TOOLS = (
    *_PLANNING_TOOLS,
    *REPORT_TOOLS,
    *INSIGHT_TOOLS,
    *SCHEDULE_TOOLS,
    *FORECAST_TOOLS,
)
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in (*TOOLS, *EXPORT_TOOLS)}
_LOGGER = logging.getLogger(__name__)
_READ_ERROR_FALLBACK = (
    "OEP could not read this evidence. Check the application diagnostics and retry."
)
_PUBLIC_TOOL_ERRORS = (
    "Align the Savings period to quarter-hour boundaries.",
    "Calculation not found in retained history.",
    "Choose a retained plan-history cursor.",
    "Choose a Savings period with one historical currency.",
    "Choose an EV charge point or thermal device for the timeline.",
    "Choose either a day or a calculation ID.",
    "Choose ev, thermal or cycle for the device kind.",
    "Choose increasing timestamps with UTC offsets within 6 hours.",
    "Choose increasing timestamps with UTC offsets within 25 hours.",
    "Choose increasing timestamps with UTC offsets within 768 hours.",
    "Choose week, month or quarter for database growth.",
    "Forecast source is not configured.",
    "No current plan or measurement evidence for that device ID.",
    "Original plan evidence is unavailable. Check storage and retry.",
    "Original plan not found.",
    "Plan archive unavailable. Check storage and retry.",
    "Provide an ISO timestamp with an explicit UTC offset.",
    "Select one forecast source for an interval window.",
    "Settlement archive unavailable.",
    "The requested plan is no longer active.",
    "The selected quarter is outside the active plan.",
    "There is no active plan.",
)
_PUBLIC_HTTP_ERRORS = (
    "Activity history is unavailable",
    "Calculation details unavailable",
    "Calculation history unavailable",
    "Choose a source ID from the selected day's forecast summary.",
    "Choose a valid calendar day",
    "Choose a valid day, page size and activity cursor",
    "Connect Home Assistant before configuring EV charging",
    "Daily forecast evidence unavailable",
    "Expected costs for this period are unavailable. Inspect application diagnostics.",
    "Home Assistant timezone is not available yet",
    "Home Assistant timezone unavailable",
    "Invalid activity type",
    "Invalid calculation identity",
    "Invalid calendar day",
)


def _reply(identifier, **payload):
    """Wrap one successful or failed call without exposing exception or request bodies."""
    return web.json_response({"jsonrpc": "2.0", "id": identifier, **payload}, headers=NO_STORE)


def _error(identifier, code, message):
    """Return a JSON-RPC error for an invalid message, method or parameters."""
    return _reply(identifier, error={"code": code, "message": message})


def _tool_args(params):
    """Verify the bounded tool name and its declared argument shape."""
    name, arguments = params.get("name"), params.get("arguments", {})
    schema = _SCHEMAS.get(name) if isinstance(name, str) else None
    if schema is None or not isinstance(arguments, dict):
        raise ValueError
    if not _valid_arguments(schema, arguments):
        raise ValueError
    return name, arguments


def _valid_arguments(schema, arguments):
    """Require only the declared fields and check string lengths before dispatch."""
    fields = arguments.keys()
    if fields - schema["properties"].keys() or set(schema.get("required", ())) - fields:
        return False
    return all(
        isinstance(value, str)
        and 1 <= len(value) <= schema["properties"][field].get("maxLength", 64)
        for field, value in arguments.items()
    )


def _tool_result(content=None, *, error=None):
    """Provide the portable text result and structured content for newer MCP clients."""
    if error is not None:
        return {"content": [{"type": "text", "text": error}], "isError": True}
    body = json.dumps(content, ensure_ascii=True, allow_nan=False)
    return {"content": [{"type": "text", "text": body}], "structuredContent": content}


def _public_read_error(error):
    """Admit fixed tool and app explanations without returning exception data."""
    messages = _PUBLIC_TOOL_ERRORS
    if isinstance(error, web.HTTPException):
        text = error.text
        canonical = next(
            (message for message in _PUBLIC_HTTP_ERRORS if type(text) is str and text == message),
            None,
        )
        messages = () if canonical is None else (canonical,)
        if canonical is not None:
            error = ValueError(canonical)
    return request_error_message(
        error,
        logger=_LOGGER,
        operation="MCP evidence read",
        safe_messages=messages,
        fallback=_READ_ERROR_FALLBACK,
    )


async def _call(identifier, params, handlers):
    """Dispatch an allowlisted read and sanitize read and serialization failures."""
    try:
        name, arguments = _tool_args(params)
    except ValueError:
        return _error(identifier, -32602, "Invalid tool or arguments")
    if name not in handlers:
        return _error(identifier, -32602, "Invalid tool or arguments")
    try:
        output = handlers[name](**arguments)
        result = _tool_result(await output if isawaitable(output) else output)
    except Exception as error:  # noqa: BLE001 - Sanitize unexpected failures at the MCP boundary.
        result = _tool_result(error=_public_read_error(error))
    return _reply(identifier, result=result)


def _initialize(identifier, params):
    """Negotiate the latest supported protocol when the client proposes another version."""
    version = params.get("protocolVersion")
    if not isinstance(version, str):
        return _error(identifier, -32602, "Missing protocol version")
    return _reply(
        identifier,
        result={
            "protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "Open Energy Planner", "version": "1.0"},
        },
    )


def _valid_message(body):
    """Recognize individually addressed JSON-RPC calls and unaddressed notifications."""
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return False
    if not isinstance(body.get("method"), str):
        return False
    return "id" not in body or type(body["id"]) in (str, int)


async def _invoke(identifier, method, params, handlers):
    """Route one MCP method through the stateless, read-only protocol."""
    if method == "tools/call":
        return await _call(identifier, params, handlers)
    path = {
        "initialize": partial(_initialize, identifier, params),
        "ping": partial(_reply, identifier, result={}),
        "tools/list": partial(
            _reply,
            identifier,
            result={
                "tools": [
                    {**tool, "annotations": {"readOnlyHint": True}}
                    for tool in (*TOOLS, *EXPORT_TOOLS)
                    if tool["name"] in handlers
                ]
            },
        ),
    }.get(method)
    return path() if path else _error(identifier, -32601, "Method not found")


async def _dispatch(body, handlers):
    """Accept individual JSON-RPC requests or notifications without server sessions."""
    if not _valid_message(body):
        return _error(None, -32600, "Invalid request")
    if "id" not in body:
        return web.Response(status=202, headers=NO_STORE)
    params = body.get("params", {})
    if not isinstance(params, dict):
        return _error(body["id"], -32602, "Invalid parameters")
    return await _invoke(body["id"], body["method"], params, handlers)


async def _read(request):
    """Bound even chunked bodies and parse them without accepting partial JSON."""
    body = bytearray()
    async for chunk in request.content.iter_chunked(INPUT_LIMIT_BYTES):
        body.extend(chunk)
        if len(body) > INPUT_LIMIT_BYTES:
            raise web.HTTPRequestEntityTooLarge(
                max_size=INPUT_LIMIT_BYTES, actual_size=len(body), headers=NO_STORE
            )
    return json.loads(body)


def _register_endpoint(app, access, planning, directory):
    """Register one bearer-only endpoint separately from browser and HA administration."""

    handlers = {tool["name"]: getattr(planning, tool["name"]) for tool in _PLANNING_TOOLS}
    for definitions, owner in (
        (REPORT_TOOLS, ReportTools(app, planning)),
        (INSIGHT_TOOLS, InsightTools(app, planning, directory)),
        (SCHEDULE_TOOLS, ScheduleTools(app, planning)),
        (FORECAST_TOOLS, ForecastTools(app, planning)),
    ):
        handlers.update({tool["name"]: getattr(owner, tool["name"]) for tool in definitions})

    async def endpoint(request):
        """Require native clients and the dedicated credential before processing protocol data."""
        mark_command_free(request)
        if "Origin" in request.headers:
            raise web.HTTPForbidden(headers=NO_STORE)
        if not access.authorize(request.headers):
            raise web.HTTPUnauthorized(headers={**NO_STORE, "WWW-Authenticate": "Bearer"})
        if request.method != "POST":
            raise web.HTTPMethodNotAllowed(request.method, ["POST"], headers=NO_STORE)
        if request.headers.get("MCP-Protocol-Version", DEFAULT_PROTOCOL) not in PROTOCOL_VERSIONS:
            raise web.HTTPBadRequest(text="Unsupported MCP protocol version", headers=NO_STORE)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(headers=NO_STORE)
        try:
            body = await _read(request)
        except (ValueError, RecursionError):
            return _error(None, -32700, "Invalid JSON")
        return await _dispatch(body, handlers)

    app.router.add_route("*", MCP_PATH, endpoint)

    shared_capture = SharedCapture(Path(directory))

    async def oauth_dispatch(method, message, protocol, scoped_handlers=None):
        """Use the same protocol and read handlers with an independent HTTPS credential."""
        if protocol is not None and protocol not in PROTOCOL_VERSIONS:
            return 400, {"error": "Unsupported MCP protocol version"}
        if method != "POST":
            return 405, None
        response = await _dispatch(
            message, handlers if scoped_handlers is None else scoped_handlers
        )
        return response.status, json.loads(response.text) if response.text else None

    async def oauth_export_dispatch(method, message, protocol, authorize_export):
        """Register raw handlers only behind a positive, rechecked server authorization."""
        if authorize_export() is not True:
            return await oauth_dispatch(method, message, protocol)
        scoped_handlers = {**handlers, **export_handlers(shared_capture, authorize_export)}
        return await oauth_dispatch(method, message, protocol, scoped_handlers)

    return oauth_dispatch, oauth_export_dispatch


def register(app, directory, planning, host_port=None):
    """Share one credential store between the MCP and installation routes."""
    access = MCPAccess(directory)
    oauth = OAuthAccess(Path(directory))
    dispatch, export_dispatch = _register_endpoint(app, access, planning, directory)
    register_settings(app, access, planning.installation_id, host_port, oauth)
    register_oauth(app, oauth, dispatch, export_dispatch, lambda: app[PAIRING_KEY].ui_url)
