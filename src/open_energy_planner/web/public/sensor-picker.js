/** Shared integration -> device -> sensor chooser for every editable sensor binding. */
import {message} from "./app-language.js";
import {sourceName} from "./display.js";
import {onSourceRefreshChange, sourceRefreshPending} from "./source-refresh.js";

const NO_DEVICE = "sources-without-device";
const CURRENT = "__sensor_picker_current__";
let picker = null;
let resolvePicker = null;
let returnFocus = null;

/** Build the singleton dialog once and keep provider text out of HTML parsing. */
function dialog() {
    let element = document.getElementById("sensor-picker-dialog");
    if (element) return element;
    element = document.createElement("dialog");
    element.id = "sensor-picker-dialog";
    element.className = "picker-dialog";
    element.setAttribute("aria-labelledby", "sensor-picker-title");
    element.innerHTML = `<div class="picker-shell">
        <header class="picker-header">
            <div><h2 id="sensor-picker-title"></h2><p class="picker-subtitle" id="sensor-picker-subtitle"></p>
                <p class="picker-subtitle picker-refresh-status" id="sensor-picker-error-status" role="status"></p></div>
            <button type="button" class="picker-close" id="sensor-picker-close" aria-label="${message("Close")}">×</button>
        </header>
        <div class="picker-content">
        <div class="picker-searchrow">
            <label class="search-box"><span class="visually-hidden">${message("Search sensor or device")}</span><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6"/><path d="m16 16 4 4"/></svg><input id="sensor-picker-search" type="search" placeholder="${message("Search sensor or device")}" autocomplete="off"></label>
            <span class="picker-count" id="sensor-picker-count" role="status"></span>
        </div>
        <nav class="picker-crumbs" id="sensor-picker-crumbs" aria-label="${message("Selected path")}"></nav>
        <div class="picker-columns" id="sensor-picker-columns" data-level="integration">
            <section class="picker-col" data-col="integration" aria-label="${message("Integration")}"><h3>${message("Integration")}</h3><div class="picker-list" id="sensor-picker-integration"></div></section>
            <section class="picker-col" data-col="device" aria-label="${message("Device")}"><h3>${message("Device")}</h3><div class="picker-list" id="sensor-picker-device"></div></section>
            <section class="picker-col" data-col="sensor" aria-label="${message("Sensor")}"><h3>${message("Sensor")}</h3><div class="picker-list" id="sensor-picker-sensor"></div></section>
        </div>
        <div class="picker-loading" id="sensor-picker-loading" hidden>
            <span class="picker-spinner" aria-hidden="true"></span>
            <p class="picker-loading-message" id="sensor-picker-refresh-status" role="status"></p>
        </div>
        </div>
        <footer class="picker-footer">
            <p class="picker-selection" id="sensor-picker-selection"></p>
            <div class="picker-actions">
                <button type="button" class="secondary" id="sensor-picker-none" hidden></button>
                <button type="button" class="secondary" id="sensor-picker-cancel">${message("Cancel")}</button>
                <button type="button" class="primary" id="sensor-picker-use" disabled>${message("Use sensor")}</button>
            </div>
        </footer>
    </div>`;
    document.body.append(element);
    onSourceRefreshChange(() => renderRefreshStatus());
    const find = id => element.querySelector(`#sensor-picker-${id}`);
    find("close").onclick = () => close(undefined);
    find("cancel").onclick = () => close(undefined);
    find("use").onclick = apply;
    find("none").onclick = () => close(null);
    element.addEventListener("cancel", event => {
        event.preventDefault();
        close(undefined);
    });
    element.addEventListener("click", event => { if (event.target === element) close(undefined); });
    find("search").addEventListener("input", () => {
        if (!picker) return;
        picker.query = find("search").value;
        if (picker.query.trim()) autoScopeForSearch();
        render();
    });
    find("columns").addEventListener("click", event => {
        if (!picker) return;
        const integration = event.target.closest("button[data-integration]");
        if (integration) { chooseIntegration(integration.dataset.integration); return; }
        const device = event.target.closest("button[data-device]");
        if (device) { chooseDevice(device.dataset.device); return; }
        const sensor = event.target.closest("button[data-sensor]");
        if (sensor) selectSensor(sensor.dataset.sensor);
    });
    find("columns").addEventListener("dblclick", event => {
        if (!picker) return;
        const sensor = event.target.closest("button[data-sensor]");
        if (sensor) { picker.sensorId = sensor.dataset.sensor; apply(); }
    });
    find("crumbs").addEventListener("click", event => {
        if (!picker) return;
        const crumb = event.target.closest("button[data-crumb]");
        if (!crumb) return;
        if (crumb.dataset.crumb === "all") {
            picker.integrationKey = null;
            picker.deviceKey = null;
            picker.sensorId = null;
        } else {
            picker.deviceKey = null;
            picker.sensorId = null;
        }
        render();
    });
    return element;
}

/** Stable grouping key for an integration type, including the synthetic current binding. */
function integrationKey(entity) {
    if (entity._pickerCurrent) return CURRENT;
    return entity.integration_domain || entity.integration_id || "other";
}

/** Public Home Assistant name used to label an integration grouping. */
function integrationName(entity) {
    if (entity._pickerCurrent) return message("Current selection outside this list");
    return entity.integration_display_name || entity.integration_name || message("Other Home Assistant sources");
}

/** Config-entry grouping key, with one fallback bucket for unregistered sources. */
function accountKey(entity) {
    return entity._pickerCurrent ? CURRENT : entity.integration_id || "other";
}

/** Account label displayed only when an integration type has multiple instances. */
function accountName(entity) {
    return entity.integration_name || message("Other Home Assistant sources");
}

/**
 * Unique device grouping key. The integration type is part of the key because
 * distinct domains can each expose unregistered sources without a device.
 */
function deviceKey(entity) {
    if (entity._pickerCurrent) return CURRENT;
    return `${integrationKey(entity)}\u0000${accountKey(entity)}\u0000${entity.device_id || NO_DEVICE}`;
}

/** Human-readable device label, with explicit fallback for unregistered helpers. */
function deviceBaseName(entity) {
    if (entity._pickerCurrent) return message("Previously selected device (unavailable)");
    if (entity.device_id) return entity.device_name || message("Home Assistant device");
    return message("Sources without a Home Assistant device");
}

/** Sensor display name, preferring the entity name over its device name. */
function sensorLabel(entity) {
    if (entity._pickerCurrent) return entity.entity_id;
    for (const key of ["name", "friendly_name", "device_name"]) {
        const value = entity[key];
        if (typeof value === "string" && value.trim() && value.trim() !== entity.entity_id) return value.trim();
    }
    return message("Sensor");
}

/** Disambiguate repeated labels deterministically with numeric colon suffixes. */
function uniqueLabels(entries) {
    const totals = new Map();
    for (const [, label] of entries) totals.set(label, (totals.get(label) || 0) + 1);
    const positions = new Map();
    return new Map(entries.map(([key, label]) => {
        if (totals.get(label) === 1) return [key, label];
        const position = (positions.get(label) || 0) + 1;
        positions.set(label, position);
        return [key, `${label}: ${position}`];
    }));
}

/** Filter compatible entities by the current search across every visible dimension. */
function matchedEntities() {
    const query = picker.query.trim().toLocaleLowerCase();
    return picker.entities.filter(entity => {
        if (!query) return true;
        return [
            sensorLabel(entity), entity.name || "", entity.entity_id,
            deviceBaseName(entity), integrationName(entity), accountName(entity),
        ].join(" ").toLocaleLowerCase().includes(query);
    });
}

/** Group entities by integration type and attach unique display labels. */
function typeEntries(entities) {
    const labels = new Map();
    const types = new Map();
    for (const entity of entities) {
        const key = integrationKey(entity);
        if (!labels.has(key)) labels.set(key, integrationName(entity));
        if (!types.has(key)) types.set(key, []);
        types.get(key).push(entity);
    }
    const names = uniqueLabels([...labels]);
    return [...types].map(([key, rows]) => ({key, label: names.get(key), entities: rows}))
        .sort((left, right) => left.label.localeCompare(right.label));
}

/** Group one integration type's entities by device and label account collisions. */
function deviceEntries(entities, typeKey) {
    const rows = entities.filter(entity => integrationKey(entity) === typeKey);
    const accounts = new Set(rows.map(accountKey));
    const grouped = new Map();
    for (const entity of rows) {
        const key = deviceKey(entity);
        if (!grouped.has(key)) grouped.set(key, {key, entity, entities: []});
        grouped.get(key).entities.push(entity);
    }
    const names = uniqueLabels([...grouped.values()].map(item => {
        const base = deviceBaseName(item.entity);
        if (item.entity._pickerCurrent || accounts.size <= 1) return [item.key, base];
        return [item.key, `${base} (${accountName(item.entity)})`];
    }));
    return [...grouped.values()].map(item => ({...item, label: names.get(item.key)}))
        .sort((left, right) => left.label.localeCompare(right.label));
}

/** Select the only sensor in the active scope without overriding multiple choices. */
function autoSelectUniqueSensor() {
    const matched = matchedEntities();
    const scope = picker.deviceKey
        ? matched.filter(entity => deviceKey(entity) === picker.deviceKey)
        : picker.integrationKey
            ? matched.filter(entity => integrationKey(entity) === picker.integrationKey)
            : [];
    if (scope.length === 1 && !scope.some(entity => entity.entity_id === picker.sensorId)) {
        picker.sensorId = scope[0].entity_id;
    }
}

/** Drop navigation or selection state that no longer exists in the filtered scope. */
function normalize() {
    const matched = matchedEntities();
    const types = typeEntries(matched);
    if (picker.integrationKey && !types.some(item => item.key === picker.integrationKey)) {
        picker.integrationKey = null;
        picker.deviceKey = null;
        picker.sensorId = null;
    }
    if (picker.integrationKey) {
        const devices = deviceEntries(matched, picker.integrationKey);
        if (picker.deviceKey && !devices.some(item => item.key === picker.deviceKey)) {
            picker.deviceKey = null;
            picker.sensorId = null;
        }
    }
    const scope = picker.deviceKey
        ? matched.filter(entity => deviceKey(entity) === picker.deviceKey)
        : picker.integrationKey
            ? matched.filter(entity => integrationKey(entity) === picker.integrationKey)
            : matched;
    if (picker.sensorId && !scope.some(entity => entity.entity_id === picker.sensorId)) {
        picker.sensorId = null;
    }
}

/** Open the first matching integration and device so search results can render. */
function autoScopeForSearch() {
    if (!picker.query.trim()) return;
    const matched = matchedEntities();
    const types = typeEntries(matched);
    if (!types.length) return;
    if (!picker.integrationKey || !types.some(item => item.key === picker.integrationKey)) {
        picker.integrationKey = types[0].key;
        picker.deviceKey = null;
    }
    const devices = deviceEntries(matched, picker.integrationKey);
    if (!picker.deviceKey || !devices.some(item => item.key === picker.deviceKey)) {
        picker.deviceKey = devices[0] ? devices[0].key : null;
    }
}

/** Build a labelled integration or device choice with its pressed state. */
function choiceButton(kind, key, label, detail, selected) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "choice";
    button.dataset[kind] = key;
    button.setAttribute("aria-pressed", String(selected));
    const title = document.createElement("strong");
    title.textContent = label;
    const note = document.createElement("small");
    note.textContent = detail;
    button.append(title, note);
    return button;
}

/** Build a sensor row with identity, context and current-choice metadata. */
function sensorButton(entity, selected) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "sensor-option";
    button.dataset.sensor = entity.entity_id;
    button.setAttribute("aria-pressed", String(selected));
    const top = document.createElement("span");
    top.className = "sensor-top";
    const title = document.createElement("strong");
    title.textContent = sensorLabel(entity);
    top.append(title);
    const code = document.createElement("code");
    code.textContent = entity.entity_id;
    const meta = document.createElement("span");
    meta.className = "sensor-meta";
    const context = entity._pickerCurrent ? message("Current selection outside this list")
        : entity.device_name || entity.integration_name || "";
    meta.textContent = context;
    if (entity.entity_id === picker.current) {
        meta.textContent = meta.textContent
            ? `${meta.textContent}: ${message("Current choice")}`
            : message("Current choice");
    }
    button.append(top, code, meta);
    return button;
}

/** Format a localized pluralized sensor count for column and result summaries. */
function countLabel(count) {
    return message(count === 1 ? "{0} sensor" : "{0} sensors", count);
}

/** Render the mobile path back through the selected integration and device. */
function renderCrumbs(types, devices) {
    const container = document.getElementById("sensor-picker-crumbs");
    container.replaceChildren();
    if (!picker.integrationKey) return;
    const type = types.find(item => item.key === picker.integrationKey);
    const all = document.createElement("button");
    all.type = "button";
    all.className = "crumb-link";
    all.dataset.crumb = "all";
    all.textContent = message("All integrations");
    container.append(all);
    const addSeparator = () => {
        const separator = document.createElement("span");
        separator.className = "crumb-sep";
        separator.setAttribute("aria-hidden", "true");
        separator.textContent = "›";
        container.append(separator);
    };
    addSeparator();
    if (picker.deviceKey) {
        const integration = document.createElement("button");
        integration.type = "button";
        integration.className = "crumb-link";
        integration.dataset.crumb = "integration";
        integration.textContent = type?.label || "";
        const device = document.createElement("span");
        device.className = "crumb-current";
        device.textContent = devices.find(item => item.key === picker.deviceKey)?.label || "";
        container.append(integration);
        addSeparator();
        container.append(device);
    } else {
        const current = document.createElement("span");
        current.className = "crumb-current";
        current.textContent = type?.label || "";
        container.append(current);
    }
}

/** Show a blocking loading overlay while keeping Cancel and Close available. */
function renderRefreshStatus() {
    if (!picker) return;
    const element = document.getElementById("sensor-picker-dialog");
    const pending = sourceRefreshPending();
    const wasPending = picker.loading;
    picker.loading = pending;
    const overlay = element.querySelector("#sensor-picker-loading");
    const status = element.querySelector("#sensor-picker-refresh-status");
    const error = element.querySelector("#sensor-picker-error-status");
    const content = element.querySelector(".picker-content");
    const search = element.querySelector("#sensor-picker-search");
    const cancel = element.querySelector("#sensor-picker-cancel");
    const use = element.querySelector("#sensor-picker-use");
    const none = element.querySelector("#sensor-picker-none");
    const text = pending ? message("Loading sensors from Home Assistant…") : "";
    if (status.textContent !== text) status.textContent = text;
    overlay.hidden = !pending;
    content.inert = pending;
    element.setAttribute("aria-busy", pending ? "true" : "false");
    if (pending) {
        use.disabled = true;
        none.disabled = true;
    } else {
        renderSelection(matchedEntities());
    }
    const hasMatches = matchedEntities().length > 0;
    const errorText = !pending && picker.loadFailed && hasMatches
        ? message("Could not load sensors from Home Assistant. Close and reopen the picker to retry.")
        : "";
    if (error.textContent !== errorText) error.textContent = errorText;
    const noMatches = document.getElementById("sensor-picker-no-matches");
    element.toggleAttribute("data-awaiting-matches", pending && Boolean(noMatches));
    if (element.open) {
        if (pending && !wasPending) {
            picker.loadingFocus = content.contains(document.activeElement) ? document.activeElement : null;
            cancel.focus();
        } else if (!pending && wasPending) {
            const restore = picker.loadingFocus;
            picker.loadingFocus = null;
            if (!content.contains(document.activeElement)) {
                const target = restore && content.contains(restore) ? restore : search;
                target?.focus();
            }
        }
    }
}

/** Redraw every column, crumb and footer from the current picker state. */
function render() {
    if (!picker) return;
    normalize();
    const matched = matchedEntities();
    const types = typeEntries(matched);
    const devices = picker.integrationKey ? deviceEntries(matched, picker.integrationKey) : [];
    const sensors = picker.deviceKey
        ? matched.filter(entity => deviceKey(entity) === picker.deviceKey)
        : [];
    const integrationList = document.getElementById("sensor-picker-integration");
    const deviceList = document.getElementById("sensor-picker-device");
    const sensorList = document.getElementById("sensor-picker-sensor");
    integrationList.replaceChildren();
    deviceList.replaceChildren();
    sensorList.replaceChildren();
    if (types.length) {
        for (const type of types) {
            integrationList.append(choiceButton("integration", type.key, type.label,
                countLabel(type.entities.length), picker.integrationKey === type.key));
        }
    } else {
        const empty = document.createElement("p");
        empty.className = "picker-empty";
        empty.id = "sensor-picker-no-matches";
        empty.textContent = picker.loadFailed
            ? message("Could not load sensors from Home Assistant. Close and reopen the picker to retry.")
            : message("No matching sensors. Adjust your search.");
        integrationList.append(empty);
    }
    if (picker.integrationKey) {
        if (devices.length) {
            for (const device of devices) {
                deviceList.append(choiceButton("device", device.key, device.label,
                    countLabel(device.entities.length), picker.deviceKey === device.key));
            }
        } else {
            const empty = document.createElement("p");
            empty.className = "picker-empty";
            empty.textContent = message("No devices found.");
            deviceList.append(empty);
        }
    } else {
        const empty = document.createElement("p");
        empty.className = "picker-empty";
        empty.textContent = message("Select an integration first.");
        deviceList.append(empty);
    }
    if (picker.deviceKey) {
        if (sensors.length) {
            for (const entity of sensors) {
                sensorList.append(sensorButton(entity, picker.sensorId === entity.entity_id));
            }
        } else {
            const empty = document.createElement("p");
            empty.className = "picker-empty";
            empty.textContent = message("No sensors found.");
            sensorList.append(empty);
        }
    } else {
        const empty = document.createElement("p");
        empty.className = "picker-empty";
        empty.textContent = message("Select a device first.");
        sensorList.append(empty);
    }
    document.getElementById("sensor-picker-count").textContent = countLabel(matched.length);
    const columns = document.getElementById("sensor-picker-columns");
    columns.dataset.level = !picker.integrationKey ? "integration" : !picker.deviceKey ? "device" : "sensor";
    renderCrumbs(types, devices);
    renderSelection(matched);
    renderRefreshStatus();
}

/** Show the active sensor, primary action availability and optional clear action. */
function renderSelection(matched) {
    const selected = matched.find(entity => entity.entity_id === picker.sensorId);
    const selection = document.getElementById("sensor-picker-selection");
    selection.replaceChildren();
    if (selected) {
        const prefix = document.createTextNode(message("Selected: {0}", sensorLabel(selected)) + " ");
        const code = document.createElement("code");
        code.textContent = selected.entity_id;
        selection.append(prefix, code);
    } else {
        selection.textContent = message("Choose a sensor from the list.");
    }
    document.getElementById("sensor-picker-use").disabled = !selected;
    const none = document.getElementById("sensor-picker-none");
    none.hidden = !picker.allowNone;
    none.textContent = picker.allowNone ? picker.noneLabel || message("Clear sensor") : "";
}

/** Switch integration, auto-advance a sole device and clear incompatible sensors. */
function chooseIntegration(key) {
    picker.integrationKey = key;
    const matched = matchedEntities();
    const devices = deviceEntries(matched, key);
    picker.deviceKey = devices.length === 1 ? devices[0].key : null;
    if (picker.sensorId && !matched.some(entity => entity.entity_id === picker.sensorId
        && integrationKey(entity) === key && (!picker.deviceKey || deviceKey(entity) === picker.deviceKey))) {
        picker.sensorId = null;
    }
    autoSelectUniqueSensor();
    render();
}

/** Switch device, clear an out-of-scope sensor and auto-select a sole option. */
function chooseDevice(key) {
    picker.deviceKey = key;
    if (picker.sensorId && !matchedEntities().some(entity =>
        entity.entity_id === picker.sensorId && deviceKey(entity) === key)) {
        picker.sensorId = null;
    }
    autoSelectUniqueSensor();
    render();
}

/** Select one sensor and keep keyboard focus on its redrawn row. */
function selectSensor(id) {
    picker.sensorId = id;
    render();
    const refreshed = document.querySelector(`#sensor-picker-sensor .sensor-option[data-sensor="${CSS.escape(id)}"]`);
    if (refreshed) refreshed.focus();
}

/**
 * Close the singleton modal, drop a committed value when its trigger was
 * replaced during a background render and restore focus when still connected.
 */
function close(value) {
    if (!picker) return;
    const active = picker;
    const resolve = resolvePicker;
    picker = null;
    resolvePicker = null;
    const element = document.getElementById("sensor-picker-dialog");
    if (element?.open) element.close();
    const focus = returnFocus;
    returnFocus = null;
    const detached = value !== undefined && active.trigger && !active.trigger.isConnected;
    resolve?.(detached ? undefined : value);
    if (focus?.isConnected) focus.focus({preventScroll: true});
}

/** Commit the highlighted sensor through the normal close path. */
function apply() {
    if (!picker || !picker.sensorId) return;
    close(picker.sensorId);
}

/** Keep compatible entities plus an explicit placeholder for an unavailable current binding. */
function compatibleEntities(entities, matches, current) {
    const compatible = entities.filter(matches);
    if (current && !compatible.some(entity => entity.entity_id === current)) {
        compatible.push({
            _pickerCurrent: true,
            entity_id: current,
            name: current,
            device_id: "",
            device_name: "",
            integration_id: "",
            integration_domain: CURRENT,
            integration_name: "",
        });
    }
    return compatible;
}

/**
 * Open the shared sensor chooser. Resolve a sensor ID, null for an explicit
 * empty optional binding, or undefined when the user cancels or its trigger is replaced.
 */
export function pickSensor({
    label, note = "", entities = [], matches = () => true, current = "",
    allowNone = false, noneLabel = "", trigger = null, load = null,
}) {
    const compatible = compatibleEntities(entities, matches, current);
    if (picker) close(undefined);
    returnFocus = trigger || document.activeElement;
    picker = {
        label, note, all: compatible, entities: compatible, current, query: "",
        integrationKey: null, deviceKey: null, sensorId: null,
        allowNone, noneLabel, trigger, loadFailed: false, loading: false, loadingFocus: null,
    };
    const currentEntity = compatible.find(entity => entity.entity_id === current);
    if (currentEntity) {
        picker.integrationKey = integrationKey(currentEntity);
        picker.deviceKey = deviceKey(currentEntity);
        picker.sensorId = currentEntity.entity_id;
    }
    const element = dialog();
    element.querySelector("#sensor-picker-title").textContent = label || message("Choose a sensor");
    element.querySelector("#sensor-picker-subtitle").textContent = note;
    const search = element.querySelector("#sensor-picker-search");
    search.value = "";
    render();
    if (load) {
        const active = picker;
        Promise.resolve(load()).then(nextEntities => {
            if (picker !== active || !Array.isArray(nextEntities)) return;
            active.loadFailed = false;
            active.all = active.entities = compatibleEntities(nextEntities, matches, current);
            const selected = active.entities.find(entity => entity.entity_id === active.sensorId);
            if (selected) {
                active.integrationKey = integrationKey(selected);
                active.deviceKey = deviceKey(selected);
            }
            normalize();
            render();
        }).catch(() => {
            if (picker !== active) return;
            active.loadFailed = true;
            render();
        });
    }
    return new Promise(resolve => {
        resolvePicker = resolve;
        if (!element.open) element.showModal();
        if (sourceRefreshPending()) element.querySelector("#sensor-picker-cancel").focus();
        else search.focus();
    });
}

/** Create a labelled button that opens the shared picker and keeps its display current. */
export function createSensorTrigger(parent, {
    label, help = "", field, value = "", entities = [], matches = () => true,
    note = "", allowNone = false, noneLabel = "", emptyLabel = "Select a sensor…",
    emptyMessage = "", className = "sensor-field", title = label, onChange = null,
    load = null,
}) {
    const wrapper = document.createElement("div");
    wrapper.className = className;
    const caption = document.createElement("span");
    caption.textContent = label;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "sensor-trigger";
    button.setAttribute("aria-label", label);
    if (field) button.dataset.field = field;
    const body = document.createElement("span");
    body.className = "sensor-trigger-body";
    const name = document.createElement("span");
    name.className = "sensor-trigger-name";
    const sub = document.createElement("span");
    sub.className = "sensor-trigger-sub";
    body.append(name, sub);
    const action = document.createElement("span");
    action.className = "sensor-trigger-action";
    action.textContent = message("Change");
    button.append(body, action);
    wrapper.append(caption);
    const explanation = document.createElement("small");
    explanation.textContent = help;
    wrapper.append(button, explanation);
    let current = value || "";
    let currentEntities = entities;
    let currentMatches = matches;

    /** Redraw the committed name, entity identity or unavailable-selection hint. */
    function refresh() {
        const entity = currentEntities.find(item => item.entity_id === current);
        const compatible = current && entity && currentMatches(entity);
        button.dataset.value = current;
        button.classList.toggle("sensor-trigger-unavailable", Boolean(current && !compatible));
        name.replaceChildren();
        sub.replaceChildren();
        if (!current) {
            name.textContent = message(emptyLabel);
            name.classList.add("sensor-trigger-empty");
        } else if (compatible) {
            name.textContent = sensorLabel(entity);
            name.classList.remove("sensor-trigger-empty");
            sub.textContent = entity.entity_id;
        } else {
            name.textContent = current;
            name.classList.remove("sensor-trigger-empty");
            sub.textContent = message("Current selection outside this list");
        }
        button.setAttribute("aria-label", label);
    }

    button.onclick = async () => {
        if (button.disabled) return;
        const chosen = await pickSensor({
            label: title, note, entities: currentEntities, matches: currentMatches,
            current, allowNone, noneLabel, trigger: button, load,
        });
        if (chosen === undefined) return;
        current = chosen || "";
        refresh();
        onChange?.(current);
    };

    if (emptyMessage && !currentEntities.some(currentMatches)) {
        const hint = document.createElement("p");
        hint.textContent = emptyMessage;
        wrapper.append(hint);
    }
    parent.append(wrapper);
    queueMicrotask(() => {
        if (picker?.trigger && !picker.trigger.isConnected) close(undefined);
    });
    const api = {
        wrapper, button, refresh,
        get entities() { return currentEntities; },
        get value() { return current; },
        set value(next) { current = next || ""; refresh(); },
        update(nextEntities, nextMatches = currentMatches) {
            currentEntities = nextEntities;
            currentMatches = nextMatches;
            refresh();
        },
    };
    button._sensorTrigger = api;
    refresh();
    return api;
}
