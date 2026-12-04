"""Join actual Dutch market rollover with the browser's initial Activity replay boundary."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.activity_fixture import ACTIVITY_SCENARIO_TIME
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

    page.goto(url + "/activity")
    initial_events, history = [], []

    def record_history(request):
        if "/v1/activities?" in request.url:
            history.append(request)

    page.route("**/v1/events", lambda route: initial_events.append(route))
    page.on("request", record_history)
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    state = page.locator(f'[data-activity-id="{identity}"] .activity-state')
    expect(state).to_have_text("Running")
    wait_for_product_reads(page)
    assert len(history) == 1

    if rollover:
        corrected = page.request.post(
            url + "/_test/market-price-activity/rollover", headers=headers
        )
        assert corrected.ok, corrected.text()
    snapshot = page.request.get(url + "/v1/events", headers=headers)
    assert snapshot.ok
    (route,) = initial_events
    route.fulfill(json=snapshot.json())
    expect(page.locator("#activity-health")).to_contain_text("Jeroen.nl")
    wait_for_product_reads(page)
    expect(state).to_have_text("Cancelled" if rollover else "Running", timeout=5000)
    assert len(history) == (2 if rollover else 1)
    state.locator("..").screenshot(
        path=f"results/ci/market-activity-{'expired' if rollover else 'pending'}-"
        f"{page.viewport_size['width']}.png",
    )
