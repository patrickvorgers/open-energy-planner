"""Playwright support for Activity snapshot and history regressions."""

from playwright.sync_api import expect

from tests.frontend.browser.helpers import TOKEN, wait_for_product_reads


def open_activity_with_held_snapshot(page, url):
    """Connect with the real history reader while holding only the initial live response."""
    page.goto(url + "/activity")
    pending, history = [], []

    def record_history(request):
        if "/v1/activities?" in request.url:
            history.append(request)

    page.route("**/v1/events", lambda route: pending.append(route))
    page.on("request", record_history)
    page.get_by_label("Installation API token").fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    return pending, history


def release_activity_snapshot(page, url, pending):
    """Release the actual current snapshot, including its cursor, then settle any history reads."""
    snapshot = page.request.get(url + "/v1/events", headers={"Authorization": f"Bearer {TOKEN}"})
    assert snapshot.ok
    (route,) = pending
    route.fulfill(json=snapshot.json())
    expect(page.locator("#activity-health")).to_contain_text("Jeroen.nl")
    wait_for_product_reads(page)
