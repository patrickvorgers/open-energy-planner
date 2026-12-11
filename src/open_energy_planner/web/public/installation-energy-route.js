/** List source and destination ports while retaining the configured AC and DC boundaries. */
export function energyPorts(topology) {
    const grid = {id:"grid", name:"Grid", kind:"ac"};
    const home = {id:"home", name:"Home", kind:"ac"};
    const solar = topology.converters.flatMap(converter => converter.sources.map(device => ({
        ...device, id:`solar-${device.index}`, converter,
    })));
    const batteries = topology.converters.flatMap(converter => converter.batteries.map(device => ({
        ...device, id:`battery-${device.index}`, kind:"battery", converter,
    })));
    return {sources:[grid, ...solar, ...batteries], targets:[home, grid, ...batteries]};
}

export function portBoundary(port) {
    if (port.kind === "battery") return "Battery storage";
    return solarStartsOnDc(port) ? "Inverter DC bus" : "AC bus";
}

function solarStartsOnDc(port) {
    return port.kind === "solar" && (port.converter.hybrid || port.boundary === "dc");
}

function conversionPoints(converter, charging) {
    const stages = charging ? converter.chargeStages : converter.dischargeStages;
    if (!stages || !(converter.ratingWatts > 0)) return null;
    const samples = stages.length ? stages : [{power_w:converter.ratingWatts, efficiency:converter.efficiency}];
    if (samples.length > 12 || Math.abs(samples.at(-1).power_w - converter.ratingWatts) > 0.0001) return null;
    const points = [[0, 0]];
    for (const {power_w, efficiency} of samples) {
        if (!(efficiency >= 0.5 && efficiency <= 1)) return null;
        const dcWatts = charging ? power_w * efficiency : power_w / efficiency;
        const [input, output] = charging ? [power_w, dcWatts] : [dcWatts, power_w];
        const [previousInput, previousOutput] = points.at(-1);
        if (input <= previousInput || output <= previousOutput) return null;
        points.push([input, output]);
    }
    return points;
}

function converterOutput(converter, watts, charging) {
    const points = conversionPoints(converter, charging);
    if (!points) return null;
    const index = points.findIndex(([bound], position) => position && watts <= bound);
    if (index < 0) return null;
    const [lowerInput, lowerOutput] = points[index - 1];
    const [upperInput, upperOutput] = points[index];
    return lowerOutput + (watts - lowerInput) * (upperOutput - lowerOutput) / (upperInput - lowerInput);
}

function addTransfer(steps, label, calculate, port, edge) {
    const input = steps.at(-1).watts;
    const watts = input === null ? null : calculate(input);
    steps.push({label, watts, efficiency:input > 0 && watts !== null ? watts / input : null, port, edge});
}

/** Trace the configured ports and apply each conversion once at the actual operating point. */
export function evaluateEnergyRoute(source, target, powerWatts) {
    if (!Number.isFinite(powerWatts) || powerWatts < 0) return [];
    const steps = [{label:source.name, watts:powerWatts, efficiency:null}];
    const dcSource = source.kind === "battery" || solarStartsOnDc(source);
    const sameBus = dcSource && target.kind === "battery" && source.converter === target.converter;
    if (source.kind === "battery") {
        addTransfer(steps, "Inverter DC bus", watts => source.discharge === null ? null : watts * source.discharge, source, "batteryDischarge");
    }
    if (dcSource && !sameBus) {
        addTransfer(steps, "Shared AC bus", watts => converterOutput(source.converter, watts, false), source, "inverterDischarge");
    }
    if (target.kind === "battery") {
        if (!sameBus) {
            addTransfer(steps, "Inverter DC bus", watts => converterOutput(target.converter, watts, true), target, "inverterCharge");
        }
        addTransfer(steps, target.name, watts => target.charge === null ? null : watts * target.charge, target, "batteryCharge");
    } else {
        const last = steps.at(-1);
        if (steps.length === 1) steps.push({...last, label:target.name, efficiency:1});
        else last.label = target.name;
    }
    return steps;
}

function create(tag, text = "") {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    return node;
}

function control(labelText, control, key) {
    const label = create("label", labelText);
    control.id = key;
    control.setAttribute("data-view-control", "");
    label.htmlFor = key;
    control.addEventListener("input", event => event.stopPropagation());
    control.addEventListener("change", event => event.stopPropagation());
    label.append(control);
    return label;
}

function options(select, choices, previous) {
    select.replaceChildren(...choices.map(port => {
        const option = create("option", port.name);
        option.value = port.id;
        return option;
    }));
    if (choices.some(port => port.id === previous)) select.value = previous;
    return choices.find(port => port.id === select.value);
}

function formatEfficiency(efficiency, maximumFractionDigits = 1) {
    return efficiency.toLocaleString(undefined, {
        style:"percent", minimumFractionDigits:1, maximumFractionDigits,
    });
}

function showSteps(result, steps) {
    const list = create("ol");
    list.className = "installation-route-steps";
    list.setAttribute("aria-label", "Power at each step");
    list.append(...steps.map(step => {
        const row = create("li");
        row.className = "installation-route-step";
        const watts = Number.isFinite(step.watts) ? `${step.watts.toLocaleString(undefined, {maximumFractionDigits:1})} W` : "Unavailable";
        row.append(create("small", step.label), create("strong", watts));
        if (step.efficiency !== null) row.append(create("small", formatEfficiency(step.efficiency)));
        return row;
    }));
    const sourceWatts = steps[0]?.watts;
    const destinationWatts = steps.at(-1)?.watts;
    const total = sourceWatts > 0 && Number.isFinite(destinationWatts)
        ? formatEfficiency(destinationWatts / sourceWatts, 2) : "Unavailable";
    const summary = create("p", "Total route efficiency");
    summary.className = "installation-route-efficiency";
    summary.append(create("strong", total));
    result.replaceChildren(list, summary);
}

/** Show an estimated power transfer without changing any saved or draft installation settings. */
export function mountRouteInspector(container, topology, selection, highlight) {
    const active = document.activeElement;
    const previous = container.contains(active) ? active.id : null;
    const {sources, targets} = energyPorts(topology);
    const heading = create("h3", "Inspect an energy route");
    const sourceField = create("select");
    const targetField = create("select");
    const powerField = create("input");
    const powerLabel = control("Source power (W)", powerField, "installation-route-watts");
    powerField.type = "number";
    powerField.min = "0";
    powerField.step = "any";
    powerField.value = String(selection.watts ?? 1000);
    const fields = create("div");
    fields.className = "installation-route-inputs";
    fields.append(control("Source", sourceField, "installation-route-source"),
        control("Destination", targetField, "installation-route-target"), powerLabel);
    const result = create("div");
    result.setAttribute("aria-live", "polite");
    const note = create("p", "The estimate uses the selected source boundary. Steps above the inverter rating are unavailable. The planner applies state-of-charge limits separately.");
    note.className = "installation-note";
    container.replaceChildren(heading, fields, result, note);
    options(sourceField, sources, selection.source);
    selection.target ??= targets.find(port => port.kind === "battery")?.id;
    let source, target;
    const updateTarget = () => {
        source = sources.find(item => item.id === sourceField.value);
        selection.source = source.id;
        target = options(targetField, targets.filter(item => item.id !== source.id), selection.target);
        selection.target = target.id;
        powerLabel.firstChild.textContent = `Source power (W): ${portBoundary(source)}`;
    };
    const updatePower = () => {
        selection.watts = powerField.value;
        const steps = evaluateEnergyRoute(source, target, powerField.valueAsNumber);
        showSteps(result, steps);
        highlight(steps, source, target);
    };
    sourceField.addEventListener("change", () => { updateTarget(); updatePower(); });
    targetField.addEventListener("change", () => {
        target = targets.find(item => item.id === targetField.value);
        selection.target = target.id;
        updatePower();
    });
    powerField.addEventListener("input", updatePower);
    updateTarget();
    updatePower();
    [sourceField, targetField, powerField].find(field => field.id === previous)?.focus({preventScroll: true});
}
