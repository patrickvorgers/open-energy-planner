"""Register cached price and contract projections without fetching providers in HTTP requests."""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from aiohttp import web

from open_energy_planner.contracts.compilation import BonusCompiler, PriceInput
from open_energy_planner.contracts.model import TariffCalculator
from open_energy_planner.notifications.api import NOTIFICATIONS
from open_energy_planner.planning_policy import PLANNING_HORIZON_HOURS
from open_energy_planner.runtime.diagnostics.logging import request_error_message

from .adapters.home_assistant import bridge

CURRENT_PRICE_INPUTS = web.AppKey("current_price_inputs", Callable)
CACHED_PRICE_STATUS = web.AppKey("cached_price_status", Callable)
EFFECTIVE_PRICE_INPUTS = web.AppKey("effective_price_inputs", Callable)

# Only these reviewed owned literals may cross the public error boundary.
PUBLIC_VALIDATION_MESSAGES = (
    "Choose Automatic or an available forecast source for every lead period",
    "Configure the market area before selecting price sources",
    "Expected source preferences and their configuration version",
    "Forecast source does not support the selected lead period",
    "Market area changed. Reload before saving price preferences",
    "Price source preferences changed. Reload before saving",
)


def _daily_prices_configured(prices, timezone):
    """Use retained daily documents only for the currently admitted market configuration."""
    return (
        prices is not None
        and timezone
        and prices.market_area
        and not getattr(prices, "configuration_issue", None)
    )


def _daily_price_period(query, now):
    """Read optional aware endpoints while retaining the app's default horizon."""
    start = datetime.fromisoformat(query.get("start", now.isoformat()))
    end = datetime.fromisoformat(
        query.get("end", (now + timedelta(hours=PLANNING_HORIZON_HOURS)).isoformat())
    )
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Price timestamps require a timezone")
    return start, end


def _current_price_document(now, contract, timeline, preview):
    """Present accepted wholesale, effective rates and optional bonus evidence."""
    return {
        "as_of": now.isoformat(),
        "contract_version": contract.version,
        "currency": contract.currency,
        "coverage": timeline.status,
        "issue": "market_prices_unavailable" if not preview else None,
        "has_bonus": not contract.tariff_script
        and any(
            contract.bonus_at(item.tariff.start + (item.tariff.end - item.tariff.start) / 2)
            is not None
            for item in preview
        ),
        "intervals": [
            {
                "start": item.tariff.start.isoformat(),
                "end": item.tariff.end.isoformat(),
                "market_price": item.tariff.market_price,
                "buy_price": item.tariff.buy_price,
                "sell_price": item.tariff.sell_price,
                "total_export_price": item.tariff.sell_price + item.bonus_rate
                if item.bonus_rate is not None
                else None,
                "bonus_issue": item.issue,
                "price_kind": item.tariff.price_kind,
                "source_id": item.tariff.source_id,
            }
            for item in preview
        ],
    }


def _tariff_preview(contract, tariffs, live):
    """Use effective script rates directly and compile bonuses only for market rates."""
    if contract.tariff_script:
        return tuple(PriceInput(tariff, None, None) for tariff in tariffs)
    location = live.report.location if live and live.report else None
    return BonusCompiler().preview(contract, tariffs, location=location)


def register(app, current_prices, contracts, live, lock, daily_prices, price_timezone):
    """Register cached price projections and the peer market-price input route.

    HTTP requests never fetch upstream providers.
    """

    def current_forecast_notices():
        """Project market-price warnings without requesting upstream data."""
        prices = current_prices()
        if prices is None:
            return ()
        contract = contracts.current
        return prices.forecast_notices(
            datetime.now(UTC), show_planning=bool(contract and not contract.tariff_script)
        )

    if NOTIFICATIONS in app:
        app[NOTIFICATIONS].register("market-price-forecasts", current_forecast_notices)

    def cached_document():
        """Project one current cache and route for both reads and confirmed preference saves."""
        prices = current_prices()
        if prices is None:
            return {"status": "not_configured"}
        now = datetime.now(UTC)
        document = prices.document(now)
        source = bridge(prices)
        if source is not None:
            document["published_source"] = source.document(now)
        return document

    async def price_snapshot(_request):
        """Return normalized price coverage/provenance without fetching during an API request."""
        return web.json_response(cached_document())

    async def save_price_preferences(request):
        """Persist manual source preferences without changing published prices or old plans."""
        if current_prices() is None or not hasattr(current_prices(), "save_preferences"):
            raise web.HTTPBadRequest(text="Configure market prices before selecting sources")
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {
                "preferences",
                "configuration_version",
                "market_area",
            }:
                raise ValueError("Expected source preferences and their configuration version")
            await current_prices().save_preferences(
                body["preferences"], body["configuration_version"], body["market_area"]
            )
            async with lock:
                if live:
                    await live.refresh_async(force=True)
            return web.json_response(cached_document())
        except (ValueError, TypeError, KeyError) as error:
            raise web.HTTPBadRequest(
                text=request_error_message(
                    error,
                    logger=logging.getLogger(__name__),
                    operation="Price source preferences",
                    safe_messages=PUBLIC_VALIDATION_MESSAGES,
                    fallback="Price source preferences could not be confirmed. Refresh source settings before retrying.",
                )
            ) from None
        except OSError:
            raise web.HTTPServiceUnavailable(
                text="Price source preferences could not be saved"
            ) from None

    def cached_tariff_source(contract, now):
        """Read the selected source and its matching readiness reason."""
        if contract.tariff_script:
            effective = app.get(EFFECTIVE_PRICE_INPUTS)
            return (
                effective(contract, now) if effective else None
            ), "home_assistant_tariffs_unavailable"
        return current_prices(), "market_prices_unavailable"

    async def read_current_prices():
        """Read current saved rates independently of plans, forecasts of consumption and bonus counters.

        Only accepted cached rates for the active source are read. No provider fetch or write
        occurs. Missing bonus eligibility remains unknown while base rates stay
        visible. Archived plan evidence is never repriced by this endpoint.
        """
        async with lock:
            now, contract = datetime.now(UTC), contracts.current
            if contract is None or contracts.issue:
                return {"issue": contracts.issue or "contract_not_configured", "intervals": []}
            prices, missing = cached_tariff_source(contract, now)
            if prices is None:
                return {"issue": missing, "intervals": []}
            try:
                timeline = prices.timeline(
                    now,
                    hours=PLANNING_HORIZON_HOURS,
                    market_area=contract.market_area,
                    currency=contract.currency,
                )
                tariffs = TariffCalculator().calculate(timeline, contract)
                preview = _tariff_preview(contract, tariffs, live)
            except (ValueError, TypeError, KeyError, OverflowError):
                return {"issue": "contract_or_market_prices_invalid", "intervals": []}
            return _current_price_document(now, contract, timeline, preview)

    async def current_price_inputs(_request):
        """Serialize the current cached price document to the Planning browser."""
        return web.json_response(await read_current_prices())

    async def daily_price_inputs(request):
        """Read precomputed daily rankings without repricing a plan or fetching a provider."""
        prices, timezone = current_prices(), price_timezone()
        if not _daily_prices_configured(prices, timezone):
            return web.json_response({"days": [], "issue": "daily_prices_unavailable"})
        now = datetime.now(UTC)
        try:
            start, end = _daily_price_period(request.query, now)
            days = await asyncio.to_thread(
                daily_prices.read, prices.market_area, timezone, start, end
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(
                text="Choose a valid price period of at most four calendar days"
            ) from None
        except OSError:
            raise web.HTTPServiceUnavailable(
                text="Daily price rankings could not be read. Retry after checking storage."
            ) from None
        return web.json_response({"days": days, "issue": None})

    from open_energy_planner.home_assistant.market_prices import register as register_market_prices

    register_market_prices(app, current_prices)
    app[CURRENT_PRICE_INPUTS] = read_current_prices
    app[CACHED_PRICE_STATUS] = cached_document
    app.router.add_get("/v1/prices", price_snapshot)
    app.router.add_put("/v1/prices/preferences", save_price_preferences)
    app.router.add_get("/v1/prices/inputs", current_price_inputs)
    app.router.add_get("/v1/prices/daily", daily_price_inputs)
