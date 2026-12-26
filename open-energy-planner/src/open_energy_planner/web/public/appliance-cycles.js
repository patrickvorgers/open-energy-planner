import {onBrowserSignOut} from "./browser-session-events.js";
import "./chart_theme.js";
import {message} from "./app-language.js";
import {money, percentage, when, optionLabel, useHomeAssistantTimezone} from "./display.js";
import {profileMetrics} from "./appliance-profile.js";
import {bindSettingsActions} from "./settings-actions.js";
import {pollApplianceEvidence} from "./appliance-evidence.js";
import {applianceApi, readApplianceEvidence, followedDevices} from "./appliance-data.js";
bindSettingsActions();
const find = id => document.getElementById(id);
let token = "", chart, energyChart, current, renderedProfile;
onBrowserSignOut(() => { token = ""; });
const RECENT_CYCLE_LIMIT = 8;
const CYCLE_EVIDENCE_REFRESH_MS = 5 * 60 * 1000;
let evidenceRefreshing = false, evidenceStarted = false;
let historyEntity, renderedHistory, historyTimezone, initialEntity;
const requestedEntity = new URLSearchParams(location.hash.slice(1)).get("entity");
const api = (path, body, method) => applianceApi(token, path, body, method);
const readEvidence = () => readApplianceEvidence(token);
function node(tag, text) { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; }
/** Refresh the selected appliance profile and its independent history. */
function profile() {
    if (!current.devices.length) { chart?.destroy(); energyChart?.destroy(); chart = energyChart = renderedProfile = null; return; }
    const device = current.devices.find(item => item.entity_id === find("profile-device").value);
    const learned = device?.profile;
    const metrics = learned ? profileMetrics(learned) : null;
    renderProfileSummary(device, learned, metrics);
    renderProfileCharts(device, learned, metrics);
    find("profile-evidence").textContent = learned ? (learned.evidence === "hourly_estimate" ? message("Profile: Historical estimate: Estimated cycles: {0}: Energy: {1} kWh: Cycle time: {2} minutes: Provisional hourly shape{3}.", learned.samples, metrics.energyKwh.toFixed(2), metrics.minutes, device.hourly_synthetic ? message(": Simulated data") : "") : message("Profile: {0}: Completed cycles: {1}: Evidence: {2}: Energy: {3} kWh: Cycle time: {4} minutes: Zero-power phases remain part of the cycle.", message(learned.evidence === "manual" ? "Manual estimate" : "Learned"), learned.evidence === "manual" ? 0 : learned.samples, message(optionLabel(learned.evidence)), metrics.energyKwh.toFixed(2), metrics.minutes)) : message("Profile not ready. Wait for automatic learning or enter duration and energy in Appliances settings.");
    renderCycleHistory(device, learned, metrics);
}

function profileKind(device, learned) {
    if (!learned) return message("Waiting for learning");
    switch (learned.evidence) {
        case "manual": return message("Manual estimate");
        case "hourly_estimate": return message(device.hourly_synthetic ? "Simulated hourly estimate" : "Historical estimate");
        case "synthetic": return message("Simulated profile");
    }
    if (device?.profile_basis === "observed") return message("Followed profile");
    if (device?.profile_basis === "statistics") return message("Historical estimate");
    return message("Learned profile");
}

function profileNote(device, learned) {
    if (!learned) {
        return device?.power_entity
            ? message("Use the appliance normally, or enter a manual profile in Appliances settings.")
            : message("Link a power sensor in Home Assistant Energy to start learning.");
    }
    if (learned.evidence === "manual") return message("Energy is spread evenly over the entered duration.");
    if (learned.evidence === "hourly_estimate") return message("Cycle timing is approximate. Finer measurements will refine it.");
    if (device?.profile_basis === "statistics") return message("Historical data cannot confirm continuous reporting.");
    return learned.samples === 1 ? message("Based on one complete cycle. Further use refines the profile.") : "";
}

function renderProfileSummary(device, learned, metrics) {
    find("profile-title").textContent = device?.name || message("Appliance");
    find("profile-summary").textContent = metrics ? message("{0} kWh per cycle: {1} minutes", money(metrics.energyKwh), metrics.minutes) : "";
    find("profile-summary").hidden = !metrics;
    find("profile-kind").textContent = profileKind(device, learned);
    const note = profileNote(device, learned);
    find("profile-note").textContent = note;
    find("profile-note").hidden = !note;
    renderProfileLearning(device?.history_import, learned);
}

/** Keep profile evidence and ongoing historical work visible at the same time. */
function renderProfileLearning(scan, learned) {
    const count = learned && learned.evidence !== "manual" ? learned.samples : null;
    const label = activeHourlyLearning(scan);
    const countText = count == null ? "" : `${message("Cycles in profile")}: ${count}`;
    find("profile-cycle-count").textContent = countText;
    const status = find("profile-learning-status");
    if (status.textContent !== label) status.textContent = label;
    find("profile-learning-summary").hidden = !countText && !label;
}

/** Describe an active hourly scan, including its percentage when the bounds are known. */
function activeHourlyLearning(scan) {
    if (scan?.phase === "discovering") return message("Discovering available hourly history…");
    if (scan?.phase !== "processing") return "";
    const label = message("Processing hourly history");
    const coverage = hourlyCoverage(scan);
    return coverage ? `${label}: ${percentage(100 * coverage.processed / coverage.total)}` : label;
}

/** Draw AC power and integrated phase energy on axes bounded below by zero. */
function renderProfileCharts(device, learned, metrics) {
    const profileKey = JSON.stringify([device?.entity_id, learned]);
    find("cycle-charts").hidden = !learned;
    if (profileKey !== renderedProfile) {
        chart?.destroy(); energyChart?.destroy(); chart = energyChart = null;
        if (learned) {
            const powers = metrics.powerW;
            const labels = metrics.labels || powers.map((_, index) => `${index * metrics.phaseMinutes}–${Math.min((index + 1) * metrics.phaseMinutes, metrics.minutes)} min`);
            const timedPower = metrics.variable ? [...powers.map((y, index) => ({x: metrics.edgesMinutes[index], y})), {x: metrics.minutes, y: powers.at(-1)}] : powers;
            chart = new Chart(find("cycle-chart"), {type: "line", data: {labels, datasets: [{label: message("Power (W)"), data: timedPower, backgroundColor: "#e69f00", borderColor: "#e69f00", stepped: true, pointRadius: 2, fill: false}]}, options: {responsive: true, maintainAspectRatio: false, scales: {...(metrics.variable ? {x: {type: "linear", title: {display: true, text: message("Elapsed minutes")}}} : {}), y: {beginAtZero: false, min: 0, title: {display: true, text: message("AC power (W)")}}}}});
            energyChart = new Chart(find("cycle-energy-chart"), {type: "bar", data: {labels, datasets: [{label: message("Energy (kWh)"), data: metrics.phaseEnergy, backgroundColor: "#e69f00"}]}, options: {responsive: true, maintainAspectRatio: false, scales: {y: {beginAtZero: false, min: 0, title: {display: true, text: metrics.variable ? message("Energy per actual phase (kWh)") : message("Energy per {0}-minute interval (kWh)", metrics.phaseMinutes)}}}}});
        }
        renderedProfile = profileKey;
    }
}

function activeCycle(run) {
    if (!run || ["complete", "idle"].includes(run.status)) return null;
    const activity = node("p");
    activity.id = "cycle-in-progress";
    activity.setAttribute("role", "status");
    activity.append(
        node("strong", message(run.status === "observed" ? "Cycle in progress" : "Cycle detected")),
        node("span", message("Started: {0}", when(run.started_at))),
        node("small", message("{0} kWh measured: Pending starts are blocked.", money(run.energy_kwh)))
    );
    if (run.status !== "observed") activity.append(node("small", message("Current state unconfirmed: Recent power and energy measurements cannot confirm whether this cycle is still running or has finished.")));
    if (run.program) activity.append(node("small", message(run.program === "additional" ? "Additional profile in use." : "Default profile in use.")));
    return activity;
}

function completedCycleRow(cycle) {
    const minutes = Math.round((new Date(cycle.completed_at) - new Date(cycle.started_at)) / 60000);
    const row = node("li");
    row.className = "cycle-run-label";
    row.append(
        node("span", message("Started: {0}", when(cycle.started_at))),
        node("span", message("Completed: {0}", when(cycle.completed_at))),
        node("small", message("{0} minutes: {1} kWh{2}", minutes, money(cycle.energy_kwh), cycle.synthetic ? message(": Simulated") : ""))
    );
    return row;
}

function appendDetectedCycles(history, device, learned) {
    const cycles = [...(device?.recent_cycles || [])].sort((left, right) => Date.parse(right.completed_at) - Date.parse(left.completed_at)).slice(0, RECENT_CYCLE_LIMIT);
    history.append(node("h2", message("Detected cycles")));
    const activity = activeCycle(device?.observed_run);
    if (activity) history.append(activity);
    if (!cycles.length) {
        history.append(node("p", message(learned ? "No recent completed cycles. The learned profile is retained." : "No completed cycles yet.")));
        return;
    }
    const list = node("ul");
    list.id = "detected-cycles";
    list.className = "activity-list";
    list.append(...cycles.map(completedCycleRow));
    history.append(list);
}

function renderLearningHistory(device, learned, metrics, profileEvidence, learningOpen) {
    const learning = node("details"); learning.id = "learning-history"; learning.open = Boolean(learningOpen);
    learning.append(node("summary", message("Learning and usable history")), profileEvidence);
    if (device?.learning_half_life_days) learning.append(node("p", message("Recency weighting: {0}-day half-life. A cycle {0} days older has half the weight. Fine timing refines hourly evidence. Each detected run counts once.", device.learning_half_life_days)));
    if (device?.hourly_synthetic) learning.append(node("p", message("Hourly evidence: Simulated data")));
    appendModelEvidence(learning, device);
    appendProfileProvenance(learning, device, learned, metrics);
    appendLearningProgress(learning, device);
    if (metrics && metrics.sourcePhaseMinutes > metrics.phaseMinutes) learning.append(node("p", message(learned?.evidence === "hourly_estimate" ? "Five-minute display: Hourly power is spread uniformly. Each energy bar estimates one twelfth of its hour. Fine measurements refine this shape later." : "Five-minute display: Coarser mean power is spread uniformly. These are estimates within each original measurement interval.")));
    if (learned?.evidence === "hourly_estimate") learning.append(node("p", message("Provisional planning profile: Hourly history cannot establish exact start times, separate runs within one hour or short power peaks. The first complete fine cycle refines this estimate automatically.")));
    return learning;
}

function appendModelEvidence(learning, device) {
    const evidenceCard = node("div"), facts = node("dl"); evidenceCard.className = "evidence-card";
    evidenceCard.append(node("h3", message("Model evidence")), facts);
    const addFact = (label, value) => facts.append(node("dt", message(label)), node("dd", value));
    for (const [label, value] of [["Fine cycles in model", device?.learned_profile?.samples ?? 0], ["Hourly estimated cycles", device?.hourly_profile?.samples ?? 0]]) addFact(label, String(value));
    learning.append(evidenceCard);
    for (const [label, value] of [["Fine cycle weight", device?.learning_weight], ["Hourly cycle weight", device?.hourly_weight]]) if (value != null) addFact(label, message("{0} at latest cycle", money(value)));
    const recent = device?.learning_history;
    if (recent?.start) {
        addFact("Recent fine history received", message("{0} to {1}", when(recent.start), when(recent.end)));
        addFact("Usable fine intervals", message("{0} of {1}: {2}", recent.usable_intervals, recent.expected_intervals, percentage(recent.expected_intervals ? 100 * recent.usable_intervals / recent.expected_intervals : null)));
    }
}

function appendProfileProvenance(learning, device, learned, metrics) {
    if (metrics?.variable) learning.append(node("p", message("Recorded state timing: This learned profile preserves actual irregular phase durations. It does not imply a fixed measurement frequency.")));
    if (learned && learned.evidence !== "manual" && learned.samples === 1) learning.append(node("p", message("Provisional profile: One complete cycle. Further cycles refine this estimate.")));
    appendProfileSource(learning, device?.profile_basis, learned);
}

function appendProfileSource(learning, basis, learned) {
    if (basis === "statistics" && learned && !["manual", "hourly_estimate"].includes(learned.evidence)) learning.append(node("p", message("Provisional statistical profile: Reconstructed from historical interval data. The energy counter supplies the total. Historical data cannot prove continuous reporting.")));
    if (basis === "observed") learning.append(node("p", message("Continuously followed profile: Complete cycles with current power reports refine this shape. Historical statistics cannot replace it.")));
}

/** Compute examined coverage of a valid hourly scan, bounded by its target window. */
function hourlyCoverage(scan) {
    const start = Date.parse(scan?.start);
    const total = Date.parse(scan?.end) - start;
    const processed = Date.parse(scan?.cursor) - start;
    if (!(total > 0) || !Number.isFinite(processed)) return null;
    return {total, processed: Math.max(0, Math.min(total, processed))};
}

function appendHourlyCoverage(learning, scan) {
    if (!scan?.start || !scan?.end) return;
    const coverage = hourlyCoverage(scan);
    learning.append(node("p", message("Examined through {0}: Target: {1} to {2}", when(scan.cursor), when(scan.start), when(scan.end))));
    if (scan.phase === "processing" && coverage) {
        const {total, processed} = coverage;
        const progress = node("progress"); progress.max = total; progress.value = processed; progress.setAttribute("aria-label", message("Hourly history progress"));
        learning.append(progress, node("span", ` ${percentage(100 * processed / total)}`));
    }
    if (scan.expected_intervals) learning.append(node("p", message("Usable hourly intervals: {0} of {1}: {2}", scan.usable_intervals, scan.expected_intervals, percentage(100 * scan.usable_intervals / scan.expected_intervals))));
}

function appendLearningProgress(learning, device) {
    const fine = device?.fine_import;
    if (fine) learning.append(node("p", message("Fine history: {0}{1}", message(optionLabel(fine.phase)), fine.cursor ? message(": Examined back to {0}", when(fine.cursor)) : "")));
    const scan = device?.history_import, status = node("p"); status.setAttribute("role", "status");
    const phases = {discovering: message("Discovering available hourly history…"), processing: message("Processing hourly history"), complete: message("Historical scan complete"), unavailable: message("No paired hourly energy and power history available"), failed: message("History processing interrupted. Retained progress will resume automatically")};
    status.textContent = message("Historical learning: {0}", phases[scan?.phase] || message(device?.power_entity ? "Waiting for background processing" : "Power sensor required"));
    learning.append(status);
    appendHourlyCoverage(learning, scan);
}

function renderCycleHistory(device, learned, metrics) {
    const sameHistoryDevice = historyEntity === device?.entity_id;
    historyEntity = device?.entity_id;
    const historyKey = JSON.stringify([device, historyTimezone]);
    if (historyKey === renderedHistory) return;
    renderedHistory = historyKey;
    const history = find("profile-history"), focused = document.activeElement, profileEvidence = find("profile-evidence");
    const learningOpen = sameHistoryDevice && find("learning-history")?.open;
    const learningFocused = sameHistoryDevice && focused?.closest("#learning-history");
    history.replaceChildren();
    appendDetectedCycles(history, device, learned);
    const learning = renderLearningHistory(device, learned, metrics, profileEvidence, learningOpen);
    if (device?.planning_issue) history.append(node("p", message(device.planning_issue)));
    history.append(learning);
    if (learningFocused) learning.querySelector("summary").focus({preventScroll: true});
}

/** Preserve the selected profile and selector focus when only read-only evidence changes. */
function showProfiles() {
    find("appliance-profiles").hidden = !current.devices.length;
    const selector = find("profile-device"), options = current.devices.map(device => [device.entity_id, device.name]);
    if (JSON.stringify([...selector.options].map(option => [option.value, option.textContent])) !== JSON.stringify(options)) {
        const selected = selector.value || requestedEntity; selector.replaceChildren();
        for (const [id, name] of options) { const option = node("option", name); option.value = id; selector.append(option); }
        if (current.devices.some(device => device.entity_id === selected)) selector.value = selected;
    }
    initialEntity ??= selector.value || undefined;
    profile();
}
/** Refresh retained evidence without replacing a selected device or unchanged charts. */
async function load() {
    if (evidenceRefreshing) return;
    evidenceRefreshing = true;
    evidenceStarted = true;
    try {
        const [data, sources, session] = await readEvidence();
        const devices = followedDevices(data, sources);
        useHomeAssistantTimezone(session.timezone);
        historyTimezone = session.timezone || "UTC";
        current = {...data, devices};
        find("connect").hidden = true;
        find("status").textContent = message(data.issue || "Connected");
        find("cycle-empty").hidden = Boolean(devices.length);
        showProfiles();
    } catch { find("status").textContent = message(current ? "Learning evidence refresh unavailable. Retained evidence is shown." : "Appliance information could not be loaded. Check the connection and reload this page."); }
    finally { evidenceRefreshing = false; }
}
pollApplianceEvidence(() => { if (evidenceStarted && !document.hidden) return load(); }, CYCLE_EVIDENCE_REFRESH_MS);
find("profile-device").onchange = () => {
    const address = new URL(location.href); address.hash = new URLSearchParams({entity: find("profile-device").value}).toString();
    location.hash = address.hash; profile();
};
window.addEventListener("hashchange", () => {
    const selected = new URLSearchParams(location.hash.slice(1)).get("entity") || initialEntity;
    const device = current?.devices.find(device => device.entity_id === selected) || current?.devices[0];
    if (device) { find("profile-device").value = device.entity_id; profile(); }
});
find("connect").onsubmit = event => { event.preventDefault(); token = find("token").value; load(); };
find("connect").querySelector("button").disabled = false;
api("setup/session").then(session => { if (session.ingress || session.authenticated) load(); }).catch(() => { find("status").textContent = message("Session information could not be loaded. Refresh this page and try again."); });
