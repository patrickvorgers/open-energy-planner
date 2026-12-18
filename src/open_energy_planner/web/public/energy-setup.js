import {message} from "./app-language.js";
import {sourceName} from "./display.js";

const ENERGY_SETTINGS = "/config/energy";
const MY_ENERGY_SETTINGS = "https://my.home-assistant.io/redirect/config_energy/";
const BATTERY_EDITOR_YEAR = 2026;
const BATTERY_EDITOR_MONTH = 12;
const BATTERY_FIELDS = {
    charge_energy_entity: message("Under Energy charged into the battery, select the cumulative charging energy meter, typically in kWh."),
    power_entity: message("Under Battery power, select the sensor that measures live charging and discharging power in W or kW."),
    soc_entity: message("Under Battery state of charge sensor, select the sensor that reports how full the battery is in percent."),
    capacity_kwh: message("Under Battery capacity, choose Enter manually and enter the total usable capacity in kWh."),
};
const ENERGY_PROBLEMS = {
    missing: message("Set up the Electricity section in Home Assistant Energy. Add grid import and any solar or grid export meters you use. Each battery needs both a charge energy meter and a discharge energy meter."),
    incomplete: message("The electricity balance is incomplete or unsupported. Check meter selections and units. Each battery needs both a charge energy meter and a discharge energy meter. Include grid export when solar or batteries are present. Use up to 16 meter channels."),
};

/** Reuse the official My link when the app cannot see the host Home Assistant. */
function homeAssistantVersion(ingress) {
    if (!ingress) return null;
    try {
        return window.top.document.querySelector("home-assistant")?.hass?.config?.version ?? null;
    } catch {
        return null;
    }
}

/** Home Assistant 2026.11 opens battery editors as dialogs from the settings list. */
function supportsBatteryEditor(version) {
    const release = /^(\d{4})\.(\d{1,2})\./.exec(version);
    if (!release) return false;
    const [, year, month] = release.map(Number);
    return year > BATTERY_EDITOR_YEAR || (year === BATTERY_EDITOR_YEAR && month >= BATTERY_EDITOR_MONTH);
}

/** Report missing settings together under the name of the affected battery. */
function missingBatteryFields(battery, entities) {
    if (!Object.hasOwn(battery, "capacity_kwh")) return [];
    const fields = Object.entries(BATTERY_FIELDS)
        .filter(([key]) => battery[key] == null)
        .map(([, label]) => label);
    if (!fields.length) return [];
    const entity = battery.energy_entity;
    const name = sourceName(entities.find(row => row.entity_id === entity), entity);
    return [{name, battery: entity, fields}];
}

/** Give specific grid guidance only when the electricity balance is known. */
function missingEnergyFields(hints, entities) {
    const batteries = hints.batteries.flatMap(battery => missingBatteryFields(battery, entities));
    if (hints.energy_status === "ready" && hints.grid_power_entities?.length === 0) {
        return [{
            name: message("Electricity grid"),
            fields: [message("Select the net grid power sensor that measures live import and export in W or kW.")],
        }, ...batteries];
    }
    return batteries;
}

/** Render the fields reported for one source and link to its editor when available. */
function energySourceItem(source, directEditor) {
    const item = document.createElement("li");
    const label = document.createElement("strong");
    label.textContent = source.name;
    item.append(label);
    if (directEditor && source.battery) item.append(" ", batteryEditorLink(source));
    const instructions = document.createElement("ul");
    instructions.replaceChildren(...source.fields.map(text => {
        const instruction = document.createElement("li");
        instruction.textContent = message(text);
        return instruction;
    }));
    item.append(instructions);
    return item;
}

function batteryEditorLink(source) {
    const link = document.createElement("a");
    link.textContent = message("Edit battery");
    link.setAttribute("aria-label", message("Edit battery: {0}", source.name));
    link.href = `${ENERGY_SETTINGS}/electricity/battery/${encodeURIComponent(source.battery)}`;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
}

/** Keep the same Energy settings and refresh controls for every report. */
function renderEnergySetupHelp(panel, missing, version, balanceProblem) {
    const directEditor = supportsBatteryEditor(version);
    const sourceList = panel.querySelector("#energy-setup-fields");
    sourceList.replaceChildren(...missing.map(source => energySourceItem(source, directEditor)));
    sourceList.hidden = !missing.length;
    panel.querySelector("#energy-setup-link").href = version ? ENERGY_SETTINGS : MY_ENERGY_SETTINGS;
    const balance = panel.querySelector("#energy-setup-balance");
    balance.textContent = balanceProblem ? message(balanceProblem) : "";
    balance.hidden = !balanceProblem;
    const instructions = panel.querySelector("#energy-setup-directions");
    instructions.textContent = message(missing.some(source => source.battery) && !directEditor
        ? "Complete the fields below. Edit each listed battery under Home battery storage."
        : "Complete the required settings in Home Assistant.");
    panel.hidden = false;
}

/** Show recovery only for Energy configuration, using the accepted source catalogue. */
export function showEnergySetupHelp(panel, catalogue, ingress) {
    const {suggestions, entities} = catalogue;
    const {energy_status: energyStatus} = suggestions;
    const missing = missingEnergyFields(suggestions, entities);
    if (energyStatus === "ready" && !missing.length) return null;
    renderEnergySetupHelp(panel, missing, homeAssistantVersion(ingress), ENERGY_PROBLEMS[energyStatus]);
    return message("Installation is waiting for your Home Assistant Energy settings.");
}
