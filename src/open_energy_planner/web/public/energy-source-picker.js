import {message} from "./app-language.js";

/** Keep source identity, rather than display names, authoritative across all appliance categories. */
export function assignedEnergySources(consumers) {
    if (consumers.issue === "consumer_configuration_unreadable") return new Set(consumers.options.map(source => source.entity_id));
    return new Set([...consumers.selected.map(source => source.entity_id), ...consumers.charging_meters, ...consumers.thermal_meters]);
}

/** Permit only the requested membership category before applying the search. */
function matchesMembership(filter, assigned) {
    if (filter === "available") return !assigned;
    if (filter === "added") return assigned;
    return true;
}

/** Keep assigned choices disabled and explain their status beside the source name. */
function sourceChoice(source, assigned, unavailable, accept) {
    const button = document.createElement("button"), name = document.createElement("strong"), state = document.createElement("small");
    button.type = "button";
    button.className = "source-choice";
    button.title = source.entity_id;
    button.disabled = assigned;
    name.textContent = source.name;
    state.textContent = message(unavailable ? "Ownership unavailable" : assigned ? "Already added" : "Available");
    button.append(name, state);
    button.onclick = () => accept(source);
    return button;
}

/** Reuse one Energy-device chooser across consumption, charging and electric-boiler settings. */
export function pickEnergySource(dialog, consumers, title) {
    const added = assignedEnergySources(consumers);
    const unavailable = consumers.issue === "consumer_configuration_unreadable";
    dialog.classList.add("source-picker");
    dialog.replaceChildren(document.createElement("div"));
    const body = dialog.firstElementChild;
    body.id = "source-dialog-body";
    body.innerHTML = `<header><h2 id="source-title"></h2><p>${message("Choose a source from Home Assistant Energy.")}</p><div class="source-filters"><label>${message("Search devices")}<input id="source-search" type="search" placeholder="${message("Device name or sensor ID")}"></label><label>${message("Show")}<select id="source-filter" aria-label="${message("Show")}"><option value="available">${message("Available")}</option><option value="added">${message("Already added")}</option><option value="all">${message("All sources")}</option></select></label></div><p id="source-count" role="status"></p></header><div id="source-results" class="source-results" role="region" aria-label="${message("Energy sources")}" tabindex="0"></div><footer><p>${message("Missing a device? Add its energy meter and device power consumption in Home Assistant Energy first.")}</p><div class="dialog-actions"><button type="button" id="close-sources">${message("Cancel")}</button></div></footer>`;
    const find = id => body.querySelector(`#${id}`);
    find("source-title").textContent = message(title);
    let selected = null;
    /** Return the original source object only after an enabled choice is activated. */
    function accept(source) {
        selected = source;
        dialog.close();
    }
    /** Filter only display names and source identities, leaving assigned sources disabled in every category. */
    function render() {
        const search = find("source-search").value.trim().toLowerCase(), filter = find("source-filter").value;
        const results = find("source-results"); results.replaceChildren(); let count = 0;
        for (const source of consumers.options) {
            const assigned = added.has(source.entity_id);
            if (!matchesMembership(filter, assigned)) continue;
            if (!`${source.name} ${source.entity_id}`.toLowerCase().includes(search)) continue;
            count += 1;
            results.append(sourceChoice(source, assigned, unavailable, accept));
        }
        if (!count) { const empty = document.createElement("p"); empty.textContent = message("No matching devices. Try another search or change the filter."); results.append(empty); }
        find("source-count").textContent = unavailable ? message("Device assignments could not be read. Restore the saved database and reload before adding devices.") : message("{0} of {1} sources shown. Devices already added in any appliance category cannot be selected again.", count, consumers.options.length);
        results.scrollTop = 0;
    }
    find("source-search").oninput = render; find("source-filter").onchange = render; find("close-sources").onclick = () => dialog.close();
    render();
    return new Promise(resolve => {
        dialog.addEventListener("close", () => resolve(selected), {once: true});
        dialog.showModal(); find("source-search").focus();
    });
}
