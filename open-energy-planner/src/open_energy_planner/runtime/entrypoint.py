"""Start the app process with explicit demo/live mode and Supervisor ingress configuration."""

import argparse
import os
from functools import partial

from aiohttp import web

from open_energy_planner.runtime.diagnostics.logging import configure_logging

from ..app import create_app
from ..supervisor import mcp_host_port
from .maintenance import create_managed_app

DEFAULT_APP_PORT = 8099
SUPERVISOR_MCP_PORT = 8100
HTTP_SHUTDOWN_TIMEOUT_SECONDS = 60
# Supervisor forwards authenticated ingress requests from this bridge peer.
SUPERVISOR_INGRESS_PEER = "172.30.32.2"


def _parse_args():
    """Read the launch mode, local address and optional public endpoints."""
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true")
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_APP_PORT)
    parser.add_argument("--data", default="/data")
    parser.add_argument(
        "--recover-storage",
        action="store_true",
        help="Restore the source of an unreleased database migration before starting",
    )
    parser.add_argument("--market-area", help="Enable price inputs for this bidding area, e.g. NL")
    parser.add_argument(
        "--ui-url",
        default=os.environ.get("OEP_PUBLIC_UI_URL"),
        help="Externally reachable standalone UI URL. Supervisor ingress is automatic",
    )
    return parser.parse_args()


def _recover_storage(directory, explicit):
    """Run explicit source recovery before considering a pending recovery request."""
    if explicit:
        from open_energy_planner.storage.adapters.lifecycle.maintenance import recover_source

        recover_source(directory)
    elif os.environ.get("OEP_RECOVER_STORAGE") == "1":
        from open_energy_planner.storage.adapters.lifecycle.maintenance import requested_recovery

        requested_recovery(directory)


def _price_factory(live, market_area):
    """Use the configured live prices with an optional explicit market area."""
    from open_energy_planner.prices.bootstrap import configured_price_factory

    prices = configured_price_factory() if live else None
    if market_area:
        from open_energy_planner.prices.bootstrap import price_factory

        return price_factory(market_area.upper())
    return prices


def _managed_application(args, prices):
    """Compose mode-specific providers and the authenticated Supervisor ingress."""
    from ..pairing import administration_token
    from ..weather.history import weather_factory
    from ..weather.provider import live_weather_factory
    from ..weather.satellite import satellite_factory

    supervisor = os.environ.get("SUPERVISOR_TOKEN")
    ingress_options = {"ingress_peer": None, "mcp_port": None, "mcp_host_port": None}
    if supervisor:
        ingress_options = {
            "ingress_peer": SUPERVISOR_INGRESS_PEER,
            "mcp_port": SUPERVISOR_MCP_PORT,
            "mcp_host_port": partial(mcp_host_port, supervisor, SUPERVISOR_MCP_PORT),
        }
    return create_managed_app(
        args.data,
        os.environ.get("OEP_API_TOKEN") or administration_token(args.data),
        factory=create_app,
        source="home_assistant" if args.live else "synthetic",
        price_factory=prices,
        weather_factory=weather_factory if args.live else None,
        live_weather_factory=live_weather_factory if args.live else None,
        satellite_factory=satellite_factory if args.live else None,
        discovery_options={"http_port": args.port, "ui_url": args.ui_url} if args.live else None,
        **ingress_options,
    )


def main():
    """Start the local HTTP app in the explicitly selected demo or live mode."""
    configure_logging()
    args = _parse_args()
    _recover_storage(args.data, args.recover_storage)
    prices = _price_factory(args.live, args.market_area)
    web.run_app(
        _managed_application(args, prices),
        host=args.host,
        port=args.port,
        shutdown_timeout=HTTP_SHUTDOWN_TIMEOUT_SECONDS,
        print=None,
    )
