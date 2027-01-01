import {batteryTimeLimitSeries} from "./battery-power-schedule.js";
// Presentation of immutable, independently validated physical flows. Never optimize or infer energy routes here.
import {message as translate} from "./app-language.js";
import {
    BALANCE_TOLERANCE_KWH, DISPLAY_ZERO_TOLERANCE_KWH, MILLISECONDS_PER_HOUR,
    TIMESTAMP_ROUNDOFF_MILLISECONDS, deviceContributions, energy, finite, installationDemand, total
} from "./balance-demand.js";

import {converterLimit, converterOutput} from "./inverter-conversion.js";

export {householdForecastEnergy} from "./balance-demand.js";
export const FLOW_COLORS = Object.freeze({solar: "#81c650", solarAC: "#165c3c", import: "#2586c4", export: "#56bac7", discharge: "#d45464", charge: "#8560b5", load: "#d29323", losses: "#88949f"});
const OTHER_BATTERY_FLOW = ["other", translate("Other"), "#667785"];
export const BATTERY_FLOW_GROUPS = [
    {key: "charge", title: translate("Charging sources"), sign: -1, routes: [
        ["pv_dc", translate("PV DC"), FLOW_COLORS.solar], ["pv_ac", translate("PV AC"), FLOW_COLORS.solarAC],
        ["grid_import", translate("Grid import"), FLOW_COLORS.import], OTHER_BATTERY_FLOW
    ]},
    {key: "discharge", title: translate("Discharge destinations"), sign: 1, routes: [
        ["own_use", translate("Own use"), "#805a1b"], ["grid_export", translate("Grid export"), FLOW_COLORS.import],
        OTHER_BATTERY_FLOW
    ]}
];
export const QUARTER_MILLISECONDS = MILLISECONDS_PER_HOUR / 4;
const PERCENT = 100;
const SOC_COLORS = ["#087f76", "#a75a17", "#2266a5", "#ad4052"];
const THERMAL_COLORS = ["#b9673c", "#8f7441", "#a14e66", "#8b648c"];
const efficiency = (value) => finite(value) && value > 0 && value <= 1;

/**
 * Integrate a covered period without mutating the intervals.
 * @param {Array} intervals Ordered intervals with epoch-millisecond start/end and mean kW value.
 * Optional coveredStart/coveredEnd clip their real coverage. Supply is positive and use negative.
 * @param {number} start Inclusive period start in epoch milliseconds.
 * @param {number} end Exclusive period end in epoch milliseconds.
 * @returns {number|null} Signed kWh, or null for an empty period, non-finite power or incomplete
 * coverage. Intersecting intervals must be ordered and contiguous within one millisecond.
 * Larger gaps or overlaps make energy unavailable. Rows outside the period are ignored.
 */
export function balancePeriodEnergy(intervals, start, end) {
    let cursor = start, result = 0;
    for (const interval of intervals) {
        const left = Math.max(start, interval.coveredStart ?? interval.start);
        const right = Math.min(end, interval.coveredEnd ?? interval.end);
        if (right <= left) continue;
        if (Math.abs(left - cursor) > TIMESTAMP_ROUNDOFF_MILLISECONDS || !finite(interval.value)) return null;
        result += interval.value * (right - left) / MILLISECONDS_PER_HOUR;
        cursor = right;
    }
    return end > start && Math.abs(cursor - end) <= TIMESTAMP_ROUNDOFF_MILLISECONDS ? result : null;
}

/** Average recorded power over the real covered duration of one display quarter. */
function projectedQuarter(source, start, first, last) {
    const end = start + QUARTER_MILLISECONDS;
    const coveredStart = Math.max(start, first), coveredEnd = Math.min(end, last);
    let cursor = coveredStart, weighted = 0, valid = true, recoveryEvidence;
    for (const row of source) {
        const left = Math.max(coveredStart, row.start), right = Math.min(coveredEnd, Math.round(row.end));
        if (right <= left) continue;
        if (Math.abs(left - cursor) > TIMESTAMP_ROUNDOFF_MILLISECONDS || !finite(row.value)) valid = false;
        weighted += (right - left) * row.value;
        if (row.reserveRecovery === true && row.value < 0) recoveryEvidence = {reserveRecovery: true};
        cursor = right;
    }
    if (Math.abs(cursor - coveredEnd) > TIMESTAMP_ROUNDOFF_MILLISECONDS) valid = false;
    const duration = coveredEnd - coveredStart;
    return {start, end, coveredStart, coveredEnd, value: valid ? weighted / duration : null,
        ...(valid && recoveryEvidence)};
}

/** Project balance bars onto UTC quarters without changing archived flows or SoC points.
 * Weight mean powers by overlap duration. Coarse intervals retain their recorded mean.
 * Partial horizon edges average only their covered duration and expose that coverage.
 * Gaps, overlaps and unavailable values invalidate the affected quarter, never become zero.
 */
export function quarterBalanceSeries(series) {
    return series.map((entry) => {
        if (entry.type !== "bar" || !entry.intervals?.length) return entry;
        const source = entry.intervals;
        const first = source[0].start, last = Math.round(source.at(-1).end);
        const intervals = [];
        for (let start = Math.floor(first / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS; start < last; start += QUARTER_MILLISECONDS) {
            intervals.push(projectedQuarter(source, start, first, last));
        }
        return {...entry, intervals};
    });
}

/** Convert signed kWh to mean kW using duration_h. Inflows are positive, outflows negative and null values remain gaps. */
function flowSeries(name, color, intervals, values, tooltipGroup, recoveryIntervals) {
    return {name, color, tooltipGroup, type: "bar", stack: "energy", unit: "kW", intervals: intervals.map((interval, index) => ({
        start: Date.parse(interval.start), end: Date.parse(interval.start) + interval.duration_h * MILLISECONDS_PER_HOUR,
        value: values[index] == null ? null : Math.abs(values[index]) <= DISPLAY_ZERO_TOLERANCE_KWH ? 0 : values[index] / interval.duration_h,
        reserveRecovery: recoveryIntervals?.[index]
    }))};
}

/**
 * Express internal stored kWh as percentages of frozen capacity at interval endpoints.
 * Start with initial_kwh, then use the previous end_kwh. Include the final end state.
 * Invalid or absent states remain null. Roundoff within the balance tolerance is clamped to 0–100%.
 */
function socSeries(plan, intervals, units, labels) {
    return units.map((unit) => {
        const points = [];
        intervals.forEach((interval, index) => {
            const start = Date.parse(interval.start), end = start + interval.duration_h * MILLISECONDS_PER_HOUR;
            const previous = index ? plan.expected_flows?.[index - 1]?.batteries?.find((battery) => battery.device_id === unit.device_id)?.end_kwh : unit.battery.initial_kwh;
            const stored = plan.expected_flows?.[index]?.batteries?.find((battery) => battery.device_id === unit.device_id)?.end_kwh;
            const percentage = (value) => finite(value) && value >= -BALANCE_TOLERANCE_KWH && value <= unit.battery.capacity_kwh + BALANCE_TOLERANCE_KWH && unit.battery.capacity_kwh > 0 ? Math.max(0, Math.min(PERCENT, value / unit.battery.capacity_kwh * PERCENT)) : null;
            points.push([start, percentage(previous)], [end, percentage(stored)]);
        });
        const identityIndex = plan.input_snapshot.problem.batteries.findIndex((battery) => battery.device_id === unit.device_id);
        const calibration = plan.battery_calibration?.[unit.device_id]
            ?? (plan.steps && (unit.calibration_charge || unit.calibration_hold_until)
                ? {hold_until: unit.calibration_hold_until, estimated: unit.calibration_charge}
                : null);
        return {name: `${labels.get(unit.device_id) || translate("Battery")}: ${translate("SoC")}`, points, color: SOC_COLORS[identityIndex % SOC_COLORS.length], axis: "soc", unit: "%", tooltipGroup: "Battery state", calibration};
    });
}

/** Preserve known terminal energy when the archived detail is unavailable. */
export function batteryRouteValues(battery, attribution, direction) {
    const amount = battery?.[`${direction}_kwh`];
    return energy(amount) ? attribution?.[direction] || {other: Math.max(0, amount)} : null;
}

/** Mark archived charging intervals that start below a battery's mandatory minimum reserve. */
function reserveRecoveryIntervals(unit, rows) {
    const {initial_kwh: initial, minimum_kwh: minimum, recover_reserve: enabled} = unit.battery;
    const mandatoryShortfall = enabled === true && initial < minimum;
    const calibrationPriority = unit.calibration_charge && !unit.calibration_due_at;
    if (!mandatoryShortfall || calibrationPriority) return [];
    return rows.map((row, index) => {
        const previous = index ? rows[index - 1]?.end_kwh : initial;
        return finite(previous) && previous < minimum - BALANCE_TOLERANCE_KWH
            && row?.charge_kwh > DISPLAY_ZERO_TOLERANCE_KWH;
    });
}

/** Read one battery's archived terminal flows in plan interval order. */
function batteryRows(plan, intervals, unit) {
    return intervals.map((_, index) =>
        plan.expected_flows?.[index]?.batteries?.find(row => row.device_id === unit.device_id));
}

/** Stack server-attributed terminal power independently of the installation balance. */
export function batteryPlanSeries(plan, labels) {
    const problem = plan.input_snapshot?.problem;
    const intervals = problem?.intervals || [], units = problem?.batteries || [];
    const states = socSeries(plan, intervals, units, labels);
    return units.flatMap((unit, index) => {
        const name = labels.get(unit.device_id) || translate("Battery {0}", index + 1);
        const state = states[index];
        const legend = {legendId: unit.device_id, legendName: name, legendColor: state.color};
        const barStyle = {outlineColor: state.color};
        const rows = batteryRows(plan, intervals, unit);
        const recovery = reserveRecoveryIntervals(unit, rows);
        const bars = BATTERY_FLOW_GROUPS.flatMap(({key, sign, routes}) => {
            const attributed = rows.map((row, intervalIndex) => batteryRouteValues(
                row, plan.battery_flow_attribution?.[intervalIndex]?.[unit.device_id], key
            ));
            return routes.map(([route, label, color], routeIndex) => ({
                ...flowSeries(`${name}: ${translate(label)}`, color, intervals,
                    attributed.map(values => values === null ? null : sign * (values[route] ?? 0)),
                    key === "charge" ? "Consumption" : "Production", key === "charge" ? recovery : undefined),
                ...legend, ...barStyle, stackOrder: routeIndex + 1
            }));
        });
        const limits = batteryTimeLimitSeries(unit, intervals, name, state.color);
        const limitLegend = {legendId: `power-limits:${unit.device_id}:${unit.power_schedule ? "window" : "rating"}`,
            legendName: translate("{0}: Power limits", name), legendColor: state.color};
        return [...bars, {...state, ...legend}, ...limits.map(series => ({...series, ...limitLegend}))];
    });
}

/** Pair the group's archived DC solar and battery terminals with converter AC exchange using their declared identities. */
function terminalFlows(flow, {units, converters, localSources}) {
    return {
        solar: localSources.map(source => flow.solar?.find(entry => entry.source_id === source.source_id)?.used_kwh),
        batteries: units.map(unit => flow.batteries?.find(entry => entry.device_id === unit.device_id)),
        conversionFlows: converters.map(inverter => flow.inverters?.find(entry => entry.inverter_id === inverter.inverter_id))
    };
}

/** Require complete charge and discharge kWh at one battery's DC terminal within the allowed zero roundoff. */
function validBatteryFlow(row) {
    return row && energy(row.charge_kwh) && energy(row.discharge_kwh);
}

/** Require both directions of the converter's archived AC energy exchange. */
function validConverterFlow(row) {
    return row && energy(row.import_kwh) && energy(row.export_kwh);
}

/** Require complete, finite terminal flows and declared efficiencies before computing losses. */
function validatedBalanceEvidence(flow, topology) {
    const evidence = terminalFlows(flow, topology);
    if (!evidence.solar.every(energy)) return null;
    if (!evidence.batteries.every(validBatteryFlow)) return null;
    if (!evidence.conversionFlows.every(validConverterFlow)) return null;
    if (!topology.converters.every(inverter => efficiency(inverter.efficiency))) return null;
    if (!topology.units.every(unit => efficiency(unit.dc_efficiency))) return null;
    return evidence;
}

/** Compare signed flows against the physical tolerance before and after display adjustments. */
function balanceConserved(row) {
    return Math.abs(total(Object.values(row))) <= BALANCE_TOLERANCE_KWH;
}

/** Accept an interval only when its saved start and positive duration support a physical projection. */
function validBalanceInterval(interval) {
    return finite(interval.duration_h) && interval.duration_h > 0 && Number.isFinite(Date.parse(interval.start));
}

/** Use converter AC exchange for a converter group and meter grid exchange for the installation. */
function exchangeForBalance(flow, converter, conversionFlows) {
    if (converter) return {imported: conversionFlows[0]?.import_kwh, exported: conversionFlows[0]?.export_kwh};
    return {imported: flow.grid_import, exported: flow.grid_export};
}

/** Recover directional DC energy at the archived AC operating point. */
function archivedDcEnergy(inverter, acEnergy, duration, charging) {
    const {ac_limit_w:ratingWatts, efficiency:fixed, charge_stages:chargeStages = [],
        discharge_stages:dischargeStages = []} = inverter;
    if (!(charging ? chargeStages : dischargeStages).length) {
        return charging ? acEnergy * fixed : acEnergy / fixed;
    }
    const scale = duration / 1000;
    const converter = {ratingWatts, chargeStages, dischargeStages};
    const limit = converterLimit(converter, charging);
    if (acEnergy > limit * scale + BALANCE_TOLERANCE_KWH) return null;
    const dcWatts = converterOutput(
        converter, Math.min(limit, Math.max(0, acEnergy / scale)), charging, {inverse:!charging}
    );
    return dcWatts === null ? null : dcWatts * scale;
}

/** Calculate the conversion loss without changing the saved AC exchange. */
function archivedConversionLoss(inverter, {import_kwh, export_kwh}, duration) {
    const charge = archivedDcEnergy(inverter, import_kwh, duration, true);
    const discharge = archivedDcEnergy(inverter, export_kwh, duration, false);
    return charge === null || discharge === null ? null : import_kwh - charge + discharge - export_kwh;
}

/** Keep signed DC/AC terminal flows physical, then move separate PV losses outside the AC display. */
function conservedBalanceRow(evidence, demand, topology, exchange, duration) {
    const {solar, batteries, conversionFlows} = evidence;
    const {load, devices, thermal} = demand;
    const {imported, exported} = exchange;
    if (![imported, exported, load].every(energy)) return null;
    const converterLosses = topology.converters.map((inverter, index) =>
        archivedConversionLoss(inverter, conversionFlows[index], duration));
    if (converterLosses.some(loss => loss === null)) return null;
    const losses = total(converterLosses)
        + total(topology.units.map((unit, index) =>
            batteries[index].charge_kwh * (1 / unit.dc_efficiency - 1)
            + batteries[index].discharge_kwh * (1 - unit.dc_efficiency)));
    const row = {
        solar: total(solar), import: imported,
        discharge: total(batteries.map(battery => battery.discharge_kwh)),
        load: -load, devices: -total(devices), thermal: -thermal, export: -exported,
        charge: -total(batteries.map(battery => battery.charge_kwh)), losses: -losses
    };
    if (!balanceConserved(row)) return null;
    if (!topology.inverter) displaySolarBoundaries(row, evidence, converterLosses, topology);
    return balanceConserved(row) ? row : null;
}

/** Show standalone solar at converter AC output and retain local hybrid solar on DC. Remove the already-accounted standalone losses from the separate loss series. */
function displaySolarBoundaries(row, {solar, conversionFlows}, converterLosses, {acSolar, localSources, converters}) {
    row.solar = total(solar.filter((_, index) => !acSolar.has(localSources[index].inverter_id)));
    row.solarAC = total(conversionFlows.filter((_, index) => acSolar.has(converters[index].inverter_id))
        .map(converter => converter.export_kwh));
    row.losses += total(converterLosses.filter((_, index) => acSolar.has(converters[index].inverter_id)));
}

/** Invalid evidence is a gap. A converter uses only its AC exchange and local DC terminals. */
function balanceRow({plan, problem, consumption}, topology, interval, index) {
    const flow = plan.expected_flows?.[index];
    if (!flow || !validBalanceInterval(interval)) return null;
    const evidence = validatedBalanceEvidence(flow, topology);
    if (evidence == null) return null;
    const exchange = exchangeForBalance(flow, topology.inverter, evidence.conversionFlows);
    const demand = topology.inverter ? {load: 0, devices: [], thermal: 0} : installationDemand(flow, problem, consumption, index);
    if (demand == null) return null;
    return conservedBalanceRow(evidence, demand, topology, exchange, interval.duration_h);
}

/** Reuse the archived thermal meter's demand label and color when plotting its scheduled AC intake. */
function thermalDisplay(work, index, {plan, consumption, labels}) {
    const meter = plan.input_snapshot?.thermal_evidence?.find(row => row.configuration.id === work.device_id)?.configuration.energy_entity;
    const name = labels.get(meter) || labels.get(work.device_id) || translate("Thermal store {0}", index + 1);
    const expected = meter ? consumption.parts.find(part => part.identity === meter) : null;
    return {name, identity: meter || work.device_id, color: expected?.color || THERMAL_COLORS[index % THERMAL_COLORS.length]};
}

/** Add scheduled thermal flows only on the installation AC boundary. */
function thermalBalanceSeries(projection, rows) {
    const {plan, problem, intervals} = projection;
    return (problem.thermal_work || []).map((work, index) => {
        const {name, identity, color} = thermalDisplay(work, index, projection);
        const values = rows.map((row, intervalIndex) => row == null ? null :
            -plan.expected_flows[intervalIndex].thermal.find(item => item.device_id === work.device_id).ac_kwh);
        return {
            ...flowSeries(`${name}: ${translate("Scheduled")}`, color, intervals, values, "Consumption"),
            legendId: identity, legendName: name, deviceState: "scheduled"
        };
    });
}

/** Continue a vehicle's planned charge until a missing archived interval makes it unknown. */
function chargedVehiclePoints(plan, work, intervals) {
    let stored = work.initial_soc * work.capacity_kwh / PERCENT;
    const points = [];
    intervals.forEach((step, index) => {
        const start = Date.parse(step.start), row = plan.expected_flows?.[index]?.ev?.find(item => item.session_id === work.session_id);
        points.push([start, stored == null ? null : stored / work.capacity_kwh * PERCENT]);
        stored = stored == null || !energy(row?.stored_kwh) ? null : stored + row.stored_kwh;
        points.push([start + step.duration_h * MILLISECONDS_PER_HOUR, stored == null ? null : stored / work.capacity_kwh * PERCENT]);
    });
    return points;
}

/** Carry the accepted starting charge through a plan with zero scheduled charging. */
function idleVehiclePoints(soc, intervals) {
    if (!Number.isFinite(soc)) return [];
    return intervals.flatMap(step => {
        const start = Date.parse(step.start);
        return [[start, soc], [start + step.duration_h * MILLISECONDS_PER_HOUR, soc]];
    });
}

/**
 * Keep a charge point's legend identity across charging and idle plans.
 * Label an unidentified connection by its charge point without inventing a vehicle name.
 */
function vehicleStateSeries({vehicle_id, point_id}, points, labels, index, batteryCount) {
    const title = labels.get(vehicle_id || point_id) || translate(vehicle_id ? "Vehicle {0}" : "Charge point", index + 1);
    const name = vehicle_id ? `${title}: ${translate("SoC")}` : `${title}: ${translate("Vehicle not identified")}`;
    const color = SOC_COLORS[(batteryCount + index) % SOC_COLORS.length];
    return {name, points, color, axis: "soc", unit: "%", tooltipGroup: "Battery state",
        legendId: `ev-soc-${point_id || vehicle_id}`};
}

/** Preserve connection order and retain charging work in older plans without connection evidence. */
function vehicleStates(plan, problem, labels, intervals, batteryCount) {
    const connections = plan.input_snapshot?.ev_connections || [];
    const vehicles = new Map(connections.map(vehicle => [vehicle.point_id, {vehicle}]));
    for (const work of problem.ev_work || []) {
        vehicles.set(work.point_id || work.vehicle_id, {vehicle: work, work});
    }
    return [...vehicles.values()].map(({vehicle, work}, index) => {
        const idleSoc = plan.ev_control_deferred ? null : vehicle.soc;
        const points = work ? chargedVehiclePoints(plan, work, intervals) : idleVehiclePoints(idleSoc, intervals);
        return vehicleStateSeries(vehicle, points, labels, index, batteryCount);
    });
}

/** Describe whether the archived household trace includes all demand or a remaining base after separate devices. */
function householdSeriesName(plan) {
    const components = plan.input_snapshot?.load_components;
    if (!components?.length) return translate("Household demand: AC");
    const base = components.find(part => part.entity_id == null);
    return translate(base?.unseparated_entities?.length ? "Household remainder: AC" : "Household base: AC");
}

/** Choose the flow labels and legend groups for the installation or local converter boundary. */
function flowDefinitions(plan, group) {
    const converter = Boolean(group.inverter);
    const definitions = [
        ["solar", translate("Solar production: DC"), "Production"],
        ...(!converter ? [["solarAC", translate("Solar production: AC"), "Production"]] : []),
        ["import", translate(converter ? "AC supply to converter" : "Grid import: AC"), "Production"],
        ["discharge", translate("Battery discharge: DC"), "Production"],
        ["load", householdSeriesName(plan), "Consumption"],
        ["export", translate(converter ? "Converter output to AC" : "Grid export: AC"), "Consumption"],
        ["charge", translate("Battery charge: DC"), "Consumption"], ["losses", translate("Conversion losses"), "Consumption"]
    ];
    return definitions.filter(([key]) => flowVisible(key, group));
}

/** Exclude installation-only household demand from converter groups and omit battery flows when no battery is attached. */
function flowVisible(key, group) {
    if (group.inverter && key === "load") return false;
    return group.units.length || !["charge", "discharge"].includes(key);
}

/** Translate each device's archived energy into a signed AC load while retaining gaps from invalid balance rows. */
function deviceBalanceSeries({consumption, intervals}, rows) {
    return consumption.parts.map(part => ({
        ...flowSeries(part.name, part.color, intervals,
            rows.map((row, index) => row == null ? null : -part.values[index]), "Consumption"),
        legendId: part.identity, legendName: part.legendName, deviceState: part.state
    }));
}

/** Combine signed flows and state-of-charge series in their existing legend order. */
function balanceSeries(projection, group, rows) {
    const {plan, problem, labels, intervals} = projection;
    const recoveryByBattery = group.units.map(unit => reserveRecoveryIntervals(unit, batteryRows(plan, intervals, unit)));
    const recovery = intervals.map((_, index) => recoveryByBattery.some(affected => affected[index]));
    const series = flowDefinitions(plan, group).map(([key, name, tooltipGroup]) =>
        flowSeries(name, FLOW_COLORS[key], intervals, rows.map(row => row?.[key]), tooltipGroup,
            key === "charge" ? recovery : undefined));
    if (!group.inverter) series.push(...deviceBalanceSeries(projection, rows));
    series.push(...socSeries(plan, intervals, group.units, labels));
    if (group.inverter) return series;
    return [
        ...series,
        ...thermalBalanceSeries(projection, rows),
        ...vehicleStates(plan, problem, labels, intervals, group.units.length)
    ];
}

/** Identify standalone PV converters whose production is displayed at AC output instead of the local DC terminal. */
function separateSolarInverters({inverters, units, sources}) {
    return new Set(inverters.filter(inverter => !inverter.hybrid
        && !units.some(unit => unit.inverter_id === inverter.inverter_id)
        && sources.some(source => source.inverter_id === inverter.inverter_id))
        .map(inverter => inverter.inverter_id));
}

/** Build one group per battery converter and keep only batteries attached to that converter. */
function converterGroups({inverters, units}, allConverters) {
    return inverters.filter(inverter => allConverters || units.some(unit => unit.inverter_id === inverter.inverter_id))
        .map((inverter, index) => ({
            id: inverter.inverter_id, inverter, name: translate("Battery converter {0}", index + 1),
            units: units.filter(unit => unit.inverter_id === inverter.inverter_id)
        }));
}

/** Project the selected installation or converter group from its own physical terminals while counting unavailable intervals. */
function balanceGroup(group, inventory, projection, acSolar) {
    const {inverters, sources} = inventory;
    const converters = !group.inverter ? inverters : inverters.filter(inverter => inverter.inverter_id === group.id);
    const localSources = sources.filter(source => converters.some(inverter => inverter.inverter_id === source.inverter_id));
    const topology = {...group, converters, localSources, acSolar};
    const rows = projection.intervals.map((interval, index) => balanceRow(projection, topology, interval, index));
    return {...group, series: balanceSeries(projection, group, rows), missing: rows.filter(row => row == null).length};
}

/** Project the saved plan into one installation AC balance and separate battery converter groups. */
export function energyBalances(plan, labels, {allConverters = false} = {}) {
    const problem = plan.input_snapshot?.problem || {};
    const intervals = problem.intervals || [];
    const inventory = {units: problem.batteries || [], sources: problem.pv_sources || [], inverters: problem.inverters || []};
    const consumption = deviceContributions(plan, intervals, labels);
    const projection = {plan, problem, intervals, labels, consumption};
    const acSolar = separateSolarInverters(inventory);
    const groups = [{id: "plant", name: translate("Installation energy balance"), units: inventory.units}, ...converterGroups(inventory, allConverters)];
    return groups.map(group => balanceGroup(group, inventory, projection, acSolar));
}
