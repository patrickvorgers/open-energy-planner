/** Own the electric-boiler fields and its confirmed settings summary. */
import {message} from "./app-language.js";
import {settingsSummary} from "./appliance-settings-detail.js";
import {assignedEnergySources} from "./energy-source-picker.js";
import {createSensorTrigger} from "./sensor-picker.js";
import {thermalDecimal as decimal} from "./thermal-evidence.js";

/** Treat every provider-supplied name and diagnostic as text, never HTML. */
function node(tag, text) { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; }
/** Check the configured sensors and complete planning assumptions. */
export function validBoiler(store) {
    const sensors = [store.energy_entity, store.temperature_entity, store.power_entity];
    return sensors.every(Boolean) && validBoilerPhysics(store) && validBoilerDraw(store);
}

/** Require finite physical assumptions, ordered temperatures and whole watts. */
function validBoilerPhysics(store) {
    const fields = ["volume_litres", "minimum_c", "maximum_c", "ambient_c", "loss_w_per_c", "heater_w"];
    if (!fields.every(key => Number.isFinite(store[key]))) return false;
    const validTemperatures = store.minimum_c >= 0 && store.maximum_c > store.minimum_c && store.maximum_c <= 120;
    const validPower = store.heater_w > 0 && Number.isInteger(store.heater_w);
    return validTemperatures && validPower && store.volume_litres > 0 && store.loss_w_per_c >= 0;
}

/** Require a nonnegative amount per local hour and positive demand for scheduling. */
function validBoilerDraw({draw_profile_kwh: profile, enabled}) {
    if (!Array.isArray(profile) || profile.length !== 24) return false;
    if (!profile.every(value => Number.isFinite(value) && value >= 0)) return false;
    return !enabled || profile.some(value => value > 0);
}

/** Keep precise draft values while temperatures use one decimal when their editor is idle. */
function numberInput(parent, store, field, changed) {
    const {key, label, help, min = 0, max, temperature = false, scale = 1, step = "any"} = field;
    const wrapper = node("label", message(label)), input = node("input");
    input.type = "number";
    input.required = true;
    input.min = min;
    input.step = step;
    if (max !== undefined) input.max = max;
    input.dataset.field = key;
    const precise = () => Number.isFinite(store[key]) ? String(store[key] / scale) : "";
    const show = () => {
        input.value = temperature && Number.isFinite(store[key]) ? (store[key] / scale).toFixed(1) : precise();
    };
    show();
    input.onfocus = () => { input.value = precise(); input.select(); };
    input.oninput = () => {
        const scaled = input.value !== "" && input.validity.valid ? Number(input.value) * scale : null;
        // Native kW step validation rejects fractional watts before removing binary floating-point residue.
        store[key] = key === "heater_w" && scaled !== null ? Math.round(scaled) : scaled;
        changed();
    };
    input.onblur = show;
    wrapper.append(input, node("small", message(help)));
    parent.append(wrapper);
}

/** Retain missing configured sources as disabled choices rather than silently substituting another sensor. */
function sourceSelect(parent, store, {key, label, help, choices}, changed) {
    const wrapper = node("label", message(label)), select = node("select");
    select.required = true;
    select.dataset.field = key;
    select.add(new Option(message("Select a source"), ""));
    for (const [value, name] of choices) select.add(new Option(name, value));
    if (store[key] && !choices.some(([value]) => value === store[key])) {
        const unavailable = new Option(message("{0}: Source unavailable", store[key]), store[key]);
        unavailable.disabled = true;
        select.add(unavailable);
    }
    select.value = store[key] || "";
    select.onchange = () => { store[key] = select.value; changed(); };
    wrapper.append(select, node("small", message(help)));
    parent.append(wrapper);
    return select;
}


/** Admit Home Assistant temperature sensors and water heaters with a supported unit. */
function isBoilerTemperatureSensor(source) {
    const sensor = source.entity_id.startsWith("sensor.") || source.entity_id.startsWith("water_heater.");
    return sensor && source.device_class === "temperature" && ["°C", "°F"].includes(source.unit);
}

/** Admit only electrical power measurement sensors. */
function isBoilerPowerSensor(source) {
    return source.entity_id.startsWith("sensor.") && source.device_class === "power" && ["W", "kW"].includes(source.unit);
}

/** Resolve the saved and draft boiler meters against current Home Assistant choices. */
function renderBoilerSources(editor, store, {current, energySources, changed, rerender, sync}) {
    const sources = node("div");
    sources.className = "settings-fields";
    sources.append(node("h3", message("Home Assistant sources")));
    const assignedSources = assignedEnergySources(energySources);
    const savedMeter = current.configuration.stores.find(saved => saved.id === store.id)?.energy_entity;
    const choices = (current.energy_consumers || []).filter(source =>
        source.entity_id === store.energy_entity || source.entity_id === savedMeter || !assignedSources.has(source.entity_id)
    ).map(source => [source.entity_id, source.name]);
    const meter = sourceSelect(sources, store, {
        key: "energy_entity", label: "Boiler consumption meter",
        help: "Choose its Home Assistant Energy meter. Individual history is requested automatically. Heating commands wait until the separate consumption baseline is available. Planned heating replaces that baseline.",
        choices,
    }, changed);
    meter.onchange = () => {
        if (meter.value === store.energy_entity) return;
        store.energy_entity = meter.value;
        store.power_entity = current.energy_consumers.find(source => source.entity_id === meter.value)?.power_entity || "";
        rerender();
        changed();
        queueMicrotask(sync);
    };
    const entities = current?.catalogue?.entities || [];
    createSensorTrigger(sources, {
        label: message("Measured water temperature"),
        help: message("Use a temperature sensor or water heater reporting °C or °F. Home Assistant report time determines freshness."),
        field: "temperature_entity", value: store.temperature_entity || "",
        entities, matches: isBoilerTemperatureSensor,
        note: message("Only temperature sensors and water heaters reporting °C or °F are listed."),
        title: message("Measured water temperature"),
        onChange: next => { store.temperature_entity = next; changed(); },
    });
    createSensorTrigger(sources, {
        label: message("Measured heater power"),
        help: message("Use the boiler's own electrical power sensor in W or kW."),
        field: "power_entity", value: store.power_entity || "",
        entities, matches: isBoilerPowerSensor,
        note: message("Only electrical power sensors in W or kW are listed."),
        title: message("Measured heater power"),
        onChange: next => { store.power_entity = next; changed(); },
    });
    editor.append(sources);
}

/** Rebuild hourly inputs while restoring the previous disclosure state. */
function renderBoilerDemandProfile(editor, store, profileOpen, changed) {
    const profile = node("details"); profile.id = "thermal-demand-profile"; profile.open = profileOpen; profile.append(node("summary", message("Expected hot-water heat demand by hour")), node("p", message("Enter expected thermal kWh drawn during each local clock hour. These declared rates are assumptions, not measured hot-water use. At least one hour must be positive before enabling planning.")));
    const hours = node("div"); hours.className = "workspace-grid";
    store.draw_profile_kwh.forEach((energy, hour) => {
        const label = node("label", message("{0}:00 to {1}:00 (thermal kWh)", String(hour).padStart(2, "0"), String(hour + 1).padStart(2, "0"))), input = node("input"); input.type = "number"; input.min = 0; input.max = 100; input.step = "any"; input.required = true; input.dataset.hour = String(hour); input.value = energy ?? "";
        input.oninput = () => { store.draw_profile_kwh[hour] = input.value !== "" && input.validity.valid ? Number(input.value) : null; changed(); }; label.append(input); hours.append(label);
    });
    profile.append(hours); editor.append(profile);
}

const BOILER_FIELDS = [
    {
        key: "volume_litres", label: "Water volume (litres)", min: 0.1,
        help: "Declare the tank volume. The first model treats the water as one uniform temperature.",
    },
    {
        key: "heater_w", label: "Electrical heating power (kW)", min: 0.001, max: 30, scale: 1000, step: 0.001,
        help: "Fixed on/off electrical power. 1 kW equals 1,000 W. This first version is for a resistive electric heater.",
    },
    {
        key: "minimum_c", label: "Minimum comfort temperature (°C)", max: 120, temperature: true,
        help: "Your required comfort level. Unachievable comfort is reported explicitly.",
    },
    {
        key: "maximum_c", label: "Maximum planning temperature (°C)", max: 120, temperature: true,
        help: "Choose a bound appropriate to the boiler. Its own thermostat and physical protection remain authoritative.",
    },
    {
        key: "ambient_c", label: "Tank surroundings temperature (°C)", max: 60, temperature: true,
        help: "The temperature around the insulated tank. This non-freezing water model supports 0 to 60 °C, no higher than the maximum planning temperature.",
    },
    {
        key: "loss_w_per_c", label: "Heat-loss coefficient (W/°C)", max: 1000,
        help: "Declare the tank's heat loss per degree of difference from its surroundings. This is a model assumption, not a measured value.",
    },
];

/** Render Home Assistant bindings, physical assumptions and hourly heat demand. */
export function renderBoilerEditor(editor, store, profileOpen, controls) {
    const {changed} = controls;
    renderBoilerSources(editor, store, controls);
    const enabledLabel = node("label"), enabled = node("input");
    enabled.type = "checkbox";
    enabled.dataset.field = "enabled";
    enabled.checked = store.enabled;
    enabled.onchange = () => { store.enabled = enabled.checked; changed(); };
    enabledLabel.append(enabled, node("span", message("Allow heating schedules")));
    editor.append(enabledLabel);
    const physics = node("div");
    physics.className = "settings-fields";
    physics.append(node("h3", message("Boiler and limits")));
    for (const field of BOILER_FIELDS) numberInput(physics, store, field, changed);
    editor.append(physics);
    renderBoilerDemandProfile(editor, store, profileOpen, changed);
}

/** Keep the approved saved view separate from editable assumptions and current Energy requests. */
export function renderBoilerSummary(store, saved, summary, requestSummary) {
    settingsSummary(summary, [["Home Assistant sources", [["Consumption meter", store.energy_entity, true], ["Water temperature", store.temperature_entity, true], ["Heater power", store.power_entity, true]]], ["Boiler and limits", [["Water volume", message("{0} litres", decimal(store.volume_litres))], ["Heating power", decimal(store.heater_w / 1000, 3) + " kW"], ["Comfort temperature", decimal(store.minimum_c) + " °C"], ["Maximum temperature", decimal(store.maximum_c) + " °C"], ["Planning", message(store.enabled ? "Permitted" : "Paused")]]]]);
    const assumptions = node("details"); assumptions.append(node("summary", message("Heat-loss and hot-water assumptions")));
    const facts = node("div"); settingsSummary(facts, [["Declared assumptions", [["Surroundings temperature", decimal(store.ambient_c) + " °C"], ["Heat loss", decimal(store.loss_w_per_c, 3) + " W/°C"]]]]);
    const list = node("dl"); list.className = "settings-summary";
    store.draw_profile_kwh.forEach((energy, hour) => { const row = node("div"); row.append(node("dt", `${String(hour).padStart(2, "0")}:00`), node("dd", message("{0} thermal kWh", decimal(energy, 3)))); list.append(row); });
    assumptions.append(facts, node("p", message("Expected heat drawn during each local clock hour. These are planning assumptions, not measured hot-water usage.")), list); summary.append(assumptions);
    settingsSummary(requestSummary, [["Saved request", [["Comfort request", saved ? decimal(saved.minimum_c) + " °C" : message("Not saved yet")], ["Planning", saved ? message(saved.enabled ? "Permitted" : "Paused") : message("Not saved yet")]]]]);
}
