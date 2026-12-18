/** Configure area-based and named applications using the existing thermal settings draft. */
import {message} from "./app-language.js";
import {settingsSummary} from "./appliance-settings-detail.js";
import {applicationFacts, heatSourceFacts, SPACE_HEATING_BUFFER_LABEL} from "./thermal-evidence.js";
import {validBuffer} from "./thermal-buffer-settings.js";

export const SPACE_HEATING = "space_heating";
export const HOT_WATER = "hot_water";
const MINIMUM_FULL_LOAD_POWER_W = 100, MAXIMUM_FULL_LOAD_POWER_W = 12000;

/** Return the saved application type label. */
export function applicationType(application) {
    if (application.buffer) return SPACE_HEATING_BUFFER_LABEL;
    return message(application.kind === SPACE_HEATING ? "Space heating" : "Domestic hot water");
}

/** Validate the preheating margin against the same limits as the saved settings. */
function validMargin(margin) {
    return Number.isFinite(margin) && margin >= 0 && margin <= 3;
}

/** Accept an omitted rating or a whole number of watts in the supported range. */
function validFullLoadPower(power) {
    return power === undefined || (Number.isInteger(power) && power >= MINIMUM_FULL_LOAD_POWER_W && power <= MAXIMUM_FULL_LOAD_POWER_W);
}

/** Reject incomplete edits before submitting the combined thermal draft. */
export function validApplication(application) {
    if (!validBuffer(application)) return false;
    if (application.kind === HOT_WATER) return Boolean(application.name.trim());
    if (!application.area_id) return false;
    if (!application.sources.every(source => validFullLoadPower(source.full_load_power_w))) return false;
    if (!application.sources.some(source => source.allow_scheduling)) return true;
    return Boolean(application.climate_entity) && validMargin(application.maximum_preheat_c);
}

/** Create one text-only form or display element. */
function node(tag, value) {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = value;
    return element;
}

/** Wrap a control with a visible label. */
function field(label, control) {
    const wrapper = node("label", message(label));
    control.setAttribute("aria-label", message(label));
    wrapper.append(control);
    return wrapper;
}

/** Create an explicitly owned settings action. */
function action(label, onClick) {
    const button = node("button", message(label));
    button.type = "button";
    button.className = "secondary";
    button.onclick = onClick;
    return button;
}

/** Group climate entities by selected HA area and retain the explicit existing choice. */
function climateOptions(select, app, catalogue, metadata) {
    const groups = new Map((catalogue.areas || []).map(area => {
        const group = node("optgroup");
        group.label = message("In {0}", area.name);
        return [area.id, group];
    }));
    const local = groups.get(app.area_id), unassigned = node("optgroup");
    unassigned.label = message("No Home Assistant area");
    for (const source of metadata.values()) {
        if (!source.entity_id.startsWith("climate.")) continue;
        const group = groups.get(source.area_id) || unassigned;
        group.append(new Option(source.name + " (" + source.entity_id + ")", source.entity_id));
    }
    const ordered = [local, ...[...groups.values()].filter(group => group !== local), unassigned];
    select.replaceChildren(new Option(message("No thermostat linked"), ""),
        ...ordered.filter(group => group?.childElementCount));
    if (app.climate_entity && !metadata.has(app.climate_entity)) {
        select.add(new Option(message("{0}: Source unavailable", app.climate_entity), app.climate_entity));
    }
    select.value = app.climate_entity || "";
}

/** Offer every eligible Energy source through one modal and an explicit area filter. */
function chooseSource(dialog, app, options, metadata, add) {
    const form = node("form"), title = node("h2", message("Add heat source"));
    title.id = "thermal-source-title";
    const select = node("select");
    select.required = true;
    const all = node("input");
    all.type = "checkbox";
    const allLabel = node("label");
    allLabel.className = "settings-switch";
    allLabel.append(all, node("span", message("Show devices from all areas")));
    allLabel.hidden = app.kind !== SPACE_HEATING;
    const status = node("p");
    status.setAttribute("role", "status");
    const actions = node("div"), confirm = node("button", message("Add source"));
    actions.className = "settings-actions";
    actions.append(confirm, action("Cancel", () => dialog.close()));
    form.append(title, field("Home Assistant Energy device", select), allLabel, status, actions);
    const available = options.filter(option => !app.sources.some(source => source.energy_entity === option.entity_id));
    const update = () => {
        const choices = allLabel.hidden || all.checked ? available :
            available.filter(option => metadata.get(option.entity_id)?.area_id === app.area_id);
        select.replaceChildren(new Option(message("Choose an Energy device"), ""),
            ...choices.map(option => new Option(option.name || option.entity_id, option.entity_id)));
        confirm.disabled = !choices.length;
        status.textContent = choices.length ? "" : message(available.length
            ? "No available devices in this area. Show devices from all areas to see other options."
            : "No additional heat sources are available.");
    };
    all.onchange = update;
    form.onsubmit = event => {
        event.preventDefault();
        if (!select.value) return;
        app.sources.push({energy_entity: select.value, allow_scheduling: false});
        dialog.close();
        add();
    };
    dialog.replaceChildren(form);
    update();
    dialog.showModal();
}

function renderHeatSource(source, option, context) {
    const {app} = context;
    const meter = source.energy_entity;
    const power = option?.power_entity;
    const space = app.kind === SPACE_HEATING;
    const section = node("section");
    section.className = "thermal-heat-source settings-facts-group";
    section.append(node("h4", option?.name || meter), node("h5", message("Energy source")), node("code", meter));
    if (power) section.append(node("h5", message("Power source")), node("code", power));
    const facts = heatSourceFacts(source, space, context);
    if (!facts.length) return section;
    const detail = node("div");
    settingsSummary(detail, [["", facts]]);
    section.append(detail);
    return section;
}

function applicationFields(app, {catalogue, metadata, draft, hasScheduling, rerender, changed}) {
    const fields = node("div");
    fields.className = "settings-fields";
    if (app.kind === SPACE_HEATING) {
        const area = node("select"), climate = node("select");
        area.dataset.field = "heating-area";
        climate.dataset.field = "climate-source";
        area.required = true;
        const occupied = new Set(draft.applications.filter(row => row !== app).map(row => row.area_id));
        area.append(new Option(message("Choose a Home Assistant area"), ""),
            ...(catalogue.areas || []).filter(row => !occupied.has(row.id)).map(row => new Option(row.name, row.id)));
        if (app.area_id && ![...area.options].some(option => option.value === app.area_id)) {
            area.add(new Option(message("{0}: Area unavailable", app.name), app.area_id));
        }
        area.value = app.area_id || "";
        climateOptions(climate, app, catalogue, metadata);
        area.onchange = () => {
            app.area_id = area.value || null;
            app.name = area.value ? area.selectedOptions[0].text : "";
            rerender();
        };
        climate.onchange = () => { app.climate_entity = climate.value || null; changed(); };
        fields.append(field("Heating area", area), field("Temperature and target", climate));
        if (hasScheduling) {
            const margin = node("input");
            margin.type = "number";
            margin.required = true;
            margin.min = "0";
            margin.max = "3";
            margin.step = "any";
            margin.value = app.maximum_preheat_c ?? "";
            margin.oninput = () => { app.maximum_preheat_c = margin.value === "" ? null : margin.valueAsNumber; changed(); };
            const label = field("Maximum preheating (°C)", margin);
            label.append(node("small", message("Degrees above the current thermostat target.")));
            fields.append(label);
        }
    } else {
        const name = node("input");
        name.required = true;
        name.maxLength = 160;
        name.value = app.name;
        name.oninput = () => { app.name = name.value; changed(); };
        fields.append(field("Application name", name));
    }
    return fields;
}

/** Retain invalid entered power for normal draft validation until it is cleared. */
function fullLoadPowerField(source, changed) {
    const power = node("input");
    power.type = "number";
    power.dataset.field = "full-load-power:" + source.energy_entity;
    power.min = MINIMUM_FULL_LOAD_POWER_W;
    power.max = MAXIMUM_FULL_LOAD_POWER_W;
    power.step = "1";
    power.value = source.full_load_power_w ?? "";
    power.oninput = () => {
        if (power.value === "" && !power.validity.badInput) delete source.full_load_power_w;
        else source.full_load_power_w = power.valueAsNumber;
        changed();
    };
    const label = field("Electrical input at full load (W)", power);
    label.append(node("small", message("Use the electrical power drawn at full load in heating mode. Leave blank for forecast only.")));
    return label;
}

/** Apply the scheduling permission before recalculating the application's draft controls. */
function schedulingSwitch(source, space, updateSources) {
    const permit = node("input"), label = node("label");
    permit.type = "checkbox";
    permit.dataset.field = "allow-scheduling:" + source.energy_entity;
    permit.checked = source.allow_scheduling;
    permit.onchange = () => {
        source.allow_scheduling = permit.checked;
        if (!permit.checked && !validFullLoadPower(source.full_load_power_w)) delete source.full_load_power_w;
        updateSources();
    };
    label.className = "settings-switch";
    const permission = node("span", message("Allow scheduling"));
    permit.setAttribute("aria-label", message("Allow scheduling"));
    permission.append(node("small", message(space
        ? "Uses a validated model and a current thermostat target to plan preheating."
        : "Saves your permission for future scheduling.")));
    label.append(permit, permission);
    return label;
}

/** Keep each heat source's controls together with its read-only facts. */
function renderSourceEditor(source, option, context, {changed, updateSources}) {
    const {app} = context;
    const space = app.kind === SPACE_HEATING;
    const section = renderHeatSource(source, option, context);
    section.append(schedulingSwitch(source, space, updateSources));
    if (space && source.allow_scheduling) section.append(fullLoadPowerField(source, changed));
    section.append(action(message("Remove {0}", option?.name || source.energy_entity), () => {
        app.sources = app.sources.filter(row => row !== source);
        updateSources();
    }));
    return section;
}

function renderAddSourceAction({app, current, dialog, sourceActions, rerender}, options, metadata) {
    const occupiedMeters = new Set(current.occupied_meters || []);
    const add = action(message("Add heat source"), () => chooseSource(dialog, app,
        options.filter(option => !occupiedMeters.has(option.entity_id)), metadata, rerender));
    add.id = "add-thermal-source";
    add.classList.remove("secondary");
    if (app.kind === SPACE_HEATING && !app.area_id) add.dataset.requiresArea = "";
    sourceActions.prepend(add);
}

/** Restore confirmed facts in their existing DOM before placing editable sources. */
function renderApplicationSummary(summary, projected, {app, metadata, sourceContext, sourceOption, hasScheduling, space}) {
    settingsSummary(summary, applicationFacts(app, projected, metadata, {space, hasScheduling}));
    const heatSources = node("div");
    if (!sourceContext.editing) {
        heatSources.append(...app.sources.map(source => renderHeatSource(source, sourceOption(source), sourceContext)));
    }
    summary.append(node("h3", message("Heat sources")), heatSources);
    if (!app.sources.length) heatSources.append(node("p", message("No heat sources linked.")));
    return heatSources;
}

/** Present editable source settings without changing the saved summary's authority. */
function renderApplicationEditor({app, current, draft, editor, dialog, sourceActions, rerender, changed}, controls, heatSources) {
    const {catalogue, metadata, options, sourceOption, hasScheduling, space, sourceContext} = controls;
    const fields = applicationFields(app, {catalogue, metadata, draft, hasScheduling, rerender, changed});
    heatSources.className = "thermal-heat-source-editor";
    heatSources.prepend(node("h3", message("Heat sources")));
    editor.append(fields, heatSources);
    const updateSources = () => {
        if (space && !app.sources.some(source => source.allow_scheduling) && !validMargin(app.maximum_preheat_c)) {
            app.maximum_preheat_c = null;
        }
        rerender();
    };
    for (const source of app.sources) {
        heatSources.append(renderSourceEditor(source, sourceOption(source), sourceContext, {changed, updateSources}));
    }
    renderAddSourceAction({app, current, dialog, sourceActions, rerender}, options, metadata);
}

/** Render the saved application facts and the draft editor with shared OEP controls. */
export function renderApplication(view) {
    const {app, current, draft, summary, editing} = view;
    const catalogue = current.catalogue || {};
    const metadata = new Map((catalogue.entities || []).map(source => [source.entity_id, source]));
    const options = current.energy_consumers || [];
    const optionById = new Map(options.map(option => [option.entity_id, option]));
    const projected = current.applications?.find(application => application.id === app.id);
    const space = app.kind === SPACE_HEATING;
    const sourceContext = {app, current, draft, editing};
    const sourceOption = source => optionById.get(source.energy_entity);
    const hasScheduling = space && app.sources.some(source => source.allow_scheduling);
    const controls = {app, catalogue, metadata, options, sourceOption, hasScheduling, space, sourceContext};
    const heatSources = renderApplicationSummary(summary, projected, controls);
    if (editing) renderApplicationEditor(view, controls, heatSources);
}
