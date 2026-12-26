import {onBrowserSignOut} from "./browser-session-events.js";
import {message} from "./app-language.js";
import {pickEnergySource} from "./energy-source-picker.js";
import {confirmAction} from "./confirmation.js";
import {bindSettingsActions} from "./settings-actions.js";
import {SaveBar} from "./save-bar.js";
import {money, optionLabel} from "./display.js";
import {profileMetrics} from "./appliance-profile.js";
import {pollApplianceEvidence} from "./appliance-evidence.js";
import {applianceSettingsApi} from "./appliance-settings-api.js";
import {islandStartToggle} from "./appliance-settings-detail.js";
/** Configuration uses the existing consumers and appliance APIs. Source meters remain owned by Home Assistant Energy. */
const base = document.querySelector('meta[name="oep-api-base"]').content;
const find = id => document.getElementById(id);
let token = "", consumerVersion, applianceVersion, retainedSpecialized = [], savedConsumers = "";
onBrowserSignOut(() => { token = ""; });
const api = applianceSettingsApi(base, () => token);
const consumerChoices = new Map(), pending = new Map();
let energySources;
let selectedId = null, editing = false, evidenceEpoch = 0, evidenceRefreshing = false;
bindSettingsActions();
const saveState = new SaveBar({
    form: "appliance-settings",
    bar: "appliance-save-bar",
    save: "save-settings",
    discard: "discard-settings",
    status: "save-state",
    read: () => [...consumerChoices].map(([id, inputs]) => [
        id, inputs.enabled.checked, inputs.enabled.checked && inputs.weather.checked,
        inputs.permission.checked, inputs.additional.checked, inputs.duration.value, inputs.energy.value,
        inputs.island.input.checked,
    ]),
});
/** Build labels as text so source names cannot inject markup. */
function node(tag, text) { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; }
/** A settled task no longer blocks changes to cycle permission or membership. */
function hasOpenCycle(task) {
    return Boolean(task && !["completed", "cancelled"].includes(task.status));
}
/** Keep all OEP-owned source choices in Settings while preserving EV/thermal-owned selections and unresolved cycles. */
function settings(consumers, specializedMeters, devices, islandModeConfigured) {
    energySources = consumers;
    consumerVersion = consumers.version;
    savedConsumers = JSON.stringify([...consumers.selected].sort((left, right) => left.entity_id.localeCompare(right.entity_id)));
    retainedSpecialized = consumers.selected.filter(item => specializedMeters.has(item.entity_id));
    const selected = new Map(consumers.selected.map(item => [item.entity_id, item]));
    consumerChoices.clear(); find("settings-devices").replaceChildren();
    for (const device of consumers.options.filter(item => !specializedMeters.has(item.entity_id))) {
        const card = node("fieldset"), legend = node("legend", device.name); card.append(legend);
        card.setAttribute("aria-label", device.name);
        const enabled = node("input"), weather = node("input"); enabled.type = "hidden"; weather.type = "checkbox"; enabled.name = device.entity_id + "_selected"; weather.name = device.entity_id + "_weather";
        enabled.checked = selected.has(device.entity_id); weather.checked = selected.get(device.entity_id)?.weather_sensitive || false;
        weather.disabled = !enabled.checked;
        const appliance = devices.find(item => item.entity_id === device.entity_id);
        enabled.disabled = hasOpenCycle(appliance?.task);
        card.append(enabled);
        const weatherLabel = node("label"), weatherText = node("span", message("Consumption depends on outdoor temperature"));
        weatherLabel.className = "settings-switch"; weatherText.append(node("small", message("Use weather sensitivity for heating or cooling."))); weatherLabel.append(weather, weatherText); card.append(weatherLabel);
        const permission = node("input"); permission.type = "checkbox"; permission.name = device.entity_id + "_shiftable"; permission.checked = Boolean(appliance?.shiftable); permission.disabled = enabled.disabled || !enabled.checked;
        const permissionLabel = node("label"), permissionText = node("span", message("Allow shifting complete cycles"));
        permissionLabel.className = "settings-switch"; permissionText.append(node("small", message("Allow a complete cycle to be scheduled before its deadline."))); permissionLabel.append(permission, permissionText); card.append(permissionLabel);
        weather.setAttribute("aria-label", message("Consumption depends on outdoor temperature")); permission.setAttribute("aria-label", message("Allow shifting complete cycles"));
        const island = islandStartToggle(appliance?.allow_island_start === true, () => saveState.update(""));
        island.label.hidden = !islandModeConfigured;
        island.input.disabled = !permission.checked;
        card.append(island.label);
        const additional = node("input");
        additional.type = "checkbox"; additional.name = device.entity_id + "_additional_profile";
        additional.checked = Boolean(appliance?.learn_additional_profile); additional.disabled = !enabled.checked;
        const additionalLabel = node("label"), additionalText = node("span", message("Learn one additional cycle profile"));
        additionalLabel.className = "settings-switch";
        additional.setAttribute("aria-label", message("Learn one additional cycle profile"));
        additionalText.append(node("small", message("Use a second profile when repeated cycles have a distinct power pattern.")));
        additionalLabel.append(additional, additionalText); card.append(additionalLabel);
        enabled.onchange = () => {
            additional.disabled = !enabled.checked;
            weather.disabled = !enabled.checked;
            permission.disabled = enabled.disabled || !enabled.checked;
            if (!enabled.checked && permission.checked) { permission.checked = false; permission.onchange(); }
        };
        card.append(node("h3", message("Energy source")), node("code", device.entity_id));
        card.append(node("h3", message("Power source")), device.power_entity ? node("code", device.power_entity) : node("p", message("Automatic cycle learning requires a power sensor. Configure device power consumption in Home Assistant Energy.")));
        card.append(node("h3", message("Manual cycle profile")), node("p", message("Optional fallback until the first complete cycle is detected. Energy is spread evenly over the duration. The estimate stays saved when a learned profile becomes available.")));
        const duration = node("input"), energy = node("input");
        duration.type = energy.type = "number"; duration.min = "15"; duration.max = "720"; duration.step = "1"; energy.min = "0.001"; energy.step = "any";
        duration.value = appliance?.manual_profile?.duration_minutes ?? ""; energy.value = appliance?.manual_profile?.energy_kwh ?? "";
        for (const [input, label] of [[duration, message("Duration (minutes)")], [energy, message("Energy consumption (kWh)")]]) {
            const wrapper = node("label", label); wrapper.append(input); card.append(wrapper);
            input.oninput = () => saveState.update("");
        }
        if (device.upstream) card.append(node("small", message("Included in {0}", device.upstream)));
        const inputs = {enabled, weather, permission, island, additional, duration, energy, card, device, appliance, evidence: appliance, openCycle: enabled.disabled};
        permission.onchange = () => { island.input.disabled = !permission.checked; if (permission.checked === Boolean(inputs.appliance?.shiftable)) pending.delete(device.entity_id); else pending.set(device.entity_id, permission.checked); saveState.update(""); };
        find("settings-devices").append(card); consumerChoices.set(device.entity_id, inputs);
    }
}
/** Load confirmed settings under the edit lock. Call only on connection, successful save or explicit refresh/discard. */
async function load() {
    evidenceEpoch += 1;
    const ownsLock = !saveState.busy;
    if (ownsLock) saveState.begin(message("Loading appliance settings…"));
    try {
        const results = await Promise.allSettled([api("v1/appliances"), api("v1/consumers?view=settings")]);
        const failed = results.find(result => result.status === "rejected");
        if (failed) throw failed.reason;
        const [data, consumers] = results.map(result => result.value);
        if (!Array.isArray(consumers.charging_meters) || !Array.isArray(consumers.thermal_meters)) throw new Error(message("Specialized-meter membership unavailable. Reload before editing appliance settings."));
        settings(consumers, new Set([...consumers.charging_meters, ...consumers.thermal_meters]), data.devices, data.island_mode_configured);
        applianceVersion = data.revision;
        pending.clear(); editing = false;
        find("connect").hidden = true;
        find("status").textContent = message(data.issue || "");
        saveState.loaded(); showAppliance();
        return true;
    } catch (error) { find("status").textContent = message(error.message); saveState.update(message(error.message)); return false; }
    finally { if (ownsLock) saveState.end(); syncEditor(); }
}
function selectedConsumers() {
    const applianceMembers = [...consumerChoices]
        .filter(([, inputs]) => inputs.enabled.checked)
        .map(([entity_id, inputs]) => ({entity_id, weather_sensitive: inputs.weather.checked}));
    return [...retainedSpecialized, ...applianceMembers].sort((left, right) => left.entity_id.localeCompare(right.entity_id));
}

/** Rebuild the comparison baseline from the settings acknowledged by their respective APIs. */
function confirmedApplianceSettings() {
    const consumers = new Map(JSON.parse(savedConsumers).map(item => [item.entity_id, item]));
    return [...consumerChoices].map(([id, {appliance}]) => [
        id, consumers.has(id), Boolean(consumers.get(id)?.weather_sensitive),
        Boolean(appliance?.shiftable), Boolean(appliance?.learn_additional_profile),
        String(appliance?.manual_profile?.duration_minutes ?? ""),
        String(appliance?.manual_profile?.energy_kwh ?? ""),
        appliance?.allow_island_start === true,
    ]);
}

function changedManualProfiles() {
    return [...consumerChoices].filter(([, inputs]) => {
        if (!inputs.enabled.checked) return false;
        const saved = inputs.appliance?.manual_profile;
        return inputs.duration.value !== String(saved?.duration_minutes ?? "")
            || inputs.energy.value !== String(saved?.energy_kwh ?? "");
    });
}

function permissionChanges(shiftable) {
    return [...pending].filter(([, enabled]) => enabled === shiftable).map(([entity_id]) => ({
        operation: "device",
        fields: {entity_id, shiftable},
        confirm: () => {
            const inputs = consumerChoices.get(entity_id);
            inputs.appliance = {...inputs.appliance, shiftable};
            pending.delete(entity_id);
        },
    }));
}

/** Apply only acknowledged edits to the comparison baseline. */
async function saveApplianceChanges(changes) {
    if (!changes.length) return;
    if (changes.length === 1) {
        const [{operation, fields, confirm}] = changes;
        const response = await api("v1/appliances/" + operation, {...fields, expected_version: applianceVersion});
        applianceVersion = response.appliances.revision;
        confirm();
        return;
    }
    const edits = changes.map(({operation, fields}) => ({operation, fields}));
    const result = await api("v1/appliances/settings", {expected_version: applianceVersion, edits});
    applianceVersion = result.revision;
    for (const change of changes.slice(0, result.applied)) change.confirm();
    if (result.error) throw new Error(result.error);
}

async function saveConsumers(selected) {
    const serialized = JSON.stringify(selected);
    if (serialized === savedConsumers) return;
    const result = await api("v1/consumers", {expected_version: consumerVersion, selected}, undefined, "PUT");
    consumerVersion = result.version;
    savedConsumers = serialized;
}

function additionalProfileChanges() {
    return [...consumerChoices].flatMap(([entity_id, inputs]) => {
        const learnAdditional = inputs.additional.checked;
        if (!inputs.enabled.checked || learnAdditional === Boolean(inputs.appliance?.learn_additional_profile)) return [];
        return [{
            operation: "profile_options",
            fields: {entity_id, learn_additional_profile: learnAdditional},
            confirm: () => { inputs.appliance = {...inputs.appliance, learn_additional_profile: learnAdditional}; },
        }];
    });
}

/** Save changed island permission through the same revision guard as other appliance edits. */
function islandStartChanges() {
    return [...consumerChoices].flatMap(([entity_id, inputs]) => {
        const allow_island_start = inputs.island.input.checked;
        if (inputs.island.label.hidden || !inputs.enabled.checked ||
            allow_island_start === (inputs.appliance?.allow_island_start === true)) return [];
        return [{
            operation: "island_start",
            fields: {entity_id, allow_island_start},
            confirm: () => { inputs.appliance = {...inputs.appliance, allow_island_start}; },
        }];
    });
}

function manualProfileChanges(manualChanges) {
    return manualChanges.map(([entity_id, inputs]) => {
        const manual = {duration_minutes: Number(inputs.duration.value), energy_kwh: Number(inputs.energy.value)};
        return {
            operation: "manual_profile",
            fields: {entity_id, ...manual},
            confirm: () => { inputs.appliance = {...inputs.appliance, manual_profile: manual}; },
        };
    });
}

/** Revoke shifting before removal and only clear confirmed edits on a partial failure. */
find("appliance-settings").onsubmit = async (event) => {
    event.preventDefault();
    if (saveState.busy) return;
    const selected = selectedConsumers();
    const memberIds = new Set(selected.map(item => item.entity_id));
    if ([...pending].some(([id, enabled]) => enabled && !memberIds.has(id))) {
        saveState.update(message("Add the device before enabling cycle shifting."));
        return;
    }
    const manualChanges = changedManualProfiles();
    if (manualChanges.some(([, inputs]) => !inputs.duration.value || !inputs.energy.value)) {
        saveState.update(message("Enter both duration and energy for a manual profile."));
        return;
    }
    evidenceEpoch += 1;
    saveState.begin();
    syncEditor();
    try {
        // Revoke before changing membership. A grant requires acknowledged membership.
        await saveApplianceChanges(permissionChanges(false));
        await saveConsumers(selected);
        await saveApplianceChanges([
            ...permissionChanges(true),
            ...additionalProfileChanges(),
            ...islandStartChanges(),
            ...manualProfileChanges(manualChanges),
        ]);
        if (!await load()) throw new Error(message("Settings were saved but could not be reloaded."));
    } catch (error) {
        saveState.loaded(true, confirmedApplianceSettings());
        saveState.update(message("Some settings may already be saved. Remaining changes are retained. {0}", error.message));
    } finally {
        saveState.end();
        syncEditor();
    }
};
find("discard-settings").onclick = async () => { await saveState.refresh(load, {discard: true}); syncEditor(); };
find("refresh").onclick = () => { find("appliance-more").open = false; return saveState.refresh(load); };
find("connect").onsubmit = event => { event.preventDefault(); token = find("token").value; load(); };
api("setup/session").then(session => { if (session.ingress || session.authenticated) load(); }).catch(error => { find("status").textContent = message(error.message); });

/** Select only OEP members while retaining all source controls for versioned API writes. */
function showAppliance() {
    const members = [...consumerChoices].filter(([, inputs]) => inputs.enabled.checked);
    if (!members.some(([id]) => id === selectedId)) selectedId = members[0]?.[0] ?? null;
    find("appliance-select").replaceChildren();
    for (const [id, inputs] of members) { const option = node("option", inputs.device.name); option.value = id; find("appliance-select").append(option); }
    find("appliance-select").value = selectedId || "";
    for (const [id, inputs] of consumerChoices) inputs.card.hidden = id !== selectedId;
    find("appliance-empty").hidden = Boolean(selectedId);
    find("appliance-detail").hidden = !selectedId;
    find("appliance-title").textContent = consumerChoices.get(selectedId)?.device.name || "";
    showEvidence();
    syncEditor();
}
const learningMessages = new Map([
    ["ready", message("Automatic learning: Ready")],
    ["provisional", message("Automatic learning: Provisional hourly profile: Collecting fine cycles")],
]);

function appendProfileEvidence(evidence, appliance) {
    const profile = appliance?.profile;
    if (!profile) {
        evidence.textContent = message("No profile available yet. Use the appliance normally or enter duration and energy to start planning.");
        return;
    }
    const simulated = profile.evidence === "synthetic"
        || (profile.evidence === "hourly_estimate" && appliance.hourly_synthetic);
    const heading = message(appliance.profile_kind || "Learned");
    evidence.append(node("p", message("Profile: {0}{1}", heading, simulated ? message(": Simulated data") : "")));
    const metrics = profileMetrics(profile);
    const facts = node("dl");
    facts.className = "settings-summary";
    for (const [label, value] of [
        [message("Average cycle"), `${money(metrics.energyKwh)} kWh`],
        [message("Cycle time"), message("{0} minutes", metrics.minutes)],
        [message("Cycles in profile"), String(profile.evidence === "manual" ? 0 : profile.samples)],
    ]) {
        const fact = node("div");
        fact.append(node("dt", label), node("dd", value));
        facts.append(fact);
    }
    evidence.append(facts, node("small", message("Planning profile: Not a measured run today.")));
}

function appendAdditionalEvidence(evidence, appliance) {
    if (!appliance?.learn_additional_profile) return;
    if (!appliance.additional_profile) {
        evidence.append(node("p", message("Additional profile: Collecting repeated cycles with a distinguishable power pattern.")));
        return;
    }
    const {minutes, energyKwh} = profileMetrics(appliance.additional_profile);
    evidence.append(node("p", message("Additional profile: {0} minutes, {1} kWh.", minutes, money(energyKwh))));
}

function learningMessage(selected, appliance) {
    if (!selected?.device.power_entity) return message("Automatic learning: Power sensor missing in Home Assistant Energy");
    return learningMessages.get(appliance?.learning_status)
        ?? message("Automatic learning: Waiting for sufficient power history and one complete cycle");
}

/** Replace only evidence and cycle locks. Keep the editor and its edit baseline intact. */
function showEvidence() {
    const selected = consumerChoices.get(selectedId);
    const appliance = selected?.evidence;
    find("appliance-membership").textContent = message(selected?.openCycle ? "Open cycle" : "Added");
    const evidence = find("appliance-evidence");
    evidence.replaceChildren();
    appendProfileEvidence(evidence, appliance);
    appendAdditionalEvidence(evidence, appliance);
    evidence.append(node("p", learningMessage(selected, appliance)));
    syncEditor();
}
/** Update confirmed appliance fields in place without rebuilding controls or dialogs. */
function reconcileApplianceSettings(inputs, device) {
    inputs.appliance = device;
    inputs.permission.checked = Boolean(device?.shiftable);
    inputs.additional.checked = Boolean(device?.learn_additional_profile);
    inputs.island.input.checked = device?.allow_island_start === true;
    inputs.island.input.disabled = !inputs.permission.checked;
    const duration = String(device?.manual_profile?.duration_minutes ?? "");
    const energy = String(device?.manual_profile?.energy_kwh ?? "");
    if (inputs.duration.value !== duration) inputs.duration.value = duration;
    if (inputs.energy.value !== energy) inputs.energy.value = energy;
}

function refreshCycleLock(inputs, device) {
    if (!device) return;
    inputs.openCycle = hasOpenCycle(device.task);
    inputs.enabled.disabled = inputs.openCycle;
    inputs.permission.disabled = inputs.openCycle || !inputs.enabled.checked;
}

/** Refresh cycle locks, adopting a newer configuration and its version only with no unsaved edits. */
function applyApplianceEvidence({devices, revision}) {
    const reconcile = !saveState.dirty && typeof revision === "string" && revision !== "";
    for (const inputs of consumerChoices.values()) {
        const device = devices.find(item => item.entity_id === inputs.device.entity_id);
        inputs.evidence = device;
        if (reconcile) reconcileApplianceSettings(inputs, device);
        refreshCycleLock(inputs, device);
    }
    if (reconcile) {
        applianceVersion = revision;
        pending.clear();
        if (saveState.dirty) saveState.loaded();
    }
    showEvidence();
}

function canRefreshEvidence() {
    return saveState.ready && !saveState.busy && !document.hidden && !evidenceRefreshing;
}

function evidenceIsCurrent(epoch) {
    return epoch === evidenceEpoch && !saveState.busy;
}

function reportEvidenceRefreshFailure() {
    const evidence = find("appliance-evidence");
    if (evidence.querySelector("[data-refresh-failed]")) return;
    const status = node("p", message("Learning evidence refresh unavailable. Retained evidence is shown."));
    status.dataset.refreshFailed = "true";
    status.setAttribute("role", "status");
    evidence.append(status);
}

/** Retain previous evidence on failure and the version protecting an unsaved draft. */
async function refreshEvidence() {
    if (!canRefreshEvidence()) return;
    const epoch = evidenceEpoch;
    evidenceRefreshing = true;
    try {
        const data = await api("v1/appliances");
        if (evidenceIsCurrent(epoch)) applyApplianceEvidence(data);
    } catch {
        if (evidenceIsCurrent(epoch)) reportEvidenceRefreshFailure();
    } finally {
        evidenceRefreshing = false;
    }
}
pollApplianceEvidence(refreshEvidence);
function syncMembershipActions(locked) {
    find("appliance-select").disabled = locked || editing || !selectedId;
    find("add-appliance").hidden = editing;
    find("edit-appliance").hidden = editing || !selectedId;
    for (const id of ["add-appliance", "edit-appliance", "remove-appliance"]) find(id).disabled = locked;
}

/** Keep SaveBar's locks and retained partial failures authoritative for configuration writes. */
function syncEditor() {
    const locked = saveState.busy || !saveState.ready;
    for (const inputs of consumerChoices.values()) inputs.card.disabled = locked || !editing;
    find("appliance-settings").classList.toggle("settings-readonly", !editing);
    for (const id of ["save-settings", "discard-settings"]) find(id).hidden = !editing;
    if (editing && !locked) find("discard-settings").disabled = false;
    syncMembershipActions(locked);
}
find("appliance-select").onchange = event => { if (saveState.busy || saveState.dirty) return; selectedId = event.target.value; showAppliance(); };
find("edit-appliance").onclick = () => { if (saveState.busy) return; editing = true; syncEditor(); };
function membershipEditingLocked() {
    return saveState.busy || saveState.dirty;
}

find("add-appliance").onclick = async () => {
    if (membershipEditingLocked()) return;
    const opening = energySources;
    const source = await pickEnergySource(find("source-dialog"), opening, message("Add appliance"));
    if (!source || energySources !== opening || membershipEditingLocked()) return;
    const inputs = consumerChoices.get(source.entity_id);
    if (!inputs || inputs.enabled.checked) return;
    inputs.enabled.checked = true; inputs.enabled.onchange(); selectedId = source.entity_id; editing = true;
    showAppliance(); saveState.update(message("Configure the selected source, then Save appliance settings to add it."));
};
function blockOpenCycleRemoval(inputs) {
    if (!inputs.openCycle) return false;
    saveState.update(message("Resolve this appliance's open cycle on Energy: Appliances before removing it."));
    return true;
}
function stillRemoving(openingId, inputs) {
    return selectedId === openingId && consumerChoices.get(openingId) === inputs;
}

find("remove-appliance").onclick = async () => {
    find("appliance-more").open = false;
    if (membershipEditingLocked() || !selectedId) return;
    const inputs = consumerChoices.get(selectedId);
    if (blockOpenCycleRemoval(inputs)) return;
    const openingId = selectedId;
    const confirmed = await confirmAction({
        title: message("Remove appliance?"),
        message: message("{0} will be removed when you confirm.\n\nIts Home Assistant source and history are retained. You can add the same source again later.", inputs.device.name),
        confirmLabel: message("Remove appliance"),
        returnFocus: find("appliance-more").querySelector("summary"),
    });
    if (!confirmed || membershipEditingLocked() || !stillRemoving(openingId, inputs)) return;
    if (blockOpenCycleRemoval(inputs)) return;
    inputs.enabled.checked = false; inputs.enabled.onchange(); editing = true; syncEditor(); saveState.update(); find("appliance-settings").requestSubmit();
};

find("discard-settings").textContent = message("Cancel");

syncEditor();
