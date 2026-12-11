/** List source and destination ports while retaining the configured AC and DC boundaries. */
export function energyPorts(topology) {
    const grid = {id:"grid", name:"Grid", kind:"ac"};
    const home = {id:"home", name:"Home", kind:"ac"};
    const solar = topology.converters.flatMap(converter => converter.sources.map(device => ({
        id:`solar-${device.index}`, name:device.name, kind:"solar", converter,
    })));
    const batteries = topology.converters.flatMap(converter => converter.batteries.map(device => ({
        ...device, id:`battery-${device.index}`, kind:"battery", converter,
    })));
    return {sources:[grid, ...solar, ...batteries], targets:[home, grid, ...batteries]};
}

export function portBoundary(port) {
    if (port.kind === "battery") return "Battery storage";
    return port.kind === "solar" && port.converter.hybrid ? "Inverter DC bus" : "AC bus";
}

function conversionPoints(converter, charging) {
    const stages = charging ? converter.chargeStages : converter.dischargeStages;
    return [
        [0, 0],
        ...stages.map(({power_w, efficiency}) => {
            const dcWatts = charging ? power_w * efficiency : power_w / efficiency;
            return charging ? [power_w, dcWatts] : [dcWatts, power_w];
        }),
    ];
}

function converterOutput(converter, watts, charging) {
    if (watts === null || converter.efficiency === null) return null;
    const stages = charging ? converter.chargeStages : converter.dischargeStages;
    if (!stages.length) {
        const capped = charging ? Math.min(watts, converter.ratingWatts) : watts;
        return charging ? capped * converter.efficiency : Math.min(capped * converter.efficiency, converter.ratingWatts);
    }
    const points = conversionPoints(converter, charging);
    const index = points.findIndex(([bound], position) => position && watts <= bound);
    if (index < 0) return points.at(-1)[1];
    const [lowerInput, lowerOutput] = points[index - 1];
    const [upperInput, upperOutput] = points[index];
    return lowerOutput + (watts - lowerInput) * (upperOutput - lowerOutput) / (upperInput - lowerInput);
}

function addTransfer(steps, label, calculate, converter = null, edge = "") {
    const input = steps.at(-1).watts;
    const watts = input === null ? null : calculate(input);
    steps.push({label, watts, efficiency:input > 0 && watts !== null ? watts / input : null, converter, edge});
}

/** Trace the configured ports and apply each conversion once at the actual operating point. */
export function evaluateEnergyRoute(source, target, powerWatts) {
    if (!Number.isFinite(powerWatts) || powerWatts < 0) return [];
    const steps = [{label:source.name, watts:powerWatts, efficiency:null}];
    const dcSource = source.kind === "battery" || source.kind === "solar" && source.converter.hybrid;
    const sameBus = dcSource && target.kind === "battery" && source.converter === target.converter;
    if (source.kind === "battery") {
        addTransfer(steps, "Inverter DC bus", watts => source.discharge === null ? null : watts * source.discharge, source.converter, "batteryDischarge");
    }
    if (dcSource && !sameBus) {
        addTransfer(steps, "Shared AC bus", watts => converterOutput(source.converter, watts, false), source.converter, "inverterDischarge");
    }
    if (target.kind === "battery") {
        if (!sameBus) {
            addTransfer(steps, "Inverter DC bus", watts => converterOutput(target.converter, watts, true), target.converter, "inverterCharge");
        }
        addTransfer(steps, target.name, watts => target.charge === null ? null : watts * target.charge, target.converter, "batteryCharge");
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

function showSteps(result, steps) {
    const list = create("ol");
    list.className = "installation-route-steps";
    list.setAttribute("aria-label", "Power at each step");
    list.append(...steps.map(step => {
        const row = create("li");
        row.className = "installation-route-step";
        const watts = Number.isFinite(step.watts) ? `${step.watts.toLocaleString(undefined, {maximumFractionDigits:1})} W` : "Unavailable";
        row.append(create("small", step.label), create("strong", watts));
        if (step.efficiency !== null) row.append(create("small", `${(step.efficiency * 100).toLocaleString(undefined, {minimumFractionDigits:1, maximumFractionDigits:1})}%`));
        return row;
    }));
    result.replaceChildren(list);
}

/** Show an estimated power transfer without changing any saved or draft installation settings. */
export function mountRouteInspector(container, topology, selection, highlight) {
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
    const note = create("p", "Configured conversion estimate. SoC limits are applied by the planner when it calculates each interval.");
    note.className = "installation-note";
    container.replaceChildren(heading, fields, result, note);
    options(sourceField, sources, selection.source);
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
}
