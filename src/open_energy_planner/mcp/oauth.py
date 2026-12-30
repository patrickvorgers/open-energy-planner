"""Installation-owned MCP OAuth registrations, browser requests and read grants."""

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic, time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..runtime.diagnostics.logging import request_error_message
from ..storage.adapters.lifecycle.files import BootstrapDurabilityError, atomic_json
from .network_access import NetworkAccess

RESOURCE_PATH = "/api/open_energy_planner/mcp"
RESOURCE_METADATA = "/.well-known/oauth-protected-resource" + RESOURCE_PATH
OAUTH_PATH = "/api/open_energy_planner/oauth"
_LEGACY_AUTHORIZATION = object()
_LEGACY_ATTESTATION = "solver_legacy_attested"
_LEGACY_ADMIN_AT = "legacy_admin_attested_at"
_LEGACY_GRANT_FIELDS = {"origin", "client_id", "access", "access_until", "refresh_until"}
BRIDGE_PATH = "/v1/mcp-oauth/bridge"
CONSENT_PATH = "/v1/mcp-oauth/consent"
READ_SCOPE = "mcp:read"
REQUEST_LIFETIME = 300
CODE_LIFETIME = 60
ACCESS_LIFETIME = 3600
REFRESH_LIFETIME = 30 * 86400
MAX_PENDING = 128
MAX_CLIENTS = 256
MAX_GRANTS = 64
UNAPPROVED_CLIENT_LIFETIME = 600
APPROVED_CLIENT_IDLE_LIFETIME = 90 * 86400
MAX_CALLBACK_URL_LENGTH = 1024
MAX_CLIENT_NAME_LENGTH = 80
MAX_CLIENT_CALLBACKS = 5
SECRET_LENGTH = 43
_PUBLIC_ERRORS = (
    "invalid_client",
    "invalid_client_metadata",
    "invalid_grant",
    "invalid_redirect_uri",
    "invalid_request",
    "invalid_scope",
    "invalid_target",
    "temporarily_unavailable",
    "unsupported_grant_type",
)
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_BEARER = re.compile(r"(?i:Bearer) +([A-Za-z0-9_-]{43})")
_GRANT_DIGEST = re.compile(r"[a-f0-9]{64}")
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RPCGrant:
    """Keep the authorization result and its request-loop freshness limits."""

    revision: int
    expires_at: float
    export: bool


class OAuthError(ValueError):
    """Report a standardized error without returning submitted data."""


def public_oauth_error(error):
    """Admit only exact, fixed OAuth error codes and sanitize unknown failures."""
    return request_error_message(
        error,
        logger=_LOGGER,
        operation="MCP OAuth exchange",
        safe_messages=_PUBLIC_ERRORS,
        fallback="server_error",
    )


def _secret():
    """Generate an opaque identifier with 256 bits of randomness."""
    return secrets.token_urlsafe(32)


def _digest(secret):
    """Store verifiers for bearer credentials and authorization codes."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _challenge(verifier):
    """Encode an S256 proof key without Base64 padding."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode()[:-1]


def _plain_oauth_url(value):
    """Require a bounded ASCII URL without controls, backslashes or a fragment."""
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_CALLBACK_URL_LENGTH:
        return False
    if not value.isascii() or any(char.isspace() or ord(char) < 33 for char in value):
        return False
    return "\\" not in value and "#" not in value


def _url_parts(value):
    """Return syntactically valid OAuth URL parts and their validated port."""
    if not _plain_oauth_url(value):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if parts.username is not None or not parts.hostname or parts.netloc.endswith(":"):
        return None
    return parts, port


def valid_redirect(value):
    """Allow HTTPS or the native-app literal loopback exception."""
    parsed = _url_parts(value)
    if parsed is None:
        return False
    parts, port = parsed
    if {"code", "error", "state"}.intersection(key for key, _ in parse_qsl(parts.query)):
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1"} and port is not None


def https_origin(value):
    """Recognize an HTTPS origin without a path, credentials or other URL components."""
    parsed = _url_parts(value)
    if parsed is None:
        return None
    parts, _ = parsed
    if parts.scheme != "https" or parts.path not in {"", "/"} or parts.query:
        return None
    return urlunsplit(("https", parts.netloc.lower(), "", "", ""))


def _with_query(redirect, **values):
    """Add the OAuth response to the exactly registered redirect target."""
    parts = urlsplit(redirect)
    additions = urlencode({key: value for key, value in values.items() if value is not None})
    query = parts.query + "&" + additions if parts.query else additions
    return urlunsplit(parts._replace(query=query))


def _client_name(args):
    """Return the bounded display name shown on the consent screen."""
    name = args.get("client_name", "MCP client")
    if (
        not isinstance(name, str)
        or not name.strip()
        or not name.isprintable()
        or len(name) > MAX_CLIENT_NAME_LENGTH
    ):
        raise OAuthError("invalid_client_metadata")
    return name


def _client_metadata(args):
    """Admit only public OAuth clients with bounded, valid callback metadata."""
    redirects = args.get("redirect_uris")
    if not isinstance(redirects, list) or not 1 <= len(redirects) <= MAX_CLIENT_CALLBACKS:
        raise OAuthError("invalid_redirect_uri")
    if not all(valid_redirect(uri) for uri in redirects):
        raise OAuthError("invalid_redirect_uri")
    if args.get("token_endpoint_auth_method", "none") != "none":
        raise OAuthError("invalid_client_metadata")
    name = _client_name(args)
    return {
        "redirect_uris": redirects,
        "client_name": name,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }


def _registration_active(client, now):
    """Keep approved clients long enough to reconnect and reclaim inactive registration slots."""
    last_granted = client.get("last_granted")
    if last_granted is not None:
        return last_granted + APPROVED_CLIENT_IDLE_LIFETIME > now
    return client["registered_at"] + UNAPPROVED_CLIENT_LIFETIME > now


class OAuthAccess:
    """Issue revocable OAuth read access without storing plain bearer tokens."""

    def __init__(self, directory, *, clock=time, elapsed=monotonic):
        """Keep durable grants outside the database and challenges in memory."""
        self.path = directory / "mcp-oauth.json"
        self.network = NetworkAccess(directory)
        self.clock = clock
        self.elapsed = elapsed
        self.authorization_revision = 0
        self.proof = _secret()
        self.pending = {}
        self.codes = {}

    def _read(self):
        """Fail closed if saved OAuth data cannot be read."""
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"clients": {}, "grants": {}}
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("clients"), dict)
            or not isinstance(state.get("grants"), dict)
        ):
            raise TypeError("Invalid OAuth data")
        return state

    def _save(self, state, *, invalidate=False):
        """Replace the store, invalidating in-flight grant snapshots after security writes."""
        try:
            atomic_json(self.path, state, mode=0o600)
        finally:
            if invalidate:
                self.authorization_revision += 1

    def authorized_clients(self):
        """List current clients with the latest evidenced original consent time."""
        state = self._read()
        now = self.clock()
        clients = {}
        for grant in state["grants"].values():
            if grant["refresh_until"] > now:
                _record_consent(clients, grant, now)
        rows = [
            {
                "client_id": client_id,
                "name": state["clients"].get(client_id, {}).get("client_name", "MCP client"),
                "authorized_at": authorized_at,
            }
            for client_id, authorized_at in clients.items()
        ]
        return sorted(rows, key=lambda row: (row["name"].casefold(), row["name"]))

    def revoke(self):
        """Revoke grants and pending consent while preserving client registrations."""
        state = self._read()
        state["grants"] = {}
        try:
            self._save(state, invalidate=True)
        except BootstrapDurabilityError:
            self._clear_transient()
            raise
        self._clear_transient()

    def revoke_client(self, client_id):
        """Remove this registration's grants, codes and pending requests, keeping the registration."""
        state = self._read()
        state["grants"] = {
            key: grant for key, grant in state["grants"].items() if grant["client_id"] != client_id
        }
        try:
            self._save(state, invalidate=True)
        except BootstrapDurabilityError:
            self._clear_client_requests(client_id)
            raise
        self._clear_client_requests(client_id)

    def _clear_client_requests(self, client_id):
        """Prevent outstanding requests and codes from restoring disconnected access."""
        for requests in (self.pending, self.codes):
            for handle, request in list(requests.items()):
                if request["client_id"] == client_id:
                    del requests[handle]

    def solver_sharing(self):
        """Older or unset stores leave exact solver sharing disabled."""
        return self._read().get("share_solver_capture") is True

    def set_solver_sharing(self, enabled):
        """Apply administrator opt-in and attest legitimate pre-existing legacy grants once."""
        state = self._read()
        if enabled and _LEGACY_ATTESTATION not in state:
            _attest_legacy_grants(state, self.clock())
        state["share_solver_capture"] = enabled
        self._save(state, invalidate=True)

    def _clear_transient(self):
        """Discard codes and consent requests as soon as the revoked grants are no longer current."""
        self.pending.clear()
        self.codes.clear()

    def register_client(self, origin, args):
        """Register public code-and-PKCE clients with exact redirect URI binding."""
        metadata = _client_metadata(args)
        state = self._read()
        clients = self._registered_clients(state)
        state["clients"] = clients
        if len(clients) >= MAX_CLIENTS:
            raise OAuthError("temporarily_unavailable")
        client_id = _secret()
        clients[client_id] = {"origin": origin, "registered_at": self.clock(), **metadata}
        self._save(state)
        return {"client_id": client_id, **metadata}

    def _registered_clients(self, state):
        """Keep linked clients while allowing unused registrations to expire."""
        now = self.clock()
        self._prune()
        protected = {item["client_id"] for item in self.pending.values()}
        protected.update(item["client_id"] for item in self.codes.values())
        return {
            key: client
            for key, client in state["clients"].items()
            if key in protected or _registration_active(client, now)
        }

    def start(self, origin, args):
        """Validate the client and callback before initiating consent or redirecting an error."""
        client = self._registered_clients(self._read()).get(args.get("client_id", ""))
        if client is None or client["origin"] != origin:
            raise OAuthError("invalid_client")
        redirect = args.get("redirect_uri")
        if redirect not in client["redirect_uris"]:
            raise OAuthError("invalid_request")
        try:
            return {"handle": self._pending_request(origin, args, client["client_name"])}
        except OAuthError as error:
            return {
                "redirect": _with_query(
                    redirect, error=public_oauth_error(error), state=args.get("state")
                )
            }

    def _pending_request(self, origin, args, name):
        """Store a bounded, single-use request only for a valid PKCE resource request."""
        if args.get("response_type") != "code" or args.get("code_challenge_method") != "S256":
            raise OAuthError("invalid_request")
        if not _CHALLENGE.fullmatch(args.get("code_challenge", "")):
            raise OAuthError("invalid_request")
        if args.get("resource", origin + RESOURCE_PATH) != origin + RESOURCE_PATH:
            raise OAuthError("invalid_target")
        if args.get("scope", READ_SCOPE) != READ_SCOPE:
            raise OAuthError("invalid_scope")
        if len(self.pending) + len(self.codes) >= MAX_PENDING:
            raise OAuthError("temporarily_unavailable")
        handle = _secret()
        self.pending[handle] = {
            **args,
            "origin": origin,
            "name": name,
            "until": self.elapsed() + REQUEST_LIFETIME,
        }
        return handle

    def _prune(self):
        """Discard expired browser requests and single-use codes."""
        now = self.elapsed()
        for collection in (self.pending, self.codes):
            for key, item in tuple(collection.items()):
                if item["until"] <= now:
                    del collection[key]

    def consent(self, handle):
        """Return the client identity and redirect destination for explicit review."""
        self._prune()
        request = self.pending.get(handle)
        if request is None:
            raise OAuthError("invalid_request")
        return {"client_name": request["name"], "redirect_uri": request["redirect_uri"]}

    def decide(self, handle, origin, allow, *, admin=False):
        """Consume authenticated consent and issue a single-use code only if approved."""
        self._prune()
        request = self.pending.get(handle)
        if request is None or request["origin"] != origin:
            raise OAuthError("invalid_request")
        del self.pending[handle]
        redirect = request["redirect_uri"]
        state = request.get("state")
        if not allow:
            return _with_query(redirect, error="access_denied", state=state)
        code = _secret()
        self.codes[_digest(code)] = {
            **request,
            "until": self.elapsed() + CODE_LIFETIME,
            "authorization": {"at": self.clock(), "admin": admin},
        }
        return _with_query(redirect, code=code, state=state)

    def token(self, origin, args):
        """Exchange a valid authorization code or rotate a refresh credential."""
        grant_type = args.get("grant_type")
        if args.get("resource", origin + RESOURCE_PATH) != origin + RESOURCE_PATH:
            raise OAuthError("invalid_target")
        if grant_type == "authorization_code":
            return self._exchange_code(origin, args)
        if grant_type == "refresh_token":
            return self._refresh(origin, args)
        raise OAuthError("unsupported_grant_type")

    def _exchange_code(self, origin, args):
        """Consume a code only after checking client, redirect and proof key."""
        self._prune()
        code = _digest(args.get("code", ""))
        request = self.codes.get(code)
        verifier = args.get("code_verifier", "")
        if request is None:
            raise OAuthError("invalid_grant")
        expected = request["origin"], request["client_id"], request["redirect_uri"]
        supplied = origin, args.get("client_id"), args.get("redirect_uri")
        if expected != supplied:
            raise OAuthError("invalid_grant")
        if not _VERIFIER.fullmatch(verifier) or not hmac.compare_digest(
            _challenge(verifier), request["code_challenge"]
        ):
            raise OAuthError("invalid_grant")
        result = self._issue(origin, request["client_id"], authorization=request["authorization"])
        del self.codes[code]
        return result

    def _refresh(self, origin, args):
        """Replace the matching refresh grant and invalidate its previous access token."""
        key = _digest(args.get("refresh_token", ""))
        grant = self._read()["grants"].get(key)
        if (
            grant is None
            or grant["origin"] != origin
            or grant["client_id"] != args.get("client_id")
            or grant["refresh_until"] <= self.clock()
        ):
            raise OAuthError("invalid_grant")
        if args.get("scope", READ_SCOPE) != READ_SCOPE:
            raise OAuthError("invalid_scope")
        return self._issue(
            origin,
            grant["client_id"],
            replace=key,
            authorization=grant.get("authorization", _LEGACY_AUTHORIZATION),
        )

    def _issue(self, origin, client_id, *, replace=None, authorization=_LEGACY_AUTHORIZATION):
        """Atomically save a bounded grant and release its credentials once."""
        now = self.clock()
        state = self._read()
        grants = {
            key: grant
            for key, grant in state["grants"].items()
            if key != replace and grant["refresh_until"] > now
        }
        if len(grants) >= MAX_GRANTS:
            raise OAuthError("temporarily_unavailable")
        access, refresh = _secret(), _secret()
        grant = {
            "origin": origin,
            "client_id": client_id,
            "access": _digest(access),
            "access_until": now + ACCESS_LIFETIME,
            "refresh_until": now + REFRESH_LIFETIME,
        }
        if authorization is not _LEGACY_AUTHORIZATION:
            grant["authorization"] = authorization
        grants[_digest(refresh)] = grant
        state["grants"] = grants
        state["clients"][client_id]["last_granted"] = now
        try:
            self._save(state, invalidate=True)
        except BootstrapDurabilityError:
            # The replacement is current. Return its credentials so neither code nor refresh is stranded.
            _LOGGER.warning("MCP OAuth grant is active, but its storage durability is uncertain.")
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "scope": READ_SCOPE,
            "expires_in": ACCESS_LIFETIME,
        }

    def authorize(self, origin, authorization):
        """Check the existing read-only authorization contract."""
        return self.current(self.rpc_authorization(origin, authorization))

    def authorize_solver_export(self, origin, authorization):
        """Require a fresh store check around every raw capture read in the worker."""
        snapshot = self.rpc_authorization(origin, authorization)
        return self.current(snapshot) and snapshot.export

    def rpc_authorization(self, origin, authorization):
        """Give read and export decisions together from a single store snapshot."""
        revision = self.authorization_revision
        state = self._read()
        grant = self._authorized_grant(origin, authorization, state)
        if grant is None:
            return None
        export = state.get("share_solver_capture") is True and _export_consent(
            grant, self.clock(), state.get(_LEGACY_ATTESTATION)
        )
        return RPCGrant(revision, grant["access_until"], export)

    def current(self, snapshot):
        """Recheck active expiry and intervening local mutations without rereading storage."""
        return (
            snapshot is not None
            and snapshot.revision == self.authorization_revision
            and snapshot.expires_at > self.clock()
        )

    def _authorized_grant(self, origin, authorization, state):
        """Find the particular current grant for this exact HTTPS resource."""
        bearer = _BEARER.fullmatch(authorization) if isinstance(authorization, str) else None
        if bearer is None:
            return None
        digest = _digest(bearer[1])
        return next(
            (
                grant
                for grant in state["grants"].values()
                if grant["origin"] == origin
                and grant["access_until"] > self.clock()
                and hmac.compare_digest(grant["access"], digest)
            ),
            None,
        )


def _consent_instant(evidence, now):
    """Require a representable recorded instant that has already occurred."""
    stamp = evidence.get("at") if isinstance(evidence, dict) else None
    if type(stamp) not in (int, float) or not 0 < stamp <= now:
        return None
    try:
        return datetime.fromtimestamp(stamp, UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _eligible_legacy_grant(grant, clients, now):
    """Recognize the original admin-only grant format and its live refresh lineage."""
    if not isinstance(grant, dict) or grant.keys() != _LEGACY_GRANT_FIELDS:
        return False
    access_digest = grant["access"]
    return (
        isinstance(access_digest, str)
        and _GRANT_DIGEST.fullmatch(access_digest) is not None
        and _legacy_lifetime(grant, now)
        and _legacy_client_matches(grant, clients, now)
    )


def _legacy_client_matches(grant, clients, now):
    """Verify historical registration and resource identities independently of token lifetime."""
    client_id = grant["client_id"]
    client = clients.get(client_id) if isinstance(client_id, str) else None
    origin = grant["origin"]
    if not isinstance(client, dict) or not isinstance(origin, str):
        return False
    return (
        https_origin(origin) == origin == client.get("origin")
        and _consent_instant({"at": client.get("registered_at")}, now) is not None
    )


def _legacy_lifetime(grant, now):
    """Allow an expired access token only while its historical refresh is still valid."""
    access_until, refresh_until = grant["access_until"], grant["refresh_until"]
    return (
        type(access_until) in (int, float)
        and type(refresh_until) in (int, float)
        and 0 < access_until < refresh_until
        and now < refresh_until <= now + REFRESH_LIFETIME
    )


def _attest_legacy_grants(state, now):
    """Record evidence once from the grants present at the administrator's first enablement."""
    for refresh_digest, grant in state["grants"].items():
        if _GRANT_DIGEST.fullmatch(refresh_digest) and _eligible_legacy_grant(
            grant, state["clients"], now
        ):
            grant["authorization"] = {_LEGACY_ADMIN_AT: now}
    state[_LEGACY_ATTESTATION] = now


def _export_consent(grant, now, first_enablement):
    """Require current consent or historical evidence bound to the first administrator enablement."""
    evidence = grant.get("authorization")
    if not isinstance(evidence, dict):
        return False
    if set(evidence) == {_LEGACY_ADMIN_AT}:
        return evidence[_LEGACY_ADMIN_AT] == first_enablement and (
            _consent_instant({"at": first_enablement}, now) is not None
        )
    return evidence.get("admin") is True and _consent_instant(evidence, now) is not None


def _record_consent(clients, grant, now):
    """Aggregate only valid consent instants and omit a date for historical grants."""
    client_id = grant["client_id"]
    clients.setdefault(client_id, None)
    instant = _consent_instant(grant.get("authorization"), now)
    if instant is not None:
        authorized_at = instant.isoformat()
        clients[client_id] = max(clients[client_id] or authorized_at, authorized_at)
