import {sourceName} from "./display.js";

const ENERGY_SETTINGS = "/config/energy";
const MY_ENERGY_SETTINGS = "https://my.home-assistant.io/redirect/config_energy/";
const BATTERY_EDITOR_YEAR = 2026;
const BATTERY_EDITOR_MONTH = 12;
const BATTERY_FIELDS = {
    charge_energy_entity: "Energy charged into the battery",
    power_entity: "Battery power",
    soc_entity: "Battery state of charge sensor (%)",
    capacity_kwh: "Battery capacity (enter usable kWh manually)",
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

/** Explain missing fields by Energy source without guessing about an incomplete balance. */
function missingEnergyFields(hints, entities) {
    const missing = [];
    if (hints.grid_power_entities && !hints.grid_power_entities.length && hints.energy_status === "ready") {
        missing.push({name: "Electricity grid", fields: ["Net grid power sensor"]});
    }
    for (const battery of hints.batteries) {
        if (!Object.hasOwn(battery, "capacity_kwh")) continue;
        const fields = Object.keys(BATTERY_FIELDS).filter(key => battery[key] == null);
        if (!fields.length) continue;
        const entity = battery.energy_entity;
        const metadata = entities.find(row => row.entity_id === entity);
        missing.push({name: sourceName(metadata, entity), battery: entity, fields: fields.map(key => BATTERY_FIELDS[key])});
    }
    return missing;
}

/** Render the fields reported for one source and link to its editor when available. */
function energySourceItem(source, directEditor) {
    const item = document.createElement("li");
    const label = document.createElement(directEditor && source.battery ? "a" : "strong");
    label.textContent = source.name;
    if (label instanceof HTMLAnchorElement) {
        label.href = `${ENERGY_SETTINGS}/electricity/battery/${encodeURIComponent(source.battery)}`;
        label.target = "_blank";
        label.rel = "noopener noreferrer";
    }
    item.append(label, `: ${source.fields.join(", ")}`);
    return item;
}

/** Show recovery only for Energy configuration, using the accepted source catalogue. */
export function showEnergySetupHelp(panel, catalogue, ingress) {
    const {suggestions, entities} = catalogue;
    const {energy_status: energyStatus} = suggestions;
    const missing = missingEnergyFields(suggestions, entities);
    if (energyStatus === "ready" && !missing.length) return null;
    const version = homeAssistantVersion(ingress);
    const sourceList = panel.querySelector("ul");
    sourceList.replaceChildren(...missing.map(source => energySourceItem(source, supportsBatteryEditor(version))));
    sourceList.hidden = !missing.length;
    panel.querySelector("a[id]").href = version ? ENERGY_SETTINGS : MY_ENERGY_SETTINGS;
    panel.querySelector("p").textContent = missing.some(source => source.battery)
        ? "Review the listed batteries under Home battery storage. Save in Home Assistant, then refresh here."
        : "Save your Energy settings in Home Assistant, then refresh here.";
    panel.hidden = false;
    if (energyStatus === "missing") return "Set up the Electricity section in Home Assistant Energy. Add grid import and any solar, grid export and battery meters you use.";
    if (energyStatus === "incomplete") return "The electricity balance is incomplete or unsupported. Check meter selections and units. Include grid export when solar or batteries are present. Use up to 16 meter channels.";
    return "Complete the missing Home Assistant Energy settings.";
}
