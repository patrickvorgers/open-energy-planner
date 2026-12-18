import {message} from "./app-language.js";
import {converterLimit, converterOutput} from "./inverter-conversion.js";

/** List source and destination ports while retaining the configured AC and DC boundaries. */
export function energyPorts(topology) {
    const grid = {id:"grid", name:message("Grid"), kind:"ac"};
    const home = {id:"home", name:message("Home"), kind:"ac", limitWatts:Infinity};
    const solar = topology.converters.flatMap(converter => converter.sources.map(device => ({
        ...device, id:`solar-${device.index}`, converter,
    })));
    const batteries = topology.converters.flatMap(converter => converter.batteries.map(device => ({
        ...device, id:`battery-${device.index}`, kind:"battery", converter,
    })));
    return {
        sources:[{...grid, limitWatts:topology.gridImport}, ...solar, ...batteries],
        targets:[home, {...grid, limitWatts:topology.gridExport}, ...batteries],
    };
}

export function portBoundary(port) {
    if (port.kind === "battery") return message("Battery storage");
    return message(solarStartsOnDc(port) ? "Inverter DC bus" : "AC bus");
}

/** Read the same DC source boundary in the topology and the route calculation. */
export function solarStartsOnDc(port, converter = port.converter) {
    return port.kind === "solar" && (converter.hybrid || port.boundary === "dc");
}

function addTransfer(steps, label, calculate, port, edge) {
    const input = steps.at(-1).watts;
    const watts = input === null ? null : calculate(input);
    steps.push({label, watts, efficiency:input > 0 && watts !== null ? watts / input : null, port, edge});
}

/** Identify routes that can transfer power directly on one converter's DC side. */
function sharesDcBus(source, target) {
    return target.kind === "battery" && source.converter === target.converter
        && (source.kind === "battery" || solarStartsOnDc(source));
}

/** Translate a downstream limit through the converter without exceeding its AC rating. */
function converterInputLimit(converter, downstream, charging) {
    const rating = converterLimit(converter, charging);
    if (!(rating > 0)) return null;
    const ratedOutput = charging ? converterOutput(converter, rating, true) : rating;
    if (ratedOutput === null) return null;
    return converterOutput(converter, Math.min(downstream, ratedOutput), charging, {inverse:true});
}

/** Translate a terminal or AC limit to the input of the receiving side, in watts. */
function destinationInputLimit(target, sameBus) {
    if (target.kind !== "battery") return target.limitWatts;
    if (target.charge === null) return null;
    const dcLimit = target.chargeLimit / target.dcEfficiency;
    return sameBus ? dcLimit : converterInputLimit(target.converter, dcLimit, true);
}

/** Express the downstream and local limits at the selected source boundary, in watts. */
function sourceOutputLimit(source, downstream, sameBus) {
    if (downstream === null) return null;
    if (source.kind === "ac") return Math.min(downstream, source.limitWatts);
    const dcSource = source.kind === "battery" || solarStartsOnDc(source);
    if (!dcSource) {
        const rating = source.ratingWatts > 0 ? source.ratingWatts : Infinity;
        return Math.min(downstream, rating);
    }
    const limit = sameBus ? downstream : converterInputLimit(source.converter, downstream, false);
    return source.kind === "battery" ? batteryStorageLimit(source, limit) : limit;
}

/** Translate the discharge limit at the battery terminal back to internal storage power. */
function batteryStorageLimit(source, limit) {
    if (limit === null || source.discharge === null) return null;
    const terminal = source.dischargeLimit * source.dcEfficiency;
    return Math.min(limit, terminal) / source.discharge;
}

/** Work backwards to the source boundary using the same conversion curves as the estimate. */
function routePowerLimit(source, target) {
    const sameBus = sharesDcBus(source, target);
    const limit = sourceOutputLimit(source, destinationInputLimit(target, sameBus), sameBus);
    return limit === null ? null : Math.floor(limit * 10) / 10;
}

/** Finish a route at a non-battery target while keeping the last conversion step. */
function finishEnergyDestination(steps, target) {
    const last = steps.at(-1);
    if (steps.length === 1) steps.push({...last, label:target.name, efficiency:1});
    else last.label = target.name;
}

/** Trace the configured ports and apply each conversion once at the actual operating point. */
export function evaluateEnergyRoute(source, target, powerWatts) {
    if (!Number.isFinite(powerWatts) || powerWatts < 0) return [];
    const steps = [{label:source.name, watts:powerWatts, efficiency:null}];
    const sameBus = sharesDcBus(source, target);
    addSourceTransfers(steps, source, sameBus);
    if (target.kind === "battery") addBatteryDestination(steps, target, sameBus);
    else finishEnergyDestination(steps, target);
    return steps;
}

/** Convert stored battery power and cross the inverter only if the route leaves its DC bus. */
function addSourceTransfers(steps, source, sameBus) {
    const dcSource = source.kind === "battery" || solarStartsOnDc(source);
    if (source.kind === "battery") {
        addTransfer(steps, message("Inverter DC bus"), watts => source.discharge === null ? null : watts * source.discharge, source, "batteryDischarge");
    }
    if (dcSource && !sameBus) {
        addTransfer(steps, message("Shared AC bus"), watts => converterOutput(source.converter, watts, false), source, "inverterDischarge");
    }
}

function addBatteryDestination(steps, target, sameBus) {
    if (!sameBus) {
        addTransfer(steps, message("Inverter DC bus"), watts => converterOutput(target.converter, watts, true), target, "inverterCharge");
    }
    addTransfer(steps, target.name, watts => target.charge === null ? null : watts * target.charge, target, "batteryCharge");
}

function create(tag, text = "") {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    return node;
}

function control(labelText, control, key) {
    const label = create("label", message(labelText));
    control.id = key;
    control.setAttribute("data-view-control", "");
    label.htmlFor = key;
    control.addEventListener("input", event => event.stopPropagation());
    control.addEventListener("change", event => event.stopPropagation());
    label.append(control);
    return label;
}

/** Keep an explicit empty choice when no valid port is selected. */
function options(select, choices, previous, emptyLabel) {
    const ports = [{id:"", name:message(emptyLabel)}, ...choices];
    select.replaceChildren(...ports.map(port => {
        const option = create("option", port.name);
        option.value = port.id;
        return option;
    }));
    select.value = choices.some(port => port.id === previous) ? previous : "";
}

/** Choose a usable example from configured ports, preferring a direct PV-to-battery route. */
function exampleRoute(sources, targets) {
    const solar = sources.filter(port => port.kind === "solar");
    const batteries = targets.filter(port => port.kind === "battery");
    for (const source of solar) {
        const target = batteries.find(item => sharesDcBus(source, item) && routePowerLimit(source, item) > 0);
        if (target) return [source.id, target.id];
    }
    const home = targets.find(port => port.id === "home");
    const source = solar.find(port => routePowerLimit(port, home) > 0);
    if (source) return [source.id, home.id];
    const grid = sources.find(port => port.id === "grid");
    const battery = batteries.find(port => routePowerLimit(grid, port) > 0);
    return battery ? [grid.id, battery.id] : ["", ""];
}

function formatEfficiency(efficiency, maximumFractionDigits = 1) {
    return efficiency.toLocaleString(undefined, {
        style:"percent", minimumFractionDigits:1, maximumFractionDigits,
    });
}

function showSteps(result, steps) {
    const list = create("ol");
    list.className = "installation-route-steps";
    list.setAttribute("aria-label", message("Power at each step"));
    list.append(...steps.map(step => {
        const row = create("li");
        row.className = "installation-route-step";
        const watts = Number.isFinite(step.watts) ? `${step.watts.toLocaleString(undefined, {maximumFractionDigits:1})} W` : message("Unavailable");
        row.append(create("small", step.label), create("strong", watts));
        if (step.efficiency !== null) row.append(create("small", formatEfficiency(step.efficiency)));
        return row;
    }));
    const sourceWatts = steps[0]?.watts;
    const destinationWatts = steps.at(-1)?.watts;
    const total = sourceWatts > 0 && Number.isFinite(destinationWatts)
        ? formatEfficiency(destinationWatts / sourceWatts, 2) : message("Unavailable");
    const summary = create("p", message("Total route efficiency"));
    summary.className = "installation-route-efficiency";
    summary.append(create("strong", total));
    result.replaceChildren(list, summary);
}

/** Clamp a known limit and tell the user when conversion cannot establish a maximum. */
function showSourceLimit(powerField, note, limit) {
    if (Number.isFinite(limit)) {
        powerField.max = String(limit);
        if (powerField.valueAsNumber > limit) powerField.value = String(limit);
        note.textContent = message("Maximum source power: {0} W. The planner applies state-of-charge limits separately.", limit.toLocaleString(undefined, {
            maximumFractionDigits:1,
        }));
    } else {
        powerField.removeAttribute("max");
        note.textContent = message(limit === null
            ? "Maximum source power unavailable. Check the conversion settings."
            : "The estimate uses the selected source boundary.");
    }
}

/** Show an estimated power transfer without changing any saved or draft installation settings. */
export function mountRouteInspector(container, topology, selection, highlight) {
    const active = document.activeElement;
    const previous = container.contains(active) ? active.id : null;
    const {sources, targets} = energyPorts(topology);
    if (!selection.manual) [selection.source, selection.target] = exampleRoute(sources, targets);
    const heading = create("h3", message("Inspect an energy route"));
    const sourceField = create("select");
    const targetField = create("select");
    const powerField = create("input");
    const powerLabel = control("Source power (W)", powerField, "installation-route-watts");
    powerField.type = "number";
    powerField.min = "0";
    powerField.step = "any";
    powerField.value = selection.manual ? selection.watts : "1000";
    const fields = create("div");
    fields.className = "installation-route-inputs";
    fields.append(control("Source", sourceField, "installation-route-source"),
        control("Destination", targetField, "installation-route-target"), powerLabel);
    const result = create("div");
    result.setAttribute("aria-live", "polite");
    const note = create("p");
    note.id = "installation-route-limit";
    powerField.setAttribute("aria-describedby", note.id);
    note.className = "installation-note";
    container.replaceChildren(heading, fields, result, note);
    options(sourceField, sources, selection.source, "No route selected");
    const updateDestinations = () => {
        options(targetField, targets.filter(item => item.id !== sourceField.value),
            selection.target, "Select destination");
    };
    const renderRoute = () => {
        selection.source = sourceField.value;
        selection.target = targetField.value;
        const source = sources.find(port => port.id === selection.source);
        const target = targets.find(port => port.id === selection.target);
        const ready = Boolean(source && target);
        powerField.disabled = !ready;
        note.hidden = !ready;
        powerLabel.firstChild.textContent = source
            ? message("Source power (W): {0}", portBoundary(source)) : message("Source power (W)");
        const limit = ready ? routePowerLimit(source, target) : Infinity;
        showSourceLimit(powerField, note, limit);
        selection.watts = powerField.value;
        const steps = ready ? evaluateEnergyRoute(source, target, powerField.valueAsNumber) : [];
        if (ready) showSteps(result, steps);
        else result.replaceChildren();
        highlight(steps, source, target);
    };
    const renderManualRoute = () => {
        selection.manual = true;
        renderRoute();
    };
    sourceField.addEventListener("change", () => {
        if (!sourceField.value) selection.target = "";
        updateDestinations();
        renderManualRoute();
    });
    targetField.addEventListener("change", renderManualRoute);
    powerField.addEventListener("input", renderManualRoute);
    updateDestinations();
    renderRoute();
    [sourceField, targetField, powerField].find(field => field.id === previous)?.focus({preventScroll: true});
}
