"""Trust only the configured Supervisor socket peer, never forwarded client-address headers."""

import re

from aiohttp import web

INGRESS_PEER = web.AppKey("ingress_peer", str)


def prefix(request):
    """Return the validated ingress prefix only for a connection from the trusted proxy."""
    expected = request.app.get(INGRESS_PEER)
    value = request.headers.get("X-Ingress-Path", "").rstrip("/")
    if (
        expected
        and request.remote == expected
        and re.fullmatch(r"/api/hassio_ingress/[A-Za-z0-9_-]+", value)
    ):
        return value
    return None


def administrator(request):
    """Use only the identity and group headers rewritten by trusted Supervisor ingress."""
    if prefix(request) is None:
        return False
    identity = request.headers.get("X-Remote-User-Id", "")
    groups = request.headers.get("X-Remote-User-Groups", "").split(",")
    return bool(re.fullmatch(r"[a-f0-9]{32}", identity) and "system-admin" in groups)
