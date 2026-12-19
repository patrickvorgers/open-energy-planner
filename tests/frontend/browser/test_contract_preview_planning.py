"""Follow the accepted dated tariff from Chromium through live planning."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from playwright.async_api import async_playwright, expect

from tests.app.contract.test_contract_app import TOKEN, running
from tests.app.planning.test_live_app import configure, send, wait_ready
from tests.ha_contract.support.metadata import setup_metadata


async def save_with_delayed_preview(page, url):
    """Save through the real API while an earlier preview still owns an HTTP request."""
    now = datetime.now(UTC)
    await page.clock.install(time=now)
    await page.clock.pause_at(now + timedelta(seconds=1))
    await page.goto(url + "/contract")
    await page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    await page.get_by_role("button", name="Connect", exact=True).click()

    effective = (now - timedelta(days=1)).date().isoformat()
    await page.get_by_label("Contract starts", exact=True).fill(effective)
    await page.get_by_label("Price rule starts", exact=True).fill(effective)
    await page.get_by_label("Import formula", exact=True).fill("market + 0.20")
    await page.get_by_label("Export formula", exact=True).fill("market")
    save = page.get_by_role("button", name="Save contract", exact=True)
    status = page.locator("#contract-status")

    async def preview_with_pending_history(route):
        """Keep the real rate preview and request one later bonus-history refresh."""
        response = await route.fetch()
        await route.fulfill(
            response=response, json={**await response.json(), "bonus_history_pending": True}
        )

    await page.route("**/v1/contracts/preview", preview_with_pending_history, times=1)
    async with page.expect_response("**/v1/contracts/preview") as validation:
        await page.clock.run_for(650)
    assert (await validation.value).ok
    await expect(save).to_be_enabled()

    held = asyncio.get_running_loop().create_future()

    async def hold_preview(route):
        """Keep exactly one competing response pending until the server confirms the save."""
        held.set_result(route)

    await page.route("**/v1/contracts/preview", hold_preview, times=1)
    await page.clock.run_for(3000)
    delayed = await asyncio.wait_for(held, timeout=5)
    async with page.expect_response(
        lambda response: response.request.method == "PUT" and response.url.endswith("/v1/contracts")
    ) as saved_response:
        await save.click()
    saved = await saved_response.value
    assert saved.ok
    accepted = await saved.json()
    await expect(status).to_contain_text("Contract saved")

    async with page.expect_response("**/v1/contracts/preview"):
        await delayed.fulfill(status=503, body="Older preview unavailable")
    await page.clock.run_for(100)
    await expect(status).to_contain_text("Contract saved")
    await expect(page.locator("#contract-save-bar")).to_have_attribute("data-save-state", "saved")
    return accepted["version"]


@pytest.mark.parametrize(
    "viewport",
    [{"width": 1440, "height": 900}, {"width": 390, "height": 844}],
    ids=["desktop", "mobile"],
)
def test_late_contract_preview_keeps_saved_version_and_plan(tmp_path, viewport):
    """The late response leaves the confirmed tariff and the matching plan intact."""

    async def scenario():
        """Use real contract admission and HiGHS with isolated source fixtures."""
        async with running(tmp_path) as (session, url), async_playwright() as playwright:
            async with session.post(
                url + "/v1/ha/catalogue", json={**setup_metadata(), "country": "NL"}
            ) as catalogue:
                assert catalogue.status == 200
            state = await configure(session, url)
            await send(session, url, state["measurement_config"])
            browser = await playwright.chromium.launch()
            try:
                page = await browser.new_page(viewport=viewport)
                page.set_default_timeout(7000)
                version = await save_with_delayed_preview(page, url)
                snapshot = await wait_ready(session, url)
                inputs = snapshot["plan"]["input_snapshot"]
                assert inputs["contract_version"] == version
                assert inputs["problem"]["intervals"][0]["buy_price"] == pytest.approx(0.30)
            finally:
                await browser.close()

    # The session-scoped sync Playwright fixture can own the pytest thread's event loop.
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(asyncio.run, scenario()).result()
