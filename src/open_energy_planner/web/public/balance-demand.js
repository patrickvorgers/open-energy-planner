/** Read frozen household and device demand. Missing archive evidence cannot become measured energy. */
import {message} from "./app-language.js";
export const MILLISECONDS_PER_HOUR = 3600000;
export const TIMESTAMP_ROUNDOFF_MILLISECONDS = 1;
export const BALANCE_TOLERANCE_KWH = 0.00001;
// Match the independent physical validator's per-flow roundoff allowance.
export const DISPLAY_ZERO_TOLERANCE_KWH = 0.0000001;
const DEVICE_COLORS = ["#b55a9d", "#5868b5", "#b9673c", "#267e78", "#8b648c", "#8f7441"];
const CHARGE_POINT_COLORS = ["#b86f8e", "#087893", "#932e47"];
/** Accept a finite numeric value without coercing missing or textual wire values. */
export const finite = (value) => typeof value === "number" && Number.isFinite(value);
/** Allow nonnegative archived kWh and the physical validator's small zero roundoff. */
export const energy = (value) => finite(value) && value >= -DISPLAY_ZERO_TOLERANCE_KWH;
/** Sum the supplied values while preserving their signed energy contributions. */
export const total = (values) => values.reduce((sum, value) => sum + value, 0);

/** Require exactly one model flow per frozen controlled device, without filling absent evidence. */
function workEnergy(flows, work, identity) {
    if (!work.length) return 0;
    if (!Array.isArray(flows) || flows.length !== work.length) return null;
    if (new Set(work.map(device => device[identity])).size !== work.length) return null;
    const matchesEachDevice = work.every(device =>
        flows.filter(row => row && row[identity] === device[identity] && energy(row.ac_kwh)).length === 1);
    return matchesEachDevice ? total(flows.map(row => row.ac_kwh)) : null;
}

/** Retain the ISO fraction below Date's millisecond precision without rounding archived timestamps. */
function timestampRemainder(start) {
    const fraction = String(start).match(/\.(\d+)(?=Z|[+-]\d{2}:\d{2}$)/)?.[1] || "";
    return Number(`0.${fraction.slice(3)}`);
}

/** Locate one valid archived energy step relative to the requested interval. */
function componentStepBounds(step, start, remainder) {
    const sourceStart = Date.parse(step.start) - start + timestampRemainder(step.start) - remainder;
    const sourceEnd = sourceStart + step.duration_h * MILLISECONDS_PER_HOUR;
    if (![sourceStart, sourceEnd].every(finite)) return null;
    if (!finite(step.duration_h) || step.duration_h <= 0) return null;
    if (!finite(step.kwh) || step.kwh < 0) return null;
    return {sourceStart, sourceEnd};
}

/** Integrate archived kWh at relative times to keep sub-millisecond weighting. */
function componentEnergy(steps, interval) {
    const start = Date.parse(interval.start);
    const end = interval.duration_h * MILLISECONDS_PER_HOUR;
    if (!finite(start) || !finite(end) || end <= 0) return null;
    return integrateComponentSteps(steps || [], start, timestampRemainder(interval.start), end);
}

/** Weight the archived demand steps by their overlap in relative milliseconds. Incomplete or discontinuous coverage stays unavailable. */
function integrateComponentSteps(steps, start, remainder, end) {
    let cursor = 0;
    let result = 0;
    for (const step of steps) {
        const bounds = componentStepBounds(step, start, remainder);
        if (bounds == null) return null;
        const {sourceStart, sourceEnd} = bounds;
        const left = Math.max(0, sourceStart);
        const right = Math.min(end, sourceEnd);
        if (right <= left) continue;
        if (Math.abs(left - cursor) > TIMESTAMP_ROUNDOFF_MILLISECONDS) return null;
        result += step.kwh * (right - left) / (sourceEnd - sourceStart);
        cursor = right;
    }
    return Math.abs(cursor - end) <= TIMESTAMP_ROUNDOFF_MILLISECONDS ? result : null;
}

/** Show original household expectation before concrete tasks replaced part of the device forecasts. */
export function householdForecastEnergy(plan, interval) {
    const components = plan.input_snapshot?.load_components || [];
    if (!components.length) return finite(interval.load_kwh) ? interval.load_kwh : null;
    const values = components.map(component => componentEnergy(component.forecast_steps, interval));
    return values.every(energy) ? total(values) : null;
}

/** Match scheduled vehicle energy to its archive meter when present, then its charge point or session. */
function chargerIdentity(work, chargerMeters) {
    return chargerMeters.get(work.point_id) || work.point_id || work.session_id;
}

/** Keep related device forecasts and scheduled flows on the same stable color. */
function contributionColor(components, tasks, activeChargePoints, chargerPowerBounds) {
    const configuredChargePoints = chargerPowerBounds.map(([identity]) => identity);
    const chargePointIds = [...new Set([...configuredChargePoints, ...activeChargePoints].filter(Boolean))].sort();
    const colorIds = [...new Set([
        ...components.map(component => component.entity_id),
        ...tasks.map(task => task.entity_id || task.task_id),
        ...activeChargePoints
    ].filter(Boolean))].sort();
    return identity => {
        const chargerIndex = chargePointIds.indexOf(identity);
        if (chargerIndex >= 0) return CHARGE_POINT_COLORS[chargerIndex % CHARGE_POINT_COLORS.length];
        return DEVICE_COLORS[Math.max(0, colorIds.indexOf(identity)) % DEVICE_COLORS.length];
    };
}

/** Read the planned AC intake of exactly one vehicle session in the archived interval. */
function vehicleEnergy(plan, index, sessionId) {
    const flows = plan.expected_flows?.[index]?.ev || [];
    const matches = flows.filter(row => row?.session_id === sessionId);
    return matches.length === 1 && energy(matches[0].ac_kwh) ? matches[0].ac_kwh : null;
}

/** Use one admissible archived AC energy contribution per vehicle session and interval. */
function vehicleContributions(plan, workItems, {intervals, labels, chargerMeters, deviceColor}) {
    return workItems.map((work, index) => {
        const identity = chargerIdentity(work, chargerMeters);
        const name = labels.get(identity) || labels.get(work.point_id) || message("Charge point {0}", index + 1);
        return {
            identity, legendName: name, state: "scheduled", name: message("{0}: Scheduled", name),
            color: deviceColor(identity),
            values: intervals.map((_interval, intervalIndex) => vehicleEnergy(plan, intervalIndex, work.session_id))
        };
    });
}

/** Derive the household remainder only when component identities and interval totals agree. */
function householdBalance(intervals, components) {
    const identities = components.map(component => component.entity_id);
    const valid = !components.length || (new Set(identities).size === identities.length && identities.filter(identity => identity == null).length === 1);
    return intervals.map(interval => {
        if (!valid) return null;
        if (!components.length) return finite(interval.load_kwh) ? interval.load_kwh : null;
        const values = components.map(component => componentEnergy(component.steps, interval));
        if (!values.every(energy) || Math.abs(total(values) - interval.load_kwh) > BALANCE_TOLERANCE_KWH) return null;
        return values[identities.indexOf(null)];
    });
}

/** Expose an appliance forecast already included in the original household demand. An unavailable household split leaves the contribution unknown. */
function expectedDeviceContribution(component, base, {intervals, labels, deviceColor}) {
    const identity = component.entity_id;
    const name = labels.get(identity) || message("Appliance");
    return {
        identity, legendName: name, state: "expected", name: message("{0}: Expected", name),
        color: deviceColor(identity), included: true,
        values: intervals.map((interval, index) => base[index] == null ? null : componentEnergy(component.steps, interval))
    };
}

/** Show each stored appliance interval's scheduled AC energy and preserve missing values as gaps. */
function scheduledApplianceContribution(task, index, {intervals, labels, deviceColor}) {
    const identity = task.entity_id || task.task_id;
    const name = labels.get(task.entity_id) || message("Appliance {0}", index + 1);
    return {
        identity, legendName: name, state: "scheduled", name: message("{0}: Scheduled", name),
        color: deviceColor(identity),
        values: intervals.map((_interval, intervalIndex) =>
            energy(task.interval_kwh?.[intervalIndex]) ? task.interval_kwh[intervalIndex] : null)
    };
}

/** Project each frozen device once. Expected contributions are already included in interval.load_kwh. */
export function deviceContributions(plan, intervals, labels) {
    const snapshot = plan.input_snapshot || {};
    const components = snapshot.load_components || [];
    const chargerMeters = new Map((snapshot.ev_evidence || []).map(row => [row.work.point_id, row.energy_entity]));
    const tasks = plan.appliance_schedule || [];
    const workItems = snapshot.problem?.ev_work || [];
    const activeChargePoints = workItems.map(work => chargerIdentity(work, chargerMeters));
    const deviceColor = contributionColor(components, tasks, activeChargePoints, snapshot.ev_power_bounds || []);
    const projection = {intervals, labels, chargerMeters, deviceColor};
    const base = householdBalance(intervals, components);
    const expected = components.filter(component => component.entity_id != null).map(
        component => expectedDeviceContribution(component, base, projection)
    );
    const scheduled = tasks.map((task, index) => scheduledApplianceContribution(task, index, projection));
    return {base, parts: [...expected, ...scheduled, ...vehicleContributions(plan, workItems, projection)]};
}

/** Validate the demand evidence that belongs only to the installation AC boundary. */
export function installationDemand(flow, problem, consumption, index) {
    const load = consumption.base[index];
    const devices = consumption.parts.map(part => part.values[index]);
    const thermal = workEnergy(flow.thermal, problem.thermal_work || [], "device_id");
    if (!energy(workEnergy(flow.ev, problem.ev_work || [], "session_id"))) return null;
    if (!devices.every(energy) || !energy(thermal)) return null;
    return {load, devices, thermal};
}
