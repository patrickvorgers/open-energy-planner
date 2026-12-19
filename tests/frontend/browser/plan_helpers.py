"""Open persisted planning examples through the real browser and app."""

from playwright.sync_api import expect

from tests.frontend.browser.documentation_fixture import START
from tests.frontend.browser.helpers import TOKEN

HEADERS = {"Authorization": "Bearer " + TOKEN}


def open_plan(page, url, *, now=START, linked=False):
    """Open the isolated 48-hour solved plan at an explicit live or historical clock."""
    page.clock.set_fixed_time(now)
    identity = page.request.get(url + "/v1/plans?limit=1", headers=HEADERS).json()["plans"][0][
        "plan_id"
    ]
    page.goto(url + "/overview" + (f"?plan={identity}" if linked else ""))
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Connected")
    return identity
