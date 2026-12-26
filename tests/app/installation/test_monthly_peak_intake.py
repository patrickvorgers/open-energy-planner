"""Verify the paired Recorder authority and bounded window at the real HTTP handler."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import _authorized_recorder_peer
from open_energy_planner.home_assistant.routes import (
    MONTHLY_PEAK_PATH,
    PEER_AUTHORIZATION,
    RECORDER_PEER_AUTH,
)
from open_energy_planner.installation.api.monthly_peak import register_peak_history
from open_energy_planner.pairing import PAIRING_KEY, Pairing
from open_energy_planner.runtime.snapshot import monthly_peak_offer


def test_recorder_post_requires_confirmed_peer(tmp_path):
    """Only the paired HA credential can advance Recorder evidence."""

    async def scenario():
        """Check authority before request parsing or acquiring the shared lock."""
        app = web.Application()
        pairing = Pairing(tmp_path, "fixture")
        pairing.peer = {"token": "paired-fixture-only"}
        app[PAIRING_KEY] = pairing
        app[RECORDER_PEER_AUTH] = _authorized_recorder_peer
        history = Mock()
        lock = asyncio.Lock()
        planning = asyncio.Event()
        register_peak_history(
            SimpleNamespace(
                app=app,
                store=SimpleNamespace(monthly_peak=SimpleNamespace(recorded=history), current=None),
                lock=lock,
                live=SimpleNamespace(
                    report=SimpleNamespace(location=SimpleNamespace(timezone="UTC")),
                    background_work=SimpleNamespace(planning=planning),
                ),
                membership=None,
            )
        )
        history.request.return_value = {"start": 900}
        async with TestClient(TestServer(app)) as client:
            response = await client.post(MONTHLY_PEAK_PATH, json={"start": 900})
            assert response.status == 403
            history.request.assert_not_called()
            headers = {PEER_AUTHORIZATION: "Bearer paired-fixture-only"}
            response = await client.post(MONTHLY_PEAK_PATH, headers=headers, data=b"not JSON")
            assert response.status == 400
            history.request.assert_not_called()
            planning.set()
            response = await client.post(MONTHLY_PEAK_PATH, headers=headers, json={"start": 900})
            assert response.status == 409
            history.request.assert_not_called()
            planning.clear()
            response = await client.post(MONTHLY_PEAK_PATH, headers=headers, json={"start": 900})
            assert response.status == 200
            history.accept.assert_called_once_with({"start": 900}, {"start": 900})

    asyncio.run(scenario())


def test_peak_request_distinguishes_unavailable_location_and_disabled_setup():
    """A missing live report does not mark pending history as completed."""
    settings = SimpleNamespace(monthly_peak_target_kw=5, monthly_peak_entity=None)
    installation = SimpleNamespace(current=settings)
    live = SimpleNamespace(report=None)
    now = datetime.now(UTC)
    assert monthly_peak_offer(installation, live, now, False) == {}
    assert monthly_peak_offer(installation, live, now, True) == {}
    live.report = SimpleNamespace(location=SimpleNamespace(timezone="UTC"))
    live.background_work = SimpleNamespace(planning=asyncio.Event())
    history = Mock()
    history.request.return_value = {"start": 900}
    installation.monthly_peak = SimpleNamespace(recorded=history)
    assert monthly_peak_offer(installation, live, now, True) == {
        "monthly_peak_request": {"start": 900},
        "monthly_peak_history_pending": True,
    }
    history.request.assert_called_once_with(settings, now, "UTC")
    live.background_work.planning.set()
    assert monthly_peak_offer(installation, live, now, True) == {}
    settings.monthly_peak_target_kw = None
    assert monthly_peak_offer(installation, live, now, True) == {
        "monthly_peak_history_pending": False
    }
