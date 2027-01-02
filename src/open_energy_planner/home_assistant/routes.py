"""Allow only the explicitly supported app/HA peer operations through the pinned TLS gateway."""

from collections.abc import Callable

from aiohttp import web

from ..mcp.oauth import BRIDGE_PATH
from .plan_status_watch import WATCH_PATH

HA_REQUESTS_PATH = "/v1/ha/requests"
MONTHLY_PEAK_PATH = "/v1/ha/monthly-peak"
TARIFF_SCRIPTS_PATH = "/v1/ha/tariff-scripts"
TARIFF_TEST_WATCH_PATH = TARIFF_SCRIPTS_PATH + "/test/watch"
PEER_AUTHORIZATION = "X-OEP-Peer-Authorization"
RECORDER_PEER_AUTH = web.AppKey("recorder_peer_authorization", Callable)

PEER_ROUTES = {
    ("GET", WATCH_PATH),
    ("GET", "/v1/version"),
    ("GET", "/v1/ha/plan-status"),
    ("GET", "/v1/ha/plan"),
    ("GET", "/v1/ha/measurement-config"),
    ("GET", HA_REQUESTS_PATH),
    ("POST", "/v1/ha/lifecycle"),
    ("POST", BRIDGE_PATH),
    ("POST", "/v1/observations"),
    ("POST", "/v1/history"),
    ("POST", "/v1/demand/history"),
    ("POST", "/v1/solar/history"),
    ("POST", "/v1/solar/feedback"),
    ("POST", "/v1/solar/ha-forecasts"),
    ("POST", "/v1/settlement"),
    ("POST", MONTHLY_PEAK_PATH),
    ("POST", "/v1/ha/catalogue"),
    ("POST", "/v1/ha/source-choices"),
    ("POST", "/v1/ha/market-prices"),
    ("POST", TARIFF_SCRIPTS_PATH),
    ("GET", TARIFF_TEST_WATCH_PATH),
    ("PUT", "/v1/enabled"),
    ("POST", "/v1/ack"),
    ("POST", "/v1/appliances/tasks"),
    ("POST", "/v1/appliances/deadline"),
    ("POST", "/v1/appliances/deadline_field"),
    ("POST", "/v1/appliances/cancel"),
    ("POST", "/v1/appliances/cycles"),
    ("GET", "/v1/appliances"),
    ("GET", "/v1/consumers"),
    ("POST", "/v1/appliances/history"),
    ("POST", "/v1/appliances/learning_round"),
    ("POST", "/v1/appliances/history_scan"),
    ("POST", "/v1/appliances/hourly_history"),
    ("POST", "/v1/appliances/fine_history"),
    ("POST", "/v1/appliances/raw_history"),
    ("POST", "/v1/appliances/claim"),
    ("POST", "/v1/appliances/feedback"),
    ("POST", "/v1/ev/observations"),
    ("POST", "/v1/ev/assign"),
    ("POST", "/v1/ev/intent"),
    ("POST", "/v1/ev/requests"),
    ("POST", "/v1/ev/cancel"),
    ("POST", "/v1/thermal/observations"),
    ("POST", "/v1/thermal/intent"),
    ("POST", "/v1/thermal/mode"),
    ("POST", "/v1/forecast-quality/history"),
}


def authorized_recorder_peer(request):
    """Use the host authorization policy for the optional Recorder routes."""
    authorize = request.app.get(RECORDER_PEER_AUTH)
    return bool(authorize and authorize(request))
