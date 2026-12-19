import {message} from "./app-language.js";

const MIN_PLACE_QUERY_LENGTH = 3;
const MAX_PLACE_QUERY_LENGTH = 160;
const PLACE_SEARCH_DEBOUNCE_MS = 250;

/** Format the stored place or its installation-owned default. */
export function locationLabel(place) {
    return place?.name ?? message("Installation location");
}

/** Add geographic names only when the place name alone is ambiguous. */
function suggestionLabel(place, places) {
    const matches = places.filter(item => item.name.toLowerCase() === place.name.toLowerCase());
    if (matches.length === 1) return place.name;
    const sameRegion = matches.filter(item => item.region === place.region);
    const detail = [place.region, sameRegion.length > 1 ? place.district : ""].filter(Boolean).join(", ");
    return detail ? `${place.name} (${detail})` : place.name;
}

/** Keep the best-ranked result when the provider supplies identical display labels. */
function appendSuggestions(results, places, select) {
    const seen = new Set();
    for (const {district, ...place} of places) {
        const label = suggestionLabel({...place, district}, places);
        const key = label.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        const option = document.createElement("li");
        option.append(button(label, () => select(place)));
        results.append(option);
    }
}

/** Use native buttons while keeping clicks independent of the enclosing editor form. */
function button(label, action) {
    const element = document.createElement("button");
    element.type = "button";
    element.textContent = label;
    element.addEventListener("click", action);
    return element;
}

/** Add a reusable single-country place selector with an installation-location default. */
export function createLocationSelector(parent, {initial, installation, search, onChange}) {
    const section = document.createElement("section");
    const title = document.createElement("strong"), current = document.createElement("p");
    title.textContent = message("Reference location");
    const value = document.createElement("input");
    value.type = "hidden";
    value.value = initial ? JSON.stringify(initial) : "";
    const dialog = document.createElement("dialog");
    dialog.className = "confirmation-dialog";
    dialog.setAttribute("aria-label", message("Change location"));
    const heading = document.createElement("h2");
    heading.textContent = message("Change location");
    const label = document.createElement("label"), query = document.createElement("input");
    query.type = "search";
    query.autocomplete = "off";
    query.maxLength = MAX_PLACE_QUERY_LENGTH;
    query.dataset.locationQuery = "";
    label.append(message("Search for a place"), query);
    const status = document.createElement("p"), results = document.createElement("ul");
    status.setAttribute("role", "status");
    const refresh = bindPlaceSearch({dialog, query, status, results, installation, search, select});
    const opener = button(message("Change location"), () => {
        query.value = "";
        refresh();
        dialog.showModal();
        query.focus();
    });
    const close = button(message("Cancel"), () => dialog.close());
    const useInstallation = button(message("Use installation location"), () => select(null));
    const actions = document.createElement("div");
    actions.className = "confirmation-actions";
    actions.append(useInstallation, close);
    dialog.append(heading, label, status, results, actions);
    section.append(title, current, opener, value, dialog);
    parent.append(section);

    /** Reflect a choice in both the editor and its dirty-state input. */
    function render() {
        current.textContent = locationLabel(read());
        useInstallation.hidden = !value.value;
    }

    /** Return a detached selection. Empty uses the actual HA coordinates on the backend. */
    function read() {
        return value.value ? JSON.parse(value.value) : null;
    }

    /** Commit a choice only on explicit selection. Closing leaves the draft unchanged. */
    function select(place) {
        const previous = value.value;
        value.value = place ? JSON.stringify(place) : "";
        dialog.close();
        render();
        if (previous !== value.value) {
            value.dispatchEvent(new Event("input", {bubbles: true}));
            onChange();
        }
    }

    dialog.addEventListener("close", () => opener.focus());
    render();
    return {
        read,
        setActive(active) {
            if (!active && dialog.open) dialog.close();
            section.hidden = !active;
        },
    };
}

/** Bind asynchronous suggestions to the lifetime of the open search dialog. */
function bindPlaceSearch({dialog, query, status, results, installation, search, select}) {
    let sequence = 0, timer;

    /** Search asynchronously and ignore replies after editing or closing. */
    async function findPlaces(name, version) {
        try {
            const places = await search(name);
            if (version !== sequence || !dialog.open || !dialog.isConnected) return;
            status.textContent = places.length ? "" : message("No places found.");
            appendSuggestions(results, places, select);
        } catch {
            if (dialog.open && sequence === version) status.textContent = message("Place search is unavailable. Try again.");
        }
    }

    /** Debounce valid text and discard any prior search immediately. */
    function refresh() {
        const version = ++sequence, name = query.value.trim();
        clearTimeout(timer);
        results.replaceChildren();
        const ready = name.length >= MIN_PLACE_QUERY_LENGTH;
        const country = installation.country;
        status.textContent = country
            ? (ready ? message("Searching…") : message("Enter at least three characters to search for a place."))
            : message("Home Assistant installation country is unavailable.");
        if (ready && country) timer = setTimeout(() => findPlaces(name, version), PLACE_SEARCH_DEBOUNCE_MS);
    }

    query.addEventListener("input", event => { event.stopPropagation(); refresh(); });
    query.addEventListener("keydown", event => { if (event.key === "Enter") event.preventDefault(); });
    dialog.addEventListener("close", () => { sequence++; clearTimeout(timer); });
    return refresh;
}
