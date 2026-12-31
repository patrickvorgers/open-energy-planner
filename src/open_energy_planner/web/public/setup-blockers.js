import {message} from "./app-language.js";

export const setupAreas = new Map([
    ["home_assistant", -1], ["connection", 0], ["solar", 1], ["battery", 2], ["review", 3],
]);

const reasons = new Map([
    ["catalogue_stale", () => message("Home Assistant source information is missing or out of date. Refresh Home Assistant data and check that the OEP integration is connected.")],
    ["energy_incomplete", () => message("Home Assistant Energy setup is incomplete. Check the required items under Home Assistant, then refresh Home Assistant data.")],
    ["energy_membership", () => message("The selected sources no longer match Home Assistant Energy. Check Settings > Dashboards > Energy. Note your unsaved settings, reload Installation to rebuild the device list, then re-enter those settings.")],
    ["connection_phases", () => message("Select a single-phase or three-phase grid connection.")],
    ["inverter_phase", () => message("Select an inverter phase available on the grid connection.")],
    ["connection_settings", () => message("Connection settings are invalid. Check the grid sensors and the import and export limits in kW.")],
    ["household_settings", () => message("Household settings are invalid. Check the annual household consumption in kWh and the Home Assistant Energy sources.")],
    ["duplicate_measurement", () => message("A sensor is assigned to more than one grid or battery measurement. Select a distinct sensor for each role in Home Assistant Energy, then refresh Home Assistant data.")],
    ["sensor_power", () => message("The grid power sensor is missing or incompatible. Select a power sensor with W or kW in Home Assistant Energy.")],
    ["sensor_energy", () => message("The energy meter is missing or incompatible. Select a cumulative energy sensor with Wh, kWh or MWh in Home Assistant Energy.")],
    ["sensor_battery", () => message("The battery state-of-charge sensor is missing or incompatible. Select a battery sensor reporting % in Home Assistant Energy.")],
    ["battery_power_sensor", () => message("The battery power sensor is missing or incompatible. Select a power sensor with W or kW for this battery in Home Assistant Energy.")],
    ["battery_settings", () => message("Battery settings are invalid. Check the charge and discharge limits, efficiencies and state-of-charge limits for this battery.")],
    ["battery_soc_order", () => message("Maximum state of charge is below the minimum. Set the maximum to at least the minimum, or lower the minimum.")],
    ["battery_soc_thresholds", () => message("Battery power limit thresholds are out of order or outside the allowed state-of-charge range. Order the thresholds from low to high within the configured range.")],
    ["battery_soc_power", () => message("Battery power limits must tighten near empty or full. Check the power limits for each state-of-charge band.")],
    ["battery_calibration_power", () => message("Periodic calibration requires charging. Set a positive charge limit or turn off periodic calibration.")],
    ["battery_calibration_interval", () => message("The calibration interval must be a whole number from 1 to 180 days.")],
    ["battery_override_island_sensor", () => message("Choose different Home Assistant entities for island mode and the battery time limit override.")],
    ["battery_energy_meters", () => message("Battery charge and discharge use the same energy sensor. Choose distinct charge and discharge meters in Home Assistant Energy.")],
    ["battery_inverter_missing", () => message("A battery has no matching inverter. Select the inverter it is connected to under Batteries.")],
    ["solar_settings", () => message("Solar settings are invalid. Check the PV source, panel ratings and inverter connection under Solar production.")],
    ["solar_panel_capacity", () => message("The panel capacities do not add up to the solar source capacity. Check the capacity in kWp for each panel group.")],
    ["solar_history_date", () => message("The confirmed solar production history ends in the future. Select an end date that has already passed.")],
    ["solar_learning_date", () => message("The solar learning start is in the future. Select today or an earlier date.")],
    ["solar_managed_panels", () => message("The linked solar panel settings changed in Home Assistant. Check the forecast link in Home Assistant Energy, then refresh Home Assistant data.")],
    ["inverter_settings", () => message("The inverter rating or conversion stages are invalid. Check the AC limit in kW, stage order and efficiencies.")],
    ["inverter_curve_endpoint", () => message("The last conversion stage must match the inverter AC limit. Open Edit conversion stages and set the last power value to the AC rating in kW.")],
    ["inverter_curve_order", () => message("Conversion stage power must increase. Open Edit conversion stages and order the power values from low to high without duplicates.")],
    ["inverter_curve_dc_order", () => message("Calculated DC power must increase between conversion stages. Open Edit conversion stages and check the power and efficiency of each stage.")],
    ["inverter_mismatch", () => message("The sources connected to this inverter have conflicting ratings or conversion settings. Use the same inverter settings for every connected source.")],
    ["inverter_hybrid", () => message("This inverter is shared by solar and a battery, but is set up as a standalone inverter. Select a hybrid inverter for shared equipment or choose separate inverters to match the installation.")],
    ["device_identity", () => message("Solar and battery use the same device identity. Refresh Home Assistant data to rebuild the device list before retrying.")],
    ["draft_incomplete", () => message("The installation draft is incomplete. Review Connection, Solar production and Batteries, then try again. If this keeps happening, check the Open Energy Planner App log.")],
]);

const measurementRoles = new Map([
    ["grid_power", () => message("Grid power")],
    ["grid_import", () => message("Grid import energy")],
    ["grid_export", () => message("Grid export energy")],
    ["solar_energy", () => message("Solar production energy")],
    ["battery_discharge", () => message("Energy discharged from the battery")],
    ["battery_charge", () => message("Energy charged into the battery")],
    ["battery_soc", () => message("State of charge sensor")],
    ["battery_power", () => message("Actual battery power sensor")],
]);
const metadataAttributes = new Set(["device_class", "unit_of_measurement", "state_class"]);
const metadataValue = /^[A-Za-z0-9_%°³/]{1,32}$/u;

/** Accept a short list of expected labels and at most one recognized value from the app. */
function hasSafeMetadataLabels({expected, found}) {
    if (!Array.isArray(expected) || expected.length < 1 || expected.length > 3) return false;
    return [...expected, found || "empty"].every(value => typeof value === "string" && metadataValue.test(value));
}

/** Describe only recognized roles and safe, bounded metadata labels from the app. */
function sensorMetadataMessage(metadata, reference) {
    const role = measurementRoles.get(metadata?.role);
    if (!reference || !role || !metadataAttributes.has(metadata.attribute)) return null;
    if (!hasSafeMetadataLabels(metadata)) return null;
    const found = metadata.found || (metadata.unrecognized ? message("unrecognized value") : message("not set"));
    const expected = new Intl.ListFormat(document.documentElement.lang || undefined, {type: "disjunction"}).format(metadata.expected);
    return message("{0} uses {1}. Expected {2} to be {3}. Found {4}. Check the sensor in Home Assistant under Developer tools > States. If the reading is already correct for this role, fix the metadata in the integration or template settings, or use customize in YAML. If the sensor measures something else, select a suitable sensor in Settings > Dashboards > Energy. Then refresh Home Assistant data.", role(), reference, metadata.attribute, expected, found);
}

/** Accept only known setup reasons and bounded references. Other server text stays private. */
export async function readSetupBlocker(response) {
    if (![400, 409].includes(response.status)) return null;
    const body = await response.json().catch(() => null);
    return recognizedSetupBlocker(body?.blocker);
}

/** Translate a known reason and retain only a bounded editor reference. */
function recognizedSetupBlocker(blocker) {
    if (!setupAreas.has(blocker?.area)) return null;
    const reference = typeof blocker.reference === "string" && /^[A-Za-z0-9_.:-]{1,255}$/.test(blocker.reference)
        ? blocker.reference : null;
    const explanation = blocker.code === "sensor_metadata"
        ? sensorMetadataMessage(blocker.metadata, reference)
        : reasons.get(blocker.code)?.();
    if (!explanation) return null;
    return {
        code: blocker.code,
        area: setupAreas.get(blocker.area),
        reference,
        message: explanation,
    };
}

/** Keep the local field and its browser validation reason visible beside the wizard actions. */
export function fieldBlocker(input) {
    const title = input.getAttribute("aria-label") || input.closest("label")?.querySelector("span")?.textContent;
    return title ? message("Check {0}. {1}", title, input.validationMessage) : input.validationMessage;
}
