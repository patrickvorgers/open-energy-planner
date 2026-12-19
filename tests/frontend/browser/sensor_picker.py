"""Drive the shared integration -> device -> sensor picker through its real controls."""

from playwright.sync_api import expect


def sensor_trigger(page, label, *, container=None):
    """Return the labelled button that opens a sensor binding."""
    return (container or page).get_by_role("button", name=label, exact=True)


def sensor_value(page, label, *, container=None):
    """Read the committed sensor identity exposed by its trigger."""
    return sensor_trigger(page, label, container=container).get_attribute("data-value")


def expect_sensor(page, label, entity_id, *, container=None):
    """Assert the trigger and its visible label represent the exact selected identity."""
    control = sensor_trigger(page, label, container=container)
    expect(control).to_have_attribute("data-value", entity_id or "")
    if entity_id:
        expect(control).to_contain_text(entity_id)
    return control


def open_sensor_picker(page, label, *, container=None):
    """Open one sensor chooser and return its trigger and modal dialog."""
    control = sensor_trigger(page, label, container=container)
    control.click()
    dialog = page.get_by_role("dialog", name=label, exact=True)
    expect(dialog).to_be_visible()
    return control, dialog


def choice_labels(dialog, kind):
    """Return visible integration or device labels in their rendered column order."""
    return dialog.locator(f"button[data-{kind}] strong").all_inner_texts()


def click_choice(dialog, kind, label):
    """Select an integration or device, using mobile breadcrumbs when a deeper column is open."""
    buttons = dialog.locator(f"button[data-{kind}]")
    for index in range(buttons.count()):
        button = buttons.nth(index)
        if button.locator("strong").inner_text() != label:
            continue
        if not button.is_visible():
            if button.get_attribute("aria-pressed") == "true":
                return button
            crumb = "all" if kind == "integration" else "integration"
            back = dialog.locator(f'#sensor-picker-crumbs button[data-crumb="{crumb}"]')
            if not back.is_visible() and kind == "device":
                back = dialog.locator('#sensor-picker-crumbs button[data-crumb="all"]')
            back.click()
            if kind == "device" and not button.is_visible():
                buttons.nth(0).click()
                for retry in range(buttons.count()):
                    candidate = buttons.nth(retry)
                    if candidate.locator("strong").inner_text() == label:
                        button = candidate
                        break
        if button.get_attribute("aria-pressed") != "true":
            button.click()
        return button
    raise AssertionError(f"No {kind} {label!r} in {choice_labels(dialog, kind)!r}")


def sensor_labels(dialog):
    """Return sensor names and IDs offered for the active device."""
    return dialog.locator("button[data-sensor]").evaluate_all(
        "buttons => buttons.map(button => [button.querySelector('strong').textContent, button.dataset.sensor])"
    )


def choose_sensor_in_dialog(dialog, entity_id):
    """Select one offered sensor and confirm it with the dialog's primary action."""
    sensor = dialog.locator(f'button[data-sensor="{entity_id}"]')
    expect(sensor).to_be_visible()
    sensor.click()
    expect(sensor).to_have_attribute("aria-pressed", "true")
    use = dialog.get_by_role("button", name="Use sensor", exact=True)
    expect(use).to_be_enabled()
    use.click()
    expect(dialog).to_be_hidden()


def pick_sensor(
    page,
    label,
    entity_id,
    *,
    container=None,
    integration=None,
    device=None,
    search=None,
):
    """Choose one sensor, optionally navigating integration/device columns or searching first."""
    control, dialog = open_sensor_picker(page, label, container=container)
    if integration is not None:
        click_choice(dialog, "integration", integration)
    if device is not None:
        click_choice(dialog, "device", device)
    if search is not None:
        dialog.locator("#sensor-picker-search").fill(search)
    choose_sensor_in_dialog(dialog, entity_id)
    return control


def clear_sensor(page, label, clear_label, *, container=None):
    """Explicitly clear an optional sensor through the picker's clear binding action."""
    control, dialog = open_sensor_picker(page, label, container=container)
    clear = dialog.locator("#sensor-picker-none")
    expect(clear).to_be_visible()
    expect(clear).to_have_text(clear_label)
    clear.click()
    expect(dialog).to_be_hidden()
    expect(control).to_have_attribute("data-value", "")
    return control
