/** Edit the simple buffer limits on their existing space-heating application. */
import {message} from "./app-language.js";
import {SPACE_HEATING_BUFFER_LABEL} from "./thermal-evidence.js";

export const bufferDefaults = () => ({
    temperature_entity: "", volume_litres: null, minimum_c: null, maximum_c: null,
    delivery_w: null, direct_cop: null, charge_cop: null, ambient_c: 18,
    loss_w_per_c: 3, enabled: false,
});

const fields = [
    ["volume_litres", "Buffer volume (L)", 1, 10000],
    ["minimum_c", "Minimum usable buffer temperature (°C)", 0, 120],
    ["maximum_c", "Maximum charging temperature (°C)", 1, 120],
    ["delivery_w", "Conservative heat delivery through the coil (W heat)", 100, 30000],
    ["direct_cop", "Direct heating COP", 1, 8],
    ["charge_cop", "Buffer charging COP", 1, 8],
];

/** Require the inherited heat source permission when buffer scheduling is enabled. */
function bufferSourceAllowed(application, row) {
    if (!row.enabled) return true;
    const source = application.sources[0];
    return source?.allow_scheduling === true
        && Number.isFinite(source.full_load_power_w) && source.full_load_power_w > 0;
}

/** Check every editable numeric buffer field against its shared physical bounds. */
function bufferFieldsValid(row) {
    return fields.every(([key, , min, max]) => Number.isFinite(row[key]) && row[key] >= min && row[key] <= max);
}

/** Match the backend's physical limits and require the inherited source permission. */
export function validBuffer(application) {
    const row = application.buffer;
    if (!row) return true;
    if (application.sources.length !== 1 || !row.temperature_entity) return false;
    if (!bufferSourceAllowed(application, row)) return false;
    return Math.max(row.minimum_c, row.ambient_c) < row.maximum_c && bufferFieldsValid(row);
}

function node(tag, value) {
    const control = document.createElement(tag);
    if (value) control.textContent = value;
    return control;
}

function labeled(title, control) {
    const label = node("label", message(title));
    control.setAttribute("aria-label", message(title));
    label.append(control);
    return label;
}

function copSensorField(row, field, title, catalogue, changed) {
    const select = node("select");
    select.dataset.field = "buffer-" + field;
    select.add(new Option(message("Use the entered COP"), ""));
    const sensors = (catalogue.entities || []).filter(entity =>
        entity.entity_id.startsWith("sensor.") && !entity.unit);
    for (const entity of sensors) {
        select.add(new Option(entity.name + " (" + entity.entity_id + ")", entity.entity_id));
    }
    if (row[field] && !sensors.some(entity => entity.entity_id === row[field])) {
        select.add(new Option(message("{0} (unavailable)", row[field]), row[field]));
    }
    select.value = row[field] || "";
    select.onchange = () => {
        if (select.value) row[field] = select.value;
        else delete row[field];
        changed();
    };
    return labeled(title, select);
}

function numberField(row, [key, title, min, max], changed) {
    const input = node("input");
    input.dataset.field = "buffer-" + key;
    input.type = "number";
    input.min = min;
    input.max = max;
    input.step = "any";
    input.value = row[key] ?? "";
    input.oninput = () => { row[key] = input.value === "" ? null : input.valueAsNumber; changed(); };
    return labeled(title, input);
}

/** Build the temperature sensor selector while keeping an unavailable saved value visible. */
function bufferTemperatureField(row, catalogue, changed) {
    const temperature = node("select");
    temperature.dataset.field = "buffer-temperature";
    temperature.add(new Option(message("Select a Home Assistant temperature sensor"), ""));
    const sensors = (catalogue.entities || []).filter(entity =>
        entity.entity_id.startsWith("sensor.") && entity.device_class === "temperature"
        && ["°C", "°F"].includes(entity.unit));
    for (const entity of sensors) temperature.add(new Option(entity.name + " (" + entity.entity_id + ")", entity.entity_id));
    if (row.temperature_entity && !sensors.some(entity => entity.entity_id === row.temperature_entity)) {
        temperature.add(new Option(message("{0} (unavailable)", row.temperature_entity), row.temperature_entity));
    }
    temperature.value = row.temperature_entity;
    temperature.onchange = () => { row.temperature_entity = temperature.value; changed(); };
    return labeled("Buffer water temperature", temperature);
}

/** Build the COP value and optional sensor fields for each COP mode. */
function bufferCopFields(row, catalogue, changed) {
    const copInputs = node("div");
    copInputs.className = "settings-fields";
    for (const field of fields.slice(-2)) {
        const [key, title] = field;
        copInputs.append(
            numberField(row, field, changed),
            copSensorField(row, key + "_entity", message("{0} sensor", message(title)), catalogue, changed),
        );
    }
    return copInputs;
}

/** Build the scheduling permission checkbox and the buffer removal button. */
function bufferActions(application, row, changed, rerender) {
    const enabled = node("input");
    enabled.type = "checkbox";
    enabled.checked = row.enabled;
    enabled.onchange = () => { row.enabled = enabled.checked; changed(); };
    const remove = node("button", message("Remove buffer from this application"));
    remove.type = "button";
    remove.className = "secondary";
    remove.onclick = () => { delete application.buffer; rerender(); };
    return [labeled("Allow buffer scheduling", enabled), remove];
}

/** Show inherited heat source and allow a Home Assistant sensor or simple entered limits. */
export function renderBuffer(editor, application, catalogue, changed, rerender) {
    const row = application.buffer;
    const section = node("section");
    section.className = "thermal-heat-source-editor";
    section.append(node("h3", SPACE_HEATING_BUFFER_LABEL));
    section.append(node("p", message("Uses this application's heat pump and thermostat. A heat meter is optional.")));
    const inputs = node("div");
    inputs.className = "settings-fields";
    inputs.append(bufferTemperatureField(row, catalogue, changed));
    for (const field of fields.slice(0, -2)) inputs.append(numberField(row, field, changed));
    section.append(inputs, bufferCopFields(row, catalogue, changed), node("small", message("Use the coil rating at the usable minimum temperature. Enter representative COP values for when a selected sensor has no recent valid reading.")));
    section.append(...bufferActions(application, row, changed, rerender));
    editor.append(section);
}
