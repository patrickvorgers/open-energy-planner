"""Route fixed Supervisor fixture URLs through a real loopback client session."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

from aiohttp import ClientSession


def supervisor_session(origin):
    """Replace only the Supervisor hostname for a test-owned HTTP/WebSocket server."""

    @asynccontextmanager
    async def session_factory(**options):
        async with ClientSession(**options) as session:
            yield SimpleNamespace(
                get=lambda url, **kwargs: session.get(
                    origin + url.removeprefix("http://supervisor"), **kwargs
                ),
                ws_connect=lambda url, **kwargs: session.ws_connect(
                    origin + url.removeprefix("http://supervisor"), **kwargs
                ),
            )

    return session_factory
