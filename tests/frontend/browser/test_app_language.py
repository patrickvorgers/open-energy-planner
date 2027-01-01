"""Exercise the language setting through the real workspace and ingress pages."""

from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright.sync_api import expect

from open_energy_planner.home_assistant.names import display_plan
from open_energy_planner.savings.evidence import evidence as plan_evidence
from tests.frontend.browser.ev_request_fixture import configure_ev
from tests.frontend.browser.helpers import TOKEN, discover, open_primary_navigation
from tests.frontend.browser.test_planning_returns import comparison_response
from tests.frontend.browser.test_unsaved_navigation import add_vehicle_draft


def _show_language(container, name):
    """Reveal the footer through the existing mobile navigation when needed."""
    menu = container.get_by_role("button", name="Menu", exact=True)
    if menu.is_visible() and menu.get_attribute("aria-expanded") == "false":
        menu.click()
    trigger = container.get_by_role("button", name=name, exact=True)
    trigger.scroll_into_view_if_needed()
    return trigger


def _open_language(container, name):
    """Use the code button next to the software version."""
    _show_language(container, name).click()
    dialog = container.locator(".language-dialog")
    expect(dialog).to_be_visible()
    return dialog


def _open_dutch_ha_workspace(page, url):
    """Host a real workspace in an English browser with a Dutch HA profile."""
    fixture_url = f"{url}/ha-language-fixture"
    page.route(
        fixture_url,
        lambda route: route.fulfill(
            content_type="text/html",
            body=(
                "<home-assistant></home-assistant><script>"
                "document.querySelector('home-assistant').hass={user:{id:'demo-nl'},"
                "locale:{language:'nl-NL',date_format:'DMY'}};</script>"
                f'<iframe id="ha-app" src="{url}/workspace?page=%2Foverview%23savings" '
                'style="position:absolute;inset:0;width:100%;height:100%;border:0"></iframe>'
            ),
        ),
    )
    page.goto(fixture_url)
    app = page.frame_locator("#ha-app")
    content = app.frame_locator("#workspace-content")
    return app, content


def _verify_sidebar_placement(page, app, content):
    """Verify version alignment, content area and interaction styling in both layouts."""
    width = page.viewport_size["width"]
    app_frame = app.locator("#workspace-content")
    original_box = app_frame.bounding_box()
    button_name = "Taal: Nederlands"
    if width < 641:
        expect(app.locator(".language-trigger")).to_be_hidden()
    trigger = _show_language(app, button_name)
    expect(trigger).to_have_text("NL")
    version_row = app.locator(".sidebar-version")
    expect(version_row.get_by_role("button", name=button_name, exact=True)).to_have_count(1)
    expect(version_row).to_contain_text("Versie")
    button_box = trigger.bounding_box()
    version_box = version_row.locator("div").bounding_box()
    assert 44 <= button_box["height"] <= 50
    assert 44 <= button_box["width"] <= 72
    assert version_box["x"] + version_box["width"] < button_box["x"]
    assert (
        abs(
            version_box["y"]
            + version_box["height"] / 2
            - button_box["y"]
            - button_box["height"] / 2
        )
        <= 2
    )
    assert app_frame.bounding_box() == original_box
    expect(trigger).to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(
        content.get_by_role("heading", name="Geschatte batterijbesparing", exact=True)
    ).to_be_visible()
    expect(content.get_by_role("heading", name="Dagelijkse besparing", exact=True)).to_be_visible()
    screenshots = Path("results/ci")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshots / f"app-language-footer-{width}.png")

    if width >= 641:
        trigger.hover()
        expect(trigger).to_have_css("background-color", "rgb(245, 251, 255)")
        page.screenshot(path=screenshots / f"app-language-footer-hover-{width}.png")


@pytest.mark.parametrize("app_site", ["activity_ingress"], indirect=True)
def test_language_follows_ha_and_can_be_overridden(app_page):
    """The language code follows HA, accepts an override, and restores Auto on request."""
    page, url = app_page
    app, content = _open_dutch_ha_workspace(page, url)
    expect(content.locator("html")).to_have_attribute("lang", "nl")
    expect(content.get_by_role("heading", name="Besparing", exact=True)).to_be_visible()
    expect(content.locator(".language-trigger")).to_have_count(0)
    _verify_sidebar_placement(page, app, content)
    dialog = _open_language(app, "Taal: Nederlands")
    expect(dialog.get_by_role("radio", name="Home Assistant volgen (Nederlands)")).to_be_checked()
    dialog.get_by_role("radio", name="English", exact=True).check()
    dialog.get_by_role("button", name="Toepassen", exact=True).click()
    expect(content.get_by_role("heading", name="Savings", exact=True)).to_be_visible()
    page.reload()
    expect(content.locator("html")).to_have_attribute("lang", "en")
    expect(_show_language(app, "Language: English")).to_have_text("EN")
    dialog = _open_language(app, "Language: English")
    expect(dialog.get_by_role("radio", name="English", exact=True)).to_be_checked()
    dialog.get_by_role("radio", name="Follow Home Assistant (Dutch)", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(content.get_by_role("heading", name="Besparing", exact=True)).to_be_visible()


def test_standalone_language_preference_is_browser_local(app_page):
    """An English standalone browser can cancel a change and apply Dutch without leaving Activity."""
    page, url = app_page
    page.goto(url + "/activity")
    dialog = _open_language(page, "Language: English")
    expect(dialog.get_by_role("radio", name="Follow Home Assistant (English)")).to_be_checked()
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    page.keyboard.press("Escape")
    expect(page.get_by_role("heading", name="Activity", exact=True)).to_be_visible()
    focus_target = "Menu" if page.viewport_size["width"] < 641 else "Language: English"
    expect(page.get_by_role("button", name=focus_target, exact=True)).to_be_focused()
    dialog = _open_language(page, "Language: English")
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(page).to_have_url(url + "/activity")
    expect(page.get_by_role("heading", name="Activiteit", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_language_switch_asks_before_discarding_a_workspace_draft(app_page):
    """Cancel retains both the draft and the previous language in the real EV editor."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/workspace?page=%2Fappliance-settings%2Fev")
    content = page.frame_locator("#workspace-content")
    expect(content.locator("#settings")).to_be_visible()
    capacity = add_vehicle_draft(content)

    dialog = _open_language(page, "Language: English")
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    confirmation = content.get_by_role("alertdialog", name="Leave without saving?", exact=True)
    confirmation.get_by_role("button", name="Cancel", exact=True).click()
    expect(capacity).to_have_value("74")

    dialog = _open_language(page, "Language: English")
    expect(dialog.get_by_role("radio", name="Follow Home Assistant (English)")).to_be_checked()
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    confirmation.get_by_role("button", name="Discard and leave", exact=True).click()
    expect(content.locator("html")).to_have_attribute("lang", "nl")
    expect(content.get_by_role("heading", name="Apparaatinstellingen", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_language_storage_refusal_preserves_charging_request_draft(app_page):
    """A failed preference write keeps the pending request across an evidence refresh."""
    page, url = app_page
    configure_ev(page, url)
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    page.goto(url + "/workspace?page=%2Fev")
    content = page.frame_locator("#workspace-content")
    card = content.locator("#vehicle-controls > article").first
    card.get_by_role("button", name="Laadverzoek plannen", exact=True).click()
    target = card.get_by_label("Doel laadniveau (%)", exact=True)
    target.fill("65")
    page.evaluate("""() => {
        const save = Storage.prototype.setItem;
        Storage.prototype.setItem = function(key, value) {
            if (key.startsWith('oep.app-language.')) throw new DOMException('Storage unavailable');
            return save.call(this, key, value);
        };
    }""")
    dialog = _open_language(page, "Taal: Nederlands")
    dialog.get_by_role("radio", name="English", exact=True).check()
    dialog.get_by_role("button", name="Toepassen", exact=True).click()
    confirmation = content.get_by_role(
        "alertdialog", name="Wijzigingen aan het laadverzoek verwerpen?"
    )
    expect(confirmation).to_contain_text(
        "De wijzigingen aan het laadverzoek zijn nog niet opgeslagen."
    )
    confirmation.get_by_role("button", name="Wijzigingen verwerpen", exact=True).click()
    expect(dialog.get_by_role("alert")).to_have_text(
        "De taalvoorkeur kon niet worden opgeslagen in deze browser."
    )
    dialog.get_by_role("button", name="Annuleren", exact=True).click()
    content.locator("#refresh-evidence").click()
    expect(content.locator("#refresh-evidence")).to_be_enabled()
    expect(target).to_have_value("65")


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
@pytest.mark.parametrize("name_case", ["configured", "generated", "captured", "duplicate"])
def test_dutch_plan_evidence_translates_only_marked_generated_names(app_page, name_case):
    """Configured fallback-like names stay literal while only marked app fallbacks are translated."""
    page, url = app_page
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    headers = {"Authorization": "Bearer " + TOKEN}
    identity = page.request.get(url + "/v1/plans?limit=20", headers=headers).json()["plans"][0][
        "plan_id"
    ]
    plan = page.request.get(url + f"/v1/plans/{identity}/comparison", headers=headers).json()[
        "plan"
    ]
    names = {
        "configured": {"battery": "Battery 1", "roof": "Solar 2", "inverter": "Inverter 1"},
        "generated": {},
        "captured": {"battery": "Battery", "roof": "Solar", "inverter": "Inverter 1"},
        "duplicate": {"battery": "Battery", "spare": "Battery 1", "roof": "Solar 2"},
    }
    plan["comparison_names"] = names[name_case]
    if name_case in {"captured", "duplicate"}:
        plan["comparison_generated_names"] = (
            ["battery", "roof"] if name_case == "captured" else ["battery"]
        )
    if name_case == "duplicate":
        physics = plan["input_snapshot"]["problem"]
        second = deepcopy(physics["batteries"][0])
        second["device_id"] = "spare"
        physics["batteries"].append(second)
        valuations = physics.get("terminal_valuations") or []
        if valuations:
            physics["terminal_valuations"].append({**valuations[0], "device_id": "spare"})
        for flow in plan.get("expected_flows", []):
            flow.setdefault("batteries", []).append(
                {"device_id": "spare", "charge_kwh": 0, "discharge_kwh": 0, "end_kwh": 2}
            )
    visible_plan = display_plan(plan, {"entities": []})
    projected = plan_evidence(visible_plan)
    page.route(
        "**/v1/plans/*/comparison?view=plan",
        lambda route: route.fulfill(json={"plan": visible_plan}),
    )
    page.route(
        "**/v1/plans/*/comparison?view=evidence",
        lambda route: route.fulfill(json={"plan_id": identity, "evidence": projected}),
    )
    page.goto(url + "/overview")
    page.get_by_label("API-token van de installatie", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Verbinden", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Verbonden")
    page.get_by_text("Dit plan begrijpen", exact=True).click()
    page.get_by_text("Details van het gekozen interval", exact=True).click()
    interval = page.locator("#interval-evidence")
    expected_group = "Inverter 1" if name_case in {"configured", "captured"} else "Omvormer 1"
    expect(interval.get_by_role("heading", name=expected_group, exact=True)).to_be_visible()
    expected_battery = (
        "Batterij 1: 1: Geplande batterij"
        if name_case == "duplicate"
        else "Battery 1: Geplande batterij"
        if name_case == "configured"
        else "Batterij 1: Geplande batterij"
    )
    expect(interval.get_by_role("heading", name=expected_battery, exact=True)).to_be_visible()
    expected_solar = (
        "Solar 2: Zonnepanelen"
        if name_case in {"configured", "duplicate"}
        else "Zonnepaneel 1: Zonnepanelen"
    )
    expect(interval.get_by_role("heading", name=expected_solar, exact=True)).to_be_visible()
    page.get_by_text("Invoer en aannames voor dit plan", exact=True).click()
    summary = page.locator("#plan-evidence")
    if name_case == "configured":
        expect(
            summary.get_by_role("heading", name="Battery 1: Plan voor de hele periode", exact=True)
        ).to_be_visible()
        expect(
            summary.get_by_role(
                "heading", name="Solar 2: Voorspelling voor de hele periode", exact=True
            )
        ).to_be_visible()
    elif name_case == "duplicate":
        expect(
            summary.get_by_role(
                "heading", name="Batterij 1: 1: Plan voor de hele periode", exact=True
            )
        ).to_be_visible()
        expect(
            summary.get_by_role(
                "heading", name="Battery 1: 2: Plan voor de hele periode", exact=True
            )
        ).to_be_visible()
    else:
        expect(
            summary.get_by_role("heading", name="Batterij 1: Plan voor de hele periode", exact=True)
        ).to_be_visible()
        expect(
            summary.get_by_role(
                "heading", name="Zonnepaneel 1: Voorspelling voor de hele periode", exact=True
            )
        ).to_be_visible()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("case", ["sensor", "waiting", "expired"])
def test_dutch_measurement_notices_translate_dynamic_sensor_and_cause(app_page, case):
    """Measurement notices keep the sensor identity while translating the cause and guidance."""
    from datetime import timedelta

    from open_energy_planner.home_assistant.notifications import explain_measurement_problem
    from open_energy_planner.home_assistant.observation_wire import (
        parse_configuration,
        parse_report,
    )
    from open_energy_planner.home_assistant.observations import SourceSpec
    from open_energy_planner.runtime.diagnostics.input_expiry import required_measurement_notice
    from open_energy_planner.runtime.diagnostics.planning_notifications import (
        PlanningStatus,
        planning_notifications,
    )

    page, url = app_page
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    now = datetime(2026, 12, 18, 9, tzinfo=UTC)
    config = parse_configuration(
        {
            "bindings": [
                {"key": "battery.soc", "entity_id": "sensor.batterij", "quantity": "soc"},
                {"key": "grid.power", "entity_id": "sensor.net", "quantity": "power"},
            ]
        }
    )
    if case == "sensor":
        report = parse_report(
            {
                "config_revision": config.revision,
                "captured_at": now.isoformat(),
                "readings": [],
                "issues": [
                    {"key": "battery.soc", "entity_id": "sensor.batterij", "reason": "unavailable"},
                    {"key": "grid.power", "entity_id": "sensor.net", "reason": "missing_entity"},
                ],
            },
            config,
            now,
        )
        reason = "required_measurement_unavailable"
        block = explain_measurement_problem(
            reason, config, report, now, {"sensor.batterij": "Batterijsensor"}
        )
        expected = (
            (
                "Batterijsensor (sensor.batterij): Home Assistant meldt onbekend of niet beschikbaar "
                "in plaats van een bruikbare waarde."
            ),
            (
                "Controleer deze sensor in Home Assistant en de selectie in de installatie-instellingen. "
                "De planning probeert het automatisch opnieuw zodra bruikbare metingen binnenkomen."
            ),
        )
        english = (
            "Home Assistant reports unknown",
            "Check this sensor",
            "Required measurement is unavailable",
        )
    elif case == "waiting":
        reason = "report_expired"
        block = explain_measurement_problem(reason, config, None, now)
        expected = (
            (
                "De Open Energy Planner-integratie heeft geen actueel meetrapport geleverd. "
                "Rapporten moeten minder dan 5 minuten oud zijn. Controleer of de Open Energy "
                "Planner-integratie is geladen en verbonden. Dit gaat over de communicatie tussen "
                "Home Assistant en deze app, niet over de leeftijd van een ongewijzigde sensorwaarde. "
                "De planning probeert het automatisch opnieuw."
            ),
        )
        english = ("The Open Energy Planner integration has not supplied", "5 minutes")
    else:
        reason = "required_measurement_expired"
        binding = SourceSpec("battery.soc", "sensor.batterij", "soc", True, 1, 60, None)
        block = required_measurement_notice(binding, now + timedelta(seconds=60))
        expected = (
            (
                "De vastgelegde metingen voor Laadniveau van de batterij (sensor.batterij) zijn "
                "verlopen voordat het plan kon worden gepubliceerd. De planning probeert het "
                "automatisch opnieuw. Als dit blijft gebeuren, controleer dan deze sensoren en hun "
                "koppelingen in de installatie."
            ),
        )
        english = ("The captured readings for", "Battery state of charge")
    notice = planning_notifications(
        PlanningStatus("not_ready", reason, now, block_text=block), lambda _reason: None
    )[0].document("planning", stale=False, fallback=True)
    page.route(
        "**/v1/notifications",
        lambda route: route.fulfill(json={"notifications": [notice], "unavailable_sources": []}),
    )
    page.goto(url + "/quality")
    page.locator(".notification-toggle").click()
    popup = page.locator("#notification-center-panel")
    title = {
        "sensor": "Vereiste meting is niet beschikbaar",
        "waiting": "Wachten op metingen van Home Assistant",
        "expired": "Vereiste planningsmeting is verlopen",
    }[case]
    expect(popup).to_contain_text(title)
    for text in expected:
        expect(popup).to_contain_text(text)
    expect(popup).to_contain_text(
        "Zolang deze situatie blijft bestaan, kan geen nieuw energieplan worden gepubliceerd."
    )
    for text in english:
        expect(popup).not_to_contain_text(text)


@pytest.mark.parametrize("app_site", ["savings"], indirect=True)
def test_planning_cost_breakdown_and_readiness_are_dutch(app_page):
    """Planning and its expanded cost breakdown keep no English financial labels in Dutch."""
    page, url = app_page
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    page.route(
        "**/v1/planning-readiness",
        lambda route: route.fulfill(
            json={
                "message": {
                    "phase": "confirmed",
                    "title": "Plan confirmed by Home Assistant",
                    "detail": "",
                    "active_plan": True,
                    "plan_id": "browser-original-plan",
                }
            }
        ),
    )
    page.route(
        "**/v1/plans/*/comparison?view=simulations",
        lambda route: comparison_response(route),
    )
    headers = {"Authorization": "Bearer " + TOKEN}
    plans = page.request.get(url + "/v1/plans?limit=1", headers=headers).json()
    plan = page.request.get(
        url + "/v1/plans/" + plans["plans"][0]["plan_id"], headers=headers
    ).json()
    page.clock.set_fixed_time(
        datetime.fromisoformat(plan["input_snapshot"]["problem"]["intervals"][0]["start"])
    )
    page.goto(url + "/overview")
    expect(page.locator("html")).to_have_attribute("lang", "nl")
    page.get_by_label("API-token van de installatie", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Verbinden", exact=True).click()
    expect(page.locator("#overview-status")).to_contain_text("Verbonden")
    expect(page.locator("#planning-readiness")).to_contain_text(
        "Plan bevestigd door Home Assistant"
    )
    expect(page.locator(".planning-version > span")).to_have_text("Planversie")
    expect(page.locator("#ems-costs > dl dt")).to_have_text(
        [
            "Verwachte economische kosten",
            "Verwacht voordeel ten opzichte van zonder batterij",
        ]
    )
    expect(page.locator(".scenario-period").first).to_contain_text("Van ")
    page.locator("#ems-costs summary").click()
    expect(page.locator("#ems-costs details dt")).to_have_text(
        [
            "Afnamekosten",
            "Terugleveropbrengst",
            "Bonusopbrengst",
            "Netto stroomkosten",
            "Slijtage",
            "Waardeverandering batterij (geen geld)",
        ]
    )
    expect(page.locator("#ems-costs details p")).to_have_text(
        [
            (
                "Netto stroomkosten = afnamekosten - terugleveropbrengst - bonusopbrengst. "
                "Getoonde bedragen zijn afgerond. Totalen gebruiken alle decimalen."
            ),
            (
                "Economische kosten = netto stroomkosten + slijtage - waardeverandering batterij. "
                "Een positieve waardeverandering verlaagt de economische kosten. "
                "Waardeverandering van de batterij is geen geld."
            ),
        ]
    )


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_dutch_notifications_translate_recovery_and_publication_paragraphs(app_page):
    """Server planning notices keep every paragraph and lifecycle variant in Dutch."""
    from open_energy_planner.runtime.diagnostics.planning_notifications import (
        PlanningStatus,
        planning_notifications,
    )

    page, url = app_page
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    since = datetime(2026, 12, 18, 9, tzinfo=UTC)
    blocked = planning_notifications(
        PlanningStatus("not_ready", "inputs_unavailable", since), lambda _reason: None
    )[0]
    result = {
        "notifications": [blocked.document("planning", stale=False, fallback=True)],
        "unavailable_sources": [],
    }
    page.route("**/v1/notifications", lambda route: route.fulfill(json=result))
    page.goto(url + "/quality")
    page.locator(".notification-toggle").click()
    popup = page.locator("#notification-center-panel")
    expect(popup).to_contain_text("Wachten op actuele planningsinvoer")
    expect(popup).to_contain_text(
        "De actuele planningsinvoer is niet beschikbaar voor de laatste controle voor publicatie."
    )
    expect(popup).to_contain_text(
        "OEP controleert binnenkomende gegevens automatisch opnieuw en kan het opnieuw proberen "
        "zodra bruikbare invoer beschikbaar is."
    )
    expect(popup).to_contain_text(
        "Zolang deze situatie blijft bestaan, kan geen nieuw energieplan worden gepubliceerd."
    )
    expect(popup).not_to_contain_text("final publication check")
    expect(popup).not_to_contain_text("while this condition remains")

    recovering = planning_notifications(
        PlanningStatus("calculating", None, since, block_reason="inputs_unavailable"),
        lambda _reason: None,
    )[0]
    result.update(notifications=[recovering.document("planning", stale=False, fallback=True)])
    page.reload()
    page.locator(".notification-toggle").click()
    popup = page.locator("#notification-center-panel")
    expect(popup).to_contain_text("Nieuw energieplan berekenen")
    expect(popup).to_contain_text(
        "De invoer is weer bruikbaar. Een nieuw energieplan wordt berekend en gecontroleerd. "
        "Dit kan een paar minuten duren. De planning is nog niet met succes voltooid."
    )
    expect(popup).not_to_contain_text("The inputs are usable again")


@pytest.mark.parametrize("stopped", [False, True])
def test_dutch_ev_charge_statuses_and_history_are_translated(app_page, stopped):
    """Completed requests, execution advice, expired history and disconnected labels are Dutch."""
    from open_energy_planner.appliances.ev.notifications import (
        EXECUTION_DEVIATION_ADVICE,
        NO_CHARGING_ADVICE,
    )

    page, url = app_page
    headers, _before = configure_ev(page, url)
    document = page.request.get(url + "/v1/ev", headers=headers).json()
    point = document["points"][0]
    point.update(
        status="request_finished",
        session_request_status="completed",
        execution_issue=NO_CHARGING_ADVICE if stopped else EXECUTION_DEVIATION_ADVICE,
    )
    document["points"].append(
        {
            **point,
            "id": "synthetic-disconnected",
            "name": "Garage",
            "status": "disconnected",
            "session_request_status": None,
            "execution_issue": None,
            "vehicle_id": None,
            "recognition": None,
        }
    )
    page.route(
        "**/v1/ev",
        lambda route: (
            route.fulfill(json=document) if route.request.method == "GET" else route.fallback()
        ),
    )
    page.route(
        "**/v1/ev/requests",
        lambda route: route.fulfill(
            json={
                "requests": [
                    {
                        "vehicle_name": "Auto",
                        "status": "expired",
                        "target_soc": 70,
                        "departure": "2026-12-18T07:00:00+01:00",
                        "repeat_weekdays": [],
                    }
                ],
                "next_cursor": None,
            }
        ),
    )
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    page.goto(url + "/ev")
    page.locator("#token").fill(TOKEN)
    page.locator("#connect button").click()
    expect(page.locator("#sessions")).to_contain_text("Verzoek afgerond")
    expect(page.locator("#sessions")).not_to_contain_text(
        "Het start niet automatisch opnieuw op deze verbinding."
    )
    advice = (
        "Het plan vraagt om te laden, maar de laatste metingen tonen geen laadvermogen. "
        "Controleer de laadlimiet van het voertuig, de status van het laadpunt "
        "en de laadautomatisering in Home Assistant."
        if stopped
        else (
            "Gemeten laden wijkt af van het plan. Controleer de laadlimiet van het voertuig, "
            "de status van het laadpunt en de laadautomatisering in Home Assistant. "
            "OEP herplant, maar kan de fysieke oorzaak niet vaststellen."
        )
    )
    expect(page.locator("#sessions")).to_contain_text(advice)
    expect(page.locator("#sessions")).to_contain_text("Losgekoppeld")
    expect(page.locator("#request-history")).to_contain_text("Verlopen")
    expect(page.locator("#sessions")).not_to_contain_text("Measured charging differs")
    expect(page.locator("#sessions")).not_to_contain_text("Disconnected")
    expect(page.locator("#request-history")).not_to_contain_text("Expired")


@pytest.mark.parametrize("app_site", ["activity"], indirect=True)
def test_dutch_activity_translates_marked_solar_fallback_only(app_page):
    """A marked solar fallback is translated while a configured literal name stays intact."""
    page, url = app_page
    discover(page, url)
    marked_id, literal_id = "1" * 32, "2" * 32
    models_marked_id, models_literal_id = "3" * 32, "4" * 32

    def history(route):
        """Return rows that differ only in owner module and the app-owned marker."""
        body = route.fetch().json()
        day = body.get("day", "2026-12-18")
        rows = []
        for index, (identity, owner, context) in enumerate(
            (
                (marked_id, "solar:training", {"label": "Solar production", "app_owned": True}),
                (literal_id, "solar:training", {"label": "Solar production"}),
                (
                    models_marked_id,
                    "models:training",
                    {"label": "Solar production", "app_owned": True},
                ),
                (models_literal_id, "models:training", {"label": "Solar production"}),
            )
        ):
            rows.append(
                {
                    "id": identity,
                    "owner": owner,
                    "kind": "training",
                    "title": "Update solar forecast",
                    "state": "completed",
                    "detail": "Synthetic solar forecast.",
                    "started_at": f"{day}T12:0{index}:00+00:00",
                    "finished_at": f"{day}T12:0{index + 1}:00+00:00",
                    "recovered": False,
                    "context": context,
                }
            )
        body["activities"] = rows
        body["next"] = None
        route.fulfill(json=body)

    page.route("**/v1/activities?**", history)
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    page.goto(url + "/activity")
    page.get_by_label("API-token van de installatie", exact=True).fill(TOKEN)
    page.get_by_role("button", name="Verbinden", exact=True).click()
    for identity in (marked_id, models_marked_id):
        expect(
            page.locator(f'#activity-list [data-activity-id="{identity}"] summary strong')
        ).to_have_text("Zonnevoorspelling bijwerken: Zonneproductie")
    for identity in (literal_id, models_literal_id):
        expect(
            page.locator(f'#activity-list [data-activity-id="{identity}"] summary strong')
        ).to_have_text("Zonnevoorspelling bijwerken: Solar production")


def test_editor_cancel_labels_stay_translated_after_initialization(app_page):
    """Settings editors keep their Cancel action in the active app language."""
    page, url = app_page
    page.add_init_script("localStorage.setItem('oep.app-language.standalone', 'nl')")
    for route, button in (
        ("/appliance-settings", "#discard-settings"),
        ("/appliance-settings/ev", "#refresh"),
        ("/appliance-settings/thermal", "#cancel-thermal"),
        ("/contract", "#reload-contract"),
    ):
        page.goto(url + route)
        expect(page.locator("html")).to_have_attribute("lang", "nl")
        expect(page.locator(button)).to_have_text("Annuleren")


@pytest.mark.parametrize("language", ["nl", "en"])
def test_contract_rate_examples_fit_narrow_sidebar_in_both_languages(app_page, language):
    """Rate examples fit the narrow contract card without a horizontal scrollbar in Dutch or English."""
    page, url = app_page
    labels = {
        "nl": {
            "token": "API-token van de installatie",
            "connect": "Verbinden",
            "edit": "Prijsregel bewerken",
            "contract_start": "Contract begint",
            "rule_start": "Prijsregel begint",
            "import_formula": "Importformule",
            "export_formula": "Terugleverformule",
            "bonus": "Terugleverbonus meenemen",
            "extra_rate": "Extra teruglevertarief",
            "cap": "Jaarlijks terugleverplafond (kWh)",
            "wrapping_header": "Afnamekosten",
            "headers": ["Marktprijs", "Afnamekosten", "Basis-teruglevering", "Extra bonus"],
        },
        "en": {
            "token": "Installation API token",
            "connect": "Connect",
            "edit": "Edit price rule",
            "contract_start": "Contract starts",
            "rule_start": "Price rule starts",
            "import_formula": "Import formula",
            "export_formula": "Export formula",
            "bonus": "Include export bonus",
            "extra_rate": "Extra export rate",
            "cap": "Annual export cap (kWh)",
            "wrapping_header": "Import cost",
            "headers": ["Spot", "Import cost", "Base export", "Extra bonus"],
        },
    }[language]
    page.add_init_script(f"localStorage.setItem('oep.app-language.standalone', '{language}')")
    discover(page, url)
    page.goto(url + "/contract")
    page.get_by_label(labels["token"], exact=True).fill(TOKEN)
    page.get_by_role("button", name=labels["connect"], exact=True).click()
    edit = page.get_by_role("button", name=labels["edit"], exact=True)
    if edit.is_visible():
        edit.click()
    page.get_by_label(labels["contract_start"], exact=True).fill("2026-01-01")
    page.get_by_label(labels["rule_start"], exact=True).fill("2026-01-01")
    page.get_by_label(labels["import_formula"], exact=True).fill("(market + 0.10) * 1.21")
    page.get_by_label(labels["export_formula"], exact=True).fill("market - 0.02")
    page.get_by_role("checkbox", name=labels["bonus"], exact=True).check()
    page.get_by_label(labels["extra_rate"], exact=True).fill("0.10 * max(market, 0)")
    page.get_by_label(labels["cap"], exact=True).fill("7500")
    preview = page.locator("#contract-preview .price-preview:visible")
    expect(preview).to_be_visible()
    expect(preview.locator("th")).to_have_text(labels["headers"])
    assert preview.evaluate("element => element.scrollWidth <= element.clientWidth")
    header = preview.get_by_role("columnheader", name=labels["wrapping_header"], exact=True)
    lines = header.evaluate(
        """element => {
            const range = document.createRange();
            range.selectNodeContents(element);
            return range.getClientRects().length;
        }"""
    )
    assert lines == (2 if language == "nl" else 1)


def test_apply_switches_a_tab_that_loaded_before_another_tab_saved_language(app_page):
    """Applying the saved Dutch choice updates a tab that still displays English."""
    page, url = app_page
    page.goto(url + "/activity")
    other_tab = page.context.new_page()
    other_tab.goto(url + "/activity")
    dialog = _open_language(other_tab, "Language: English")
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(other_tab.get_by_role("heading", name="Activiteit", exact=True)).to_be_visible()

    dialog = _open_language(page, "Language: English")
    expect(dialog.get_by_role("radio", name="Nederlands", exact=True)).to_be_checked()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(page.get_by_role("heading", name="Activiteit", exact=True)).to_be_visible()


def test_auto_clears_an_override_after_a_transient_storage_read_failure(app_page):
    """Only a successful storage read can confirm that no override is saved."""
    page, url = app_page
    page.goto(url + "/activity")
    page.evaluate("localStorage.setItem('oep.app-language.standalone', 'nl')")
    page.reload()
    expect(page.get_by_role("heading", name="Activiteit", exact=True)).to_be_visible()
    _fail_preference_reads(page)
    dialog = _open_language(page, "Taal: Nederlands")
    dialog.get_by_role("radio", name="Home Assistant volgen (Engels)").check()
    dialog.get_by_role("button", name="Toepassen", exact=True).click()
    expect(page.get_by_role("heading", name="Activity", exact=True)).to_be_visible()
    assert page.evaluate("localStorage.getItem('oep.app-language.standalone')") is None


def _fail_preference_reads(page):
    """Make only the language preference unreadable until the current page reloads."""
    page.evaluate("""() => {
        const read = Storage.prototype.getItem;
        Storage.prototype.getItem = function(key) {
            if (key.startsWith('oep.app-language.')) throw new DOMException('Read unavailable');
            return read.call(this, key);
        };
    }""")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_applying_current_language_after_read_failure_keeps_workspace_draft(app_page):
    """An unchanged selection needs no navigation consent, even when storage cannot be read."""
    page, url = app_page
    discover(page, url)
    page.goto(url + "/workspace?page=%2Fappliance-settings%2Fev")
    content = page.frame_locator("#workspace-content")
    expect(content.locator("#settings")).to_be_visible()
    capacity = add_vehicle_draft(content)
    _fail_preference_reads(page)

    dialog = _open_language(page, "Language: English")
    expect(dialog.get_by_role("radio", name="Follow Home Assistant (English)")).to_be_checked()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(content.get_by_role("alertdialog", name="Leave without saving?")).to_have_count(0)
    expect(capacity).to_have_value("74")


def _delay_next_activity_load(page):
    """Hold one image so the active document renders before its load event."""

    def insert_image(route):
        response = route.fetch()
        html = response.text().replace("</body>", '<img alt="" src="/deferred-test-image"></body>')
        route.fulfill(response=response, body=html)

    pending = []
    page.route("**/deferred-test-image", pending.append)
    page.route("**/activity?embedded=1", insert_image, times=1)
    return pending


def test_workspace_applies_current_shell_language_to_differently_localized_content(app_page):
    """Auto resets both the original shell and content loaded after another tab chose Dutch."""
    page, url = app_page
    page.goto(url + "/workspace?page=%2Foverview%23savings")
    content = page.frame_locator("#workspace-content")
    expect(content.get_by_role("heading", name="Savings", exact=True)).to_be_visible()

    other_tab = page.context.new_page()
    other_tab.goto(url + "/activity")
    dialog = _open_language(other_tab, "Language: English")
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(other_tab.get_by_role("heading", name="Activiteit", exact=True)).to_be_visible()

    pending = _delay_next_activity_load(page)
    open_primary_navigation(page)
    page.get_by_role("link", name="Activity", exact=True).click()
    expect(content.get_by_role("heading", name="Activiteit", exact=True)).to_be_visible()
    assert pending
    expect(page).to_have_url(url + "/workspace?page=%2Foverview%23savings")
    dialog = _open_language(page, "Language: English")
    dialog.get_by_role("radio", name="Follow Home Assistant (English)", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(content.get_by_role("heading", name="Activity", exact=True)).to_be_visible()
    expect(page).to_have_url(url + "/workspace?page=%2Factivity")


def test_language_choice_applies_when_workspace_content_is_inaccessible(app_page):
    """Apply can reload the workspace even when its iframe has no readable document."""
    page, url = app_page
    page.goto(url + "/workspace?page=%2Factivity")
    content = page.frame_locator("#workspace-content")
    expect(content.get_by_role("heading", name="Activity", exact=True)).to_be_visible()
    unavailable = url + "/oep-language-frame"
    page.route(unavailable, lambda route: route.abort())
    with page.expect_event("requestfailed", predicate=lambda request: request.url == unavailable):
        page.locator("#workspace-content").evaluate(
            "(frame, url) => { frame.src = url; }", unavailable
        )
    page.wait_for_function("document.getElementById('workspace-content').contentDocument === null")

    dialog = _open_language(page, "Language: English")
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()
    expect(content.get_by_role("heading", name="Activiteit", exact=True)).to_be_visible()
    expect(page).to_have_url(url + "/workspace?page=%2Factivity")


def _open_access_workspace(app_page):
    """Use real ingress authentication and the real desktop/mobile workspace shell."""
    page, url = app_page
    page.goto(url + "/workspace?page=%2Fai-access")
    content = page.frame_locator("#workspace-content")
    expect(content.locator("#mcp-access")).to_be_visible()
    return page, content


def _apply_dutch(page):
    dialog = _open_language(page, "Language: English")
    dialog.get_by_role("radio", name="Nederlands", exact=True).check()
    dialog.get_by_role("button", name="Apply", exact=True).click()


def _begin_access_language_change(page, content):
    _apply_dutch(page)
    warning = content.get_by_role("alertdialog", name="Switch language and reload AI access?")
    expect(warning).to_be_visible()
    return warning


def _enable_https_access_fixture(page, url):
    """Reuse the real initial Access document without a live response in the route callback."""
    path = url + "/v1/mcp-access"
    response = page.request.get(path)
    assert response.ok
    initial = {**response.json(), "https_proof": "synthetic-proof"}
    page.route(
        path,
        lambda route: (
            route.fulfill(json=initial) if route.request.method == "GET" else route.fallback()
        ),
    )


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_language_switch_asks_before_discarding_mcp_network_draft(app_page):
    """Keep the typed subnet on cancel and reload only on explicit consent."""
    page, url = app_page
    _enable_https_access_fixture(page, url)
    page, content = _open_access_workspace(app_page)
    content.get_by_role("tab", name="Manage").click()
    scope = content.get_by_label("HTTPS network access")
    scope.select_option("local")
    networks = content.get_by_label("Allowed local networks")
    networks.fill("192.168.11.0/24")

    warning = _begin_access_language_change(page, content)
    expect(warning).to_contain_text("Unsaved network settings will be discarded.")
    warning.get_by_role("button", name="Cancel", exact=True).click()
    expect(networks).to_have_value("192.168.11.0/24")
    warning = _begin_access_language_change(page, content)
    warning.get_by_role("button", name="Switch language", exact=True).click()
    expect(content.get_by_role("heading", name="AI-toegang", exact=True)).to_be_visible()
    expect(content.get_by_role("heading", name="MCP", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_language_switch_protects_the_once_visible_mcp_token(app_page):
    """Cancel the language change without losing the one-time token display."""
    page, content = _open_access_workspace(app_page)
    content.get_by_role("tab", name="Manual").click()
    content.get_by_role("button", name="Enable and create token").click()
    token = content.get_by_label("New read token")
    expect(token).to_be_visible()
    issued = token.input_value()
    warning = _begin_access_language_change(page, content)
    expect(warning).to_contain_text("Copy the new read token before switching languages.")
    warning.get_by_role("button", name="Cancel", exact=True).click()
    if not issued or token.input_value() != issued:
        pytest.fail("Cancel did not preserve the one-time read token.", pytrace=False)


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_language_switch_protects_the_mcp_return_to_client_step(app_page):
    """Keep the OAuth return URL available after canceling the language change."""
    page, url = app_page
    _enable_https_access_fixture(page, url)
    handle = "n" * 43
    callback = "http://127.0.0.1:4625/callback"
    page.evaluate(
        "handle => sessionStorage.setItem('open-energy-planner:mcp-consent', handle)", handle
    )

    def consent(route):
        if route.request.method == "POST":
            route.fulfill(json={"redirect": callback + "?code=synthetic-code"})
        else:
            route.fulfill(json={"client_name": "Example AI client", "redirect_uri": callback})

    page.route(url + "/v1/mcp-oauth/consent*", consent)
    page, content = _open_access_workspace(app_page)
    content.get_by_role("button", name="Allow read-only access").click()
    back = content.get_by_role("link", name="Return to client")
    expect(back).to_be_visible()
    warning = _begin_access_language_change(page, content)
    expect(warning).to_contain_text("Return to your MCP client before switching languages")
    warning.get_by_role("button", name="Cancel", exact=True).click()
    expect(back).to_have_attribute("href", callback + "?code=synthetic-code")


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
@pytest.mark.parametrize("policy", ["network", "solver-sharing"])
@pytest.mark.parametrize(
    ("language", "labels"),
    [
        (
            "en",
            (
                "Language: English",
                "Nederlands",
                "Apply",
                "Switch language and reload AI access?",
                "OEP could not confirm that it will survive a restart.",
                "Cancel",
                "Share exact solver inputs via MCP",
                "HTTPS network access",
                "Allowed local networks",
                "Save network access",
                "Storage could not confirm it will survive a restart.",
            ),
        ),
        (
            "nl",
            (
                "Taal: Nederlands",
                "English",
                "Toepassen",
                "Taal wijzigen en AI-toegang herladen?",
                "OEP kon niet bevestigen dat die na een herstart behouden blijft.",
                "Annuleren",
                "Exacte solver-invoer via MCP delen",
                "HTTPS-netwerktoegang",
                "Toegestane lokale netwerken",
                "Netwerktoegang opslaan",
                "Opslag kon niet bevestigen dat deze na een herstart behouden blijft.",
            ),
        ),
    ],
    ids=["english", "dutch"],
)
def test_language_switch_preserves_uncertain_access_policy_warning(
    app_page, policy, language, labels
):
    """Warn in the current language when an active policy might not survive a restart."""
    page, url = app_page
    page.add_init_script(f"localStorage.setItem('oep.app-language.standalone', '{language}')")
    _enable_https_access_fixture(page, url)
    status_id = "#mcp-" + policy + "-status"
    if policy == "solver-sharing":
        initial = {"enabled": True}
    else:
        initial = {"local_only": False, "networks": []}

    def respond(route):
        if route.request.method == "PUT":
            route.fulfill(json={**route.request.post_data_json, "durability_uncertain": True})
        else:
            route.fulfill(json=initial)

    page.route(url + "/v1/mcp-oauth/" + policy, respond)
    page, content = _open_access_workspace(app_page)
    (
        trigger,
        target,
        apply,
        title,
        message,
        cancel,
        sharing_label,
        network_label,
        networks_label,
        save_label,
        status_text,
    ) = labels
    content.get_by_role("tab", name="Beheren" if language == "nl" else "Manage").click()
    if policy == "solver-sharing":
        toggle = content.get_by_role("switch", name=sharing_label)
        expect(toggle).to_be_checked()
        toggle.uncheck()
    else:
        content.get_by_label(network_label).select_option("local")
        content.get_by_label(networks_label).fill("192.168.11.0/24")
        content.get_by_role("button", name=save_label).click()
    status = content.locator(status_id)
    expect(status).to_contain_text(status_text)
    dialog = _open_language(page, trigger)
    dialog.get_by_role("radio", name=target, exact=True).check()
    dialog.get_by_role("button", name=apply, exact=True).click()
    warning = content.get_by_role("alertdialog", name=title)
    expect(warning).to_contain_text(message)
    warning.get_by_role("button", name=cancel, exact=True).click()
    expect(status).to_contain_text(status_text)
    expect(content.locator("html")).to_have_attribute("lang", language)


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_language_switch_waits_for_mcp_disconnect_result(app_page):
    """Keep feedback for an unsuccessful disconnect visible before allowing a reload."""
    page, url = app_page
    _enable_https_access_fixture(page, url)
    pending = {}
    sharing = url + "/v1/mcp-oauth/solver-sharing"

    def hold(route):
        pending[route.request.method] = route
        route.request.frame.evaluate(
            "(method) => { document.documentElement.dataset['pending' + method.toLowerCase()] = 'yes'; }",
            route.request.method,
        )

    def consent(route):
        if route.request.method == "DELETE":
            hold(route)
        else:
            route.fulfill(
                json={
                    "has_grants": True,
                    "clients": [
                        {"client_id": "a" * 43, "name": "Example AI client", "authorized_at": None}
                    ],
                }
            )

    page.route(sharing, hold, times=1)
    page.route(url + "/v1/mcp-oauth/consent", consent)
    page, content = _open_access_workspace(app_page)
    content.get_by_role("tab", name="Manage").click()
    content.get_by_role("button", name="Disconnect Example AI client").click()
    content.get_by_role("alertdialog").get_by_role("button", name="Disconnect", exact=True).click()
    expect(content.locator("html")).to_have_attribute("data-pendingdelete", "yes")
    _apply_dutch(page)
    status = content.locator("#access-language-wait")
    expect(status).to_be_visible()

    expect(content.locator("html")).to_have_attribute("data-pendingget", "yes")
    pending["GET"].fulfill(json={"enabled": False})
    expect(content.locator("#connect")).to_be_hidden()
    expect(status).to_be_visible()
    pending["DELETE"].fulfill(status=503)
    expect(status).to_be_hidden()
    expect(content.locator("#mcp-clients-status")).to_have_text(
        "Could not disconnect the assistant. Try again."
    )
    _apply_dutch(page)
    expect(content.get_by_role("heading", name="AI-toegang", exact=True)).to_be_visible()
    expect(content.get_by_role("heading", name="MCP", exact=True)).to_be_visible()


@pytest.mark.parametrize("app_site", ["ingress"], indirect=True)
def test_language_switch_waits_for_saved_ev_request_cancellation(app_page):
    """Keep the saved request and visible error when a draft-free cancellation fails."""
    page, url = app_page
    configure_ev(page, url)
    page.goto(url + "/workspace?page=%2Fev")
    content = page.frame_locator("#workspace-content")
    card = content.locator("#vehicle-controls > article").first
    plan = card.get_by_role("button", name="Plan charging request", exact=True)
    plan.click()
    target = card.get_by_label("Target state of charge (%)", exact=True)
    target.fill("65")
    plan.click()
    expect(card).to_contain_text("Planned charging request: Target: 65.0%")
    expect(target).to_have_count(0)

    pending = []

    def hold_cancel(route):
        pending.append(route)
        route.request.frame.evaluate("document.documentElement.dataset.pendingEvCancel = 'yes'")

    page.route(url + "/v1/ev/cancel", hold_cancel, times=1)
    cancel = card.get_by_role("button", name="Cancel charging request", exact=True)
    cancel.click()
    content.get_by_role("alertdialog", name="Cancel charging request?").get_by_role(
        "button", name="Cancel charging request", exact=True
    ).click()
    expect(content.locator("html")).to_have_attribute("data-pending-ev-cancel", "yes")
    _apply_dutch(page)
    wait = content.locator("#ev-language-wait")
    expect(wait).to_contain_text("Wait for the charging request change")
    expect(wait).to_be_visible()
    expect(content.locator("html")).to_have_attribute("lang", "en")

    pending[0].fulfill(status=503)
    expect(wait).to_be_hidden()
    expect(
        card.get_by_role("status").filter(has_text="outcome could not be confirmed")
    ).to_be_visible()
    expect(
        card.get_by_role("status").filter(has_text="Saved. Waiting for planning.")
    ).to_be_visible()
    expect(card).to_contain_text("Planned charging request: Target: 65.0%")
    _apply_dutch(page)
    expect(content.get_by_role("heading", name="Auto laden", exact=True)).to_be_visible()


def test_registered_app_language_is_inherited_and_selectable(app_page):
    """A catalogue registration drives locale matching, language options and English fallback."""
    page, url = app_page

    def add_french(route):
        response = route.fetch()
        registry = """
        appLanguages.fr = {
            name: "French", nativeName: "Français", messages: {"Activity": "Activité"}
        };
        """
        route.fulfill(response=response, body=response.text() + registry)

    page.route("**/app-languages.js", add_french)
    page.route(
        url + "/language-host",
        lambda route: route.fulfill(
            content_type="text/html",
            body=(
                "<home-assistant></home-assistant><script>"
                "document.querySelector('home-assistant').hass={locale:{language:'fr-CA'}};"
                f'</script><iframe id="ha-app" src="{url}/activity" '
                'style="position:absolute;inset:0;width:100%;height:100%;border:0"></iframe>'
            ),
        ),
    )
    page.goto(url + "/language-host")
    app = page.frame_locator("#ha-app")
    expect(app.get_by_role("heading", name="Activité", exact=True)).to_be_visible()
    dialog = _open_language(app, "Language: French")
    expect(dialog.get_by_role("radio", name="Follow Home Assistant (French)")).to_be_checked()
    expect(dialog.get_by_role("radio", name="Français", exact=True)).to_have_attribute(
        "value", "fr"
    )
