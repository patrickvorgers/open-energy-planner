"""Join actual Dutch market rollover with the browser's initial Activity replay boundary."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.activity_fixture import ACTIVITY_SCENARIO_TIME
from tests.frontend.browser.activity_helpers import (
    open_activity_with_held_snapshot,
    release_activity_snapshot,
)
from tests.frontend.browser.helpers import TOKEN, discover, wait_for_product_reads


@pytest.mark.parametrize("app_site", ["activity"], indirect=True)
@pytest.mark.parametrize("rollover", [False, True])
def test_price_expiry_refreshes_only_the_startup_page_that_missed_its_outcome(app_page, rollover):
    """Reuse a current page, then recover the real cancelled price attempt if it was missed."""
    page, url = app_page
    page.clock.install(time=ACTIVITY_SCENARIO_TIME)
    discover(page, url)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    started = page.request.post(url + "/_test/market-price-activity/open", headers=headers)
    assert started.ok, started.text()
    identity = started.json()["activity_id"]

    initial_events, history = open_activity_with_held_snapshot(page, url)
    state = page.locator(f'[data-activity-id="{identity}"] .activity-state')
    expect(state).to_have_text("Running")
    wait_for_product_reads(page)
    assert len(history) == 1

    if rollover:
        corrected = page.request.post(
            url + "/_test/market-price-activity/rollover", headers=headers
        )
        assert corrected.ok, corrected.text()
    release_activity_snapshot(page, url, initial_events)
    expect(state).to_have_text("Cancelled" if rollover else "Running", timeout=5000)
    assert len(history) == (2 if rollover else 1)
    state.locator("..").screenshot(
        path=f"results/ci/market-activity-{'expired' if rollover else 'pending'}-"
        f"{page.viewport_size['width']}.png",
    )
