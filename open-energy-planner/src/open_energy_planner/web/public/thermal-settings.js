/** Type-specific configuration reuses versioned app settings and shared save controls. */
import {onBrowserSignOut} from "./browser-session-events.js";
import {message} from "./app-language.js";
import {SaveBar} from "./save-bar.js";
import {confirmAction} from "./confirmation.js";
import {bindSettingsActions} from "./settings-actions.js";
import {useHomeAssistantTimezone} from "./display.js";
import {identity} from "./identity.js";
import {sourceRefresh, retainInputs} from "./source-refresh.js";
import {refreshSensorEditor} from "./sensor-picker.js";
import {assignedEnergySources, pickEnergySource} from "./energy-source-picker.js";
import {applianceSettingsApi} from "./appliance-settings-api.js";
import {appendIslandStartToggle} from "./appliance-settings-detail.js";
import {applicationType, HOT_WATER, renderApplication, SPACE_HEATING, validApplication} from "./thermal-applications.js";
import {renderBoilerEditor, renderBoilerSummary, validBoiler} from "./thermal-boiler-settings.js";
import {bufferDefaults, renderBuffer} from "./thermal-buffer-settings.js";

const base = document.querySelector('meta[name="oep-api-base"]').content;
const find = id => document.getElementById(id);
let token = "", current = null, energySources, draft = {stores: []}, savedVersion = null;
onBrowserSignOut(() => { token = ""; });
const api = applianceSettingsApi(base, () => token);
let selectedId = null, editOriginId = null, editing = false, conflict = false, requestGeneration = 0;
bindSettingsActions();
const saveState = new SaveBar({form: "thermal-settings", bar: "thermal-save-bar", save: "save-thermal", discard: "cancel-thermal", status: "thermal-save-state", read: () => draft, canSave: () => editing && !conflict && validDraft(), canDiscard: () => editing});
find("cancel-thermal").textContent = message("Cancel");

/** Locate the selected editor in the full retained configuration draft. */
function selected() { return [...draft.stores, ...(draft.applications || [])].find(store => store.id === selectedId); }
/** Derive names from Home Assistant instead of introducing another editable identity. */
function displayName(store) {
    if (store.kind) return current?.catalogue?.areas?.find(area => area.id === store.area_id)?.name || store.name || message("New thermal application");
    return current?.devices?.find(device => device.id === store.id)?.name || current?.energy_consumers?.find(source => source.entity_id === store.energy_entity)?.name || message("New electric boiler");
}

/** Check every retained store, including drafts outside the selected editor. The server validates authoritatively. */
function validDraft() {
    if (!(draft.applications || []).every(validApplication)) return false;
    return draft.stores.every(validBoiler);
}

/** Keep edit mode and the shared save state synchronized after rendering or an asynchronous operation. */
function syncEditor() {
    const store = selected();
    syncEditorControls(store);
    syncEditorMode(store);
    saveState.update();
}

function syncEditorControls(store) {
    const editingEnabled = editing && !saveState.busy;
    const selectionDisabled = saveState.busy || editing || !store;
    find("thermal-editor").classList.toggle("settings-readonly", !editing);
    for (const control of document.querySelectorAll("#thermal-editor :is(input, select, button), #add-thermal-source")) {
        control.disabled = !editingEnabled || "requiresArea" in control.dataset;
    }
    for (const id of ["thermal-store-select", "edit-thermal"]) find(id).disabled = selectionDisabled;
    for (const id of ["add-thermal-application", "refresh-thermal", "refresh-thermal-evidence"]) {
        find(id).disabled = saveState.busy;
    }
}

function syncEditorMode(store) {
    find("thermal-editor").hidden = !editing;
    find("thermal-summary").hidden = editing;
    const description = find("thermal-description");
    description.textContent = message(editing
        ? "Edit this appliance's configuration. Changes are applied only after Save."
        : "Saved configuration. Choose Edit settings to make changes.");
    description.hidden = Boolean(store?.kind);
    for (const id of ["save-thermal", "cancel-thermal"]) find(id).hidden = !editing;
    for (const id of ["edit-thermal", "add-thermal-application", "thermal-more"]) find(id).hidden = editing;
}
/** Refresh choices without replacing a selection still present in the draft. */
function refreshStoreSelector() {
    const selector = find("thermal-store-select"); selector.replaceChildren();
    const entries = [...draft.stores, ...(draft.applications || [])];
    for (const store of entries) {
        selector.add(new Option(store.kind ? displayName(store) + ": " + applicationType(store) : displayName(store), store.id));
    }
    if (!selected()) selectedId = entries[0]?.id || null;
    selector.value = selectedId || "";
}

/** Show a selected store without discarding edits made to any other store. */
function renderEditor() {
    const profileOpen = find("thermal-demand-profile")?.open ?? false;
    refreshStoreSelector();
    const store = selected(), editor = find("thermal-editor"); editor.replaceChildren();
    find("add-thermal-source")?.remove();
    find("thermal-empty").hidden = Boolean(store); find("thermal-detail").hidden = !store;
    if (!store) { syncEditor(); return; }
    find("thermal-title").textContent = displayName(store);
    find("thermal-type").textContent = store.kind ? applicationType(store) : message("Electric boiler");
    find("thermal-boiler-context").hidden = Boolean(store.kind);
    find("thermal-detail").classList.toggle("thermal-application-layout", Boolean(store.kind));
    if (store.kind) renderApplicationSettings(editor, store);
    else renderBoilerSettings(editor, store, profileOpen);
    syncEditor();
}

/** Render a thermal application and its optional physical buffer in the current draft. */
function renderApplicationSettings(editor, store) {
    renderApplication({app: store, current, draft, editor, summary: find("thermal-summary"),
        dialog: find("thermal-heat-source-dialog"), sourceActions: find("thermal-source-actions"), editing,
        rerender: () => retainInputs(renderEditor), changed: () => saveState.update()});
    if (store.buffer) renderBuffer(editor, store, current.catalogue || {}, () => saveState.update(), renderEditor, async () => { await refreshSources(); return current?.catalogue?.entities || []; });
    if (current.island_mode_configured && store.sources.some(source => source.allow_scheduling)) {
        appendIslandStartToggle(editor, store, () => saveState.update());
    }
}

/** Render the boiler's physical settings and its island start permission. */
function renderBoilerSettings(editor, store, profileOpen) {
    renderBoilerEditor(editor, store, profileOpen, {
        current,
        energySources,
        editing,
        changed: () => saveState.update(),
        rerender: () => retainInputs(renderEditor),
        sync: syncEditor,
        refresh: async () => { await refreshSources(); return current?.catalogue?.entities || []; },
    });
    if (current.island_mode_configured) appendIslandStartToggle(editor, store, () => saveState.update());
    renderSummary(store);
}

/** Project saved settings and the retained request independently of unsaved inputs. */
function renderSummary(store) {
    const saved = current.configuration.stores.find(row => row.id === store.id);
    renderBoilerSummary(store, saved, find("thermal-summary"), find("thermal-request-summary"));
}

/** Load settings only on explicit transitions. Background evidence never replaces an edited draft. */
async function load(selection = selectedId) {
    const generation = ++requestGeneration;
    const results = await Promise.allSettled([api("v1/thermal"), api("v1/consumers")]);
    if (generation !== requestGeneration) return false;
    const failed = results.find(result => result.status === "rejected");
    if (failed) throw failed.reason;
    const [data, consumers] = results.map(result => result.value);
    energySources = consumers; data.energy_consumers = consumers.options;
    current = data; useHomeAssistantTimezone(data.timezone || data.catalogue?.timezone);
    draft = structuredClone(data.configuration || {stores: []}); savedVersion = data.configuration_version; selectedId = selection;
    editing = false; conflict = false; find("connect").hidden = true; find("thermal-settings").hidden = false; find("status").textContent = message(data.issue || "");
    renderEditor(); saveState.loaded(); syncEditor(); return true;
}

/** Admit newer evidence while leaving all configuration inputs and their saved revision intact. */
function applyRefreshedEvidence(data) {
    current = data;
    useHomeAssistantTimezone(data.timezone || data.catalogue?.timezone);
    conflict = data.configuration_version !== savedVersion;
    renderRefreshedEvidence(selected());
    find("status").textContent = message(data.issue || "");
    const warning = conflict
        ? message("Thermal settings changed elsewhere. Cancel and reload before editing or saving.")
        : undefined;
    saveState.update(warning);
}

/** Keep current evidence refreshes subordinate to an explicit settings reload or save. */
async function refreshEvidence() {
    if (!current || saveState.busy) return;
    const generation = requestGeneration;
    try {
        const data = await api("v1/thermal");
        if (generation !== requestGeneration || saveState.busy) return;
        applyRefreshedEvidence(data);
    } catch (error) {
        find("status").textContent = message(error.message);
    }
}

function renderRefreshedEvidence(store) {
    if (!store) return;
    if (!store.kind) renderSummary(store);
    else if (!editing) renderEditor();
}

find("thermal-store-select").onchange = event => { selectedId = event.target.value; renderEditor(); };
const refreshSources = sourceRefresh(api, "thermal", find("refresh-thermal-sources"), find("status"), async (catalogue, signal) => {
    const opening = current;
    if (saveState.busy || !opening) return;
    const consumers = await api("v1/consumers", undefined, signal);
    if (saveState.busy || current !== opening) return;
    energySources = consumers; current.energy_consumers = consumers.options;
    current.catalogue = catalogue;
    refreshSensorEditor(find("thermal-settings"), catalogue.entities, () => {
        if (!saveState.busy && current === opening) {
            retainInputs(renderEditor);
            saveState.update();
        }
    });
});
find("refresh-thermal-sources").onclick = () => { if (!saveState.busy) return refreshSources(); };
find("edit-thermal").onclick = () => { editOriginId = selectedId; editing = true; renderEditor(); refreshSources(); };
const applicationDialog = find("thermal-application-dialog");
const applicationKind = find("thermal-application-kind"), bufferOwner = find("thermal-buffer-owner");
applicationKind.onchange = () => {
    const isBuffer = applicationKind.value === "space_heating_buffer";
    bufferOwner.closest("label").hidden = !isBuffer;
    bufferOwner.required = isBuffer;
};
find("add-thermal-application").onclick = () => {
    if (editing || saveState.busy) return;
    const options = (draft.applications || []).filter(app =>
        app.kind === SPACE_HEATING && !app.buffer && app.sources.length === 1);
    bufferOwner.replaceChildren(new Option(message("Choose a space heating application"), ""),
        ...options.map(app => new Option(displayName(app), app.id)));
    applicationKind.onchange();
    applicationDialog.showModal();
};
find("close-thermal-application").onclick = () => applicationDialog.close();
function addBufferApplication() {
    const owner = (draft.applications || []).find(app =>
        app.id === bufferOwner.value && app.kind === SPACE_HEATING && !app.buffer);
    if (!owner) return;
    editOriginId = selectedId;
    owner.buffer = bufferDefaults();
    selectedId = owner.id;
    editing = true;
    applicationDialog.close();
    renderEditor();
    find("thermal-editor").querySelector('[data-field="buffer-temperature"]')?.focus();
    refreshSources();
}

function addStandardApplication(kind) {
    if (![SPACE_HEATING, HOT_WATER].includes(kind)) return;
    const application = {id: identity(), kind, name: "", area_id: null, climate_entity: null, maximum_preheat_c: null, sources: []};
    editOriginId = selectedId;
    (draft.applications ??= []).push(application);
    selectedId = application.id;
    editing = true;
    applicationDialog.close();
    renderEditor();
    find("thermal-editor").querySelector("select, input")?.focus();
    refreshSources();
}

find("thermal-application-form").onsubmit = event => {
    event.preventDefault();
    if (editing || saveState.busy) return;
    const kind = find("thermal-application-kind").value;
    if (kind === "space_heating_buffer") return addBufferApplication();
    if (kind === "electric_boiler") {
        applicationDialog.close();
        return addElectricBoiler();
    }
    addStandardApplication(kind);
};
/** Refresh Energy choices with the editor temporarily busy. */
async function loadBoilerChoices() {
    saveState.begin(message("Loading Home Assistant Energy devices…"));
    syncEditor();
    try {
        energySources = await api("v1/consumers");
        current.energy_consumers = energySources.options;
        return true;
    } catch (error) {
        find("status").textContent = message(error.message);
        return false;
    } finally {
        saveState.end();
        syncEditor();
    }
}

/** Accept an Energy choice only while its opening configuration still owns the editor. */
function admitBoilerChoice(choice, opening) {
    if (!choice) return null;
    if (current !== opening || editing || saveState.busy) return null;
    return unassignedBoilerSource(choice.entity_id);
}

/** Recheck the latest Energy snapshot after the modal closes. */
async function addElectricBoiler() {
    if (saveState.busy || editing || saveState.dirty) return;
    const opening = current;
    if (!await loadBoilerChoices() || current !== opening || editing) return;
    find("add-thermal-application").focus();
    const chosen = await pickEnergySource(find("source-dialog"), energySources, message("Add electric boiler"));
    const source = admitBoilerChoice(chosen, opening);
    if (source) startBoilerDraft(source);
}

function unassignedBoilerSource(entityId) {
    const source = energySources.options.find(option => option.entity_id === entityId);
    if (source && !assignedEnergySources(energySources).has(source.entity_id)) return source;
    find("status").textContent = message("The selected Energy device is no longer available. Refresh Home Assistant sources and choose an available device.");
    return null;
}

function startBoilerDraft(source) {
    const store = {id: identity(), energy_entity: source.entity_id, temperature_entity: "", power_entity: source.power_entity || "", volume_litres: null, minimum_c: null, maximum_c: null, ambient_c: null, loss_w_per_c: null, heater_w: null, draw_profile_kwh: Array(24).fill(0), enabled: false};
    editOriginId = selectedId; draft.stores.push(store); selectedId = store.id; editing = true; renderEditor(); saveState.update(); refreshSources();
}
find("thermal-settings").onsubmit = async event => {
    event.preventDefault();
    if (saveState.busy || !editing || conflict) return;
    if (!validDraft()) return;
    ++requestGeneration; saveState.begin(); syncEditor();
    try { await api("v1/thermal/configuration", {configuration: draft, expected_version: savedVersion}); await load(); }
    catch (error) { find("status").textContent = message(error.message); saveState.update(message("{0} If the response was interrupted, settings may have been saved. Reload before retrying.", error.message)); }
    finally { saveState.end(); syncEditor(); }
};
find("cancel-thermal").onclick = () => saveState.refresh(() => load(editOriginId), {discard: true}).finally(syncEditor);
find("refresh-thermal").onclick = () => { find("thermal-more").open = false; return saveState.refresh(load).finally(syncEditor); };
/** Permit a confirmed removal only for the same draft and selected settings row. */
function ownsThermalRemoval(opening) {
    if (saveState.busy || editing || conflict) return false;
    return draft === opening.draft && selectedId === opening.id && selected() === opening.store;
}

/** Stage removal in the draft. Save or cancel still owns its final effect. */
function stageThermalRemoval(store) {
    editOriginId = selectedId;
    const collection = store.kind ? "applications" : "stores";
    draft[collection] = draft[collection].filter(row => row.id !== selectedId);
    selectedId = null;
    editing = true;
    renderEditor();
    saveState.update();
}

/** Open the confirmation and recheck ownership once it resolves. */
async function removeThermal() {
    find("thermal-more").open = false;
    const store = selected();
    const opening = {draft, id: selectedId, store};
    if (saveState.busy || editing || !store) return;
    if (!await confirmThermalRemoval(store)) return;
    if (ownsThermalRemoval(opening)) stageThermalRemoval(store);
}
find("remove-thermal").onclick = removeThermal;

/** Explain what removal affects and restore focus to the selected settings menu. */
function confirmThermalRemoval(store) {
    return confirmAction({
        title: message(store.kind ? "Remove thermal application?" : "Remove electric boiler?"),
        message: message("{0} will be removed from these settings.\n\nHome Assistant sources and historical evidence are retained. Choose Save settings to apply the removal. Cancel in the editor restores the saved settings.", displayName(store)),
        confirmLabel: message(store.kind ? "Remove application" : "Remove boiler"),
        returnFocus: find("thermal-more").querySelector("summary"),
    });
}

find("refresh-thermal-evidence").onclick = refreshEvidence;
find("connect").onsubmit = async event => { event.preventDefault(); token = find("token").value; try { await load(); } catch (error) { find("status").textContent = message(error.message); } };
fetch(base + "setup/session", {redirect: "error", cache: "no-store"}).then(response => response.json()).then(session => { useHomeAssistantTimezone(session.timezone); if (session.ingress || session.authenticated) return load(); }).catch(error => { find("status").textContent = message(error.message); });

