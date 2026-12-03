"""Publish independent browser fixture sources through normal versioned application APIs."""

from tests.frontend.browser.helpers import TOKEN


def publish_cycle_sources(page, url, catalogue, source_ids, *, settings_view=False):
    """Admit the exact Energy links and select the scenario's consumer meters."""
    headers = {"Authorization": "Bearer " + TOKEN}
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=catalogue).ok
    consumer_path = "/v1/consumers"
    if settings_view:
        consumer_path += "?view=settings"
    consumers = page.request.get(url + consumer_path, headers=headers).json()
    assert page.request.put(
        url + "/v1/consumers",
        headers=headers,
        data={
            "expected_version": consumers["version"],
            "selected": [
                {"entity_id": source_id, "weather_sensitive": False} for source_id in source_ids
            ],
        },
    ).ok
    return headers


def open_appliance_view(page, url, path):
    """Authenticate in memory through the normal visible appliance page form."""
    page.goto(url + path)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
