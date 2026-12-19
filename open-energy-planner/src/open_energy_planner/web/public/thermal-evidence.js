/** Keep actual boiler measurements separate from requests and predicted comfort. */
import {message} from "./app-language.js";
import {when} from "./display.js";

export const SPACE_HEATING_BUFFER_LABEL = message("Space heating buffer (Beta)");

/** Preserve unavailable evidence and format temperature with one decimal by default. */
export function thermalDecimal(value, digits = 1) {
    return Number.isFinite(value)
        ? value.toLocaleString(undefined, {minimumFractionDigits: digits, maximumFractionDigits: digits})
        : message("Unavailable");
}

/** Retain each observed quantity and the Home Assistant report time independently. */
function measuredBoilerFacts(actual) {
    const power = Number.isFinite(actual?.power_w) ? actual.power_w / 1000 : null;
    return [
        message("Measured temperature: {0} °C", thermalDecimal(actual?.temperature_c)),
        message("Measured heater power: {0} kW", thermalDecimal(power, 2)),
        actual?.observed_at ? message("HA report: {0}", when(actual.observed_at)) : message("No fresh measurement available."),
    ];
}

/** Present the current original interval and maximum predicted comfort deficit. */
function plannedBoilerFacts(rows, now) {
    const active = rows.find(row => Date.parse(row.start) <= now && now < Date.parse(row.end));
    const request = active ? message("Planned heating request: {0}", message(active.power_w > 0 ? "On" : "Off")) : message("No current heating request.");
    const deficits = rows.map(row => row.shortfall_kwh).filter(Number.isFinite);
    const comfort = deficits.length
        ? message("Largest predicted comfort deficit: {0} thermal kWh", thermalDecimal(Math.max(...deficits), 3))
        : message("No current predicted comfort evidence.");
    return [request, comfort];
}

/** Present the measured, planned and independent heat demand and ending-stock evidence. */
export function boilerMonitorFacts(device, now) {
    return [
        ...measuredBoilerFacts(device.actual),
        ...plannedBoilerFacts(device.planned || [], now),
        message("Unserved hot-water heat demand: {0} thermal kWh", thermalDecimal(device.unmet_draw_kwh, 3)),
        message("Ending stock target: {0} °C", thermalDecimal(device.ending_target_c)),
        message("Predicted ending stock deficit: {0} thermal kWh", thermalDecimal(device.ending_stock_shortfall_kwh, 3)),
    ];
}

/** Combine saved permission with observed attribution and the selected scheduling model. */
export function heatSourceFacts(source, space, context) {
    const {editing, draft} = context;
    const meter = source.energy_entity;
    const facts = editing ? [] : savedSourceFacts(source, space);
    if (!space) {
        const isBoiler = draft.stores.some(store => store.energy_entity === meter);
        facts.push(["Scheduling model", message(isBoiler ? "Electric boiler" : "Forecast only")]);
    }
    facts.push(...sharedSourceFacts(meter, context));
    return facts;
}

/** Report mode and attribution only when applications share this meter. */
function sharedSourceFacts(meter, {app, current, draft}) {
    const uses = draft.applications.filter(application => application.sources.some(link => link.energy_entity === meter));
    if (uses.length < 2) return [];
    const mode = current.source_modes?.[meter]?.application_id;
    const savedMode = current.applications?.find(row => row.id === mode);
    const draftMode = uses.find(application => application.id === mode);
    const facts = [["Reported operating mode", savedMode?.name || draftMode?.name || message("Not reported")]];
    const attribution = current.mode_attribution?.[meter];
    if (!attribution) return facts;
    const energy = value => value.toLocaleString(undefined, {maximumFractionDigits: 2}) + " kWh";
    const period = attribution.retained_from ? message("Since {0}", when(attribution.retained_from)) : message("Last 30 days");
    return [...facts, ["Attribution period", period],
        ["Attributed electricity", energy(attribution.applications_kwh[app.id] ?? 0)],
        ["Unattributed electricity at source", energy(attribution.unknown_kwh)]];
}

/** Describe the persisted permission and declared full-load electrical input. */
function savedSourceFacts(source, space) {
    const facts = [["Planning permission", message(source.allow_scheduling ? "Allowed" : "Forecast only")]];
    if (space && source.allow_scheduling && source.full_load_power_w !== undefined) {
        facts.push(["Electrical input at full load", `${source.full_load_power_w.toLocaleString()} W`]);
    }
    return facts;
}

/** Show saved room inputs and the app's independently projected measurements. */
export function applicationFacts(app, projected, metadata, {space, hasScheduling}) {
    if (!space) return [];
    const facts = [["Heating area", projected?.name || app.name],
        ["Temperature and target", metadata.get(app.climate_entity)?.name || app.climate_entity || "No thermostat linked"],
        ["Outdoor temperature", "Automatic from weather data"]];
    if (hasScheduling) facts.push(["Maximum preheating", `+${app.maximum_preheat_c} °C`]);
    return [["Home Assistant sources", [...facts, ...projectedRoomFacts(projected)]]];
}

/** Preserve missing room evidence instead of supplying inferred temperatures. */
function projectedRoomFacts(projected) {
    if (!projected) return [];
    const facts = [];
    if (projected.actual) facts.push(["Current thermostat target", `${projected.actual.target_c} °C`]);
    if (projected.preheat_limit_c != null) facts.push(["Current preheating limit", `${projected.preheat_limit_c} °C`]);
    if (projected.planning_status) facts.push(["Planning status", message(projected.planning_status)]);
    return facts;
}
