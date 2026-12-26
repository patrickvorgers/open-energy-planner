/** Thermal monitoring and daily intent reuse the existing app and HA contracts. */
import {onBrowserSignOut} from "./browser-session-events.js";
import {message} from "./app-language.js";
import {localOccurrenceLabels, when, useHomeAssistantTimezone} from "./display.js";
import "./chart_theme.js";
import {calendarDays, calendarTime} from "./chart_days.js";
import {bindSettingsActions} from "./settings-actions.js";
import {boilerMonitorFacts, SPACE_HEATING_BUFFER_LABEL, thermalDecimal as decimal} from "./thermal-evidence.js";
bindSettingsActions();
const base = document.querySelector('meta[name="oep-api-base"]').content;
const find = id => document.getElementById(id);
const EVIDENCE_REFRESH_MILLISECONDS = 30 * 1000;
const QUARTER_MILLISECONDS = 15 * 60 * 1000;
let requestGeneration = 0;
let token = "", current = null, selectedId = null, chart = null, busy = false, minimumDirty = false, minimum = null;
onBrowserSignOut(() => { token = ""; });
/** Read original evidence or submit one explicit intent through the authorized app. */
async function api(path, body) {
    const response = await fetch(base + path, {method: body ? "POST" : "GET", headers: {Authorization: `Bearer ${token}`, "Content-Type": "application/json"}, body: body ? JSON.stringify(body) : undefined, redirect: "error", cache: "no-store"});
    if (!response.ok) throw new Error(await response.text());
    return response.json();
}
/** Source names and diagnostics are text, never markup. */
function node(tag, text) { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; }
/** Send one daily action, keeping failed input and never claiming physical execution. */
async function intent(field, value) {
    if (busy || !selectedId) return;
    busy = true;
    requestGeneration += 1;
    const controls = [...find("thermal-controls").querySelectorAll("input, button"), find("thermal-store-select")];
    controls.forEach(control => { control.disabled = true; });
    try { await api("v1/thermal/intent", {device_id: selectedId, field, value}); if (field === "minimum_c") minimumDirty = false; await load(); find("status").textContent = message("Request saved. Home Assistant determines physical operation."); }
    catch (error) { find("status").textContent = message(error.message); }
    finally { busy = false; controls.forEach(control => { control.disabled = false; }); }
}
/** Populate the store selector from the accepted device list. */
function renderDeviceSelector(devices) {
    const selector = find("thermal-store-select");
    selector.replaceChildren();
    for (const device of devices) {
        const option = node("option", device.name);
        option.value = device.id;
        selector.append(option);
    }
    selector.value = selectedId || "";
    selector.disabled = busy || !devices.length;
}
/** Refresh measurements and the retained plan without replacing an unapplied comfort request. */
async function load() {
    const generation = ++requestGeneration;
    const data = await api("v1/thermal");
    if (generation !== requestGeneration) return;
    current = data;
    useHomeAssistantTimezone(data.timezone || data.catalogue?.timezone);
    if (!data.devices.some(device => device.id === selectedId)) {
        selectedId = data.devices[0]?.id || null;
        minimumDirty = false;
    }
    renderDeviceSelector(data.devices);
    find("connect").hidden = true;
    find("thermal-monitor").hidden = false;
    renderBufferEvidence(data.applications || []);
    renderSelection();
}

/** Present published buffer modes separately from the boiler's comfort controls. */
function renderBufferEvidence(applications) {
    let panel = find("space-heating-buffers");
    if (!panel) {
        panel = node("section");
        panel.id = "space-heating-buffers";
        panel.className = "panel-stack";
        find("thermal-monitor").before(panel);
    }
    const focused = document.activeElement;
    const owner = focused.matches("summary") && panel.contains(focused)
        ? focused.parentElement.dataset.application : null;
    const expanded = new Set([...panel.querySelectorAll("details[open]")].map(details => details.dataset.application));
    const buffers = applications.filter(application => application.buffer);
    panel.hidden = !buffers.length;
    panel.replaceChildren(...buffers.map(application => bufferCard(application, expanded.has(application.id))));
    if (owner) {
        const replacement = [...panel.querySelectorAll("details")].find(details => details.dataset.application === owner);
        replacement?.querySelector("summary")?.focus({preventScroll: true});
    }
}

/** Present one buffer's original plan while retaining the user's disclosure state. */
function bufferCard(application, expanded) {
    const card = node("article");
    card.className = "chart-card";
    const temperature = application.actual?.buffer_temperature_c;
    card.append(node("h2", application.name + ": " + SPACE_HEATING_BUFFER_LABEL));
    card.append(node("p", Number.isFinite(temperature) ? message("Measured buffer temperature: {0} °C", decimal(temperature)) : message("Waiting for a fresh buffer temperature from Home Assistant.")));
    const plan = application.buffer_plan || [];
    if (!plan.length) {
        card.append(node("p", message("No current buffer plan. The normal heating controls remain available.")));
        return card;
    }
    const details = node("details");
    details.dataset.application = application.id;
    details.open = expanded;
    details.append(node("summary", message("Planned buffer operation")));
    const list = node("ul");
    const modes = {charge_buffer: message("Charge buffer"), use_buffer: message("Use buffer"), direct_heating: message("Direct heating")};
    const labels = localOccurrenceLabels(plan.map(row => row.start));
    for (const row of plan) list.append(node("li", labels.get(Date.parse(row.start)) + ": " + modes[row.mode] + " (" + decimal(row.end_c) + " °C)"));
    details.append(list);
    card.append(details);
    return card;
}
/** Keep the displayed boiler and intent target aligned before any asynchronous refresh. */
function renderSelection() {
    const device = current.devices.find(device => device.id === selectedId);
    find("thermal-title").textContent = device?.name || message("Electric boiler");
    find("thermal-empty").hidden = Boolean(device); find("thermal-controls").hidden = !device;
    find("status").textContent = current.issue || "";
    if (device) {
        find("thermal-toggle").textContent = message(device.enabled ? "Pause thermal planning" : "Enable thermal planning");
        const target = find("comfort-target"); target.max = device.maximum_c;
        if (!minimumDirty) {
            minimum = device.minimum_c;
            const value = document.activeElement === target ? String(minimum) : minimum.toFixed(1);
            if (target.value !== value) target.value = value;
        }
    }
    renderEvidence();
}
/** Separate measured temperatures and power from requests and predicted comfort. */
function renderEvidence() {
    const parent = find("thermal-evidence"); parent.replaceChildren();
    const device = current?.devices?.find(candidate => candidate.id === selectedId);
    if (!device) { parent.append(node("p", message("No configured store is selected."))); renderChart(null); return; }
    if (device.issue) parent.append(node("p", message(device.issue)));
    parent.append(...boilerMonitorFacts(device, Date.now()).map(fact => node("p", fact)));
    renderChart(device);
}

/** Render planned interval power and temperature using the bundled interactive chart engine. */
function renderChart(device) {
    const rows = device?.planned || [], visible = rows.length > 0;
    find("thermal-chart-card").hidden = !visible;
    if (!visible) { if (chart) chart.destroy(); chart = null; return; }
    const points = rows.map(row => ({start: Date.parse(row.start), end: Date.parse(row.end)}));
    const datasets = [
        {type: "bar", label: message("Electrical heating power"), yAxisID: "y", backgroundColor: "#e2ab35", data: rows.map((row, index) => ({...points[index], x: (points[index].start + points[index].end) / 2, y: row.power_w / 1000}))},
        {type: "line", label: message("Predicted water temperature"), yAxisID: "temperature", borderColor: "#21836d", pointRadius: 0, stepped: "after", data: rows.map((row, index) => ({x: points[index].end, y: row.end_c}))},
    ];
    const temperatures = rows.map(row => row.end_c).filter(Number.isFinite);
    const x = {type: "linear", min: points[0].start, max: points.at(-1).end, afterBuildTicks: scale => {
        const first = Math.ceil(scale.min / QUARTER_MILLISECONDS), last = Math.floor(scale.max / QUARTER_MILLISECONDS), stride = Math.max(1, Math.ceil((last - first) / 7)); scale.ticks = [];
        for (let quarter = first; quarter <= last; quarter += stride) scale.ticks.push({value: quarter * QUARTER_MILLISECONDS});
    }, ticks: {callback: calendarTime}};
    const options = {responsive: true, maintainAspectRatio: false, parsing: false, animation: false, interaction: {mode: "index", intersect: false}, scales: {x, y: {min: 0, title: {display: true, text: message("Electrical power (kW)")}}, temperature: {position: "right", min: Math.max(0, Math.min(device.minimum_c, ...temperatures) - 2), max: Math.max(device.maximum_c, ...temperatures) + 2, grid: {drawOnChartArea: false}, title: {display: true, text: message("Water temperature (°C)")}, ticks: {callback: value => decimal(value)}}}, plugins: {tooltip: {bodyFont: {family: "monospace"}, callbacks: {title: items => message("{0} to {1}", when(rows[items[0].dataIndex].start), when(rows[items[0].dataIndex].end, {hour: "2-digit", minute: "2-digit"})), label: item => `${item.dataset.label.padEnd(29)} ${decimal(item.parsed.y, item.dataset.yAxisID === "temperature" ? 1 : 2).padStart(8)} ${item.dataset.yAxisID === "temperature" ? "°C" : "kW"}`}}}};
    if (chart) { chart.data.datasets = datasets; chart.options = options; chart.update("none"); }
    else chart = new Chart(find("thermal-plan-chart"), {type: "bar", data: {datasets}, plugins: [calendarDays], options});
    find("thermal-plan-summary").textContent = message("{0}: {1} planned intervals: Comfort target: {2} °C: Maximum planning temperature: {3} °C", device.name, rows.length, decimal(device.minimum_c), decimal(device.maximum_c));
}


find("comfort-target").onfocus = () => { if (minimum !== null) find("comfort-target").value = String(minimum); find("comfort-target").select(); };
find("comfort-target").oninput = event => { minimum = event.target.value === "" ? null : Number(event.target.value); minimumDirty = true; };
find("comfort-target").onblur = () => { if (Number.isFinite(minimum)) find("comfort-target").value = minimum.toFixed(1); };
find("comfort-request").onsubmit = event => { event.preventDefault(); intent("minimum_c", minimum); };
find("thermal-toggle").onclick = () => intent("enabled", !current.devices.find(device => device.id === selectedId).enabled);
find("reset-comfort").onclick = () => { minimumDirty = false; renderSelection(); load().catch(error => { find("status").textContent = message(error.message); }); };
find("thermal-store-select").onchange = event => { selectedId = event.target.value; minimumDirty = false; renderSelection(); load().catch(error => { find("status").textContent = message(error.message); }); };
find("refresh-thermal-evidence").onclick = () => !busy && load().catch(error => { find("status").textContent = message(error.message); });
find("connect").onsubmit = event => { event.preventDefault(); token = find("token").value; load().catch(error => { find("status").textContent = message(error.message); }); };
fetch(base + "setup/session", {redirect: "error", cache: "no-store"}).then(response => response.json()).then(session => { useHomeAssistantTimezone(session.timezone); if (session.ingress || session.authenticated) return load(); }).catch(error => { find("status").textContent = message(error.message); });
setInterval(() => { if (current && !busy) load().catch(error => { find("status").textContent = message(error.message); }); }, EVIDENCE_REFRESH_MILLISECONDS);
