"""Keep failed or unacknowledged EV/boiler saves private, recoverable and version guarded."""

import pytest
from playwright.sync_api import expect

from tests.frontend.browser.ev_settings_fixture import add_ev_appliance
from tests.frontend.browser.helpers import (
    TOKEN,
    add_thermal_appliance,
    complete_source_refresh,
    discover_boiler_sources,
    wait_for_product_reads,
)
from tests.frontend.browser.sensor_picker import pick_sensor


def _edit_settings(page, url, editor, headers):
    body = discover_boiler_sources(page, url)
    body["suggestions"]["consumers"] = [
        {"entity_id": "sensor.roof", "power_entity": "sensor.grid", "upstream": None}
    ]
    assert page.request.post(url + "/v1/ha/catalogue", headers=headers, data=body).ok
    page.goto(url + "/appliance-settings/" + editor)
    page.get_by_label("Installation API token", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Connect", exact=True).click()
    if editor == "ev":
        with complete_source_refresh((page, url), "ev", body):
            add_ev_appliance(page, "vehicle")
        pick_sensor(page, "Vehicle state of charge", "sensor.soc0", search="sensor.soc0")
        field = page.locator('[data-field="capacity_kwh"]')
        field.fill("64")
        page.locator('[data-field="maximum_w"]').fill("11")
    else:
        with complete_source_refresh((page, url), "thermal", body):
            add_thermal_appliance(page)
        pick_sensor(
            page, "Measured water temperature", "sensor.temperature", search="sensor.temperature"
        )
        for key, value in (
            ("volume_litres", "180"),
            ("minimum_c", "45"),
            ("maximum_c", "65"),
            ("ambient_c", "20"),
            ("loss_w_per_c", "1.2"),
            ("heater_w", "2"),
        ):
            page.locator(f'[data-field="{key}"]').fill(value)
        field = page.locator('[data-field="volume_litres"]')
    wait_for_product_reads(page)
    return field


def _stored_settings(page, url, editor, headers):
    state = page.request.get(url + "/v1/" + editor, headers=headers).json()
    return state["vehicles"] if editor == "ev" else state["configuration"]["stores"]


@pytest.mark.parametrize("editor", ["ev", "thermal"])
@pytest.mark.parametrize(
    ("outcome", "expected_status", "committed"),
    [
        ("network", "Reload before retrying", True),
        ("json", "Reload before retrying", True),
        ("http", "Reload before retrying", False),
        ("conflict", "Refresh before saving", False),
        ("token", "The installation token was rejected.", False),
    ],
    ids=["network", "json", "http", "conflict", "token"],
)
def test_settings_write_failures_are_safe_and_preserve_recovery(
    app_page, editor, outcome, expected_status, committed
):
    """Keep drafts and recover settings after a failed or unacknowledged write."""
    page, url = app_page
    headers = {"Authorization": "Bearer " + TOKEN}
    field = _edit_settings(page, url, editor, headers)
    page.evaluate(
        """({editor,outcome}) => {
        const nativeFetch=window.fetch;
        window.writeBodiesRead=0; window.writeAttempts=0; window.writeSignal=null;
        window.fetch=async(path,options)=>{
            if(!String(path).endsWith('v1/'+editor+'/configuration')) return nativeFetch(path,options);
            ++window.writeAttempts; window.writeSignal=Boolean(options.signal);
            if(outcome==='conflict') {
                const body=JSON.parse(options.body); body.expected_version='stale-version';
                return nativeFetch(path,{...options,body:JSON.stringify(body)});
            }
            if(outcome==='http'||outcome==='token') {
                const response=new Response('PRIVATE-WRITE-SENTINEL-'+ 'x'.repeat(10000),{status:outcome==='token'?401:500});
                response.text=()=>{++window.writeBodiesRead; return Promise.resolve('PRIVATE-WRITE-SENTINEL');};
                return response;
            }
            const response=await nativeFetch(path,options);
            if(!response.ok) throw new Error('Synthetic write fixture was rejected');
            if(outcome==='network') throw new TypeError('PRIVATE-NETWORK-SENTINEL');
            const malformed=new Response('PRIVATE-JSON-SENTINEL',{status:200});
            return malformed;
        };
        window.restoreWrites=()=>{window.fetch=nativeFetch;};
    }""",
        {"editor": editor, "outcome": outcome},
    )
    page.get_by_role("button", name="Save settings", exact=True).click()
    status = page.locator("#status")
    expect(status).to_contain_text(expected_status)
    expect(status).not_to_contain_text("PRIVATE-")
    assert page.evaluate("window.writeBodiesRead") == 0
    assert page.evaluate("window.writeAttempts") == 1
    assert page.evaluate("window.writeSignal") is False
    expect(field).to_have_value("64" if editor == "ev" else "180")
    expect(field).to_be_enabled()
    assert len(_stored_settings(page, url, editor, headers)) == int(committed)
    page.evaluate("window.restoreWrites()")
    if committed:
        page.get_by_role("button", name="Cancel", exact=True).click()
    else:
        page.get_by_role("button", name="Save settings", exact=True).click()
    saved = page.locator("#dirty" if editor == "ev" else "#thermal-save-state")
    expect(saved).to_have_text("All changes saved.")
    rows = _stored_settings(page, url, editor, headers)
    assert len(rows) == 1
    assert rows[0]["capacity_kwh" if editor == "ev" else "volume_litres"] == (
        64 if editor == "ev" else 180
    )
