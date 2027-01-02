"""Public HA price actions obey discovery, availability and independent task ownership."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("homeassistant")

from aiohttp import ClientResponseError
from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntries, ConfigEntryState
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.market_prices import MarketPriceBridge
from tests.custom_component.support.chain import running_chain


async def _assert_invalid_delivery_days(bridge, request, now):
    """Reject duplicate, out-of-window and malformed IDs before any action runs."""
    for days, message in (
        ([*request["days"], *request["days"]], "Duplicate market price day"),
        ([{**request["days"][0], "date": "2026-11-03"}], "Market price days outside"),
        (
            [{**request["days"][0], "request_id": "truncated"}],
            "Invalid market price day request",
        ),
    ):
        with pytest.raises(ValueError, match=message):
            await bridge.capture({**request, "days": days}, now)


async def _assert_pending_transfer_lifecycle(bridge, request, report, day):
    """Retain undelivered replies until success or a permanent HTTP rejection."""
    reply = report["responses"][0]
    client = SimpleNamespace(request=AsyncMock(side_effect=TimeoutError))
    with patch.object(bridge, "capture", AsyncMock(return_value=report)):
        await bridge.transfer(request, client)
        assert bridge.replies
        client.request.side_effect = None
        await bridge.transfer(request, client)
        assert bridge.replies == {}
        for status in (400, 409, 413):
            bridge.replies = {day: reply}
            client.request.side_effect = ClientResponseError(None, (), status=status)
            await bridge.transfer(request, client)
            assert bridge.replies == {}


async def _assert_partial_report(hass, sensor, request, now):
    """Keep the pending publication status when a later day in the request succeeds."""
    hass.states.async_set(sensor.entity_id, "off")
    today = {"date": now.date().isoformat(), "request_id": "b" * 32}
    bridge = MarketPriceBridge(hass)
    report = await bridge.capture({**request, "days": [*request["days"], today]}, now)
    assert report["reason"] == "waiting_for_publication"
    assert report["responses"] == [{**today, "data": {"NL": [{"price": -50}]}}]


def test_discovery_availability_retry_and_transfer_ownership(tmp_path):
    """Only the eligible official entry is queried after availability, with retries and cached transfers."""

    async def scenario():
        """Run a real HA service registry with a controlled Nord Pool response and no external HTTP."""
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await bootstrap.async_load_base_functionality(hass)
        now = datetime(2026, 11, 1, 12, 10, tzinfo=UTC)
        request = {
            "market_area": "NL",
            "currency": "EUR",
            "days": [{"date": "2026-11-02", "request_id": "a" * 32}],
        }
        entry = SimpleNamespace(
            data={"areas": ["NL"], "currency": "EUR"},
            state=ConfigEntryState.LOADED,
            entry_id="configured-entry",
        )
        entries = []
        hass.config_entries = SimpleNamespace(async_entries=lambda domain: entries)
        calls = []

        async def prices(call):
            """Return one labelled fixture payload and record the public action parameters."""
            calls.append(call.data)
            return {"NL": [{"price": -50}]}

        hass.services.async_register(
            "nordpool", "get_prices_for_date", prices, supports_response=SupportsResponse.ONLY
        )
        bridge = MarketPriceBridge(hass)
        assert (await bridge.capture(request, now))["reason"] == "not_configured"
        entries.append(entry)
        registry = er.async_get(hass)
        sensor = registry.async_get_or_create(
            "binary_sensor", "nordpool", "NL-tomorrow_price_available"
        )
        hass.states.async_set(sensor.entity_id, "off")
        assert (await bridge.capture(request, now))["reason"] == "waiting_for_publication"
        assert calls == []
        hass.states.async_set(sensor.entity_id, "on")
        first = await bridge.capture(request, now)
        assert first["responses"][0]["request_id"] == "a" * 32
        assert calls == [
            {
                "config_entry": "configured-entry",
                "date": "2026-11-02",
                "areas": ["NL"],
                "currency": "EUR",
            }
        ]
        await bridge.capture(request, now + timedelta(minutes=1))
        assert len(calls) == 1
        await _assert_invalid_delivery_days(bridge, request, now + timedelta(minutes=1))
        cached = await bridge.capture(request, now + timedelta(minutes=1))
        assert cached["responses"] == first["responses"]
        assert len(calls) == 1
        await _assert_pending_transfer_lifecycle(
            bridge, request, first, now.date() + timedelta(days=1)
        )
        assert (await bridge.capture(request, now + timedelta(minutes=2)))["responses"] == []
        assert len(calls) == 1
        await bridge.capture(request, now + timedelta(minutes=9, seconds=59))
        assert len(calls) == 1
        await bridge.capture(request, now + timedelta(minutes=10))
        assert len(calls) == 2
        await _assert_partial_report(hass, sensor, request, now)
        entries.append(entry)
        assert (await bridge.capture(request, now))["reason"] == "ambiguous"
        entries.pop()
        entry.state = ConfigEntryState.NOT_LOADED
        assert (await bridge.capture(request, now))["reason"] == "not_loaded"
        entry.data["currency"] = "SEK"
        assert (await bridge.capture(request, now))["reason"] == "incompatible"
        await bridge.close()
        await hass.async_stop(force=True)

    asyncio.run(scenario())


def test_transfer_loads_market_timezone_asynchronously():
    """Use HA's async timezone loader before reporting market prices."""
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=Mock(return_value=[])))
    bridge = MarketPriceBridge(hass)
    request = {"market_area": "NL", "currency": "EUR", "days": []}
    client = SimpleNamespace(request=AsyncMock())
    load_zone = AsyncMock(wraps=dt_util.async_get_time_zone)

    with patch.object(dt_util, "async_get_time_zone", load_zone):
        asyncio.run(bridge.transfer(request, client))

    load_zone.assert_awaited_once_with("Europe/Oslo")
    client.request.assert_awaited_once_with(
        "POST",
        "/v1/ha/market-prices",
        {
            "market_area": "NL",
            "currency": "EUR",
            "available": False,
            "reason": "not_configured",
            "responses": [],
        },
    )


def test_missing_diagnostic_uses_market_clock_and_close_cancels_work(tmp_path):
    """Fallback time follows CET/CEST rather than HA timezone and provider work is owned at unload."""

    async def scenario():
        """Check the 14:05 boundary and cancel a blocked optional transfer."""
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await bootstrap.async_load_base_functionality(hass)
        entry = SimpleNamespace(
            data={"areas": ["NL"], "currency": "EUR"},
            state=ConfigEntryState.LOADED,
            entry_id="entry",
        )
        hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry])
        calls = []

        async def prices(call):
            """Count requests without reaching Nord Pool."""
            calls.append(call.data)
            return {}

        hass.services.async_register(
            "nordpool", "get_prices_for_date", prices, supports_response=SupportsResponse.ONLY
        )
        request = {
            "market_area": "NL",
            "currency": "EUR",
            "days": [{"date": "2026-11-02", "request_id": "b" * 32}],
        }
        bridge = MarketPriceBridge(hass)
        await bridge.capture(request, datetime(2026, 11, 1, 13, 4, tzinfo=UTC))
        assert calls == []
        await bridge.capture(request, datetime(2026, 11, 1, 13, 5, tzinfo=UTC))
        assert len(calls) == 1

        async def blocked(*_args):
            """Hold the optional transfer until integration unload cancels it."""
            await asyncio.Event().wait()

        client = SimpleNamespace(request=AsyncMock(side_effect=blocked))
        bridge.start({**request, "days": []}, client)
        task = bridge.task
        bridge.start(request, client)
        assert bridge.task is task
        await bridge.close()
        assert task.done()
        bridge.start(request, client)
        assert bridge.task is task
        await hass.async_stop(force=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("failed_module", ["ev", "measurements"])
def test_module_failure_cannot_suppress_independent_market_price_work(monkeypatch, failed_module):
    """Broken measurement or EV projections cannot suppress the independent price exchange."""
    from custom_components.open_energy_planner import coordinator as coordinator_module
    from custom_components.open_energy_planner import ev

    async def scenario():
        """Run real HA synchronization and inject only the domain fault and price-start observer."""
        async with running_chain() as (_hass, entry, _url, _root):
            coordinator = entry.runtime_data
            coordinator.plan_watch_task.cancel()
            snapshot = coordinator.client.service_requests
            request = {"market_area": "NL", "currency": "EUR", "days": []}

            async def with_price_request():
                """Add provider work to the real authenticated app snapshot."""
                return {**await snapshot(), "market_price_request": request}

            monkeypatch.setattr(coordinator.client, "service_requests", with_price_request)
            broken = Mock(side_effect=ValueError("Invalid fixture module projection"))
            if failed_module == "ev":
                monkeypatch.setattr(ev, "receive", broken)
            else:
                read_status = coordinator.client.plan_status

                async def needs_measurements():
                    """Advertise an app measurement revision without changing price requests."""
                    return {**await read_status(), "measurements_required": True}

                monkeypatch.setattr(coordinator.client, "plan_status", needs_measurements)
                monkeypatch.setattr(
                    coordinator.client,
                    "measurement_config",
                    AsyncMock(return_value={"measurement_config": {"revision": "demo-1"}}),
                )
                monkeypatch.setattr(coordinator_module, "ObservationBridge", broken)
            started = Mock()
            monkeypatch.setattr(coordinator.market_prices, "start", started)
            await coordinator.sync()
            broken.assert_called_once()
            started.assert_called_once_with(request, coordinator.client)

    asyncio.run(scenario())


def test_rate_limit_defers_ha_market_action():
    """A provider-directed retry delay applies to the actual HA action path."""

    async def scenario():
        """Return a 40-minute HTTP 429 cooldown before the action returns prices."""
        instant = datetime(2026, 11, 1, 13, tzinfo=UTC)
        bridge = MarketPriceBridge(SimpleNamespace())
        day = instant.date()
        request = SimpleNamespace(area="NL", currency="EUR", days={day: "a" * 32})
        rate_limit = ClientResponseError(None, (), status=429, headers={"Retry-After": "2400"})
        fetch = AsyncMock(side_effect=[rate_limit, {"NL": [{"price": 5}]}])
        with patch.object(bridge, "_fetch_day", fetch):
            assert await bridge._capture_day(None, request, day, instant) == "request_failed"
            assert (
                await bridge._capture_day(None, request, day, instant + timedelta(minutes=39))
                == "request_failed"
            )
            fetch.assert_awaited_once()
            assert (
                await bridge._capture_day(None, request, day, instant + timedelta(minutes=40))
                is None
            )
            assert bridge.replies[day]["request_id"] == "a" * 32

    asyncio.run(scenario())
