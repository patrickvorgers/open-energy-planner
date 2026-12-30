/** Type-specific configuration reuses versioned app settings and shared save controls. */
import {onBrowserSignOut} from "./browser-session-events.js";
import {effectiveChargingPhases, phaseCountLabel, phaseLabel, phaseOptions, SUPPORTED_PHASE_COUNTS} from "./grid-phases.js";
import {message} from "./app-language.js";
import {when, money, percentage, percentageInput, inputNumber, optionLabel, useHomeAssistantTimezone, sourceName} from "./display.js";
import {appendIslandStartToggle, settingsSummary} from "./appliance-settings-detail.js";
import {identity} from "./identity.js";
import {SaveBar} from "./save-bar.js";
import {confirmAction} from "./confirmation.js";
import {bindSettingsActions} from "./settings-actions.js";
import {fetchSourceChoice, retainInputs, SOURCE_WAIT_MS, sourceRefresh} from "./source-refresh.js";
import {assignedEnergySources, pickEnergySource} from "./energy-source-picker.js";
import {createSensorTrigger, refreshSensorEditor} from "./sensor-picker.js";
import {applianceSettingsApi} from "./appliance-settings-api.js";
bindSettingsActions();
const base = document.querySelector('meta[name="oep-api-base"]').content;
const find = (id) => document.getElementById(id);
const VEHICLE_FIELDS = ["id", "soc_entity", "soc_timestamp_attribute", "connected_entity", "charging_entity", "location_entity", "capacity_kwh", "maximum_w", "target_soc", "departure_time", "charging_phases", "efficiency_stages"];
const VEHICLE_SECTIONS = [
    ["basics", "Vehicle basics"],
    ["recognition", "Automatic vehicle recognition"],
    ["profile", "Charging profile"],
    ["preferences", "Charging preferences"],
];
const POINT_FIELDS = ["id", "energy_entity", "power_entity", "connected_entity", "minimum_w", "maximum_w", "control", "vehicle_ids", "ere", "allow_island_start", "phase", "switch_cost"];
const WATTS_PER_KW = 1000;
const DEFAULT_VEHICLE_PREFERENCES = {target_soc: 80, departure_time: "07:00"};
let token = "", current, energySources, draft, editing = false, selectedId = null, editOriginId = null;
onBrowserSignOut(() => { token = ""; });
let configurationLoadVersion = 0;
const api = applianceSettingsApi(base, () => token, ["Each stage must increase both AC and battery power"]);
const saveState = new SaveBar({form: "settings", bar: "ev-save-bar", save: "save", discard: "refresh", status: "dirty", read: () => draft, canSave: () => editing && !needsVehicleBasics()});
find("refresh").textContent = message("Cancel");
find("settings").hidden = true;
function node(tag, text) { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; }
/** Restore editor actions after SaveBar processes the same bubbling change event. */
function changed() { saveState.update(); queueMicrotask(syncEditor); }
/** Select one existing identity without merging vehicle and charge-point configuration models. */
function selected() { return draft?.vehicles.find(row => row.id === selectedId) || draft?.points.find(row => row.id === selectedId); }
/** Show precise display kW while physical configuration retains whole watts. */
function power(value) { return Number.isFinite(value) ? (value / WATTS_PER_KW).toLocaleString(undefined, {minimumFractionDigits: 1, maximumFractionDigits: 3}) + " kW" : message("Unavailable"); }
/** Keep source-derived names separate from immutable OEP identities. */
function displayName(row, vehicle) {
    if (!vehicle) return current.energy_consumers.find(source => source.entity_id === row.energy_entity)?.name || current.points.find(saved => saved.id === row.id)?.name || message("New charge point");
    const source = current.catalogue.entities.find(entity => entity.entity_id === row.soc_entity);
    return (vehicle ? current.vehicles : current.points).find(saved => saved.id === row.id)?.name || (vehicle ? sourceName({device_name: source?.device_name, entity_id: source?.entity_id}, source?.integration_name || message("New vehicle")) : message("New charge point"));
}
/** New vehicles can save with default preferences once their source and physical limits are ready. */
function needsVehicleBasics() {
    const row = selected();
    if (!editing || !row) return false;
    if (!draft.vehicles.includes(row)) return false;
    if (current.vehicles.some(car => car.id === row.id)) return false;
    const basics = find("vehicles").querySelector(":scope > section:not([hidden]) > details[data-ev-section=basics]");
    return [...(basics?.querySelectorAll("[required],[data-required]") ?? [])].some(field =>
        field.dataset.required === "true" ? !field.dataset.value : (!field.value || !field.validity.valid));
}
/** Keep the same vehicle sections and compact summaries in view and edit mode. */
function vehicleSections(parent, name, opened, row, editable = false) {
    return Object.fromEntries(VEHICLE_SECTIONS.map(([key, title]) => {
        const group = node("details"), summary = node("summary"), body = node("div");
        group.className = "ev-group"; group.dataset.evSection = key; group.name = name;
        summary.append(node("strong", message(title)), node("small", sectionSummary(row, key)));
        body.className = editable ? "ev-group-body settings-fields" : "ev-group-body";
        group.append(summary, body); parent.append(group); group.open = opened === key;
        return [key, body];
    }));
}
/** Summarize the values that distinguish the four vehicle sections when closed. */
function sectionSummary(row, section) {
    switch (section) {
        case "basics": return basicsSummary(row);
        case "recognition": return recognitionSummary(row);
        case "profile": return chargingProfileSummary(row);
        default: return message("{0} target, {1}", percentage(row.target_soc), row.departure_time || message("no departure time"));
    }
}

/** Summarize identity and physical vehicle limits from the same draft as the controls. */
function basicsSummary(row) {
    if (!row.soc_entity || !row.capacity_kwh || !row.maximum_w) return message("Battery sensor, usable capacity and AC power required");
    const source = current.catalogue.entities.find(entity => entity.entity_id === row.soc_entity);
    return message("{0}: {1} kWh, maximum {2}", source?.name || row.soc_entity, row.capacity_kwh.toLocaleString(), power(row.maximum_w));
}

/** State the count of configured optional recognition signals. */
function recognitionSummary(row) {
    const count = ["connected_entity", "charging_entity", "location_entity"].filter(key => row[key]).length;
    if (!count) return message("Optional Home Assistant sources");
    return message(count === 1 ? "{0} source linked" : "{0} sources linked", count);
}

/** Summarize the effective AC curve shown in the vehicle profile. */
function chargingProfileSummary(row) {
    const phases = vehicleChargingPhases(row);
    if (!phases) return message("No effective charging curve");
    const stages = phases === row.charging_phases ? row.efficiency_stages : current.efficiency_defaults[phases];
    const count = stages.length;
    const mode = phaseCountLabel(phases);
    return message(count === 1 ? "{0}: {1} efficiency stage" : "{0}: {1} efficiency stages", mode, count);
}

/** Disable controls until editing is ready. Keep hidden and stage-limit controls locked. */
function lockDraftControls(locked) {
    for (const section of document.querySelectorAll("#vehicles > section, #points > section")) {
        for (const control of section.querySelectorAll("input, select, button")) {
            const stageLimited = control.dataset.stageLimit === "true";
            control.disabled = locked || !editing || section.hidden || stageLimited || Boolean(control.closest("[data-ere-fields][hidden]"));
        }
    }
}

/** Collapse and hide later sections until the basics are complete, and refresh their summaries. */
function syncVehicleSections(row, missingBasics) {
    for (const group of find("vehicles").querySelectorAll("section:not([hidden]) > details.ev-group")) {
        const key = group.dataset.evSection;
        group.hidden = missingBasics && key !== "basics";
        if (group.hidden) group.open = false;
        group.querySelector("summary small").textContent = sectionSummary(row, key);
    }
}

/** Use the same read-only, Edit and Cancel boundary as the other Appliances editors. */
function syncEditor() {
    const locked = saveState.busy || !saveState.ready;
    lockDraftControls(locked);
    const row = selected(), missingBasics = needsVehicleBasics();
    syncVehicleSections(row, missingBasics);
    syncEditorVisibility(row, locked, missingBasics);
    for (const id of ["save", "refresh"]) find(id).hidden = !editing;
    for (const id of ["edit-ev", "add-ev", "ev-more"]) find(id).hidden = editing;
    if (editing && !saveState.busy) find("refresh").disabled = false;
}
/** Restore the selected empty, draft or saved view along with its instructional text. */
function syncEditorVisibility(row, locked, missingBasics) {
    find("ev-device-select").disabled = locked || editing || !row;
    find("edit-ev").disabled = locked || !selected(); find("add-ev").disabled = locked;
    find("ev-editor").hidden = !editing; find("ev-summary").hidden = editing;
    find("ev-description").textContent = message(missingBasics
        ? "Connect the battery sensor and enter the vehicle limits first."
        : editing ? "Changes are applied after Save." : "Choose Edit settings to make changes.");
}

/** Retain precise numeric drafts while target SoC shows one decimal when idle and exact values during editing. */
function input(card, row, {key, label, help, type = "number", limits = {}, accessibleLabel = label}) {
    const wrapper = node("label"), control = node("input"); wrapper.className = "ev-field"; wrapper.append(node("span", message(label))); control.type = type; control.required = true;
    control.setAttribute("aria-label", message(accessibleLabel));
    const watts = ["maximum_w", "minimum_w", "power_w"].includes(key);
    Object.assign(control, limits); if (["target_soc", "efficiency_percent"].includes(key)) percentageInput(control, row[key]); else control.value = row[key] === null || row[key] === undefined || row[key] === "" ? "" : watts ? row[key] / WATTS_PER_KW : row[key]; control.dataset.field = key;
    control.oninput = () => { const value = type === "number" ? inputNumber(control) : control.value; row[key] = watts && value !== null ? Math.round(value * WATTS_PER_KW) : value; changed(); };
    wrapper.append(control); if (help) wrapper.append(node("small", message(help))); card.append(wrapper); return control;
}
/** Render a selector for the allowed values of an editable setting. */
function select(card, row, {key, label, help, options}) {
    const wrapper = node("label"), control = node("select"); wrapper.className = "ev-field"; wrapper.append(node("span", message(label))); control.required = true; control.dataset.field = key;
    control.setAttribute("aria-label", message(label));
    const blank = node("option", message("Select a source")); blank.value = ""; control.append(blank);
    for (const [value, text] of options) { const option = node("option", text); option.value = value; control.append(option); }
    control.value = row[key] || ""; control.onchange = () => { row[key] = control.value; changed(); };
    wrapper.append(control, node("small", message(help))); card.append(wrapper);
    return control;
}
/** Prefer the paired live charge point before a saved eligible point. */
function vehicleChargingPhases(vehicle, points = draft.points) {
    const active = current.points.find(point => point.vehicle_id === vehicle.id);
    const point = points.find(item => item.id === active?.id && item.vehicle_ids.includes(vehicle.id))
        || points.find(item => item.vehicle_ids.includes(vehicle.id));
    return effectiveChargingPhases(vehicle.charging_phases, point?.phase, current.connection_phases);
}

/** Explain the single-phase template without overwriting the car's three-phase settings. */
function singlePhaseCurveNote() {
    return message("The connection or charge point limits this vehicle to single-phase charging. The single-phase charging curve applies.");
}

/** Edit AC-to-battery conversion on the car, using the same form and save boundary as its limits. */
function chargingEfficiency(card, row) {
    const phases = select(card, row, {key: "charging_phases", label: "AC charging phases",
        help: "A three-phase vehicle can also charge on one phase. The connection and charge point determine the effective charging phases.",
        options: SUPPORTED_PHASE_COUNTS.map(count => [String(count), phaseCountLabel(count)])});
    phases.options[0].textContent = message("Not set (total limit only)");
    phases.required = false;
    const group = node("fieldset");
    group.className = "settings-fields ev-efficiency-stages";
    group.append(node("legend", message("Charging efficiency stages")));
    card.append(group);

    const defaults = () => structuredClone(current.efficiency_defaults[row.charging_phases]);
    const drawStages = () => {
        const effective = vehicleChargingPhases(row);
        group.hidden = !effective;
        while (group.children.length > 1) group.lastElementChild.remove();
        if (group.hidden) return;
        if (effective !== row.charging_phases) {
            const effectiveCurve = node("div");
            effectiveCurve.className = "ev-effective-curve";
            settingsSummary(effectiveCurve, [[null, current.efficiency_defaults[effective].map(stage =>
                [power(stage.power_w), percentage(stage.efficiency_percent)])]]);
            effectiveCurve.append(node("p", singlePhaseCurveNote()));
            group.append(effectiveCurve);
            return;
        }
        group.append(node("p", message("Order the stages from lowest to highest AC power.")));
        const headings = node("div"); headings.className = "ev-stage-row ev-stage-labels";
        headings.append(node("span", message("AC power (kW)")), node("span", message("Efficiency (%)")));
        group.append(headings);
        row.efficiency_stages.forEach((stage, index) => {
            const position = index + 1;
            const fields = node("div"); fields.className = "ev-stage-row";
            const remove = node("button", "×");
            remove.type = "button"; remove.className = "secondary";
            remove.setAttribute("aria-label", message("Remove stage {0}", position));
            remove.dataset.stageLimit = String(row.efficiency_stages.length === 1);
            remove.onclick = () => {
                row.efficiency_stages.splice(index, 1);
                drawStages(); changed(); group.querySelectorAll("input")[Math.min(index, row.efficiency_stages.length - 1) * 2].focus();
            };
            input(fields, stage, { key: "power_w", label: "AC power (kW)", help: "", limits: {min: 0.001, max: 100, step: 0.001}, accessibleLabel: message("Stage {0} AC power (kW)", position) });
            input(fields, stage, { key: "efficiency_percent", label: "Efficiency (%)", help: "", limits: {min: 1, max: 100, step: "any"}, accessibleLabel: message("Stage {0} efficiency (%)", position) });
            fields.append(remove); group.append(fields);
        });
        const actions = node("div"); actions.className = "ev-stage-actions";
        const add = node("button", message("Add stage")), reset = node("button", message("Restore defaults"));
        add.type = reset.type = "button"; add.className = reset.className = "secondary";
        add.dataset.stageLimit = String(row.efficiency_stages.length >= current.max_efficiency_stages);
        add.onclick = () => {
            row.efficiency_stages.push({power_w: null, efficiency_percent: row.efficiency_stages.at(-1).efficiency_percent});
            drawStages(); changed(); group.querySelectorAll("input[data-field=power_w]")[row.efficiency_stages.length - 1].focus();
        };
        reset.onclick = () => {
            row.efficiency_stages = defaults();
            drawStages(); changed(); group.querySelector("input").focus();
        };
        actions.append(add, reset); group.append(actions);
        syncEditor();
    };
    phases.onchange = () => {
        if (phases.value) {
            row.charging_phases = Number(phases.value);
            row.efficiency_stages = defaults();
        } else {
            delete row.charging_phases;
            delete row.efficiency_stages;
        }
        drawStages(); changed();
    };
    drawStages();
}
/** A different car's SoC must not retain the previous car's recognition bindings. */
function setSocSource(row, source) {
    if (row.soc_entity !== source) for (const field of ["connected_entity", "charging_entity", "location_entity"]) delete row[field];
    row.soc_entity = source;
}
/** Percentage SoC may omit HA's optional battery class, but incompatible classes remain excluded. */
function isVehicleSoc(entity) { return entity.device_entry_type !== "service" && entity.entity_id.startsWith("sensor.") && entity.unit === "%" && ["battery", ""].includes(entity.device_class); }
const RECOGNITION_FIELDS = [
    ["connected_entity", "Vehicle plugged in", "binary_sensor.", "plug", "Optional. This car's cable status helps distinguish it before charging starts. If the integration only exposes a text or state sensor, use a Home Assistant template binary sensor."],
    ["charging_entity", "Vehicle charging", "binary_sensor.", "battery_charging", "Optional. This car's charging status supports recognition after charging starts. If the integration only exposes a text or state sensor, use a Home Assistant template binary sensor."],
    ["location_entity", "Vehicle location", "device_tracker.", null, "Optional. Only Home or Away and the sample time are sent. Exact coordinates are not sent to the planner."],
];

/** Request fresh Home Assistant choices without replacing the open settings draft. */
async function refreshEvCatalogue() {
    const opening = current;
    return fetchSourceChoice(api, "ev", AbortSignal.timeout(SOURCE_WAIT_MS), catalogue => {
        if (current !== opening) return;
        current.catalogue = catalogue;
        return catalogue.entities;
    });
}

/** Use device identity first, or the same integration instance for device-less sources. */
function recognitionCandidates(source) {
    if (!source) return [];
    return current.catalogue.entities.filter(entity => source.device_id
        ? entity.device_id === source.device_id
        : source.integration_id && entity.integration_id === source.integration_id);
}

/** Set a unique offered default only when editing a previously unset recognition field. */
function defaultRecognitionSource(row, field, options, deviceClass) {
    if (!editing || row[field] !== undefined) return;
    const preferred = options.filter(entity => !deviceClass || entity.device_class === deviceClass);
    row[field] = preferred.length === 1 ? preferred[0].entity_id : null;
}

/** Offer compatible sources across integrations and infer defaults only from the same vehicle. */
function recognitionSources(card, row) {
    const entities = current.catalogue.entities;
    const socSource = entities.find(entity => entity.entity_id === row.soc_entity);
    const candidates = recognitionCandidates(socSource);
    for (const [field, label, domain, deviceClass, help] of RECOGNITION_FIELDS) {
        const matches = entity => entity.entity_id.startsWith(domain);
        if (socSource) defaultRecognitionSource(row, field, candidates.filter(matches), deviceClass);
        createSensorTrigger(card, {
            label: message(label), help: message(help), field, value: row[field] || "",
            entities, matches, preferredSource: socSource,
            allowNone: true, noneLabel: message("Not provided"), emptyLabel: message("Not provided"),
            emptyMessage: message("No compatible sources are available. Recognition can use the other configured evidence."),
            className: "ev-field sensor-field", title: message(label),
            refresh: refreshEvCatalogue,
            onChange: next => { row[field] = next || null; changed(); },
        });
    }
}

/** Search all binary sensors without guessing that any one of them means plugged in. */
function connectedSource(card, row) {
    const group = node("fieldset");
    group.className = "settings-fields ev-charge-point-fields";
    group.append(node("legend", message("Physical connection")));
    card.append(group);
    const candidates = current.catalogue.entities.filter(entity => entity.entity_id.startsWith("binary_sensor."));
    createSensorTrigger(group, {
        label: message("Vehicle connected"),
        help: message("Choose a sensor that stays On while plugged in, even when charging is paused. Charging, door and fault sensors do not establish a connection."),
        field: "connected_entity", value: row.connected_entity || "", entities: candidates,
        matches: entity => entity.entity_id.startsWith("binary_sensor."),
        note: message("Only binary sensors are listed."), emptyLabel: message("Select a source"),
        title: message("Vehicle connected"), className: "ev-field sensor-field",
        refresh: refreshEvCatalogue,
        onChange: next => { row.connected_entity = next; changed(); },
    });
}
/** List the charge points whose final allowed vehicle this would remove. */
function dependentChargePoints(row) {
    if (!draft.vehicles.includes(row)) return [];
    return draft.points.filter(point => point.vehicle_ids.includes(row.id) && point.vehicle_ids.every(id => id === row.id));
}

/** Confirmation can no longer act on a different loaded draft or selected row. */
function removalStillApplies(row, openingDraft, openingId) {
    if (saveState.busy || saveState.dirty) return false;
    return draft === openingDraft && selectedId === openingId && selected() === row;
}

/** Stage removal in the same draft that the versioned settings save will validate. */
function stageRemoval(row) {
    editOriginId = selectedId;
    const rows = draft.vehicles.includes(row) ? draft.vehicles : draft.points;
    rows.splice(rows.indexOf(row), 1);
    if (rows === draft.vehicles) {
        for (const point of draft.points) point.vehicle_ids = point.vehicle_ids.filter(id => id !== row.id);
    }
    editing = true;
    render();
    changed();
}

/** Stage a confirmed removal through versioned Save, keeping Cancel and archived history intact. */
async function removeSelected() {
    find("ev-more").open = false;
    const row = selected();
    if (saveState.busy || saveState.dirty || !row) return;
    const dependent = dependentChargePoints(row);
    if (dependent.length) {
        saveState.update(message("This vehicle is the only allowed vehicle for: {0}. Edit or remove the listed charge points first.", dependent.map(point => displayName(point, false)).join(", ")));
        return;
    }
    const openingDraft = draft, openingId = selectedId;
    const vehicle = draft.vehicles.includes(row);
    const confirmed = await confirmAction({
        title: message(vehicle ? "Remove vehicle?" : "Remove charge point?"),
        message: message("{0} will be removed from these settings.\n\nHome Assistant sources and historical evidence are retained. Choose Save settings to apply the removal. Cancel in the editor restores the saved settings.", displayName(row, vehicle)),
        confirmLabel: message(vehicle ? "Remove vehicle" : "Remove charge point"),
        returnFocus: find("ev-more").querySelector("summary"),
    });
    if (confirmed && removalStillApplies(row, openingDraft, openingId)) stageRemoval(row);
}

/** Render the existing vehicle and charge-point configuration without operational controls. */
function render() {
    const all = [...draft.vehicles, ...draft.points];
    if (!all.some(row => row.id === selectedId)) selectedId = all[0]?.id || null;
    find("ev-empty").hidden = Boolean(selectedId); find("ev-detail").hidden = !selectedId;
    const openByVehicle = new Map([...find("vehicles").children].map(card => [
        card.dataset.vehicleId, card.querySelector("details.ev-group[open]")?.dataset.evSection,
    ]));
    find("vehicles").replaceChildren(); find("points").replaceChildren();
    for (const row of draft.vehicles) renderVehicleEditor(row, openByVehicle);
    for (const row of draft.points) renderChargePointEditor(row);
    renderDeviceSelector();
    renderSummary(); saveState.update();
    syncEditor();
}
/** Keep the same section and compatible SoC options for a vehicle's draft. */
function renderVehicleEditor(row, openByVehicle) {
    const card = node("section"); card.dataset.vehicleId = row.id; card.hidden = row.id !== selectedId;
    const opened = openByVehicle.has(row.id) ? openByVehicle.get(row.id)
        : current.vehicles.some(car => car.id === row.id) ? undefined : "basics";
    const {basics, recognition, profile, preferences} = vehicleSections(card, "edit-" + row.id, opened, row, true);
    const socTrigger = createSensorTrigger(basics, {
        label: message("Vehicle state of charge"),
        help: message("Choose the sensor that reports this car's battery percentage."),
        field: "soc_entity", value: row.soc_entity || "",
        entities: current.catalogue.entities.filter(isVehicleSoc), matches: isVehicleSoc,
        note: message("Only compatible battery percentage sensors are listed."),
        emptyMessage: message("No compatible battery sensor was found. Refresh Home Assistant sources to check again."),
        title: message("Vehicle state of charge"), className: "ev-field sensor-field",
        refresh: refreshEvCatalogue,
        onChange: next => { setSocSource(row, next); render(); changed(); },
    });
    socTrigger.button.dataset.required = "true";
    recognitionSources(recognition, row);
    const advanced = node("details"); advanced.append(node("summary", message("Optional original sample timestamp")));
    const stamp = input(advanced, row, { key: "soc_timestamp_attribute", label: "SoC timestamp attribute", help: "Original sample timestamps are detected when supplied in common timestamp attributes. Optionally enter an exact attribute name to override detection. An old value remains a labelled last-known estimate.", type: "text" }); stamp.required = false; stamp.oninput = () => { row.soc_timestamp_attribute = stamp.value || null; changed(); }; recognition.append(advanced);
    input(basics, row, { key: "capacity_kwh", label: "Usable battery capacity (kWh)", help: "Usable energy, not the manufacturer's gross pack size.", limits: {min: 0.1, max: 1000, step: 0.1} });
    input(basics, row, { key: "maximum_w", label: "Maximum vehicle AC charging power (kW)", help: "The car's own AC limit. The lower of this and the charge point limit applies.", limits: {min: 0.001, max: 100, step: 0.001} });
    chargingEfficiency(profile, row);
    input(preferences, row, { key: "target_soc", label: "Target state of charge (%)", help: "Default battery percentage for a newly planned charging request. Each request can override it.", limits: {min: 0, max: 100, step: "any"} });
    input(preferences, row, { key: "departure_time", label: "Default departure time", help: "Local Home Assistant time for a new automatic request when this car connects without a planned request. Existing requests retain their own departure.", type: "time" });
    find("vehicles").append(card);
}

/** Render the Energy-owned sources, control limits and permitted vehicles for a draft charger. */
function renderChargePointEditor(row) {
    const card = node("section");
    card.className = "settings-fields";
    card.hidden = row.id !== selectedId;
    card.append(node("h3", message("Home Assistant sources")));
    appendChargePointSources(card, row);
    const refreshPhases = appendChargePointLimits(card, row);
    if (current.island_mode_configured && row.control !== "read_only") appendIslandStartToggle(card, row, changed);
    appendAllowedVehicles(card, row, refreshPhases);
    if (current.ere_available) renderEreEditor(card, row);
    find("points").append(card);
}

/** Display the fixed Energy source identities and keep live power evidence in the draft. */
function appendChargePointSources(card, row) {
    const energySource = current.energy_consumers.find(source => source.entity_id === row.energy_entity);
    if (editing && energySource) row.power_entity = energySource.power_entity || "";

    const sources = node("div");
    sources.className = "ev-energy-sources";
    const energy = node("code", row.energy_entity);
    energy.dataset.field = "energy-source";
    sources.append(node("h4", message("Energy source")), energy);
    if (!energySource) {
        sources.append(node("p", message("This device is no longer configured in Home Assistant Energy. Restore it there, then refresh Home Assistant sources.")));
    }

    sources.append(node("h4", message("Power source")));
    if (row.power_entity) {
        const power = node("code", row.power_entity);
        power.dataset.field = "power-source";
        sources.append(power);
    } else {
        sources.append(node("p", message("Configure device power consumption in Home Assistant Energy, then refresh Home Assistant sources before saving.")));
    }
    card.append(sources);
    connectedSource(card, row);
}

/** Show the effective phase count for each allowed vehicle as the charger draft changes. */
function renderChargePointPhasePreview(preview, point) {
    preview.replaceChildren();
    const effectivePhases = [];
    for (const car of draft.vehicles.filter(vehicle => point.vehicle_ids.includes(vehicle.id))) {
        const phases = effectiveChargingPhases(car.charging_phases, point.phase, current.connection_phases);
        if (!phases) continue;
        effectivePhases.push([
            displayName(car, true),
            phaseCountLabel(phases),
        ]);
    }
    if (effectivePhases.length) {
        settingsSummary(preview, [[message("Effective charging phases"), effectivePhases]]);
    }
}

/** Show only the control limits applicable to the selected capability. */
function appendChargePointLimits(card, row) {
    const phase = select(card, row, {
        key: "phase", label: "Charge point phase",
        help: "Without a phase assignment, only the total import limit applies to this charge point.",
        options: phaseOptions().filter(([value]) => value),
    });
    phase.options[0].textContent = phaseLabel("");
    phase.required = false;
    const preview = node("section");
    preview.className = "ev-phase-preview";
    preview.setAttribute("aria-live", "polite");
    card.append(preview);
    const refreshPhases = () => renderChargePointPhasePreview(preview, row);
    phase.addEventListener("change", refreshPhases);
    refreshPhases();
    card.append(node("h3", message("Charging limits")));
    const control = select(card, row, { key: "control", label: "Control capability", help: "Physical actions remain in your HA automation. Measurement only never produces a charging request.", options: [["read_only", message("Measurement only")], ["on_off", message("On/off at fixed power")], ["variable", message("Variable power")]] });
    control.parentElement.style.gridColumn = "1 / -1";
    control.onchange = () => { row.control = control.value; row.minimum_w = row.control === "variable" ? "" : 0; render(); changed(); };
    const minimum = input(card, row, { key: "minimum_w", label: "Minimum active charging power (kW)", help: "Lowest power for variable charging only. On/off charging uses the lower of the point and vehicle maxima. Off remains available.", limits: {min: 0, max: 100, step: 0.001} });
    minimum.required = row.control === "variable";
    minimum.parentElement.hidden = row.control !== "variable";
    input(card, row, { key: "maximum_w", label: "Maximum charging power (kW)", help: "Point/cable upper limit, not a required vehicle rating. An 11 kW point can charge a 3.68 kW car at 3.68 kW. Set each car's actual AC limit under Vehicles.", limits: {min: 0.001, max: 100, step: 0.001} });
    const switchCost = input(card, row, { key: "switch_cost", label: "Switch cost (per switch)", help: "Charged for every on/off transition of this charge point, in the contract currency. It discourages repeated switching. Leave at zero to disable.", limits: {min: 0, max: 100, step: "any"} });
    switchCost.required = false;
    switchCost.parentElement.hidden = row.control === "read_only";
    return refreshPhases;
}

/** Separate related controls with a rule while keeping an accessible fieldset. */
function appendChargePointSection(card, group) {
    const section = node("div");
    section.className = "ev-charge-point-section";
    group.classList.add("ev-charge-point-fields");
    section.append(group);
    card.append(section);
}

/** Retain explicit allowed-vehicle decisions in the same charge-point draft. */
function appendAllowedVehicles(card, row, refreshPhases) {
    const group = node("fieldset");
    group.append(node("legend", message("Allowed vehicles")));
    for (const car of draft.vehicles) {
        const label = node("label"), check = node("input");
        check.type = "checkbox";
        check.checked = row.vehicle_ids.includes(car.id);
        check.onchange = () => {
            row.vehicle_ids = check.checked
                ? [...row.vehicle_ids, car.id] : row.vehicle_ids.filter(id => id !== car.id);
            refreshPhases();
            changed();
        };
        label.append(check, node("span", current.vehicles.find(vehicle => vehicle.id === car.id)?.name || car.soc_entity || message("New vehicle")));
        group.append(label);
    }
    appendChargePointSection(card, group);
}

/** Use the existing charger form and save bar for a Dutch installation's ERE policy. */
function renderEreEditor(card, row) {
    const group = node("fieldset"), label = node("label"), enabled = node("input");
    group.append(node("legend", message("Renewable charging credits (ERE)")));
    enabled.type = "checkbox"; enabled.checked = Boolean(row.ere);
    label.append(enabled, node("span", message("Include ERE in planning"))); group.append(label);
    const fields = node("div"); fields.className = "settings-fields"; fields.dataset.ereFields = ""; group.append(fields);
    const shared = draft.points.find(point => point.id !== row.id && point.ere)?.ere;
    const settings = row.ere || (shared ? {...shared} : {period: "quarter", rate: null});
    const period = select(fields, settings, { key: "period", label: "Booking period", help: "Use the period your ERE provider books. Participating charge points share the period and rate.", options: [["quarter", message("Calendar quarter")], ["year", message("Calendar year")]] });
    const rate = input(fields, settings, { key: "rate", label: "Net compensation (EUR/kWh)", help: "Enter the amount you receive per eligible kWh, after provider costs.", limits: {min: 0.000001, max: 100, step: "any"} });
    function applyEnabled() {
        fields.hidden = !enabled.checked;
        period.disabled = rate.disabled = !enabled.checked;
    }
    enabled.onchange = () => { row.ere = enabled.checked ? settings : null; applyEnabled(); changed(); };
    applyEnabled();
    appendChargePointSection(card, group);
}

/** Show measured progress under the selected charge point and label the shared cap explicitly. */
function ereFacts(pointId) {
    const saved = current.points.find(point => point.id === pointId);
    const booking = current.ere_booking;
    if (!saved?.ere) return [[message("Status"), message("Off")]];
    const facts = [
        [message("Booking period"), message(saved.ere.period === "quarter" ? "Calendar quarter" : "Calendar year")],
        [message("Net compensation"), money(saved.ere.rate) + " EUR/kWh"],
    ];
    if (booking) {
        const dates = {dateStyle: "medium", timeStyle: undefined};
        const lastDay = new Date(Date.parse(booking.end) - 1);
        facts.push([message("Current period"), `${when(booking.start, dates)} – ${when(lastDay, dates)}`]);
    }
    if (booking?.overlapping_meters) return [...facts, [message("Period totals"), message("Use separate charge point and gross grid import meters in Home Assistant Energy.")]];
    const charged = booking?.chargers?.[pointId];
    if (!booking?.through || !Number.isFinite(charged)) return [...facts, [message("Period totals"), message("Waiting for matching Home Assistant meter history")]];
    const energy = value => value.toLocaleString(undefined, {maximumFractionDigits: 2}) + " kWh";
    return [...facts,
        [message("Measured through"), when(booking.through)],
        [message("Charged at this point"), energy(charged)],
        [message("Gross grid import for installation"), energy(booking.gross_import_kwh)],
        [message("Eligible charging for installation"), energy(booking.eligible_kwh)],
        [message("Estimated compensation for installation"), `${money(booking.estimated_income)} EUR`],
    ];
}

/** Record the same stable OEP identity in both saved categories' selector options. */
function renderDeviceSelector() {
    const selector = find("ev-device-select"); selector.replaceChildren();
    for (const [rows, label, vehicle] of [[draft.vehicles, "Vehicles", true], [draft.points, "Charge points", false]]) {
        if (!rows.length) continue;
        const group = node("optgroup"); group.label = message(label);
        for (const row of rows) { const option = node("option", displayName(row, vehicle) + message(vehicle ? ": Vehicle" : ": Charge point")); option.value = row.id; group.append(option); }
        selector.append(group);
    }
    selector.value = selectedId || "";
}

/** Show saved sources, charging settings and defaults. Preserve the open section for the same vehicle. */
function renderSavedVehicle(overview, row) {
    const capacity = Number.isFinite(row.capacity_kwh)
        ? row.capacity_kwh.toLocaleString(undefined, {maximumFractionDigits: 3}) + " kWh" : message("Unavailable");
    const basicsFacts = [
        [message("State of charge"), row.soc_entity, true],
        [message("Usable battery"), capacity],
        [message("Maximum AC power"), power(row.maximum_w)],
    ];
    const effective = vehicleChargingPhases(row, current.points);
    const stages = effective === row.charging_phases ? row.efficiency_stages : current.efficiency_defaults[effective];
    const capability = row.charging_phases ? phaseCountLabel(row.charging_phases)
        : message("Not set (total limit only)");
    const efficiency = [[message("Vehicle capability"), capability]];
    if (effective) efficiency.push(
        [message("Effective charging phases"), phaseCountLabel(effective)],
        ...stages.map(stage => [power(stage.power_w), percentage(stage.efficiency_percent)]),
    );
    const opened = overview.dataset.vehicleId === row.id
        ? overview.querySelector("details.ev-group[open]")?.dataset.evSection : undefined;
    overview.replaceChildren(); overview.dataset.vehicleId = row.id;
    const {basics, recognition, profile, preferences} = vehicleSections(overview, "saved-vehicle", opened, row);
    settingsSummary(basics, [[null, basicsFacts]]);
    settingsSummary(recognition, [[null, [
        [message("Vehicle plugged in"), row.connected_entity, true],
        [message("Vehicle charging"), row.charging_entity, true],
        [message("Vehicle location"), row.location_entity, true],
        [message("Original SoC sample timestamp"), row.soc_timestamp_attribute || message("Automatic")],
    ]]]);
    settingsSummary(profile, [[null, efficiency]]);
    if (effective && effective !== row.charging_phases) profile.append(node("p", singlePhaseCurveNote()));
    settingsSummary(preferences, [[null, [[message("Target SoC"), percentage(row.target_soc)], [message("Departure time"), row.departure_time]]]]);
}

/**
 * Clear the saved vehicle's open-section state. Show Energy sources and charger
 * limits, including minimum power only for variable control.
 */
function renderSavedChargePoint(overview, row) {
    const sourceFacts = [
        [message("Consumption meter"), row.energy_entity, true],
        [message("Measured power"), row.power_entity, true],
        [message("Connection status"), row.connected_entity, true],
    ];
    const limits = [
        [message("Control"), message({read_only: "Measurement only", on_off: "On/off at fixed power", variable: "Variable power"}[row.control])],
    ];
    if (row.control === "variable") limits.push([message("Minimum active power"), power(row.minimum_w)]);
    limits.push([message("Maximum charging power"), power(row.maximum_w)]);
    limits.push([message("Charge point phase"), phaseLabel(row.phase)]);
    if (Number.isFinite(row.switch_cost) && row.switch_cost > 0) limits.push([message("Switch cost"), money(row.switch_cost) + " " + message("per switch")]);
    const vehicles = row.vehicle_ids.map(id => {
        const car = draft.vehicles.find(item => item.id === id);
        return car ? displayName(car, true) : id;
    }).join(", ") || message("None");
    limits.push([message("Allowed vehicles"), vehicles]);
    delete overview.dataset.vehicleId;
    const sections = [["Home Assistant sources", sourceFacts], ["Charging capability", limits]];
    if (current.ere_available) sections.push(["Renewable charging credits (ERE)", ereFacts(row.id)]);
    settingsSummary(overview, sections);
}

/** Use confirmed vehicle preferences or charge-point status, with fallbacks for unsaved devices. */
function renderRequestSummary(row, vehicle) {
    find("ev-request-title").textContent = message(vehicle ? "Charging request" : "Charging sessions");
    find("ev-request-description").textContent = message(vehicle ? "Target state of charge and departure remain available under Energy and through the HA integration." : "Connection, automatic vehicle recognition and charging evidence remain under Energy. Recognition is checked for each physical connection.");
    const saved = (vehicle ? current.vehicles : current.points).find(item => item.id === row.id);
    const preferences = saved ?? DEFAULT_VEHICLE_PREFERENCES;
    settingsSummary(find("ev-request-summary"), [[vehicle && !saved ? "Initial defaults" : "Saved defaults",
        vehicle ? [["Target SoC", percentage(preferences.target_soc)], ["Departure time", preferences.departure_time]]
            : [["Status", saved?.status ? message(optionLabel(saved.status)) : message("Not saved yet")]]]]);
}
/** Show only saved type-specific configuration, with operational preferences kept in the side panel. */
function renderSummary() {
    const row = selected();
    if (!row) { find("ev-summary").replaceChildren(); find("ev-request-summary").replaceChildren(); return; }
    const vehicle = draft.vehicles.includes(row);
    find("ev-title").textContent = displayName(row, vehicle); find("ev-kind").textContent = message(vehicle ? "Vehicle" : "Charge point");
    const overview = find("ev-summary");
    if (vehicle) renderSavedVehicle(overview, row);
    else renderSavedChargePoint(overview, row);
    renderRequestSummary(row, vehicle);
}
/** Adopt only the latest paired configuration read. Keep SaveBar transitions atomic. */
async function load(selection = selectedId) {
    const version = ++configurationLoadVersion;
    const results = await Promise.allSettled([api("v1/ev"), api("v1/consumers?view=settings")]);
    if (version !== configurationLoadVersion) return;
    try {
        const failed = results.find(result => result.status === "rejected");
        if (failed) throw failed.reason;
        [current, energySources] = results.map(result => result.value); useHomeAssistantTimezone(current.timezone);
        current.energy_consumers = energySources.options;
        draft = {vehicles: current.vehicles.map((row) => Object.fromEntries(VEHICLE_FIELDS.map((key) => [key, structuredClone(row[key])]))), points: current.points.map((row) => Object.fromEntries(POINT_FIELDS.map((key) => [key, structuredClone(row[key])])))};
        find("vehicles").replaceChildren(); find("ev-summary").replaceChildren();
        selectedId = selection; editing = false; find("connect").hidden = true; find("settings").hidden = false; find("status").textContent = message(current.issue || ""); render(); saveState.loaded(); syncEditor();
    } catch (error) { find("status").textContent = message(error.message); saveState.update(message(error.message)); }
}
/** Refresh energySources ownership and current.energy_consumers choices without replacing draft overrides.
 * Discard results while settings are busy or another configuration has replaced the read's owner.
 */
const refreshSources = sourceRefresh(api, "ev", find("refresh-ev-sources"), find("status"), async (catalogue, signal) => {
    const opening = current;
    if (saveState.busy || !opening) return;
    const refreshed = await api("v1/consumers?view=settings", undefined, signal);
    if (saveState.busy || current !== opening) return;
    current.catalogue = catalogue;
    energySources = refreshed;
    current.energy_consumers = refreshed.options;
    refreshSensorEditor(find("settings"), catalogue.entities, () => {
        if (!saveState.busy && current === opening) retainInputs(render);
    });
});
find("refresh-ev-sources").onclick = () => { if (!saveState.busy) return refreshSources(); };
find("edit-ev").onclick = () => { if (!saveState.busy && selected()) { editOriginId = selectedId; editing = true; syncEditor(); refreshSources(); } };
find("ev-device-select").onchange = event => { if (saveState.busy || editing) return; selectedId = event.target.value; render(); };
find("add-ev").onclick = () => {
    if (saveState.busy || editing || saveState.dirty) return;
    const dialog = find("ev-add-dialog");
    const pointRadio = dialog.querySelector('input[name="ev-add-kind"][value="point"]');
    const pointChoice = find("ev-add-point-choice");
    const note = find("ev-add-note");
    const hasVehicle = (draft?.vehicles?.length || 0) > 0;
    pointRadio.disabled = !hasVehicle;
    pointChoice.style.opacity = hasVehicle ? "" : "0.5";
    if (!hasVehicle) {
        dialog.querySelector('input[name="ev-add-kind"][value="vehicle"]').checked = true;
        note.textContent = message("Add a vehicle first. A charge point can only be configured after at least one vehicle exists.");
        note.hidden = false;
    } else {
        note.hidden = true;
        note.textContent = "";
    }
    dialog.showModal();
};
/** Recheck the latest Energy list before staging the chosen charge point. */
function stageAvailableChargePoint(picked) {
    const source = energySources.options.find(option => option.entity_id === picked.entity_id);
    if (!source || assignedEnergySources(energySources).has(source.entity_id)) {
        find("status").textContent = message("The selected Energy device is no longer available. Refresh Home Assistant sources and choose an available device.");
        return;
    }
    stageNewDevice(false, source);
}

/** Cancel a picker result when its settings owner changed while the modal was open. */
function pickerStillOwnsDraft(picked, opening) {
    if (!picked || current !== opening) return false;
    return !saveState.busy && !editing;
}

/** Refresh Energy availability and stage only a current, available choice. */
async function stagePickedChargePoint() {
    const opening = current;
    saveState.begin(message("Loading Home Assistant Energy devices…"));
    syncEditor();
    try {
        energySources = await api("v1/consumers?view=settings");
        current.energy_consumers = energySources.options;
    } catch (error) {
        find("status").textContent = message(error.message);
        return;
    } finally {
        saveState.end();
        syncEditor();
    }
    if (current !== opening || editing) return;
    find("add-ev").focus();
    const picked = await pickEnergySource(find("source-dialog"), energySources, message("Add charge point"));
    if (pickerStillOwnsDraft(picked, opening)) stageAvailableChargePoint(picked);
}

/** Begin an unsaved device draft with the same typed settings defaults. */
function stageNewDevice(vehicle, source) {
    const row = vehicle
        ? {id: identity(), soc_entity: "", soc_timestamp_attribute: null, capacity_kwh: "", maximum_w: "", ...DEFAULT_VEHICLE_PREFERENCES}
        : {id: identity(), energy_entity: source.entity_id, power_entity: source.power_entity || "", connected_entity: "", minimum_w: 0, maximum_w: "", control: "read_only", vehicle_ids: [], switch_cost: 0};
    editOriginId = selectedId;
    (vehicle ? draft.vehicles : draft.points).push(row);
    selectedId = row.id;
    editing = true;
    render();
    changed();
    refreshSources();
}

find("continue-add-ev").onclick = async () => {
    if (saveState.busy || editing) return;
    const selectedKind = document.querySelector('input[name="ev-add-kind"]:checked')?.value;
    const hasVehicle = (draft?.vehicles?.length || 0) > 0;
    if (selectedKind === "point" && !hasVehicle) {
        find("ev-add-note").hidden = false;
        return;
    }
    const vehicle = selectedKind === "vehicle";
    find("ev-add-dialog").close();
    if (vehicle) {
        stageNewDevice(true, null);
        return;
    }
    await stagePickedChargePoint();
};
find("remove-ev").onclick = removeSelected;
find("reload-ev").onclick = () => { find("ev-more").open = false; return saveState.refresh(load); };
/** Expose the first invalid field before the browser tries to focus a closed section. */
let openingInvalidSection = false;
find("settings").addEventListener("invalid", event => {
    const group = event.target.closest("details.ev-group");
    if (!group || openingInvalidSection) return;
    openingInvalidSection = true; group.open = true;
    // Native validation can run microtasks between invalid events in the same submission.
    setTimeout(() => { openingInvalidSection = false; }, 0);
}, true);
/** Save one shared booking policy when the selected charge point participates. */
function configurationToSave() {
    const policy = current.ere_available && selected()?.ere;
    if (!policy) return draft;
    return {...draft, points: draft.points.map(point => point.ere ? {...point, ere: policy} : point)};
}

find("settings").onsubmit = async (event) => { event.preventDefault(); if (saveState.busy || !editing) return; saveState.begin(); syncEditor(); try { await api("v1/ev/configuration", {configuration: configurationToSave(), expected_version: current.configuration_version}); await load(); } catch (error) { find("status").textContent = message(error.message); saveState.update(message(error.message)); } finally { saveState.end(); syncEditor(); } };
find("refresh").onclick = () => saveState.refresh(() => load(editOriginId), {discard: true}).finally(syncEditor);
find("refresh-evidence").onclick = () => saveState.refresh(load);
find("connect").onsubmit = (event) => { event.preventDefault(); token = find("token").value; load(); };
fetch(base + "setup/session", {redirect: "error"}).then((response) => response.json()).then((session) => { useHomeAssistantTimezone(session.timezone); if (session.ingress || session.authenticated) load(); }).catch((error) => { find("status").textContent = message(error.message); });
