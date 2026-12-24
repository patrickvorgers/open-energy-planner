/** Render saved, type-specific configuration with the shared Settings presentation. */
import {message} from "./app-language.js";
import {identity} from "./identity.js";

/** Present one device's island permission using the common Courtyard settings switch. */
export function islandStartToggle(checked, onChange) {
    const label = document.createElement("label"), input = document.createElement("input");
    const text = document.createElement("span");
    label.className = "settings-switch";
    input.type = "checkbox";
    input.dataset.field = "allow_island_start";
    input.checked = checked;
    input.setAttribute("aria-label", message("Allow starts in island mode"));
    text.textContent = message("Allow starts in island mode");
    const help = document.createElement("small");
    help.id = "island-start-help-" + identity();
    help.textContent = message("Allow this device to be scheduled during island mode.");
    text.append(help);
    input.setAttribute("aria-describedby", help.id);
    input.onchange = () => onChange(input.checked);
    label.append(input, text);
    return {label, input};
}

/** Keep an absent permission equivalent to off and preserve old device records. */
export function appendIslandStartToggle(parent, draft, changed) {
    const toggle = islandStartToggle(draft.allow_island_start === true, enabled => {
        if (enabled) draft.allow_island_start = true;
        else delete draft.allow_island_start;
        changed();
    });
    parent.append(toggle.label);
}

export function settingsSummary(parent, sections) {
    parent.replaceChildren();
    for (const [heading, facts] of sections) {
        const group = document.createElement("section"), title = document.createElement("h3"), list = document.createElement("dl");
        group.className = "settings-facts-group"; title.textContent = message(heading); list.className = "settings-summary";
        for (const [label, value, code = false] of facts) {
            const row = document.createElement("div"), term = document.createElement("dt"), description = document.createElement("dd"), text = document.createElement(code ? "code" : "span");
            term.textContent = message(label); text.textContent = value ?? message("Unavailable");
            description.append(text); row.append(term, description); list.append(row);
        }
        if (heading) group.append(title);
        group.append(list); parent.append(group);
    }
}
