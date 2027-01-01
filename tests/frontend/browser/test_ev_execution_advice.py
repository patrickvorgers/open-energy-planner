"""Show real EV execution-deviation projection and recovery on desktop and mobile."""

from datetime import timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from open_energy_planner.appliances.ev.service import EVService
from tests.app.ev.support.devices import (
    CAR,
    POINT,
    SESSION,
    catalogue,
    observations,
    planned_requests,
    settings,
)
from tests.frontend.browser.helpers import TOKEN, discover


@pytest.mark.parametrize(
    ("measured_w", "advice"),
    [
        (0, "The plan requests charging, but the latest observations show no charging."),
        (1500, "OEP replans but cannot determine the physical cause."),
    ],
)
def test_ev_execution_advice_names_the_device_and_preserves_measured_soc(
    app_page, monkeypatch, measured_w, advice
):
    """Feed a sustained synthetic charging mismatch through the domain service and render its real API response."""
    page, url = app_page
    original_document = EVService.document
    recovered = [False]

    def observed_document(service, now, timezone, catalogue=None, plan=None, *, calculating=()):
        """Supply confirmed post-startup evidence through the real API projection."""
        if service.state["points"]:
            before = now - timedelta(seconds=61)
            expected = {
                "valid_until": (now + timedelta(hours=1)).isoformat(),
                "steps": [
                    {
                        "start": (before - timedelta(seconds=60)).isoformat(),
                        "end": (now + timedelta(hours=1)).isoformat(),
                        "devices": {
                            POINT: {"power_w": 2300, "session_id": SESSION, "vehicle_id": CAR}
                        },
                    }
                ],
            }
            if service.report is None:
                initial = observations(service, before)
                initial["points"][0]["power_w"] = measured_w
                service.receive(initial, before)
                service.assign(POINT, CAR, SESSION, before)
                planned_requests(service, before)
                expected["ev_context"] = {"revision": service.hard_revision(now, timezone)}
                service.execution_deviated(expected, before)
            expected["ev_context"] = {"revision": service.hard_revision(now, timezone)}
            plan = expected
            body = observations(service, now)
            body["points"][0]["power_w"] = 2300 if recovered[0] else measured_w
            service.receive(body, now)
            service.execution_deviated(expected, now)
        return original_document(service, now, timezone, catalogue, plan, calculating=calculating)

    monkeypatch.setattr(EVService, "document", observed_document)
    discovery = discover(page, url)
    charging = catalogue()
    discovery["entities"].extend(
        {"state_class": "", "device_id": "", **entity} for entity in charging["entities"]
    )
    discovery["suggestions"]["consumers"] = charging["suggestions"]["consumers"]
    headers = {"Authorization": f"Bearer {TOKEN}"}
    response = page.request.post(url + "/v1/ha/catalogue", headers=headers, data=discovery)
    assert response.ok, response.text()
    version = page.request.get(url + "/v1/ev", headers=headers).json()["configuration_version"]
    response = page.request.post(
        url + "/v1/ev/configuration",
        headers=headers,
        data={"expected_version": version, "configuration": settings()},
    )
    assert response.ok, response.text()
    page.goto(url + "/ev")
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    sessions = page.locator("#sessions")
    expect(sessions).to_contain_text("Wallbox")
    expect(sessions).to_contain_text("Measured SoC: 50.0%")
    expect(sessions).to_contain_text("Check the vehicle charge limit")
    expect(sessions).to_contain_text(advice)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    Path("results/ci").mkdir(parents=True, exist_ok=True)
    page.screenshot(
        path=f"results/ci/ev-execution-advice-{measured_w}w-{page.viewport_size['width']}.png",
        full_page=True,
    )
    recovered[0] = True
    page.locator("#refresh-evidence").click()
    expect(sessions).not_to_contain_text("Check the vehicle charge limit")
