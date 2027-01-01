import {BROWSER_SIGN_IN_EVENT, onBrowserSignOut} from "./browser-session-events.js";
import {addBatteryPowerSchedule, batteryPowerSchedule, batterySection} from "./battery-power-schedule.js";
import {addPowerStages, batterySocLimits, inverterStages, openLinkedPowerStages, revealStageInput, setInverterChargeAvailable, sharedSolarStagesRow} from "./installation-power-stages.js";
import {inverterConnectionSelect, inverterRenameButton} from "./installation-inverter-names.js";
import {money, when, percentage, percentageInput, inputNumber, useHomeAssistantTimezone, sourceName, localDate, localInstant, currencySymbol} from "./display.js";
import {guardNavigation, SaveBar} from "./save-bar.js";
import {sessionResponse} from "./settings-actions.js";
import {renderConnectionCheck} from "./connection-check.js";
import {inferredPhases, phaseOptions, DEFAULT_PHASE_VOLTAGE_V, SINGLE_PHASE_COUNT} from "./grid-phases.js";
import {InstallationLayout} from "./installation-layout.js";
import {PriceSourceSettings} from "./price-sources.js";
import {appendOptions, installationField, installationSensorField, matchesSensor, setupSensorChoices} from "./setup-fields.js";
import {fieldBlocker, readSetupBlocker} from "./setup-blockers.js";
import {SOURCE_WAIT_MS, fetchSourceChoice, sourceRefresh} from "./source-refresh.js";
import {azimuthLabel, DIRECTION_CHOICES, editableSolarPanels, solarGeometryForSave} from "./solar-geometry.js";
import {showEnergySetupHelp} from "./energy-setup.js";
import {message as translate} from "./app-language.js";
// The browser collects settings. Domain validation, storage and planning stay in the app.
const $ = (id) => document.getElementById(id);
const ISLAND_CANDIDATE_REUSE_MS = 60000;
const MAX_PANEL_NAME_LENGTH = 200;
const DEFAULT_CALIBRATION_INTERVAL_DAYS = 14;
const DEFAULT_CALIBRATION_HOLD_HOURS = 3;
const PAIRING_STATUS_TIMEOUT_MILLISECONDS = 5000;
const MAX_INVERTER_ID_LENGTH = 128;
let token = "", ingressSession = false, sessionAuthenticated = false,
    config,
    islandSensorTrigger = null,
    islandCandidates = null,
    islandCandidatesLoadedAt = 0,
    islandLoadVersion = 0,
    step = 0,
    wizardAdvanceGeneration = 0,
    busy = false,
    discoveryTimer;
onBrowserSignOut(() => {
    token = "";
    sessionAuthenticated = false;
    ++configurationGeneration;
    ++strategyRequestVersion;
    clearTimeout(discoveryTimer);
    clearTimeout(strategyRetryTimer);
});
const visitedWizardSteps = new Set();
const strategyControlIds = ["strategy", "strategy-absolute", "strategy-relative", "strategy-budget"];
const setRelativeTolerance = percentageInput($("strategy-relative"), "");
let requestedStrategy = null, installationBaseline = null, installationReady = false;
let strategyRequestVersion = 0;
let strategyNeedsReload = false;
let strategyPendingRequest = null;
let configurationGeneration = 0;
let pendingSolarSources = [];
let inverterNames = new Map();
const generatedSolarNames = new Set();
const MAX_SAVED_INVERTER_NAMES = 150;
/** Capture only persisted installation fields, including values hidden by display formatting. */
function installationControlValues(controls) {
    return [...controls]
        .filter(isInstallationControl)
        .map(control => [
            control.id || control.name || control.dataset.field || "",
            control.type,
            control.type === "checkbox" ? control.checked : control.dataset.originalPanelName ?? control.dataset.precisePercentage ?? control.value,
        ]);
}

/** The staged JSON fields own persistence even while a popup moves in the form. */
function isInstallationControl(control) {
    return ["INPUT", "SELECT", "TEXTAREA"].includes(control.tagName)
        && !control.matches("[data-strategy-setting],[data-view-control],[data-stage-view-input]");
}

/** Include provider provenance even when the visible geometry has not changed. */
function solarImportValues(source) {
    const imports = (source.ha_imports || []).map(provider => [
        provider.adapter, provider.entry_id, provider.inverter_limit_w ?? null,
        provider.panels.map(panel => [panel.panel_id, panel.capacity_w, panel.azimuth, panel.tilt, panel.name || ""]),
    ]);
    return [source.entity_id, imports];
}

/** Resolve user-facing names independently from the electrical identity. */
function inverterName(id, fallback = id) {
    return inverterNames.get(id) || fallback;
}

/** Publish a staged presentation change through the usual Installation SaveBar. */
function renameInverter(id, name) {
    ++configurationGeneration;
    inverterNames.set(id, name);
    generatedSolarNames.delete(id);
    refreshSolarInverterChoices();
    refreshHybridConnections();
    saveState.update();
    layout.sync();
}

const installationValues = () => [
    installationControlValues($("wizard").elements),
    solarRows.map(editor => solarImportValues(editor.old)),
    [...inverterNames].sort(([a],[b]) => a.localeCompare(b)),
    [...generatedSolarNames].sort(),
];
/** Imported Energy members need confirmation even when their prefilled controls have not changed. */
const installationDirty = () => installationReady && (pendingSolarSources.length > 0 || JSON.stringify(installationValues()) !== installationBaseline);
// Keep category snapshots precise so pending navigation consent cannot discard a newer draft.
const saveState = new SaveBar({form: "wizard", bar: "installation-save-bar", save: "save", discard: "discard-installation", status: "installation-save-state", canSave: () => step === 5 ? priceSettings.dirty : step === 4 ? hasEditedStrategy() : !layout.wizard || step === 3, read: () => [
    ...(installationDirty() ? [["installation", installationValues(), pendingSolarSources]] : []),
    ...(hasEditedStrategy() ? [["strategy", strategyValues()]] : []),
    ...(priceSettings.dirty ? [["price-sources", priceSettings.values]] : []),
]});
const layout = new InstallationLayout(saveState, value => { if (!busy) showStep(value); }, () => inverterNames, navigateWizard);
$("allow-feed-in").addEventListener("change", () => {
    const limit = $("export");
    if ($("allow-feed-in").checked) limit.value = limit.dataset.previousLimit || "";
    else { limit.dataset.previousLimit = limit.value; limit.value = "0"; }
});
for (const id of ["connection-phases", "connection-fuse"]) {
    $(id).addEventListener("change", updateConnectionPhases);
}
$("edit-installation").addEventListener("click", () => { ++configurationGeneration; });
for (const type of ["input", "change"]) $("wizard").addEventListener(type, event => {
    if (!event.target.hasAttribute("data-view-control")) ++configurationGeneration;
});
const priceSettings = new PriceSourceSettings(() => { saveState.update(); layout.sync(); });
const help = {
    phase: "The battery follows its inverter. With no phase assignment, only the total grid limit applies.",
    calibration_enabled: "Periodically reach 100.0% and hold without active discharge. Up to 2.0 percentage points of natural absorption drift is allowed. Your Home Assistant automation must execute the battery commands.",
    calibration_interval_days: "Choose an interval from 1 to 180 days. The default is 14 days. The first due date follows this interval after enabling. Later dates are based on the last measured completion.",
    calibration_hold_hours: "Continuous hours after a measured 100.0%. Discharge, a fall below 98.0% or a measurement gap longer than five minutes restarts the hold.",
    energy_entity: "Cumulative energy leaving the battery. Managed read-only in Home Assistant Settings > Dashboards > Energy.",
    charge_energy_entity: "Cumulative energy entering the battery. Managed read-only in Home Assistant Settings > Dashboards > Energy.",
    entity_id:
        "Select the cumulative AC solar production meter. Battery discharge must not be included.",
    capacity:
        "Total panel nameplate capacity in kWp. Ten 400 W panels are 4 kWp.",
    orientation:
        "Choose the main panel direction. East-west means panels split across those directions.",
    rating: "Maximum AC power in kW from the inverter specification. A hybrid shares this limit between solar and battery.",
    efficiency:
        "Conversion efficiency as a fraction: 0.96 means 96.0%. Retain the default unless you know a better value.",
    hybrid: "Solar and battery share this inverter and can exchange energy directly through DC.",
    can_curtail:
        "Allow proposed solar on/off commands. Your HA automation must implement them.",
    learning_start:
        "Optional. Choose a date after replacing panels, changing the meter or another fundamental installation change. Uses midnight in Home Assistant time. Older history is kept but does not train or validate this source.",
    curtailment_entity_id:
        "Optional. Select a Home Assistant sensor that reports whether this solar group was switched off. The sensor is on when the group is switched off and off when it is allowed to produce.",
    soc_entity:
        "Battery state of charge in percent. Managed read-only in Home Assistant Energy.",
    power_entity:
        "Normalized battery power from Home Assistant Energy: discharge positive, charging negative. Change the source/direction there.",
    can_follow_grid: "Allow this battery or its inverter to follow the connection-level zero-grid command. Home Assistant automations configure the physical controller. Otherwise the planner publishes fixed power only.",
    power_inverted:
        "Home Assistant Energy normalizes the power direction. No additional inversion is applied.",
    capacity_kwh:
        "Usable battery energy in kWh from Home Assistant Energy. Read-only here. Not current stored energy or inverter power.",
    charge: "Maximum permitted charging power at the battery terminal, in kW.",
    charge_efficiency_percent: "This is the share of DC terminal energy stored in the battery.",
    discharge_efficiency_percent: "This is the share of stored energy supplied at the battery DC terminals.",
    discharge:
        "Maximum permitted discharging power at the battery terminal, in kW.",
    connection:
        "Choose its own AC inverter or the named shared hybrid. This determines losses and shared limits.",
    minimum_soc:
        "Hard planning reserve in percent. Physical battery protection remains local.",
    maximum_soc:
        "Highest charge level in percent that planning may charge to. Periodic calibration may still charge to 100%. Physical battery protection remains local.",
    recover_reserve:
        "When measured energy is below the minimum, restore it as early as the planning intervals and physical limits allow and continue to 2.0 percentage points above the minimum, capped by the configured maximum, before optimizing costs. When off, the strategy chooses when to charge. Further discharge below reserve is always forbidden.",
    wear_cost_per_kwh:
        "Wear cost in your contract currency per kWh discharged from internal battery storage. Cell losses are included. Charging is not charged again. Zero excludes wear cost.",
};
const solarRows = [],
    batteryRows = [];
const status = (text) => {
    const display = translate(text);
    $("status").textContent = display;
    $("status").hidden = installationReady;
    if (installationReady) saveState.update(display);
};
const identity = (prefix) =>
    `${prefix}_${Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16)).join("")}`;
const requestFailureMessages = new Map([
    ["/v1/pairing/approve", "Could not pair with Home Assistant. Try again."],
    ["/v1/pairing/reset", "Could not remove the Home Assistant pairing. Try again."],
    ["/v1/setup?refresh=1", "Could not refresh installation settings. Try again."],
]);

/** Select owned recovery text for unstructured or unrecognized responses. */
function installationRequestErrorMessage(path, status) {
    if (status === 401) return "The installation token was rejected.";
    if (status === 409) return "Settings changed on the server. Reload before saving again.";
    if (path === "/v1/setup/preview" || path === "/v1/setup") {
        return "Open Energy Planner could not check the installation. Keep your edits and retry. If it fails again, check the Open Energy Planner App log.";
    }
    return requestFailureMessages.get(path) ?? "The installation request failed. Try again.";
}

async function api(path, method = "GET", body, signal) {
    const response = await fetch(document.querySelector('meta[name="oep-api-base"]').content + path.replace(/^\//, ""), {
        method,
        headers: {
            Authorization: `Bearer ${token}`,
            "Content-Type": "application/json",
        },
        body: body === undefined ? undefined : JSON.stringify(body),
        redirect: "error",
        signal,
    }).catch(error => { throw installationTransportError(error, path, method); });
    if (!response.ok) throw await installationRequestFailure(response, path, method, signal);
    const value = await response.json().catch(error => { throw installationTransportError(error, path, method); });
    signal?.throwIfAborted();
    return value;
}
/** Adapt the setup API to source chooser paths with an optional request body. */
function sourceChoiceApi(path, body, signal) {
    return api(path, body === undefined ? "GET" : "POST", body, signal);
}
/** Recognize the write whose response confirms persistence of the setup draft. */
function isInstallationSave(path, method) {
    return path === "/v1/setup" && method === "PUT";
}

/** Give the operator a recovery step when the server may have committed the write. */
function unconfirmedInstallationSave() {
    return new Error("Open Energy Planner could not confirm what was saved. Open Installation in another tab to check the saved settings before retrying.");
}

/** Distinguish an uncertain setup write from a failed read or preview. */
function installationTransportError(error, path, method) {
    return isInstallationSave(path, method)
        ? unconfirmedInstallationSave()
        : error;
}

/** Convert a failed HTTP response into bounded installation recovery feedback. */
async function installationRequestFailure(response, path, method, signal) {
    if (signal) return new Error("Home Assistant source request failed.");
    const isSave = isInstallationSave(path, method);
    if (isSave && response.status >= 500) return unconfirmedInstallationSave();
    const blocker = isSave || path === "/v1/setup/preview" ? await readSetupBlocker(response) : null;
    const message = blocker?.message ?? installationRequestErrorMessage(path, response.status);
    return Object.assign(new Error(message), {status: response.status, blocker});
}

/** Build one physical draft field with the current matching Home Assistant choices. */
function field(parent, title, key, value, options = {}) {
    if (options.list) options.choices = sensorChoices(options.list, value, options.assigned);
    const detected = options.managed && options.choices && !options.list
        || options.list && value && sensorChoices(options.list, undefined, options.assigned).some(([id]) => id === value);
    return installationField(parent, {
        title: translate(title), key, value, options, detected, help: translate(help[key] || ""), helpId: identity("help"),
    });
}

/** Build a phase field within the existing inverter editor. */
function addInverterPhase(settings, phase) {
    return field(settings, "Inverter phase", "phase", phase || "", {
        choices: phaseOptions($("connection-phases").value === String(SINGLE_PHASE_COUNT)),
    });
}

/** Rebuild inverter options after a connection type changes without silently saving invalid wiring. */
function updateInverterPhaseOptions() {
    for (const control of document.querySelectorAll('[data-key="phase"]')) {
        const previous = control.value;
        const choices = phaseOptions($("connection-phases").value === String(SINGLE_PHASE_COUNT));
        control.replaceChildren();
        appendOptions(control, choices);
        control.value = choices.some(([value]) => value === previous) ? previous : "";
    }
}

/** Suggest total import from the fuse while keeping the total field independently editable. */
function updateConnectionPhases(event) {
    const count = Number($("connection-phases").value);
    const fuse = Number($("connection-fuse").value);
    if (count && fuse > 0) {
        const voltage = config.phase_voltage_v || DEFAULT_PHASE_VOLTAGE_V;
        $("import").value = String(count * voltage * fuse / 1000);
    }
    if (event.target.id === "connection-phases") updateInverterPhaseOptions();
}

/** Resolve current Home Assistant choices for one field role. */
function sensorChoices(kind, selected, assigned) {
    return setupSensorChoices(config.catalogue.data?.entities || [], kind, selected, assigned);
}

function row(container, collection, title, old = {}) {
    const node = document.createElement("fieldset"),
        legend = document.createElement("legend");
    legend.textContent = translate(title);
    node.append(legend);
    const item = { node, old };
    collection.push(item);
    $(container).append(node);
    return node;
}
/** Read only complete, adapter-normalized metadata for this exact Energy production meter. */
function solarSuggestion(entity) {
    return config.catalogue.data.suggestions.solar_configurations?.find(item => item.entity_id === entity && item.issue === null);
}
/** Seed a new source from complete HA geometry before its physical converter is confirmed. */
function suggestedSolarSource(entity_id) {
    const suggestion = solarSuggestion(entity_id);
    if (!suggestion) return {entity_id};
    const panels = structuredClone(suggestion.providers.flatMap(provider => provider.panels));
    return {entity_id, panels, capacity_w: panels.reduce((total, panel) => total + panel.capacity_w, 0), orientation: "south", ha_imports: structuredClone(suggestion.providers)};
}
/** Insert one exact plane without deriving any values from its display name. */
function addSolarPanel(geometry, source, panel = {}) {
    const group = document.createElement("div"), heading = document.createElement("h3");
    group.className = "solar-panel";
    group.dataset.panelId = panel.panel_id || identity("panel");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", translate("Panel group {0}", geometry.querySelectorAll(".solar-panel").length + 1));
    heading.textContent = group.getAttribute("aria-label");
    group.append(heading);
    field(group, "Panel group name", "panel_name", panel.name || "");
    const name = group.querySelector('[data-key="panel_name"]');
    name.maxLength = MAX_PANEL_NAME_LENGTH;
    // Native text inputs remove CR/LF. Keep the original until an explicit name edit.
    name.dataset.originalPanelName = panel.name || "";
    /** Keep the accessible group heading synchronized with its editable display name. */
    const updateName = event => {
        if (event) delete name.dataset.originalPanelName;
        const value = name.dataset.originalPanelName ?? name.value;
        const title = value.trim() ? value : translate("Panel group {0}", [...geometry.querySelectorAll(".solar-panel")].indexOf(group) + 1);
        heading.textContent = title;
        group.setAttribute("aria-label", title);
    };
    name.addEventListener("input", updateName);
    field(group, "Panel capacity (kWp)", "panel_capacity", panel.capacity_w ? panel.capacity_w / 1000 : "", {type: "number", min: "0.001", required: true});
    field(group, "Tilt (°)", "panel_tilt", panel.tilt ?? "", {type: "number", min: "0", max: "90", required: true});
    const azimuth = field(group, "Azimuth (° clockwise from north)", "panel_azimuth", panel.azimuth ?? "", {type: "number", min: "0", max: "360", required: true});
    const direction = field(group, "Direction shortcut", "panel_direction", "", {choices: DIRECTION_CHOICES.map(([value, label]) => [value, translate(label)])});
    direction.setAttribute("data-view-control", "");
    /** A shortcut changes the exact input. Reading an arbitrary angle never rounds that input. */
    const updateDirection = () => {
        const value = azimuth.value === "" ? null : Number(azimuth.value);
        direction.value = value !== null && DIRECTION_CHOICES.some(([key]) => key === String(value % 360)) ? String(value % 360) : "";
        azimuth.closest("label").querySelector("small").textContent = localizedAzimuthLabel(value);
    };
    azimuth.addEventListener("input", updateDirection);
    direction.addEventListener("change", () => {
        if (direction.value === "") return;
        azimuth.value = direction.value;
        azimuth.dispatchEvent(new Event("input", {bubbles: true}));
    });
    updateDirection();
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "secondary";
    remove.textContent = translate("Remove panel group");
    remove.onclick = () => {
        group.remove();
        [...geometry.querySelectorAll(".solar-panel")].forEach((panelGroup, index) => {
            const input = panelGroup.querySelector('[data-key="panel_name"]');
            const name = input.dataset.originalPanelName ?? input.value;
            panelGroup.setAttribute("aria-label", name.trim() ? name : translate("Panel group {0}", index + 1));
            panelGroup.querySelector("h3").textContent = panelGroup.getAttribute("aria-label");
        });
        source.dispatchEvent(new Event("input", {bubbles: true}));
    };
    group.append(remove);
    geometry.insertBefore(group, geometry.querySelector(":scope > button"));
    updateName();
}

/** Use the same named plane editor for imported and manually configured geometry. */
function renderSolarGeometry(geometry, source, panels) {
    geometry.replaceChildren();
    const explanation = document.createElement("p");
    explanation.setAttribute("data-panel-ownership", "");
    geometry.append(explanation);
    for (const panel of panels) addSolarPanel(geometry, source, panel);
    const add = document.createElement("button");
    add.type = "button";
    add.className = "secondary";
    add.textContent = translate("Add panel group");
    add.onclick = () => {
        addSolarPanel(geometry, source);
        source.dispatchEvent(new Event("input", {bubbles: true}));
    };
    geometry.append(add);
}

/** Translate compass direction names returned by the shared geometry helper. */
function localizedAzimuthLabel(value) {
    const label = azimuthLabel(value);
    const separator = label.indexOf(": ");
    return separator === -1 ? translate(label) : label.slice(0, separator) + ": " + translate(label.slice(separator + 2));
}

/** Explain the repair for this meter using only the normalized Energy discovery result. */
function solarPanelRecovery(entity) {
    const catalogue = config.catalogue;
    const suggestions = catalogue?.data?.suggestions;
    if (catalogue?.stale || suggestions?.energy_status !== "ready") return "";
    const issue = suggestions.solar_configurations?.find(group => group.entity_id === entity)?.issue;
    if (issue === "solar_configuration_unsupported") {
        return translate("OEP cannot import panel settings in the format used by the linked forecast. Check the link in Home Assistant Energy and update or reload the integration if supported.");
    }
    if (issue === "solar_configuration_incomplete") {
        return translate("The linked forecast did not supply complete panel settings. Check the panel data and the forecast link in Home Assistant Energy.");
    }
    if (issue === "solar_configuration_ambiguous") {
        return translate("The forecast association is ambiguous. Check that each forecast entry is assigned to only one production meter in Home Assistant Energy.");
    }
    return "";
}

/** Present accepted ownership alongside the repair suggested by current discovery. */
function solarOwnershipMessage(state, capacity, recovery) {
    if (state.state === "manual_override") return translate("Manual panel settings are retained even if Home Assistant changes. Clear the override to follow Home Assistant again.");
    if (state.state === "manual_fallback") {
        return recovery
            ? recovery + " " + translate("Enter the panel groups here.")
            : translate("Manual panel settings. Home Assistant could not provide complete panel geometry. Enter the panel groups here.");
    }
    if (!state.managed) return translate("Manual panel settings. No forecast configuration is linked in Home Assistant.");
    if (state.state !== "unavailable") return translate("Managed by Home Assistant. Panel settings are followed automatically. Edit them in Home Assistant.");
    return unavailableSolarPanelMessage(capacity, recovery);
}

/** Explain what to do when automatic following cannot obtain panel settings. */
function unavailableSolarPanelMessage(capacity, recovery) {
    if (capacity) {
        return recovery
            ? recovery + " " + translate("Last accepted settings are retained. Select Use manual panel settings to edit them.")
            : translate("Home Assistant panel settings could not be refreshed. Last accepted settings are retained. Edit the source configuration in Home Assistant.");
    }
    return recovery || translate("Waiting for complete Home Assistant panel settings. No panel geometry has been assumed.");
}

/** Admit provider updates only while the unsaved draft still follows Home Assistant. */
function followsUnsavedSolarGeometry(state, followDraftGeometry, savedSource) {
    return state.state === "following" && followDraftGeometry && !savedSource;
}

/** Find complete changed provider geometry while protecting any entered manual values. */
function changedSolarProposal(state, followDraftGeometry, savedSource, source, geometry) {
    if (!followsUnsavedSolarGeometry(state, followDraftGeometry, savedSource)) return null;
    const proposal = suggestedSolarSource(source.entity_id);
    if (!proposal.panels?.length) return null;
    const currentImports = source.ha_imports || [];
    if (!currentImports.length && [...geometry.querySelectorAll("[data-key]")].some(control => control.value !== "")) return null;
    return JSON.stringify(currentImports) === JSON.stringify(proposal.ha_imports) ? null : proposal;
}

/** Release an unsaved provider association while retaining its visible planes and any manual edits. */
function releaseDraftPanelOwnership(state, editor, savedSource, followDraftGeometry) {
    const imported = editor.old.ha_imports?.length;
    if (!savedSource && imported) editor.old = {...editor.old, ha_imports: []};
    return state.state === "manual_fallback" && !imported && followDraftGeometry;
}

/** Preserve explicit stored or imported planes and leave unreadable new geometry blank. */
function initialSolarGeometry(source, requiresExplicitGeometry) {
    if (requiresExplicitGeometry && !source.capacity_w && !source.panels?.length) {
        return [{capacity_w: null, azimuth: null, tilt: null}];
    }
    return editableSolarPanels(source);
}

/** Restore the complete current automatic proposal when a user explicitly clears the override. */
function restoreAutomaticGeometry(geometry, editor, state) {
    if (state.state !== "following") return;
    const proposal = suggestedSolarSource(editor.old.entity_id);
    if (!proposal.panels?.length) return;
    editor.old = {...editor.old, ...proposal};
    renderSolarGeometry(geometry, editor.node, proposal.panels);
}

/** Keep eligible, unsaved HA-owned drafts in sync without replacing manual or saved geometry. */
function bindSolarGeometryOwnership(geometry, editor, manualControl) {
    const ownership = config.panel_settings?.[editor.old.entity_id] || {managed: true, state: "unavailable"};
    const {node, old} = editor;
    let followDraftGeometry = ownership.managed || ownership.state === "manual_fallback";
    let automaticOwnership = ownership.automatic || ownership;
    renderSolarGeometry(geometry, node, initialSolarGeometry(old, followDraftGeometry || manualControl.checked));
    /** Populate unsaved HA-owned geometry on recovery without replacing manual or physical drafts. */
    editor.updateOwnership = (state, changed = false) => {
        automaticOwnership = state.automatic || state;
        if (manualControl.checked) {
            geometry.disabled = false;
            geometry.querySelector("[data-panel-ownership]").textContent = solarOwnershipMessage({state: "manual_override"}, editor.old.capacity_w);
            return;
        }
        state = automaticOwnership;
        const savedSource = config.solar?.sources.some(source => source.entity_id === editor.old.entity_id);
        if (!state.managed) followDraftGeometry = releaseDraftPanelOwnership(state, editor, savedSource, followDraftGeometry);
        const proposal = changedSolarProposal(state, followDraftGeometry, savedSource, editor.old, geometry);
        if (proposal) {
            editor.old = {...editor.old, ...proposal};
            renderSolarGeometry(geometry, node, proposal.panels);
        }
        changed ||= !savedSource && state.managed && !followDraftGeometry;
        geometry.disabled = state.managed;
        const explanation = solarOwnershipMessage(state, editor.old.capacity_w, solarPanelRecovery(editor.old.entity_id));
        geometry.querySelector("[data-panel-ownership]").textContent = changed
            ? explanation + " " + translate("Home Assistant panel settings changed. Your draft is retained. Reload saved settings before saving.")
            : explanation;
    };
    geometry.addEventListener("input", () => {
        if (!geometry.disabled) followDraftGeometry = false;
    });
    manualControl.addEventListener("change", () => {
        if (!manualControl.checked) {
            restoreAutomaticGeometry(geometry, editor, automaticOwnership);
            followDraftGeometry = true;
        }
        editor.updateOwnership(automaticOwnership);
    });
    editor.updateOwnership(ownership);
}

/** Add physical inverter settings separately from the provider-owned panel geometry. */
function addSolarInverterFields(node, inverterId, inverter) {
    const settings = document.createElement("section");
    settings.className = "solar-inverter-settings";
    const heading = document.createElement("h3");
    heading.textContent = translate("Shared inverter settings");
    const link = document.createElement("div");
    link.className = "inverter-connection-fields";
    settings.append(heading, link);
    const connection = inverterConnectionSelect(link);
    const id = document.createElement("input");
    id.type = "hidden";
    id.dataset.key = "inverter_id";
    id.value = inverterId || identity("solar");
    settings.append(id);
    const rating = field(
        settings,
        "Inverter AC rating (kW)",
        "rating",
        inverter.ac_limit_w ? inverter.ac_limit_w / 1000 : "",
        { type: "number", min: "0.001", required: true },
    );
    const hybrid = field(
        settings,
        "Hybrid inverter with battery connection",
        "hybrid",
        inverter.hybrid,
        { type: "checkbox" },
    );
    const phase = addInverterPhase(settings, inverter.phase);
    phase.addEventListener("change", () => synchronizeInverterPhase(id.value.trim(), phase.value));
    const adoptCurve = bindSolarInverterCurve(settings, rating, inverter);
    const launcher = sharedStageButton("Edit conversion stages");
    launcher.onclick = () => {
        const owner = sharedSolarStagesRow(node, solarRows.map(item => item.node));
        openLinkedPowerStages(owner.querySelector("[data-inverter-stages]"), launcher);
    };
    const stages = document.createElement("div");
    stages.className = "installation-inverter-action";
    const stageLabel = document.createElement("span");
    stageLabel.textContent = translate("Conversion stages");
    stages.append(stageLabel, launcher);
    settings.append(stages);
    inverterRenameButton(link, () => connection.selectedOptions[0]?.textContent || "",
        label => renameInverter(id.value.trim(), label));
    node.append(settings);
    connection.addEventListener("change", () => selectSolarInverter(node, connection.value));
    node.dataset.originalInverterId = id.value;
    node.dataset.curveInverterId = id.value;
    /** Adopt the saved template for a clean row joining another existing inverter. */
    function syncConnection() {
        const selected = id.value.trim();
        if (selected) rememberSolarInverterName(selected, node);
        const saved = config.solar?.inverters.find(record =>
            record.inverter_id === selected && record.hybrid === hybrid.checked);
        if (adoptCurve(saved ?? inverter)) {
            node.dataset.curveInverterId = saved ? selected : node.dataset.originalInverterId;
        }
        syncSolarInverterEditors();
    }
    id.addEventListener("input", syncConnection);
    hybrid.addEventListener("change", syncConnection);
    syncSolarInverterEditors();
    return settings;
}

/** Keep a shared inverter's phase when a different source becomes its editor owner. */
function synchronizeInverterPhase(inverterId, value) {
    for (const {node} of solarRows) {
        if (node.querySelector('[data-key="inverter_id"]').value.trim() === inverterId) {
            node.querySelector('[data-key="phase"]').value = value;
        }
    }
}

/** Bind a PV source to an existing inverter using its type and rating, or start a new one. */
function selectSolarInverter(node, id) {
    const rows = solarRows.map(editor => editor.node);
    const fieldFor = (row, key) => row.querySelector(`[data-key="${key}"]`);
    const source = rows.find(row => fieldFor(row, "inverter_id").value.trim() === id);
    const rating = fieldFor(node, "rating");
    if (source && source !== node) {
        rating.value = fieldFor(source, "rating").value;
        fieldFor(node, "hybrid").checked = fieldFor(source, "hybrid").checked;
        fieldFor(node, "phase").value = fieldFor(source, "phase").value;
    }
    const identityField = fieldFor(node, "inverter_id");
    identityField.value = id || identity("solar");
    rememberSolarInverterName(identityField.value, node);
    identityField.dispatchEvent(new Event("input", {bubbles:true}));
    rating.dispatchEvent(new Event("input", {bubbles:true}));
}

/** Keep compatible source rows selectable by inverter name while using IDs for the link. */
function refreshSolarInverterChoices() {
    const rows = solarRows.map(editor => editor.node);
    const choices = new Map();
    for (const row of rows) {
        const id = row.querySelector('[data-key="inverter_id"]').value.trim();
        if (id && !choices.has(id)) choices.set(id, inverterName(id));
    }
    for (const row of rows) {
        const picker = row.querySelector("[data-inverter-connection]");
        picker.replaceChildren();
        appendOptions(picker, [...choices, ["", translate("Use a separate inverter")]]);
        picker.value = row.querySelector('[data-key="inverter_id"]').value.trim();
    }
}

/** Replace a clean private template when its PV joins a persisted inverter group. */
function bindSolarInverterCurve(settings, rating, record) {
    let controller = new AbortController();
    let panel = createPanel();
    /** Keep rating input bound to only the currently active conversion controls. */
    function createPanel() {
        const signal = controller.signal;
        return addPowerStages(settings, record, "inverter", {
            limitControls:[rating], readLimit:() => watts(rating.valueAsNumber, record.ac_limit_w), signal,
        });
    }
    return next => {
        if (!next || next === record || panel.querySelector("[data-curve-edited]")) return false;
        controller.abort();
        panel.remove();
        controller = new AbortController();
        record = next;
        panel = createPanel();
        return true;
    };
}


/** Keep the hybrid curve accessible through Batteries and validate only its owning row. */
function syncSolarInverterEditors() {
    const rows = solarRows.map(({node}) => node);
    for (const row of rows) {
        const stages = row.querySelector("[data-inverter-stages]");
        setInverterChargeAvailable(stages, row.querySelector('[data-key="hybrid"]').checked);
        const owner = sharedSolarStagesRow(row, rows);
        const phase = row.querySelector('[data-key="phase"]');
        if (phase) phase.closest("label").hidden = owner !== row;
        stages.hidden = owner !== row;
        for (const control of stages.querySelectorAll(".installation-stage-summary,.installation-stage-launch")) {
            control.hidden = true;
        }
    }
    refreshSolarInverterChoices();
}

/** Compose the independent forecast preference and editable panel ownership controls. */
function addSolarPanelSettings(node, editor, old) {
    field(node, "Forecast source", "forecast_source", old.forecast_source || "automatic", {
        choices: [["automatic", translate("Automatic")], ["pvwatts", "PVWatts"], ["ha", "Home Assistant"], ["ml", translate("Machine learning")]],
    });
    const forecastHelp = document.createElement("p");
    forecastHelp.textContent = translate("Automatic uses historical forecast assessment and matched recorded comparisons. Machine learning activates only after its forecast accuracy improves enough. PVWatts remains available when evidence is insufficient. Home Assistant forecasts require a supported provider and compatible production metering.");
    node.append(forecastHelp);
    const manualControl = field(node, "Use manual panel settings", "manual_panel_settings", Boolean(old.manual_panel_settings), {type: "checkbox"});
    const geometry = document.createElement("fieldset");
    geometry.className = "solar-geometry";
    geometry.setAttribute("aria-label", translate("Panel geometry"));
    node.append(geometry);
    bindSolarGeometryOwnership(geometry, editor, manualControl);
}

/** Match the read-only production meter to its accepted Energy balance assignment. */
function solarEnergySensorChoices(entity) {
    const assigned = config.catalogue.data.suggestions.terms.find(term => term.entity_id === entity)?.entity_id;
    return sensorChoices("energy", entity, assigned).filter(([id]) => id === entity);
}

/** Build one detected PV editor with HA-owned geometry and independently editable converter settings. */
function addSolar(old = {}) {
    old = { ...old, source_id: old.source_id || config.devices.find((d) => d.kind === "solar" && d.energy_entity === old.entity_id).id };
    const inverter =
        (config.solar?.inverters || []).find(
            (i) => i.inverter_id === old.inverter_id,
        ) || {};
    const node = row("solar-rows", solarRows, "Solar source", old);
    field(node, "Production energy sensor", "entity_id", old.entity_id, {
        choices: solarEnergySensorChoices(old.entity_id),
        required: true,
    }).disabled = true;
    const editor = solarRows.at(-1);
    addSolarPanelSettings(node, editor, old);
    const inverterSettings = addSolarInverterFields(node, old.inverter_id, inverter);
    field(
        inverterSettings,
        "Allow proposed solar on/off commands",
        "can_curtail",
        old.can_curtail,
        { type: "checkbox" },
    );
    const feedbackEntities = config.catalogue?.data?.entities || [];
    const feedbackMatches = entity => matchesSensor(entity, "curtailment");
    installationSensorField(inverterSettings, {
        title: translate("Solar on/off feedback sensor"), key: "curtailment_entity_id",
        value: old.curtailment_entity_id || "", help: translate(help.curtailment_entity_id), helpId: identity("help"),
        entities: feedbackEntities, matches: feedbackMatches,
        detected: Boolean(old.curtailment_entity_id && feedbackEntities.some(entity =>
            entity.entity_id === old.curtailment_entity_id && feedbackMatches(entity))),
        allowNone: true, noneLabel: translate("No feedback sensor"),
        refresh: async () => {
            const next = await api("/v1/setup?refresh=1");
            if (next?.catalogue) config.catalogue = next.catalogue;
            return config.catalogue?.data?.entities || [];
        },
    });
    const learningStart = field(node, "Learning data from", "learning_start", old.learning_start ? localDate(old.learning_start) : "", {type: "date"});
    learningStart.closest("label").className = "solar-learning-start";
    learningStart.max = localDate();
    learningStart.addEventListener("input", () => { learningStart.max = localDate(); });
}
/** Use a meter's own name underneath the Energy Dashboard battery display name. */
function batteryMeterLabel(entity, metadata = config.catalogue?.data?.entities?.find(item => item.entity_id === entity)) {
    if (!entity) return translate("Unavailable");
    const name = metadata?.name?.trim();
    return name && name !== entity ? `${name} (${entity})` : entity;
}

/** Show battery readings and capacity from Home Assistant as read-only. */
function addBatteryReadings(node, old, capacity) {
    const reserveLabels = {
        measurement_unavailable: "Waiting for usable measurements",
        reserve_satisfied: "Reserve satisfied",
        recovery_required: "Recovery required",
        below_reserve: "Below reserve: Charging follows the strategy",
    };
    const reserveNote = document.createElement("p");
    const device = config.devices.find((d) => d.id === old.device_id);
    reserveNote.textContent = translate("Reserve status at last refresh: {0}", translate(reserveLabels[device?.reserve_status] || reserveLabels.measurement_unavailable));
    node.append(reserveNote);
    field(node, "Energy discharged from the battery", "energy_entity", old.energy_entity, {
        choices: [[old.energy_entity, batteryMeterLabel(old.energy_entity)]], required: true, managed: true,
    }).disabled = true;
    field(node, "Energy charged into the battery", "charge_energy_entity", old.charge_energy_entity, {
        choices: [[old.charge_energy_entity, batteryMeterLabel(old.charge_energy_entity)]], required: true, managed: true,
    }).disabled = true;
    const energyBattery = config.catalogue.data.suggestions.batteries.find(battery => battery.energy_entity === old.energy_entity);
    field(node, "State of charge sensor", "soc_entity", old.soc_entity, {
        list: "soc",
        assigned: energyBattery?.soc_entity,
        managed: true,
        required: true,
    }).disabled = true;
    field(
        node,
        "Actual battery power sensor",
        "power_entity",
        old.power_entity,
        { list: "power", required: true, managed: true, assigned: energyBattery?.power_entity },
    ).disabled = true;
    field(
        node,
        "Invert measured battery power",
        "power_inverted",
        old.power_inverted,
        { type: "checkbox" },
    ).disabled = true;
    field(capacity, "Usable capacity (kWh)", "capacity_kwh", old.capacity_kwh, {
        type: "number",
        min: "0.001",
        required: true,
    }).disabled = true;
}

/** Describe accepted calibration progress independently of the editable timing controls. */
function calibrationMessage(progress) {
    if (progress.status === "unavailable") {
        return translate("Calibration: Progress unavailable. Check the active database before continuing.");
    }
    const hold = progress.hold_until ? translate("Holding until {0}.", when(progress.hold_until)) : "";
    if (progress.status === "overdue") {
        return [translate("Calibration: Target passed at {0}.", when(progress.due_at)), hold, translate("Charging or valid measurements are still required.")].filter(Boolean).join(" ");
    }
    if (hold) return translate("Calibration: {0}", hold);
    const completion = progress.completed_at ? translate("Last completed {0}.", when(progress.completed_at)) : translate("No completed calibration recorded yet.");
    return translate("Calibration: Target {0}. {1}", when(progress.due_at), completion);
}

/** Bind optional calibration timing and show any accepted progress. */
function addBatteryCalibration(node, old) {
    const toggle = field(node, "Periodic battery calibration", "calibration_enabled", old.calibration_enabled ?? false, {type: "checkbox"});
    const calibrationDefaults = {
        calibration_interval_days: old.calibration_interval_days ?? DEFAULT_CALIBRATION_INTERVAL_DAYS,
        calibration_hold_hours: old.calibration_hold_hours ?? DEFAULT_CALIBRATION_HOLD_HOURS,
    };
    const calibrationFields = document.createElement("fieldset");
    calibrationFields.className = "calibration-fields";
    calibrationFields.setAttribute("aria-label", translate("Calibration timing"));
    field(calibrationFields, "Calibration interval (days)", "calibration_interval_days", calibrationDefaults.calibration_interval_days, {type: "number", min: "1", max: "180", required: true});
    calibrationFields.querySelector("input").step = "1";
    field(calibrationFields, "Calibration hold (hours)", "calibration_hold_hours", calibrationDefaults.calibration_hold_hours, {type: "number", min: "0.25", max: "24", required: true});
    const windowNote = document.createElement("p");
    windowNote.className = "installation-note";
    windowNote.textContent = translate("Planning starts 24 hours before the target. Each calculation looks 24 hours ahead.");
    node.append(calibrationFields, windowNote);
    const showCalibration = () => {
        if (!toggle.checked) {
            for (const input of calibrationFields.querySelectorAll("input")) {
                if (!input.validity.valid) input.value = calibrationDefaults[input.dataset.key];
            }
        }
        calibrationFields.hidden = calibrationFields.disabled = !toggle.checked;
        windowNote.hidden = !toggle.checked;
    };
    toggle.addEventListener("change", showCalibration);
    showCalibration();
    const progress = config.devices?.find(device => device.id === old.device_id)?.calibration;
    if (!old.calibration_enabled || !progress) return;
    const status = document.createElement("p");
    status.className = "installation-note calibration-status";
    status.setAttribute("role", "status");
    status.textContent = calibrationMessage(progress);
    node.append(status);
}

/** Add the power limits and the user-owned zero-grid capability. */
function addBatteryPowerControls(node, old) {
    const charge = field(
        node,
        "Maximum charge power (kW)",
        "charge",
        old.charge_limit_w === undefined ? "" : old.charge_limit_w / 1000,
        { type: "number", required: true },
    );
    const discharge = field(
        node,
        "Maximum discharge power (kW)",
        "discharge",
        old.discharge_limit_w === undefined ? "" : old.discharge_limit_w / 1000,
        { type: "number", required: true },
    );
    field(node, "Can follow zero grid target", "can_follow_grid", old.can_follow_grid ?? false, {
        type: "checkbox",
    });
    return {charge, discharge};
}

/** Project an existing fraction into percentage units without losing its editable precision. */
function efficiencyPercent(fraction, fallback) {
    return fraction == null ? fallback : Number((fraction * 100).toPrecision(15));
}

/** Add the manual directional efficiency settings for the battery's DC terminals. */
function addBatteryEfficiencies(node, old) {
    const options = {type: "number", min: "0.0001", max: "100", required: true};
    const charge = efficiencyPercent(old.charge_efficiency, 98);
    const discharge = efficiencyPercent(old.discharge_efficiency, 97);
    const group = document.createElement("div");
    group.className = "installation-battery-efficiencies";
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", translate("Battery efficiency"));
    percentageInput(field(group, "Charge efficiency (%)", "charge_efficiency_percent", charge, options), charge);
    percentageInput(field(group, "Discharge efficiency (%)", "discharge_efficiency_percent", discharge, options), discharge);
    node.append(group);
}

/** Derive a fallback rating from positive configured battery power. */
function defaultBatteryInverterRating(limits) {
    const powers = Object.values(limits).map(control => control.valueAsNumber).filter(power => power > 0);
    return powers.length ? Math.max(...powers) : NaN;
}

/** Keep each hybrid converter option tied to its stable inverter ID. */
function addBatteryConverterFields(node, inverterId, own, {charge, discharge}) {
    const settings = document.createElement("section");
    settings.className = "battery-inverter-settings";
    const heading = document.createElement("h3");
    heading.textContent = translate("Inverter");
    settings.append(heading);
    node.append(settings);
    const hybrids = solarRows
        .map((item) => values(item.node))
        .filter((i) => i.hybrid)
        .map((source) => [source.inverter_id, inverterName(source.inverter_id)]);
    const link = document.createElement("div");
    link.className = "inverter-connection-fields";
    settings.append(link);
    const connection = field(
        link,
        "Solar connection",
        "connection",
        own.hybrid ? inverterId : "standalone",
        {
            choices: [
                ["standalone", translate("Own inverter")],
                ...new Map(hybrids.map(([id, name]) => [id, inverterName(id, name)])).entries(),
            ],
        },
    );
    const rating = field(
        settings,
        "Own inverter AC rating (kW)",
        "rating",
        own.hybrid ? "" : own.ac_limit_w ? own.ac_limit_w / 1000 : "",
        { type: "number", min: "0.001" },
    );
    addInverterPhase(settings, own.hybrid ? "" : own.phase);
    addBatteryInverterRename(link, connection, batteryRows.at(-1).old, node.dataset.standaloneInverter);
    const battery = batteryRows.at(-1).old;
    const powerLimits = {charge, discharge};
    const readRating = () => watts(
        rating.valueAsNumber || defaultBatteryInverterRating(powerLimits), own.ac_limit_w,
    );
    addPowerStages(settings, own.hybrid ? {} : own, "inverter", {
        limitControls:[rating, charge, discharge],
        readRating,
        readLimit:direction => {
            const power = watts(powerLimits[direction].valueAsNumber, battery[direction + "_limit_w"]);
            return Number.isFinite(power) ? Math.min(readRating(), power) : readRating();
        },
    });
    const shared = addSharedBatteryEditor(settings);
    connection.addEventListener("change", () => syncBatteryConverterStages(node, connection));
    shared.onclick = () => {
        const rows = solarRows.map(({node}) => node);
        const source = rows.find(node => {
            const id = node.querySelector('[data-key="inverter_id"]').value.trim();
            return node.querySelector('[data-key="hybrid"]').checked && id === connection.value;
        });
        if (source) {
            const owner = sharedSolarStagesRow(source, rows);
            openLinkedPowerStages(owner.querySelector("[data-inverter-stages]"), shared);
        }
    };
    syncBatteryConverterStages(node, connection);
}

/** Allocate a dedicated ID that stays stable while the installation draft is open. */
function standaloneBatteryInverter(battery, inverter) {
    if (battery.inverter_id && !inverter.hybrid) return battery.inverter_id;
    const occupied = new Set([
        ...(config.installation?.inverters || []).map(saved => saved.inverter_id),
        ...(config.solar?.inverters || []).map(saved => saved.inverter_id),
        ...batteryRows.map(({node}) => node.dataset.standaloneInverter),
    ]);
    const base = `inv_${battery.device_id}`;
    let id = base.slice(0, MAX_INVERTER_ID_LENGTH);
    for (let suffix = 2; occupied.has(id); suffix++) {
        const ending = `-${suffix}`;
        id = base.slice(0, MAX_INVERTER_ID_LENGTH - ending.length) + ending;
    }
    return id;
}

/** Rename the dedicated inverter or the exact hybrid selected by this battery. */
function addBatteryInverterRename(settings, connection, battery, standalone) {
    const selected = () => connection.value === "standalone" ? standalone : connection.value;
    const display = () => {
        if (connection.value !== "standalone") return connection.selectedOptions[0]?.textContent || "";
        const meter = config.catalogue.data.entities.find(entity => entity.entity_id === battery.energy_entity);
        return inverterName(standalone, translate("{0} inverter", sourceName(meter, translate("Battery"))));
    };
    inverterRenameButton(settings, display, label => renameInverter(selected(), label));
}

/** Show where the linked battery gets its conversion settings. */
function addSharedBatteryEditor(node) {
    const panel = document.createElement("section");
    panel.className = "installation-power-stages";
    panel.dataset.sharedInverterStages = "";
    const title = document.createElement("span");
    title.textContent = translate("Shared AC/DC conversion stages");
    const note = document.createElement("p");
    note.className = "installation-note";
    note.textContent = translate("Shared by the connected PV and batteries. These stages apply only when a route crosses between AC and DC.");
    const button = sharedStageButton("Edit conversion stages");
    const description = document.createElement("div");
    description.append(title, note);
    panel.append(description, button);
    node.append(panel);
    return button;
}

/** Launch the same physical inverter's dialog from either linked card. */
function sharedStageButton(label) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = translate(label);
    button.setAttribute("aria-haspopup", "dialog");
    return button;
}

/** Only an independent inverter owns its rating and separate conversion draft. */
function syncBatteryConverterStages(node, connection) {
    const own = connection.value === "standalone";
    const rating = node.querySelector('[data-key="rating"]');
    rating.closest("label").hidden = !own;
    rating.disabled = !own;
    node.querySelector('[data-key="phase"]').closest("label").hidden = !own;
    node.querySelector("[data-inverter-stages]").hidden = !own;
    node.querySelector("[data-shared-inverter-stages]").hidden = own;
}


/** Build a battery editor with HA-owned measurements/capacity and app-owned limits. Hybrid labels retain stable converter option values. */
function addBattery(old = {}) {
    old = { ...old, device_id: old.device_id || config.devices.find((d) => d.kind === "battery" && d.energy_entity === old.energy_entity).id };
    const own =
        (config.installation?.inverters || []).find(
            (i) => i.inverter_id === old.inverter_id,
        ) || {};
    const node = row("battery-rows", batteryRows, "Battery", old);
    node.dataset.batteryId = old.device_id;
    node.dataset.standaloneInverter = standaloneBatteryInverter(old, own);
    const groups = Object.fromEntries(["measurements", "capacity", "power", "efficiency", "maintenance"].map(key => {
        const {section, body} = batterySection(key, true);
        node.append(section);
        return [key, body];
    }));
    addBatteryReadings(groups.measurements, old, groups.capacity);
    const limits = addBatteryPowerControls(groups.power, old);
    addBatteryEfficiencies(groups.efficiency, old);
    addPowerStages(groups.power, old, "battery", {
        limitControls:[limits.charge, limits.discharge],
        readLimit:direction => watts(limits[direction].valueAsNumber, old[direction + "_limit_w"]),
    });
    addBatteryPowerSchedule(groups.power, field, old.power_schedule, limits, addBatteryOverridePicker);
    addBatteryReserveAndMaintenance(groups, old);
    addBatteryConverterFields(node, old.inverter_id, own, limits);
}

/** Keep the island-mode sensor separate from the optional battery control. */
function matchesInstallationSource(entity, kind) {
    if (!matchesSensor(entity, kind)) return false;
    if (kind === "battery_override") {
        return entity.entity_id !== $("island-mode-sensor").querySelector("select")?.value;
    }
    if (kind === "island") {
        return !batteryRows.some(({node}) => node.querySelector('[data-key="schedule_enabled"]').checked
            && node.querySelector('[data-key="schedule_override"]').value === entity.entity_id);
    }
    return true;
}

/** Choose a Home Assistant on/off entity with the existing optional source picker. */
function addBatteryOverridePicker(parent, value) {
    const kind = "battery_override";
    const matches = entity => matchesInstallationSource(entity, kind);
    let entities = config.catalogue?.data?.entities || [];
    const load = () => fetchSourceChoice(sourceChoiceApi, kind, AbortSignal.timeout(SOURCE_WAIT_MS), (choices, signal) => {
        signal.throwIfAborted();
        if (!trigger.button.isConnected) return null;
        entities = Array.from(new Map([...entities, ...choices.entities].map(entity => [entity.entity_id, entity])).values());
        trigger.update(entities, matches);
        return entities;
    });
    const trigger = installationSensorField(parent, {
        title: translate("Skip time-based limits when active (optional)"),
        key: "schedule_override", value, entities, matches, allowNone: true, kind,
        noneLabel: translate("None"), helpId: identity("help"),
        help: translate("When this Home Assistant entity is on, the normal power limits apply. When it is off or unavailable, the time window applies."),
        load, refresh: load,
    });
}

/** Group battery reserve, wear and calibration without changing their saved fields. */
function addBatteryReserveAndMaintenance(groups, old) {
    field(
        groups.capacity,
        "Minimum state of charge (%)",
        "minimum_soc",
        old.minimum_soc ?? 10,
        { type: "number", max: "100", required: true },
    );
    field(
        groups.capacity,
        "Maximum state of charge (%)",
        "maximum_soc",
        old.maximum_soc ?? 100,
        { type: "number", max: "100", required: true },
    );
    field(groups.capacity, "Restore minimum reserve immediately", "recover_reserve", old.recover_reserve ?? false,
          { type: "checkbox" });
    field(
        groups.maintenance,
        "Cost per kWh (optional)",
        "wear_cost_per_kwh",
        old.wear_cost_per_kwh ?? 0,
        { type: "number", required: true },
    );
    addBatteryCalibration(groups.maintenance, old);
}
/** Show a discovered PV label without mutating its inverter's identity. */
function solarSourceName(entity, fallback = entity) {
    return sourceName(config.catalogue.data.entities.find(item => item.entity_id === entity), fallback);
}

/** Freeze a default name when a PV inverter first appears in the installation draft. */
function rememberSolarInverterName(id, row) {
    if (inverterNames.has(id)) return;
    const entity = row.querySelector('[data-key="entity_id"]').value;
    const readable = solarSourceName(entity, translate("Solar")).replace(/\(\s*sensor\.[^)]*\)/giu, "")
        .replace(/[\p{C}\p{Z}]/gu, " ").trim();
    const characters = Array.from(readable || translate("Solar"));
    const activeIds = solarRows.map(({node}) => node.querySelector('[data-key="inverter_id"]').value.trim());
    const nameKey = name => name.trim().replace(/\s+/gu, " ").toLowerCase();
    const reserved = new Set(activeIds.flatMap(activeId =>
        inverterNames.has(activeId) ? [nameKey(inverterNames.get(activeId))] : []));
    const withSuffix = suffix => characters.slice(0, 100 - suffix.length).join("").trimEnd() + suffix;
    let name = withSuffix(translate(" inverter"));
    for (let number = 2; reserved.has(nameKey(name)); number++) {
        name = withSuffix(translate(" inverter {0}", number));
    }
    inverterNames.set(id, name);
    generatedSolarNames.add(id);
}

/** Read saved definitions from exact numeric drafts rather than rounded minimum-SoC display values. */
function values(node) {
    return Object.fromEntries(
        [...node.querySelectorAll("[data-key]")].map((input) => [
            input.dataset.key,
            input.type === "checkbox"
                ? input.checked
                : input.type === "number"
                  ? (input.dataset.emptyAsNull && input.value === "" ? null : inputNumber(input))
                  : input.dataset.key === "panel_name" ? input.dataset.originalPanelName ?? input.value : input.value.trim(),
        ]),
    );
}
/** Keep retained records in their saved order and append newly discovered records. */
function savedOrder(records, saved = [], key) {
    const position = new Map(saved.map((record, index) => [record[key], index]));
    return records.sort((a, b) => (position.get(a[key]) ?? saved.length) - (position.get(b[key]) ?? saved.length));
}
/** Carry exact stored watts through the kW editor when the value is unchanged. */
function watts(kilowatts, savedWatts) {
    if (kilowatts === savedWatts / 1000) return savedWatts;
    const scaled = kilowatts * 1000;
    const rounded = Math.round(scaled);
    return Math.abs(scaled - rounded) <= Number.EPSILON * Math.abs(scaled) ? rounded : scaled;
}
/** Register an inverter or reject conflicting settings for its ID. */
function registerConverter(inverters, converter) {
    const {inverter_id} = converter;
    if (inverters.has(inverter_id) && JSON.stringify(inverters.get(inverter_id)) !== JSON.stringify(converter)) {
        const message = translate("The sources connected to this inverter have conflicting ratings or conversion settings. Use the same inverter settings for every connected source.");
        throw Object.assign(new Error(message), {blocker: {area: 1, code: "inverter_mismatch", reference: inverter_id}});
    }
    inverters.set(inverter_id, converter);
}

/** Serialize the panel controls without rounding an unchanged saved rating. */
function panelDefinitions(node, originalPanels) {
    return [...node.querySelectorAll(".solar-panel")].map(group => {
        const plane = values(group);
        const original = originalPanels.find(panel => panel.panel_id === group.dataset.panelId);
        return {
            panel_id: group.dataset.panelId,
            name: plane.panel_name,
            capacity_w: watts(plane.panel_capacity, original?.capacity_w),
            azimuth: plane.panel_azimuth,
            tilt: plane.panel_tilt,
        };
    });
}

/** Preserve an exact saved instant when the date control still shows its original HA day. */
function learningStart(date, previous) {
    if (!date) return null;
    return previous && localDate(previous) === date ? previous : localInstant(date);
}

/** Build a solar source while preserving unchanged legacy panel definitions and learning instants. */
function solarDefinition({node, old}, inverters) {
    const draft = values(node);
    if (draft.learning_start && draft.learning_start > localDate()) {
        throw new Error("Choose a learning start date no later than today in Home Assistant time.");
    }
    const originalPanels = editableSolarPanels(old);
    const panels = panelDefinitions(node, originalPanels);
    const geometry = solarGeometryForSave(old, originalPanels, panels);
    const owner = sharedSolarStagesRow(node, solarRows.map(item => item.node));
    requireResolvedCurveDraft(node, owner, draft.inverter_id);
    const saved = config.solar?.inverters.find(inverter => inverter.inverter_id === owner.dataset.curveInverterId);
    const conversion = owner === node ? draft : values(owner);
    const rating = watts(draft.rating, saved?.ac_limit_w);
    registerConverter(inverters, {
        inverter_id: draft.inverter_id,
        ac_limit_w: rating,
        efficiency: conversion.efficiency,
        hybrid: draft.hybrid,
        ...(conversion.phase ? {phase: conversion.phase} : {}),
        ...inverterStages(conversion, saved, {charge:draft.hybrid, rating}),
    });
    return {
        ...old,
        source_id: old.source_id,
        entity_id: draft.entity_id,
        inverter_id: draft.inverter_id,
        ...geometry,
        manual_panel_settings: draft.manual_panel_settings,
        ha_imports: draft.manual_panel_settings ? [] : old.ha_imports || [],
        can_curtail: draft.can_curtail,
        forecast_source: draft.forecast_source,
        learning_start: learningStart(draft.learning_start, old.learning_start),
        curtailment_entity_id: draft.curtailment_entity_id || null,
        // Preserve immutable legacy declarations. Feedback now owns admission.
        unrestricted_history_start: old.unrestricted_history_start ?? null,
        unrestricted_history_end: old.unrestricted_history_end ?? null,
    };
}

/** Do not silently drop a source's explicit curve edits when it is regrouped. */
function requireResolvedCurveDraft(node, owner, id) {
    if (!node.querySelector("[data-curve-edited]")) return;
    const original = node.dataset.curveInverterId;
    const stillUsed = solarRows.some(item =>
        item.node !== node && item.node.querySelector('[data-key="inverter_id"]').value.trim() === original);
    if (owner !== node || (original !== id && stillUsed)) {
        throw new Error("Save or restore the edited inverter curve before changing its shared connection.");
    }
}

/** Reuse the chosen hybrid converter or register a standalone battery inverter. */
function batteryConverter(draft, old, inverters, standaloneInverter) {
    if (draft.connection !== "standalone") {
        const converter = inverters.get(draft.connection);
        if (!converter?.hybrid) throw new Error("Choose a connected solar inverter or Own inverter.");
        return converter;
    }
    const saved = config.installation?.inverters.find(inverter => inverter.inverter_id === old.inverter_id);
    const converter = {
        inverter_id: standaloneInverter,
        ac_limit_w: watts(draft.rating || Math.max(draft.charge, draft.discharge), saved?.ac_limit_w),
        efficiency: draft.efficiency,
        hybrid: false,
        ...(draft.phase ? {phase: draft.phase} : {}),
        ...inverterStages(draft, saved),
    };
    registerConverter(inverters, converter);
    return converter;
}

function batteryDefinition(draft, old, converter) {
    return {
        ...old,
        device_id: old.device_id,
        energy_entity: draft.energy_entity,
        charge_energy_entity: draft.charge_energy_entity,
        inverter_id: converter.inverter_id,
        soc_entity: draft.soc_entity,
        power_entity: draft.power_entity,
        power_inverted: draft.power_inverted,
        can_follow_grid: draft.can_follow_grid,
        capacity_kwh: draft.capacity_kwh,
        charge_limit_w: watts(draft.charge, old.charge_limit_w),
        discharge_limit_w: watts(draft.discharge, old.discharge_limit_w),
        minimum_soc: draft.minimum_soc,
        maximum_soc: draft.maximum_soc,
        recover_reserve: draft.recover_reserve,
        calibration_enabled: draft.calibration_enabled,
        calibration_interval_days: draft.calibration_interval_days,
        calibration_hold_hours: draft.calibration_hold_hours,
        wear_cost_per_kwh: draft.wear_cost_per_kwh,
        charge_efficiency: efficiencyFraction(draft.charge_efficiency_percent, old.charge_efficiency),
        discharge_efficiency: efficiencyFraction(draft.discharge_efficiency_percent, old.discharge_efficiency),
        ...batterySocLimits(draft),
        power_schedule: batteryPowerSchedule(draft, old.power_schedule),
    };
}

/** Retain the exact stored coefficient when its displayed value was accepted unchanged. */
function efficiencyFraction(percent, original) {
    return original != null && percent === efficiencyPercent(original) ? original : percent / 100;
}

/** Keep a blank target optional and preserve the selected meter as a separate input. */
function monthlyPeakSettings() {
    return {
        monthly_peak_target_kw: $("monthly-peak-target").valueAsNumber,
        monthly_peak_entity: $("monthly-peak-entity").querySelector("select")?.value || null,
    };
}

function definitions() {
    const inverters = new Map();
    const sources = solarRows.map(row => solarDefinition(row, inverters));
    const used = new Map();
    const batteries = batteryRows.map(({node, old}) => {
        const draft = values(node);
        const converter = batteryConverter(draft, old, inverters, node.dataset.standaloneInverter);
        used.set(converter.inverter_id, converter);
        return batteryDefinition(draft, old, converter);
    });
    const terms = config.catalogue.data.suggestions.terms;
    return {
        inverter_names: {
            ...inverterNamesForSave(inverters, used),
            expected_version: config.inverter_names.version,
        },
        installation: {
            grid_power_entity: $("grid").value.trim(),
            additional_grid_power_entities: (config.catalogue.data.suggestions.grid_power_entities || []).slice(1),
            grid_power_inverted: $("grid-invert").checked,
            grid_export_entity: $("export-energy").value.trim() || null,
            island_mode_entity: $("island-mode-sensor").querySelector("select")?.value || null,
            island_mode_inverted: $("island-mode-invert").checked,
            additional_grid_export_entities: (config.catalogue.data.suggestions.settlement?.exports || []).slice(1),
            import_limit_w: watts(Number($("import").value), config.installation?.import_limit_w),
            ...monthlyPeakSettings(),
            connection_phases: Number($("connection-phases").value),
            fuse_a: Number($("connection-fuse").value) || null,
            export_limit_w: $("allow-feed-in").checked ? watts(Number($("export").value), config.installation?.export_limit_w) : 0,
            batteries: savedOrder(batteries, config.installation?.batteries, "device_id"),
            inverters: savedOrder([...used.values()], config.installation?.inverters, "inverter_id"),
            expected_version: config.installation?.version ?? null,
        },
        solar: {
            sources: savedOrder(sources, config.solar?.sources, "entity_id"),
            inverters: savedOrder(
                [...inverters.values()].filter(i => sources.some(s => s.inverter_id === i.inverter_id)),
                config.solar?.inverters, "inverter_id",
            ),
            expected_version: config.solar?.version ?? null,
        },
        demand: {
            terms,
            exclusions: config.demand?.exclusions || [],
            annual_kwh: Number($("annual").value),
            timezone: $("timezone").value.trim(),
            expected_version: config.demand?.version ?? null,
        },
    };
}
/** Recover which prior display names were generated and can yield to explicit aliases. */
function loadGeneratedSolarNames(state) {
    generatedSolarNames.clear();
    for (const id of state?.generated || []) generatedSolarNames.add(id);
}

/** Retain saved and explicit aliases before adding defaults within the name document limit. */
function inverterNamesForSave(solar, batteries) {
    const named = [...inverterNames].filter(([id]) => solar.has(id) || batteries.has(id));
    const retained = named.filter(([id]) => !generatedSolarNames.has(id));
    const defaults = named.filter(([id]) => generatedSolarNames.has(id));
    const selected = defaults.slice(0, Math.max(0, MAX_SAVED_INVERTER_NAMES - retained.length));
    return {
        names: Object.fromEntries([...retained, ...selected]),
        generated: selected.map(([id]) => id).sort(),
    };
}

/** Keep the selected converter when the solar draft still offers it. */
function refreshHybridConnections() {
    const hybrids = solarRows.map(({node}) => values(node)).filter(source => source.hybrid);
    const choices = ["standalone", ...new Set(hybrids.map(source => source.inverter_id))].map(id => [
        id,
        id === "standalone" ? translate("Own inverter") : inverterName(id),
    ]);
    let changed = false;
    for (const {node} of batteryRows) {
        const select = node.querySelector('[data-key="connection"]');
        const previous = select.value;
        select.replaceChildren();
        appendOptions(select, choices);
        select.value = [...select.options].some(option => option.value === previous) ? previous : "standalone";
        syncBatteryConverterStages(node, select);
        if (select.value !== previous) {
            changed = true;
            status(translate("A hybrid connection was removed. Confirm the affected battery's solar connection before saving."));
        }
    }
    return changed;
}

let connectionCheckRead;

/** Keep the standard setup landing and allow a direct link to diagnostics. */
function initialInstallationArea() {
    return layout.wizard || location.hash === "#connection-check" ? -1 : 0;
}

/** Refresh diagnostics independently of discovery and saved/editor state. */
async function loadConnectionCheck() {
    connectionCheckRead?.abort();
    const read = new AbortController();
    connectionCheckRead = read;
    const button = $("run-connection-check");
    button.disabled = true;
    try {
        const signal = AbortSignal.any([read.signal, AbortSignal.timeout(PAIRING_STATUS_TIMEOUT_MILLISECONDS)]);
        const {connection} = await api("/v1/connection-check", "GET", undefined, signal);
        const names = new Map((config?.installation?.batteries || []).map(battery => [battery.device_id, battery.name]));
        renderConnectionCheck(connection, names);
    } catch {
        if (!read.signal.aborted) renderConnectionCheck(null, new Map());
    } finally {
        if (connectionCheckRead === read) button.disabled = false;
    }
}
$("run-connection-check").addEventListener("click", loadConnectionCheck);
window.addEventListener("hashchange", event => {
    if (!installationReady || location.hash !== "#connection-check") return;
    if (guardNavigation(() => {
        history.replaceState(history.state, "", event.newURL);
        location.reload();
    })) {
        history.replaceState(history.state, "", event.oldURL);
        return;
    }
    showStep(-1);
});

/** Select an existing setup area and refresh hybrid choices without writing any configuration. */
function showStep(value) {
    setInstallationBlocker("");
    step = value;
    if (step !== -1 && location.hash === "#connection-check") {
        history.replaceState(history.state, "", location.pathname + location.search);
    }
    if (layout.wizard && step <= 3) visitedWizardSteps.add(step);
    if (step === 2) refreshHybridConnections();
    document.querySelectorAll("[data-step]").forEach((node) => {
        node.hidden = Number(node.dataset.step) !== step;
    });

    $("back").disabled = step === -1;
    $("next").hidden = step === 3;
    saveState.update();
    layout.show(step);
    const check = $("connection-check");
    check.hidden = step !== -1 || layout.wizard;
    if (!check.hidden) void loadConnectionCheck();
    ++wizardAdvanceGeneration;
}
/** Validate an installation area before locking controls and reveal its invalid field. */
function validateVisible(area = step, selector = "input,select") {
    const inputs = document.querySelector(`[data-step="${area}"]`).querySelectorAll(selector);
    const invalid = [...inputs].find(input =>
        !input.closest("[data-inverter-stages][hidden]") && !input.checkValidity());
    if (!invalid) return true;
    if (area !== step) showStep(area);
    if (area === 0) layout.revealConnectionSettings();
    else revealInvalidSource(area, invalid);
    revealStageInput(invalid);
    setInstallationBlocker(fieldBlocker(invalid));
    invalid.reportValidity();
    return false;
}

/** Reveal the selected solar or battery draft before the browser reports invalid input. */
function revealInvalidSource(area, input) {
    const container = area === 1 ? "solar-rows" : area === 2 ? "battery-rows" : null;
    if (!container) return;
    const selector = area === 1 ? "installation-solar" : "installation-battery";
    $(selector).value = String([...$(container).children].findIndex(row => row.contains(input)));
    layout.selectDevice(selector, container);
    return $(selector).selectedOptions[0]?.dataset.name;
}

/** Update and optionally focus the message alongside the wizard actions. */
function setInstallationBlocker(message, focus = false) {
    const alert = $("installation-blocker");
    alert.textContent = message;
    alert.hidden = !message;
    if (focus && message) alert.focus();
}

/** Resolve a blocked source in the current draft. No server string becomes a selector. */
function blockedEditor(blocker) {
    const reference = blocker.reference;
    if (!reference) return null;
    if (blocker.area === 1) return solarRows.find(({old, node}) =>
        old.entity_id === reference || node.querySelector('[data-key="inverter_id"]').value === reference);
    if (blocker.area === 2) return batteryRows.find(({old, node}) =>
        [old.device_id, old.soc_entity, old.power_entity, old.energy_entity, old.charge_energy_entity, node.dataset.standaloneInverter].includes(reference));
    return null;
}

/** Reveal the relevant draft before announcing the validation or request failure. */
function showInstallationFailure(error) {
    const blocker = error.blocker;
    const message = translate(error instanceof TypeError
        ? "Could not reach Open Energy Planner. Check the Home Assistant app connection and retry without leaving this page."
        : error.message);
    const label = blocker ? revealBlockedArea(blocker) : null;
    const showLabel = label && !(blocker.code === "sensor_metadata" && label === blocker.reference);
    setInstallationBlocker(showLabel ? translate("Check {0}. {1}", label, message) : message, true);
}

/** Open the owning step and identify the affected source or inverter by its label. */
function revealBlockedArea(blocker) {
    const editor = blockedEditor(blocker);
    if (blocker.area !== 3) showStep(blocker.area);
    const name = editor && revealInvalidSource(blocker.area, editor.node);
    if (blocker.area === 0) layout.revealConnectionSettings();
    return blocker.code.startsWith("inverter")
        ? inverterName(blocker.reference, name)
        : name || blocker.reference;
}

const PRICE_STATUS_REFRESH_MS = 30000;
const STRATEGY_RETRY_MS = 30000;
const CENTS_PER_EURO = 100;
const PERCENT_SCALE = 100;
let priceTimer, priceRequestVersion = 0;
let strategyRetryTimer;
/** Poll price status and update the source panels without applying stale responses.
 * Clear published coverage and active rows on failed reads. Refresh related strategy
 * status and schedule the next poll after completion. Preserve editable source drafts.
 */
async function refreshPriceSources() {
    clearTimeout(priceTimer);
    const requestVersion = ++priceRequestVersion;
    try {
        const prices = await api("/v1/prices");
        if (requestVersion !== priceRequestVersion) return;
        const policy = prices.selection_policy;
        if (policy) $("price-horizon").textContent = translate("Blocks count hours ahead from now, not calendar days. Source choices apply only to predictions for unpublished hours. Prices beyond {0} hours value remaining battery energy. They do not extend the plan. Requested price coverage: {1} hours.", policy.planning_horizon_hours, policy.price_coverage_hours);
        if (policy) $("price-selection-policy").textContent = translate("Lower mean absolute error (MAE) is better. A switch requires at least {0} and {1} ct/kWh improvement on {2} consecutive daily assessments, using the last {3} days with at least {4} settled days and {5} matched hours.", percentage(policy.relative_improvement*PERCENT_SCALE), money(policy.absolute_improvement_eur_per_kwh*CENTS_PER_EURO), policy.consecutive_days, policy.window_days, policy.minimum_days, policy.minimum_hours);
        $("price-sources").hidden = false;
        $("price-market").textContent = prices.market_area
            ? translate("Market area: {0}", prices.market_area)
            : translate("Waiting for market price configuration.");
        priceSettings.update(prices);
        saveState.update();
        layout.sync();
    } catch {
        if (requestVersion !== priceRequestVersion) return;
        $("price-sources").hidden = false;
        $("price-published-coverage").textContent = translate("Published Nord Pool coverage unavailable. Retrying automatically.");
        $("price-source-list").replaceChildren();
        $("price-source-provenance").replaceChildren();
        $("price-market").textContent = translate("Price source status unavailable. Retrying automatically.");
    }
    refreshStrategy();
    try { await refreshSourceNames(); }
    catch { /* Retain the last confirmed names when metadata is temporarily unavailable. */ }
    priceTimer = setTimeout(refreshPriceSources, PRICE_STATUS_REFRESH_MS);
}
/** Accept metadata only while its confirmed configuration still owns the editor. */
function installationReadIsCurrent(previous) {
    return installationReady && !saveState.busy && previous === config;
}

/** Poll presentation metadata without reloading saved configuration or overwriting any draft. */
async function refreshSourceNames(signal) {
    if (!installationReady) return;
    const previous = config;
    const state = await api("/v1/setup", "GET", undefined, signal);
    if (!state.catalogue?.data || !installationReadIsCurrent(previous)) return;
    const panelsChanged = state.solar?.version !== config.solar?.version;
    if (panelsChanged && !layout.editing && !installationDirty()) {
        await load(false, false, signal);
        return state.catalogue.data;
    }
    adoptSourceMetadata(state, panelsChanged);
    return state.catalogue.data;
}

/** Install read-only metadata without replacing saved settings or the user's drafts. */
function adoptSourceMetadata(state, panelsChanged) {
    config.catalogue = state.catalogue;
    config.devices = state.devices;
    config.panel_settings = state.panel_settings;
    if (state.installation?.version === config.installation?.version) {
        config.battery_power_override_status = state.battery_power_override_status;
    }
    config.annual_estimate = state.annual_estimate;
    if (state.installation?.island_mode_entity === config.installation?.island_mode_entity
        && Boolean(state.installation?.island_mode_inverted) === Boolean(config.installation?.island_mode_inverted)) {
        config.island_mode_status = state.island_mode_status;
    }
    refreshEditorOwnership(state.panel_settings, panelsChanged);
    refreshOptionNames(state.catalogue.data.entities);
    refreshSolarInverterChoices();
    refreshSourceLabels(state.catalogue.data.entities);
    updateIslandModeFields();
    layout.refreshNames(config);
}

function refreshEditorOwnership(panelSettings, panelsChanged) {
    for (const editor of solarRows) {
        const ownership = panelSettings?.[editor.old.entity_id];
        if (ownership) editor.updateOwnership(ownership, panelsChanged);
    }
}

function refreshOptionNames(entities) {
    const hybrids = solarRows.map(({node}) => values(node)).filter(source => source.hybrid);
    for (const select of document.querySelectorAll("#wizard select[data-key]")) {
        for (const option of select.options) {
            const converter = select.dataset.key === "connection" && hybrids.find(source => source.inverter_id === option.value);
            if (converter) { option.textContent = inverterName(option.value); continue; }
            const metadata = entities.find(row => row.entity_id === option.value);
            const batteryMeter = select.closest("#battery-rows")
                && ["energy_entity", "charge_energy_entity"].includes(select.dataset.key);
            if (batteryMeter) option.textContent = batteryMeterLabel(option.value, metadata);
            else if (metadata) option.textContent = `${sourceName(metadata, translate("Sensor"))} (${option.value})`;
        }
    }
}

function refreshSourceLabels(entities) {
    for (const label of document.querySelectorAll("[data-source-entity]")) {
        const metadata = entities.find(row => row.entity_id === label.dataset.sourceEntity);
        if (metadata) label.textContent = `${label.dataset.sourceTitle}: ${sourceName(metadata, translate("Sensor"))} (${label.dataset.sourceEntity}): `;
    }
    for (const button of document.querySelectorAll(".sensor-trigger[data-sensor-kind]")) {
        const available = button.dataset.sensorKind === "island" ? islandPickerEntities(entities) : entities;
        button._sensorTrigger?.update(available, entity => matchesInstallationSource(entity, button.dataset.sensorKind));
    }
}

/** Apply the read-only grid sensor selections from the accepted Energy catalogue. */
function loadGridSensorFields(hints) {
    for (const [id, kind, assigned, fallback] of [
        [
            "grid",
            "power",
            hints.grid_power_entities?.[0],
            hints.grid_power || config.installation?.grid_power_entity,
        ],
        [
            "export-energy",
            "energy",
            hints.grid_export,
        ],
    ]) {
        const selected = assigned || fallback;
        $(id).replaceChildren();
        appendOptions($(id), sensorChoices(kind, selected, assigned));
        $(id).value = selected || "";
        $(id).disabled = true;
    }
    $("grid-invert").checked =
        false;
    $("grid-invert").disabled = true;
}

/** Name which raw sensor state means island mode for the current inversion setting. */
function islandModeHelp(inverted) {
    return translate(inverted
        ? "Optional Home Assistant binary sensor. On means grid connected. Off means island mode."
        : "Optional Home Assistant binary sensor. On means island mode. Off means grid connected.");
}

/** Present live status only for the saved sensor and inversion setting. */
function updateIslandModeFields() {
    const sensor = $("island-mode-sensor").querySelector("select")?.value;
    const invert = $("island-mode-invert");
    $("island-mode-invert-field").hidden = false;
    invert.disabled = !sensor;
    const help = $("island-mode-help");
    if (help) help.textContent = islandModeHelp(invert.checked);
    const savedInverted = config.installation?.island_mode_inverted === true;
    const evidence = sensor === config.installation?.island_mode_entity
        && invert.checked === savedInverted ? config.island_mode_status : null;
    const status = $("island-mode-status");
    status.hidden = !evidence;
    if (evidence) status.textContent = translate(islandModeStatusLabel(evidence));
}

/** Name the current mode, retaining the last confirmed state while unavailable. */
function islandModeStatusLabel({available, confirmed}) {
    if (available) return confirmed ? "Island mode active" : "Grid connected";
    if (confirmed === null) return "Waiting for the island mode sensor";
    return confirmed
        ? "Island mode sensor unavailable. Still using island mode."
        : "Island mode sensor unavailable. Still using grid operation.";
}

/** Combine active metadata with picker-only island candidates, keeping active records authoritative. */
function islandPickerEntities(active = config.catalogue?.data?.entities || []) {
    const entities = new Map(active.map(entity => [entity.entity_id, entity]));
    for (const entity of islandCandidates || []) {
        if (!entities.has(entity.entity_id)) entities.set(entity.entity_id, entity);
    }
    return [...entities.values()];
}

/** Rebuild the Grid editor from confirmed installation and Energy sources. */
function loadIslandModeFields() {
    const savedSensor = config.installation?.island_mode_entity;
    const field = $("island-mode-sensor");
    let selectedSensor = savedSensor || "";
    $("island-mode-invert").checked = Boolean(savedSensor && config.installation?.island_mode_inverted);
    field.replaceChildren();
    const version = ++islandLoadVersion;
    islandCandidates = null;
    islandCandidatesLoadedAt = 0;
    let trigger;
    const load = () => {
        if (islandCandidates && Date.now() - islandCandidatesLoadedAt < ISLAND_CANDIDATE_REUSE_MS) {
            return islandPickerEntities();
        }
        return fetchSourceChoice(
            sourceChoiceApi, "island", AbortSignal.timeout(SOURCE_WAIT_MS),
            async (catalogue, signal) => {
                signal.throwIfAborted();
                if (version !== islandLoadVersion || trigger.button !== islandSensorTrigger?.button) return null;
                islandCandidates = catalogue.entities;
                islandCandidatesLoadedAt = Date.now();
                const entities = islandPickerEntities();
                trigger.update(entities, entity => matchesInstallationSource(entity, "island"));
                return entities;
            },
        );
    };
    trigger = installationSensorField(field, {
        title: translate("Island mode sensor"), key: "island_mode_entity", kind: "island",
        value: savedSensor,
        help: islandModeHelp($("island-mode-invert").checked),
        helpId: "island-mode-help", entities: islandPickerEntities(),
        matches: entity => matchesInstallationSource(entity, "island"),
        allowNone: true, noneLabel: translate("No island mode sensor"),
        load,
        refresh: () => {
            islandCandidates = null;
            islandCandidatesLoadedAt = 0;
            return load();
        },
    });
    islandSensorTrigger = trigger;
    $("island-mode-invert").onchange = updateIslandModeFields;
    field.onchange = () => {
        const sensor = field.querySelector("select")?.value || "";
        if (sensor !== selectedSensor) {
            $("island-mode-invert").checked = false;
            selectedSensor = sensor;
        }
        updateIslandModeFields();
    };
    updateIslandModeFields();
}

/** Load compatible power sensors with the common optional Home Assistant picker. */
function loadMonthlyPeakSensor(catalogue) {
    const field = $("monthly-peak-entity");
    const value = config.installation?.monthly_peak_entity;
    field.replaceChildren();
    const matches = entity => matchesSensor(entity, "power", value);
    let entities = catalogue.data.entities || [];
    const load = () => fetchSourceChoice(
        sourceChoiceApi, "monthly_peak", AbortSignal.timeout(SOURCE_WAIT_MS),
        async (choices, signal) => {
            signal.throwIfAborted();
            if (!trigger.button.isConnected) return null;
            entities = Array.from(new Map([...entities, ...choices.entities].map(entity => [entity.entity_id, entity])).values());
            trigger.update(entities, matches);
            return entities;
        },
    );
    const trigger = installationSensorField(field, {
        title: translate("Monthly peak sensor"), key: "monthly_peak_entity", kind: "power",
        value, entities, matches, allowNone: true, noneLabel: translate("Calculate from grid import"),
        helpId: "monthly-peak-sensor-help",
        help: translate("Optional. Use a power sensor that reports the highest quarter-hour import and resets each month."),
        load,
    });
}

/** Apply confirmed connection and household values to the editor. */
function loadConnectionFields(catalogue, hints) {
    loadGridSensorFields(hints);
    loadIslandModeFields();
    $("import").value = config.installation
        ? config.installation.import_limit_w / 1000
        : "";
    $("connection-phases").value = config.installation
        ? String(config.installation.connection_phases || inferredPhases(config.installation.import_limit_w))
        : "";
    $("connection-fuse").value = config.installation?.fuse_a ?? "";
    $("monthly-peak-target").value = config.installation?.monthly_peak_target_kw ?? "";
    loadMonthlyPeakSensor(catalogue);
    updateInverterPhaseOptions();
    $("export").value = config.installation
        ? config.installation.export_limit_w / 1000
        : "";
    $("allow-feed-in").checked = config.installation?.export_limit_w !== 0;
    delete $("export").dataset.previousLimit;
    const estimate = config.annual_estimate;
    $("annual").value = config.demand?.annual_kwh ?? estimate?.annual_kwh ?? "";
    $("annual-field").hidden = Boolean(estimate || config.demand);
    $("grid-field").hidden = Boolean($("grid").value);
    $("timezone").value = catalogue.data.timezone;
    useHomeAssistantTimezone(catalogue.data.timezone);
}

/** Match legacy batteries by their existing sensors only when no Energy meter was saved. */
function matchesSavedBattery(battery, hint) {
    const {energy_entity, soc_entity, power_entity} = hint;
    if (battery.energy_entity === energy_entity) return true;
    if (battery.energy_entity) return false;
    return Boolean((soc_entity && battery.soc_entity === soc_entity) || (power_entity && battery.power_entity === power_entity));
}

/** Populate the solar editor in catalogue order and report saved sources that disappeared. */
function loadDetectedSolar(entities, savedSources) {
    solarRows.splice(0);
    $("solar-rows").replaceChildren();
    pendingSolarSources = [];
    const sources = entities.map(entity => {
        const saved = savedSources.find(source => source.entity_id === entity);
        if (saved) return saved;
        pendingSolarSources.push(entity);
        return suggestedSolarSource(entity);
    });
    for (const source of sources) addSolar(source);
    for (const {node} of solarRows) {
        rememberSolarInverterName(node.querySelector('[data-key="inverter_id"]').value, node);
    }
    refreshSolarInverterChoices();
    return savedSources.some(source => !entities.includes(source.entity_id));
}

/** Match each saved battery at most once and report batteries that disappeared. */
function loadDetectedBatteries(hints, savedBatteries) {
    const usedBatteries = new Set();
    const detected = hints.map(hint => {
        const saved = savedBatteries.find(battery => !usedBatteries.has(battery) && matchesSavedBattery(battery, hint));
        if (saved) usedBatteries.add(saved);
        return {...saved, ...hint, power_inverted: false};
    });
    for (const battery of detected) addBattery(battery);
    return usedBatteries.size < savedBatteries.length;
}

/** Refresh both editors even when the first reports a change in membership. */
function loadDetectedDevices(hints) {
    const removedSolar = loadDetectedSolar(hints.solar_sources, config.solar?.sources || []);
    const removedBattery = loadDetectedBatteries(hints.batteries, config.installation?.batteries || []);
    return removedSolar || removedBattery;
}

/** Reload HA discovery and confirmed settings. Keep source identities and independent revision guards. */
async function load(refresh = false, discard = false, signal) {
    const generation = ++configurationGeneration;
    let nextConfig;
    try { nextConfig = await api(refresh ? "/v1/setup?refresh=1" : "/v1/setup", "GET", undefined, signal); }
    catch (error) {
        if (generation !== configurationGeneration) return;
        throw error;
    }
    if (generation !== configurationGeneration) return;
    if (nextConfig.mode !== "home_assistant")
        throw new Error("Installation setup requires Home Assistant mode.");
    await refreshInstallationPreferences(refresh, discard, signal);
    if (generation !== configurationGeneration) return;
    config = nextConfig;
    inverterNames = new Map(Object.entries(config.inverter_names?.names || {}));
    loadGeneratedSolarNames(config.inverter_names);
    installationReady = false;
    refreshPriceSources();
    applyInstallationCatalogue(config.catalogue, discard);
}

/** Settle confirmed preferences for explicit reloads without overwriting an independent draft. */
async function refreshInstallationPreferences(refresh, discard, signal) {
    if (!discard && (!refresh || saveState.dirty)) {
        void refreshStrategy();
        return;
    }
    // Bounded Energy recovery does not wait for, or cancel, a separate preference read.
    const preference = refreshStrategy(true, {preserveDraft: Boolean(signal)});
    if (!signal) await preference;
}

/** Show the confirmed editor or keep discovery retrying while the catalogue is unavailable. */
function applyInstallationCatalogue(catalogue, discard) {
    const energyHelp = $("energy-setup-help");
    energyHelp.hidden = true;
    $("reload").hidden = false;
    const waiting = waitingForCatalogue(catalogue);
    if (waiting) {
        $("connect").hidden = true;
        showUnavailableInstallation(waiting, discard);
        clearTimeout(discoveryTimer);
        discoveryTimer = setTimeout(
            () => load().catch(error => status(error.message)),
            5000,
        );
        return;
    }
    const energyProblem = showEnergySetupHelp(energyHelp, catalogue.data, ingressSession);
    if (energyProblem) {
        $("connect").hidden = true;
        $("reload").hidden = true;
        clearTimeout(discoveryTimer);
        showUnavailableInstallation(energyProblem, discard);
        return;
    }
    loadConfirmedInstallation(catalogue, discard);
}

/** Explain why the Home Assistant source catalogue cannot yet be read. */
function waitingForCatalogue(catalogue) {
    if (!catalogue.data || catalogue.stale) {
        return translate("Waiting for Home Assistant. Install the Open Energy Planner integration from Home Assistant Marketplace. For a standalone installation, approve the matching connection request here. Check local discovery networking if no request appears.");
    }
    if (catalogue.refresh_pending) {
        return translate("Refreshing Home Assistant configuration. Waiting for the integration to upload current sensors and Energy settings.");
    }
    return null;
}

/** Hide an unusable editor while keeping the setup and strategy areas available. */
function showUnavailableInstallation(message, discard) {
    $("wizard").hidden = true;
    status(message);
    layout.loaded(config, false, discard);
    showStep(layout.area >= 4 ? layout.area : -1);
}

/** Rebuild physical editors and their saved baseline from one confirmed configuration. */
function loadConfirmedInstallation(catalogue, discard) {
    clearTimeout(discoveryTimer);
    batteryRows.splice(0);
    $("battery-rows").replaceChildren();
    const hints = catalogue.data.suggestions;
    loadConnectionFields(catalogue, hints);
    const membershipChanged = loadDetectedDevices(hints);
    $("connect").hidden = true;
    $("wizard").hidden = false;
    $("installation-save-bar").hidden = false;
    $("strategy-settings").hidden = false;
    const keepArea = layout.ready && !layout.wizard;
    layout.loaded(config, true, discard);
    showStep(keepArea || layout.area >= 4 ? layout.area : initialInstallationArea());
    installationBaseline = JSON.stringify(installationValues());
    if (!saveState.ready) saveState.loaded();
    installationReady = true;
    if (!config.installation?.version) installationBaseline = null;
    saveState.update();
    layout.sync();
    status(loadedInstallationMessage(membershipChanged));
}

/** Prioritize membership changes over first-time setup and new sources. */
function loadedInstallationMessage(membershipChanged) {
    if (membershipChanged) return translate("Device membership changed in Home Assistant. Removed devices are excluded automatically. Confirm missing properties and save to resume planning. Historical plans remain unchanged.");
    if (layout.wizard) return translate("Home Assistant Energy configuration is ready. Confirm your physical ratings before saving.");
    if (pendingSolarSources.length) return translate("Review and save new Home Assistant solar sources: {0}.", pendingSolarSources.map(entity => solarSourceName(entity)).join(", "));
    return translate("Saved configuration loaded.");
}
$("connect").onsubmit = async (event) => {
    event.preventDefault();
    token = $("token").value;
    try {
        await load();
        $("token").value = "";
        refreshPairing();
    } catch (error) {
        status(translate(error.message));
    }
};
let pairingView = "", pairingBusy = false;
/** Run one explicit standalone pairing action and allow retry after a failed request. */
function pairingAction(label, path, payload) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = translate(label);
    button.onclick = async () => {
        button.disabled = true;
        try {
            await api(path, "POST", payload);
            pairingView = "";
            await load(true);
        } catch (error) { status(translate(error.message)); }
        finally { button.disabled = false; }
    };
    return button;
}

/** Replace the pairing controls and update visibility from the received HA pairing state. */
function renderPairing(state) {
    const container = $("pairing-candidates");
    container.replaceChildren();
    $("pairing").hidden = state.supervisor_managed || (!state.paired && state.pending.length === 0);
    if (state.paired) {
        const connected = document.createElement("p");
        connected.textContent = translate("Connected to {0}.", state.peer_name);
        const reset = pairingAction("Forget Home Assistant connection", "/v1/pairing/reset", {});
        container.append(connected, reset);
    }
    for (const candidate of state.pending) {
        const row = document.createElement("div");
        const details = document.createElement("p");
        details.textContent = translate("{0}. Verification code: {1}", candidate.name, candidate.verification);
        const approve = pairingAction(
            "Pair this Home Assistant", "/v1/pairing/approve", {request_id: candidate.request_id}
        );
        row.append(details, approve);
        container.append(row);
    }
}

/** Refresh optional pairing status without blocking setup or losing the current controls. */
async function refreshPairing() {
    if ((!token && !sessionAuthenticated) || pairingBusy) return;
    const readStatus = $("pairing-read-status");
    pairingBusy = true;
    try {
        const signal = AbortSignal.timeout(PAIRING_STATUS_TIMEOUT_MILLISECONDS);
        const state = await api("/v1/pairing", "GET", undefined, signal);
        const view = JSON.stringify(state);
        if (view !== pairingView) {
            renderPairing(state);
            pairingView = view;
        }
        readStatus.textContent = "";
        readStatus.hidden = true;
    } catch {
        readStatus.textContent = translate("Home Assistant pairing status unavailable. Retrying automatically.");
        readStatus.hidden = false;
    } finally { pairingBusy = false; }
}
window.addEventListener(BROWSER_SIGN_IN_EVENT, () => {
    sessionAuthenticated = true;
    refreshPairing();
    if (!config || waitingForCatalogue(config.catalogue)) {
        void load().catch(error => status(error.message));
    }
});
setInterval(refreshPairing, 3000);
/** Refresh read-only data or explicitly discard a draft. Failed reads retain the existing editor. */
const refreshDraftSources = sourceRefresh(
    sourceChoiceApi, null,
    $("reload"), $("status"), async (_catalogue, signal) => refreshSourceNames(signal)
);
/** Reload a conflicted strategy before discarding its draft. Preserve unrelated editors. */
async function discardStrategyDraft() {
    if (strategyNeedsReload) {
        await saveState.refresh(
            () => loadStrategy(true, AbortSignal.timeout(SOURCE_WAIT_MS)),
            {discard: true},
        );
    } else {
        setStrategyValues(requestedStrategy);
    }
    if (!strategyNeedsReload) {
        layout.editing = false;
        saveState.update(translate("Planning strategy edits cancelled. Installation draft retained."));
    }
    layout.sync();
}

/** Discard the current independent section without reloading physical settings. */
async function discardPreferenceDraft() {
    if (step === 5) {
        priceSettings.discard();
        layout.editing = false;
        saveState.update(translate("Price source edits cancelled. Other drafts retained."));
        layout.sync();
        return true;
    }
    if (step === 4) {
        await discardStrategyDraft();
        return true;
    }
    return false;
}

async function refreshInstallation(discard) {
    if (saveState.busy || (discard && await discardPreferenceDraft())) return;
    if (saveState.dirty && !discard) {
        $("status").hidden = false;
        await refreshDraftSources();
        saveState.update($("status").textContent);
        return;
    }
    await saveState.refresh(() => load(!discard, discard), {discard});
    for (const id of ["grid", "export-energy", "grid-invert"]) $(id).disabled = true;
    setStrategyAvailability(requestedStrategy === null);
    showStep(step);
}
$("reload").onclick = () => refreshInstallation(false);

/** Recheck Energy while retaining independent preference drafts and showing retry feedback. */
async function refreshEnergySetup() {
    if (saveState.busy) return;
    const button = $("energy-setup-refresh");
    const progress = translate("Refreshing Home Assistant data…");
    button.disabled = true;
    saveState.begin(progress);
    status(progress);
    try { await load(true, false, AbortSignal.timeout(SOURCE_WAIT_MS)); }
    catch { status(translate("Could not refresh Home Assistant data. Try again.")); }
    finally {
        saveState.end();
        button.disabled = false;
        layout.sync();
    }
}
$("energy-setup-refresh").onclick = refreshEnergySetup;
$("discard-installation").onclick = () => refreshInstallation(true);
$("back").onclick = () => navigateWizard(step - 1);
$("next").onclick = () => navigateWizard(step + 1);

/** Validate every crossed stage and keep the final review on the normal preview path. */
function canAdvanceWizard(target) {
    if (!layout.ready) return false;
    for (let area = step; area < target; area += 1) {
        if (area === 2 && area !== step && refreshHybridConnections()) {
            showStep(area);
            return false;
        }
        if (!validateVisible(area)) return false;
    }
    return target !== 3 || [0, 1].every(area => validateVisible(area));
}

/** Open a visited step or advance by one step when the requested step is still locked. */
function navigateWizard(requested) {
    if (busy || saveState.busy || requested === step) return;
    if (requested < step) return showStep(requested);
    const target = visitedWizardSteps.has(requested) ? requested : step + 1;
    if (!canAdvanceWizard(target)) return;
    setInstallationBlocker("");
    if (target === 3) return previewWizard();
    showStep(target);
}

/** Load review evidence without overriding a later navigation. */
async function previewWizard() {
    const generation = ++wizardAdvanceGeneration, draft = configurationGeneration;
    const isCurrent = () => generation === wizardAdvanceGeneration && draft === configurationGeneration;
    try {
        const summary = await api("/v1/setup/preview", "POST", definitions());
        if (!isCurrent()) return;
        $("review").textContent =
            translate("{0} solar source(s), {1} battery/batteries, {2} kWh annual household consumption.", summary.solar_sources, summary.batteries, summary.annual_kwh);
        showStep(3);
    } catch (error) {
        if (isCurrent()) showInstallationFailure(error);
    }
}
$("wizard").onsubmit = (event) => event.preventDefault();
/** Adopt the saved installation response and reset the local comparison baseline. */
function acceptSavedInstallation(result) {
    const changedInstallation = config.installation?.version !== result.installation.version;
    config.demand = result.demand;
    config.inverter_names = result.inverter_names;
    inverterNames = new Map(Object.entries(result.inverter_names?.names || {}));
    loadGeneratedSolarNames(result.inverter_names);
    config.solar = result.solar;
    config.installation = result.installation;
    if (config.installation.export_limit_w === 0) delete $("export").dataset.previousLimit;
    pendingSolarSources = [];
    installationBaseline = JSON.stringify(installationValues());
    const confirmation = changedInstallation
        ? translate("Installation saved. Refreshing Home Assistant measurements before recalculating.")
        : translate("Installation saved. Home Assistant will provision {0} virtual device(s).", result.devices.length);
    return confirmation
        + (result.warnings.length ? " " + translate("Fixed PV may exceed the configured export limit. Check the Home Assistant notification.") : "");
}

/** Rebuild each PV editor from the committed shared inverter, retaining the current PV selection. */
function restoreSavedSolarEditors() {
    loadDetectedSolar(config.catalogue.data.suggestions.solar_sources, config.solar?.sources || []);
    layout.selectDevice("installation-solar", "solar-rows");
    installationBaseline = JSON.stringify(installationValues());
}

/** Validate the selected area before taking ownership of the draft and its saved versions. */
function canSaveSettings() {
    if (busy || !layout.editing) return false;
    if (step === 5) return true;
    if (!strategyDraftCanSave()) return false;
    if (step === 4) return true;
    if ((layout.wizard && step !== 3) || !validateVisible(0)) return false;
    return !installationDirty() || [1, 2].every(area =>
        validateVisible(area, ".installation-power-stages input"));
}

/** Unchanged planning preferences do not require revalidating their fields. */
function strategyDraftCanSave() {
    return !hasEditedStrategy() || validStrategyDraft();
}

/** Confirm the section that was saved while keeping other independent drafts in the editor. */
function showSavedSettings(message) {
    if (step === 4) {
        layout.editing = false;
        saveState.update(layout.wizard ? translate("Planning strategy saved. Review the installation draft before saving its settings.") : translate("Planning strategy saved. Installation draft retained without saving."));
        return;
    }
    const savedArea = layout.wizard ? 0 : step;
    layout.saved(config);
    showStep(savedArea);
    status(message);
    saveState.update(message);
}

/** Save the price-source draft and refresh price status after the write finishes. */
async function savePricePreferences() {
    ++priceRequestVersion;
    try {
        await priceSettings.save(api);
        layout.editing = false;
        saveState.update(translate("Price source preferences saved. Other drafts retained without saving."));
    } finally { refreshPriceSources(); }
}

/** Store draft text so an empty input remains distinct from zero. */
function strategyValues() {
    return [
        $("strategy").value,
        $("strategy-absolute").value,
        $("strategy-relative").dataset.precisePercentage,
        $("strategy-budget").value,
        $("strategy-confirm-tolerance").checked,
    ];
}

function setStrategyValues(values) {
    $("strategy").value = values?.[0] ?? "";
    $("strategy-absolute").value = values?.[1] ?? "";
    setRelativeTolerance(values?.[2]);
    $("strategy-budget").value = values?.[3] ?? "";
    $("strategy-confirm-tolerance").checked = false;
}

function setStrategyAvailability(unavailable) {
    for (const id of [...strategyControlIds, "strategy-confirm-tolerance"]) {
        layout.controls.set($(id), unavailable);
    }
}

function hasEditedStrategy() {
    return requestedStrategy !== null
        && strategyValues().some((value, index) => value !== requestedStrategy[index]);
}

function toleranceValues(values) {
    return {absolute: Number(values[1]), relative_percent: Number(values[2])};
}

function validStrategyDraft() {
    const invalid = strategyControlIds.slice(1).map($).find(input => !input.validity.valid);
    if (!invalid) return true;
    if (step !== 4) {
        showStep(4);
        layout.editing = true;
        layout.sync();
    }
    $("strategy-advanced").open = true;
    invalid.reportValidity();
    return false;
}

/** Compare edited preferences against the same saved baseline. */
async function saveEditedStrategy() {
    const draft = strategyValues(), baseline = requestedStrategy;
    const body = {strategy: draft[0], expected_strategy: baseline[0]};
    if (draft[4] || draft[1] !== baseline[1] || draft[2] !== baseline[2]) {
        body.financial_tolerance = toleranceValues(draft);
        body.expected_financial_tolerance = toleranceValues(baseline);
    }
    if (draft[4] || draft[3] !== baseline[3]) {
        body.solver_budget_s = Number(draft[3]);
        body.expected_solver_budget_s = Number(baseline[3]);
    }
    try {
        const saved = await api("/v1/strategy", "PUT", body);
        applyStrategyRead(saved, true, draft, baseline);
    } catch (error) {
        if (error.status === 409) strategyNeedsReload = true;
        throw error;
    }
}

$("save").onclick = async () => {
    if (!canSaveSettings()) return;
    ++configurationGeneration;
    ++strategyRequestVersion;
    busy = true;
    saveState.begin();
    layout.sync();
    status(translate("Saving installation…"));
    let installationCommitted = false, failure = null;
    try {
        if (step === 5) {
            await savePricePreferences();
            return;
        }
        let message = translate("Settings saved.");
        if (step !== 4 && installationDirty()) {
            message = acceptSavedInstallation(await api("/v1/setup", "PUT", definitions()));
            installationCommitted = true;
        }
        if (hasEditedStrategy()) await saveEditedStrategy();
        showSavedSettings(message);
    } catch (error) {
        failure = error;
    } finally {
        finishInstallationSave(installationCommitted, failure);
    }
};

/** Restore draft controls before opening the editor named by any blocker. */
function finishInstallationSave(installationCommitted, failure) {
    busy = false;
    saveState.end();
    if (installationCommitted) restoreSavedSolarEditors();
    setStrategyAvailability(requestedStrategy === null);
    showStep(step);
    if (failure) reportInstallationSaveFailure(failure);
}

/** Keep recovery text beside the save actions and in the active wizard step. */
function reportInstallationSaveFailure(error) {
    const detail = [translate("Save could not be confirmed."), translate(error.message), translate("Your edits are retained. Earlier independent saves may already be committed. Discard changes to reload if a version conflict requires it.")].join(" ");
    status(detail);
    saveState.update(detail);
    if (layout.wizard) showInstallationFailure(error);
}

async function initializeIngress() {
    try {
        const base = document.querySelector('meta[name="oep-api-base"]').content;
        const response = await sessionResponse(base);
        const session = await response.json();
        if (!session.ingress && !session.authenticated) return;
        ingressSession = Boolean(session.ingress);
        sessionAuthenticated = true;
        $("connect").hidden = true;
        await load();
        refreshPairing();
    } catch (error) {
        status(translate("Waiting for the Home Assistant app connection: {0}", translate(error.message)));
    }
}
initializeIngress();

/** Load the independent preference without delaying installation rendering or reporting aborted reads. */
async function refreshStrategy(updateChoice = false, {preserveDraft = false} = {}) {
    // A save owns its preference baseline even when pairing triggers an explicit reload.
    if (busy) return;
    if (!updateChoice && (saveState.busy || strategyPendingRequest)) return;
    const pending = loadStrategy(updateChoice, AbortSignal.timeout(SOURCE_WAIT_MS));
    const requestVersion = strategyRequestVersion;
    try { await pending; }
    catch { reportStrategyReadFailure(requestVersion, updateChoice, preserveDraft); }
}

/** Leave newer reads and drafts in charge when an independent read fails. */
function reportStrategyReadFailure(requestVersion, updateChoice, preserveDraft) {
    if (requestVersion !== strategyRequestVersion) return;
    const invalidateBaseline = updateChoice && (!preserveDraft || !hasEditedStrategy());
    showStrategyReadFailure(invalidateBaseline);
    if (requestedStrategy === null) scheduleStrategyRetry();
}

/** Recover an unavailable strategy even while price or source discovery is stalled. */
function scheduleStrategyRetry() {
    clearTimeout(strategyRetryTimer);
    strategyRetryTimer = setTimeout(() => {
        if (requestedStrategy !== null) return;
        // A save can supersede this read while the baseline is still unavailable.
        scheduleStrategyRetry();
        void refreshStrategy();
    }, STRATEGY_RETRY_MS);
}

/** Show the unavailable state and invalidate a baseline only when an explicit reload fails. */
function showStrategyReadFailure(updateChoice) {
    if (updateChoice) {
        requestedStrategy = null;
        setStrategyValues(null);
        $("strategy-confirm-tolerance").closest("label").hidden = true;
        setStrategyAvailability(true);
        layout.sync();
    }
    $("strategy-settings").hidden = false;
    $("installation-save-bar").hidden = false;
    $("strategy-status").textContent = requestedStrategy === null
        ? translate("Strategy settings unavailable. Retrying automatically.")
        : translate("Could not refresh the planning strategy. Your current settings and edits are retained.");
}
/** Synchronize saved intent only on initial load, explicit reload or successful save. */
async function loadStrategy(updateChoice = true, signal) {
    const requestVersion = ++strategyRequestVersion;
    const selected = strategyValues(), baseline = requestedStrategy;
    const pending = api("/v1/strategy", "GET", undefined, signal);
    strategyPendingRequest = pending;
    let state;
    try { state = await pending; }
    finally {
        // An older passive read must not release a newer explicit request's ownership.
        if (strategyPendingRequest === pending) strategyPendingRequest = null;
    }
    if (requestVersion !== strategyRequestVersion) return;
    applyStrategyRead(state, updateChoice, selected, baseline);
}

/** Apply a current strategy response without taking ownership from an intervening edit. */
function applyStrategyRead(state, updateChoice, selected, baseline) {
    const stillOwnsChoice = baseline === requestedStrategy
        && strategyValues().every((value, index) => value === selected[index]);
    if (requestedStrategy === null || (updateChoice && stillOwnsChoice)) {
        const {absolute, relative_percent} = state.financial_tolerance;
        setStrategyValues([state.requested, absolute, relative_percent, state.solver_budget_s]);
        requestedStrategy = strategyValues();
        strategyNeedsReload = false;
    }
    syncStrategyControls(state);
}

/** Show the server's control limits, currency and recovery message after a strategy read. */
function syncStrategyControls(state) {
    $("strategy-settings").hidden = false;
    $("installation-save-bar").hidden = false;
    const budget = $("strategy-budget");
    [budget.min, budget.max] = state.solver_budget_bounds_s;
    $("strategy-currency").textContent = currencySymbol(state.currency);
    $("strategy-absolute").dataset.currency = state.currency ?? "";
    setStrategyAvailability(false);
    $("strategy-confirm-tolerance").closest("label").hidden = !state.issue;
    if (!state.issue) $("strategy-confirm-tolerance").checked = false;
    if (!saveState.ready) saveState.loaded();
    saveState.update();
    layout.sync();
    $("strategy-status").textContent = state.issue
        ? translate("Planning strategy settings could not be read. To replace unreadable advanced settings, confirm the values under Advanced and save.")
        : "";
}
