import {percentage} from "./display.js";

const svgNamespace = "http://www.w3.org/2000/svg";
const formatting = {charge: "Charge", discharge: "Discharge"};
const dcRailInset = 6;
const dcArrowClearance = 8;

/** Create a diagram element with its CSS role and label or child elements. */
function element(tag, className, ...children) {
    const node = document.createElement(tag);
    node.className = className;
    node.append(...children);
    return node;
}

/** Read exact draft percentages when the display has rounded the visible value. */
function readValue(row, key) {
    const control = row.querySelector(`[data-key="${key}"]`);
    return control?.type === "checkbox" ? control.checked : control?.dataset.precisePercentage ?? control?.value;
}

/** Normalize a configured efficiency and retain missing or invalid values as unknown. */
function ratio(value, scale = 1) {
    if (value == null || value === "") return null;
    const number = Number(value) / scale;
    return number > 0 && number <= 1 ? number : null;
}

/** Read live editor rows and the matching device names from the installation selector. */
function readRows(kind, container, selector) {
    const choices = document.getElementById(selector).options;
    return [...document.getElementById(container).children].map((row, index) => {
        const value = key => readValue(row, key);
        return {
            kind, index, name: choices[index]?.dataset.name || `${kind === "solar" ? "Solar source" : "Battery"} ${index + 1}`,
            connection: value(kind === "solar" ? "inverter_id" : "connection")?.trim(),
            hybrid: value("hybrid"),
            rating: Number(value("rating")),
            efficiency: ratio(value("efficiency")),
            charge: ratio(value("charge_efficiency_percent"), 100),
            discharge: ratio(value("discharge_efficiency_percent"), 100),
            entity: value(kind === "solar" ? "entity_id" : "energy_entity"),
        };
    });
}

/** Match the converter settings that Setup compares for solar sources that share an ID. */
function sameSolarConverter(converter, source) {
    return converter.hybrid === source.hybrid
        && Object.is(converter.rating, source.rating)
        && converter.efficiency === source.efficiency;
}

/** Group draft solar rows by converter and annotate each source with its saved meter boundary. */
function solarConverters(solar, savedSources) {
    const converters = new Map();
    const boundaries = new Map(savedSources.map(source => [source.entity_id, source.measurement_boundary]));
    for (const source of solar) {
        const key = source.connection || source;
        if (!converters.has(key)) converters.set(key, {...source, sources: [], batteries: []});
        converters.get(key).sources.push(source);
        source.boundary = boundaries.get(source.entity) || "ac";
    }
    for (const [key, converter] of converters) {
        if (converter.sources.some(source => !sameSolarConverter(converter, source))) converters.delete(key);
    }
    return converters;
}

/** Reuse the saved standalone ID, or reserve a separate branch for a newly detached battery. */
function batteryConverterKey(battery, saved, savedInverters) {
    if (battery.connection !== "standalone") return battery.connection;
    const savedKey = saved?.inverter_id;
    return savedKey && !savedInverters.get(savedKey)?.hybrid ? savedKey : battery;
}

/** Apply the saved DC factor and attach the battery to its resolved converter. */
function attachBattery(converters, key, battery, dcEfficiency) {
    if (battery.charge !== null) battery.charge *= dcEfficiency;
    if (battery.discharge !== null) battery.discharge *= dcEfficiency;
    if (!converters.has(key)) converters.set(key, {...battery, connection: null, sources: [], batteries: []});
    converters.get(key).batteries.push(battery);
}

/** Attach draft batteries to valid branches and report links the solar draft can no longer resolve. */
function addBatteries(converters, batteries, installation) {
    const savedByEntity = new Map((installation?.batteries || []).map(battery => [battery.energy_entity, battery]));
    const savedInverters = new Map((installation?.inverters || []).map(inverter => [inverter.inverter_id, inverter]));
    const unresolved = [];
    const standalone = new Map();
    for (const battery of batteries) {
        const saved = savedByEntity.get(battery.entity);
        const key = batteryConverterKey(battery, saved, savedInverters);
        const isStandalone = battery.connection === "standalone";
        if (!isStandalone && !converters.get(key)?.hybrid) {
            unresolved.push(battery);
            continue;
        }
        const target = isStandalone ? standalone : converters;
        attachBattery(target, key, battery, saved?.dc_efficiency ?? 1);
    }
    return {standalone, unresolved};
}

/** Build topology from current controls and use saved configuration for meter boundaries and DC factors. */
function collectTopology(config) {
    const solar = readRows("solar", "solar-rows", "installation-solar");
    const batteries = readRows("battery", "battery-rows", "installation-battery");
    const converters = solarConverters(solar, config.solar?.sources || []);
    const {standalone, unresolved} = addBatteries(converters, batteries, config.installation);
    return {solar, converters: [...converters.values(), ...standalone.values()], unresolved};
}

/** Create a labelled OEP device card and make it navigable when a settings callback exists. */
function diagramNode(icon, title, detail, visit = null) {
    const picture = document.createElement("img");
    picture.src = new URL(`icons/${icon}.svg`, import.meta.url).href;
    picture.alt = "";
    const text = element("span", "installation-diagram-label",
        element("strong", "", title), element("small", "", detail));
    const node = element(visit ? "button" : "div", "installation-diagram-node", picture, text);
    if (visit) {
        node.classList.add("secondary");
        node.type = "button";
        node.addEventListener("click", visit);
    }
    return node;
}

/** Match focused cards across diagram redraws without relying on their visible names. */
function deviceCard(device, detail, navigate) {
    const node = diagramNode(device.kind, device.name, detail, () => navigate(device));
    node.dataset.diagramDevice = JSON.stringify([device.kind, device.index, device.entity]);
    return node;
}

/** Present a directional stage with its configured efficiency or an unknown value. */
function efficiencyEdge(value, title, reverse) {
    return element("div", `installation-diagram-edge${reverse ? " is-return" : ""}`,
        element("span", "", value === null ? title : `${percentage(value * 100)} ${title}`));
}

/** Create parallel charge and discharge stages for one bidirectional connection. */
function doubleEdge(charge, discharge, labels = formatting) {
    return element("div", "installation-diagram-edges",
        efficiencyEdge(charge, labels.charge, false), efficiencyEdge(discharge, labels.discharge, true));
}

const scenarios = [
    ["grid", "Charge from grid"],
    ["solar", "Charge from hybrid PV"],
    ["acSolar", "Charge from AC solar"],
    ["discharge", "Discharge to home"],
    ["cycle", "Grid to battery to home"],
];


/** Start at grid or solar AC, hybrid DC, or stored battery energy according to the selected route. */
function routeSteps(name, converter, battery) {
    const toDc = ["Inverter DC bus", converter.efficiency];
    const toAc = ["Home AC", converter.efficiency];
    const charge = ["Stored in battery", battery.charge];
    const discharge = ["Inverter DC bus", battery.discharge];
    if (name === "solar") return [["Available on DC bus", 1], charge];
    if (name === "discharge") return [["Stored in battery", 1], discharge, toAc];
    if (name === "cycle") return [["Grid AC", 1], toDc, charge, discharge, toAc];
    return [[name === "acSolar" ? "Solar AC output" : "Grid AC", 1], toDc, charge];
}

/** Offer the selected solar route only when a compatible source is configured. */
function routeAvailable(name, converter, topology) {
    if (name === "solar") return converter.hybrid && converter.sources.length > 0;
    if (name === "acSolar") return topology.converters.some(candidate => candidate !== converter && candidate.sources.length > 0);
    return true;
}

/** Apply each stage to the remaining example energy and expose unknown downstream results. */
function routeResult(result, name, converter, battery) {
    let energy = 10;
    const steps = routeSteps(name, converter, battery).map(([label, efficiency], index) => {
        energy = energy === null || efficiency === null ? null : energy * efficiency;
        return element("li", "installation-route-step",
            element("small", "", label),
            element("strong", "", energy === null ? "Unavailable" : `${energy.toLocaleString(undefined, {maximumFractionDigits:2})} kWh`),
            element("small", "", index === 0 ? "Starting point" : percentage(efficiency === null ? null : 100 * efficiency)));
    });
    const text = name === "solar"
        ? "The example starts on the inverter DC bus after solar input conversion."
        : "This example uses the configured efficiencies and assumes that 10 kWh can enter the selected route.";
    const list = element("ol", "installation-route-steps", ...steps);
    list.setAttribute("aria-label", "Energy at each step");
    result.replaceChildren(list, element("p", "installation-note", text));
}

/** Highlight the converter and battery stages actually used by the selected route. */
function highlightRoute(name, converter, battery, branches) {
    branches.forEach(({branch, ac, batteryEdges}, candidate) => {
        const selected = candidate === converter;
        ac.children[0]?.classList.toggle("is-active", selected && ["grid", "acSolar", "cycle"].includes(name));
        ac.children[1]?.classList.toggle("is-active", selected && ["discharge", "cycle"].includes(name));
        branch.classList.toggle("installation-route-active", selected);
        batteryEdges.forEach((edges, item) => {
            const matching = selected && converter.batteries[item] === battery;
            edges.children[0].classList.toggle("is-active", matching && name !== "discharge");
            edges.children[1].classList.toggle("is-active", matching && ["discharge", "cycle"].includes(name));
        });
    });
}

/** Move focus only if the previous inspector owned it and its controls were replaced. */
function restoreRouteFocus(previous, picker, buttons, selectedRoute) {
    if (!previous) return;
    if (previous.id === picker.id && !picker.hidden) {
        picker.focus({preventScroll: true});
        return;
    }
    const button = buttons.find(item => item.dataset.route === previous.dataset.route && !item.disabled);
    const target = button ?? buttons.find(item => item.dataset.route === selectedRoute);
    target?.focus({preventScroll: true});
}

/** Render the inspector and retain the user's route and battery while those choices remain available. */
function updateRoute(container, topology, branches, selection) {
    const options = topology.converters.flatMap(converter => converter.batteries.map(battery => ({battery, converter})));
    const heading = element("h3", "", "Inspect an energy route");
    const active = document.activeElement;
    const previous = container.contains(active) ? active : null;
    if (!options.length) {
        container.replaceChildren(heading, element("p", "installation-note", "No battery routes are configured."));
        if (previous) {
            heading.tabIndex = -1;
            heading.focus({preventScroll: true});
        }
        return;
    }
    const picker = element("select", "");
    picker.setAttribute("data-view-control", "");
    picker.id = "installation-route-battery";
    picker.append(...options.map(({battery}) => {
        const option = element("option", "", battery.name);
        option.value = String(battery.index);
        return option;
    }));
    picker.value = options.some(({battery}) => String(battery.index) === selection.battery) ? selection.battery : picker.options[0].value;
    const result = element("div", "installation-route-result");
    result.setAttribute("aria-live", "polite");
    const controls = element("div", "installation-route-buttons");
    const buttons = scenarios.map(([name, label]) => {
        const button = element("button", "secondary", label);
        button.type = "button";
        button.dataset.route = name;
        button.addEventListener("click", () => { selection.route = name; show(); });
        controls.append(button);
        return button;
    });
    const show = () => {
        selection.battery = picker.value;
        const {battery, converter} = options.find(option => String(option.battery.index) === picker.value);
        if (!routeAvailable(selection.route, converter, topology)) selection.route = "grid";
        scenarios.forEach(([name], index) => {
            buttons[index].disabled = !routeAvailable(name, converter, topology);
            buttons[index].setAttribute("aria-pressed", String(selection.route === name));
        });
        routeResult(result, selection.route, converter, battery);
        highlightRoute(selection.route, converter, battery, branches);
    };
    picker.addEventListener("input", event => event.stopPropagation());
    picker.addEventListener("change", event => { event.stopPropagation(); show(); });
    const label = element("label", "", "Route battery");
    label.htmlFor = picker.id;
    label.hidden = options.length === 1;
    picker.hidden = label.hidden;
    container.replaceChildren(heading, label, picker, controls, result);
    show();
    restoreRouteFocus(previous, picker, buttons, selection.route);
}

/** Render one inverter and the batteries that share its DC side. */
function converterBranch(converter, navigate) {
    const bidirectional = converter.batteries.length > 0;
    const ac = bidirectional
        ? doubleEdge(converter.efficiency, converter.efficiency, {charge:"AC to DC", discharge:"DC to AC"})
        : element("div", "installation-diagram-edges",
            efficiencyEdge(converter.efficiency, "DC to AC", true));
    const identity = converter.connection && !/^solar_[0-9a-f]{24,}$/.test(converter.connection)
        ? converter.connection : bidirectional ? "Battery inverter" : "Solar inverter";
    const detail = converter.hybrid ? "Hybrid inverter: DC bus" : bidirectional ? "Battery inverter: DC bus" : "Solar inverter";
    const node = diagramNode("inverter", identity, detail);
    node.classList.add("installation-diagram-converter");
    const branch = element("div", "installation-diagram-branch", ac, node);
    const batteryEdges = [];
    if (bidirectional) {
        const batteries = converter.batteries.map(battery => {
            const edges = doubleEdge(battery.charge, battery.discharge);
            batteryEdges.push(edges);
            return element("div", "installation-diagram-battery", edges,
                deviceCard(battery, "Battery storage", navigate));
        });
        branch.append(element("div", "installation-diagram-batteries", ...batteries));
    }
    return {branch, ac, node, batteryEdges};
}

/** Append a physical SVG path with an endpoint arrow where the route is directional. */
function wire(svg, path, direction) {
    const line = document.createElementNS(svgNamespace, "path");
    line.setAttribute("d", path);
    if (direction) line.setAttribute("class", "installation-diagram-solar-wire");
    svg.append(line);
    return line;
}

/** Connect a source to its AC or DC endpoint using geometry relative to the board. */
function solarWire(svg, {boardWidth, bounds, grid, maximumBottom, singleSource, dcSpacing, dcCount}, location, index) {
    const {node, target} = location;
    const ac = target === grid;
    const start = bounds(node);
    const destination = bounds(target);
    let path;
    if (ac && singleSource) {
        path = `M${destination.center},${start.bottom} V${destination.top - 1}`;
    } else if (ac) {
        const junction = destination.top - 10;
        // Keep the wrapped AC route clear of the DC exit lane and side rails.
        const entry = start.bottom === maximumBottom
            ? `M${start.center},${start.bottom} V${junction}`
            : `M${start.center},${start.bottom} V${start.bottom + 9} H3 V${junction}`;
        path = `${entry} H${destination.center} V${destination.top - 1}`;
    } else {
        const gutter = dcRailInset + index * dcSpacing;
        const left = destination.left < boardWidth / 2;
        const rail = left ? gutter : boardWidth - gutter;
        const targetX = left ? destination.left - 1 : destination.right + 1;
        const offset = index / dcCount;
        path = `M${start.center},${start.bottom} V${start.bottom + 4 + 4 * offset} H${rail} V${destination.top + 9 + 24 * offset} H${targetX}`;
    }
    const line = wire(svg, path, true);
    line.setAttribute("marker-end", "url(#installation-diagram-arrow)");
}

/** Declare the SVG marker shared by all directional solar lines on the board. */
function addArrowMarker(svg) {
    const defs = document.createElementNS(svgNamespace, "defs");
    const marker = document.createElementNS(svgNamespace, "marker");
    for (const [name, value] of Object.entries({
        id:"installation-diagram-arrow", markerWidth:"7", markerHeight:"7", refX:"6", refY:"3.5",
        orient:"auto", markerUnits:"userSpaceOnUse",
    })) marker.setAttribute(name, value);
    const arrow = document.createElementNS(svgNamespace, "polygon");
    arrow.setAttribute("points", "0,0 7,3.5 0,7");
    marker.append(arrow);
    defs.append(marker);
    svg.append(defs);
}

/** Draw an undirected section of the shared AC bus without adding an arrow. */
function acWire(svg, path) {
    wire(svg, path, false).setAttribute("class", "installation-diagram-ac-wire");
}

/** Join converter AC ports with one trunk and route separately when cards stack. */
function drawAcBus(boardWidth, svg, grid, branches, bounds) {
    const rows = new Map();
    for (const {ac} of branches) {
        const {top} = bounds(ac);
        if (!rows.has(top)) rows.set(top, []);
        rows.get(top).push(...[...ac.children].map(edge => bounds(edge).center));
    }
    const ordered = [...rows.entries()].sort(([first], [second]) => first - second);
    const rail = boardWidth - 4;
    ordered.forEach(([top, ports], index) => {
        const entryY = top - 10;
        const entryX = index === 0 ? grid.center : rail;
        if (index === 0) acWire(svg, `M${entryX},${grid.bottom} V${entryY}`);
        if (index === 1) {
            const lastY = ordered.at(-1)[0] - 10;
            acWire(svg, `M${grid.right},${grid.bottom - 8} H${rail} V${lastY}`);
        }
        const left = Math.min(entryX, ...ports);
        const right = Math.max(entryX, ...ports);
        if (left < right) acWire(svg, `M${left},${entryY} H${right}`);
        for (const port of new Set(ports)) acWire(svg, `M${port},${entryY} V${top}`);
    });
}

/** Fan out from one side rail so batteries on later grid rows stay connected to their inverter. */
function drawBatteryBus(svg, {node, batteryEdges}, bounds) {
    if (batteryEdges.length < 2) return;
    const inverter = bounds(node);
    const rail = inverter.left + 5;
    const branches = new Map();
    for (const edges of batteryEdges) {
        const top = bounds(edges).top;
        if (!branches.has(top)) branches.set(top, []);
        branches.get(top).push(...[...edges.children].map(edge => bounds(edge).center));
    }
    const firstY = Math.min(...branches.keys()) - 6;
    const lastY = Math.max(...branches.keys()) - 6;
    const paths = [`M${inverter.center},${inverter.bottom} V${firstY}`];
    if (firstY !== lastY) paths.push(`M${rail},${firstY} V${lastY}`);
    for (const [top, ports] of branches) {
        const junction = top - 6;
        paths.push(`M${rail},${junction} H${Math.max(...ports)}`);
        for (const port of ports) paths.push(`M${port},${junction} V${top}`);
    }
    wire(svg, paths.join(" "), false).classList.add("installation-diagram-dc-wire");
}

/** Let users fix a missing converter link without showing a nonexistent electrical route. */
function unresolvedBatteries(batteries, navigate) {
    return element("div", "installation-diagram-unresolved", ...batteries.map(battery =>
        deviceCard(battery, "Converter connection unresolved", navigate)));
}

/** Recompute wires from current card bounds after a render or resize. */
function drawWires(board, svg, grid, branches, sources) {
    svg.replaceChildren();
    addArrowMarker(svg);
    const connected = sources.filter(({target}) => target);
    const dcCount = connected.filter(({target}) => target !== grid).length;
    const dcIntervals = Math.max(0, dcCount - 1);
    // Keep an approach into the inverter for the arrow, even on the innermost rail.
    const reservedSpace = dcRailInset + dcArrowClearance;
    board.style.setProperty("--installation-diagram-rail-space", `${reservedSpace + 3 * dcIntervals}px`);
    const dcSpacing = (parseFloat(getComputedStyle(board).paddingLeft) - reservedSpace) / Math.max(1, dcIntervals);
    const boardRect = board.getBoundingClientRect();
    const bounds = node => {
        const rect = node.getBoundingClientRect();
        return {
            center: (rect.left + rect.right) / 2 - boardRect.left,
            left: rect.left - boardRect.left, right: rect.right - boardRect.left,
            top: rect.top - boardRect.top, bottom: rect.bottom - boardRect.top,
        };
    };
    drawAcBus(boardRect.width, svg, bounds(grid), branches, bounds);
    branches.forEach(branch => drawBatteryBus(svg, branch, bounds));
    const maximumBottom = Math.max(...sources.map(({node}) => bounds(node).bottom));
    const solarGeometry = {
        boardWidth:boardRect.width, bounds, grid, maximumBottom, singleSource:sources.length === 1, dcSpacing, dcCount,
    };
    let dcIndex = 0;
    connected.forEach(source => solarWire(svg, solarGeometry, source, source.target === grid ? 0 : dcIndex++));
}

/** Connect each source card to its physical AC or hybrid DC destination. */
function solarConnections(topology, branches, grid, navigate) {
    return topology.solar.map(source => {
        const inverter = topology.converters.find(candidate => candidate.sources.includes(source));
        if (!inverter) {
            const node = deviceCard(source, "Conflicting inverter settings", navigate);
            node.dataset.connection = "unresolved";
            return {node, target: null};
        }
        const node = deviceCard(source,
            `${inverter.hybrid ? "Hybrid PV" : "Solar PV"}: ${source.boundary.toUpperCase()} meter`, navigate);
        const connectedToDc = inverter.hybrid;
        node.dataset.connection = connectedToDc ? "dc" : "ac";
        return {node, target: connectedToDc ? branches.get(inverter).node : grid};
    });
}

/** Read the same draft controls as the editor. The diagram does not own or persist a second topology. */
export class InstallationDiagram {
    /** Own the diagram and observe layout changes for accurate connections. */
    constructor(container, navigate) {
        this.container = container;
        this.navigate = navigate;
        this.selection = {battery:"", route:"grid"};
        this.observer = new ResizeObserver(() => this.draw?.());
        this.observer.observe(container);
    }

    /** Rebuild the diagram from current controls and the supplied saved configuration. */
    render(config) {
        if (this.container.hidden) return;
        const board = this.container.querySelector(".installation-diagram-board");
        const active = document.activeElement;
        const focusedDevice = board.contains(active) ? active.dataset.diagramDevice : undefined;
        const topology = collectTopology(config);
        const svg = document.createElementNS(svgNamespace, "svg");
        svg.setAttribute("aria-hidden", "true");
        const grid = diagramNode("home", "Shared AC bus", "Home and grid");
        grid.classList.add("installation-diagram-grid");
        const branchesByConverter = new Map(topology.converters.filter(converter => converter.hybrid || converter.batteries.length)
            .map(converter => [converter, converterBranch(converter, this.navigate)]));
        const branches = [...branchesByConverter.values()];
        const wiring = solarConnections(topology, branchesByConverter, grid, this.navigate);
        board.replaceChildren(svg);
        if (wiring.length) board.append(element("div", "installation-diagram-solar", ...wiring.map(({node}) => node)));
        board.append(grid);
        if (branches.length) board.append(element("div", "installation-diagram-branches",
            ...branches.map(converter => converter.branch)));
        if (topology.unresolved.length) board.append(unresolvedBatteries(topology.unresolved, this.navigate));
        this.draw = () => drawWires(board, svg, grid, branches, wiring);
        this.draw();
        if (focusedDevice !== undefined) {
            board.querySelector(`[data-diagram-device="${CSS.escape(focusedDevice)}"]`)
                ?.focus({preventScroll: true});
        }
        updateRoute(this.container.querySelector("#installation-route"), topology, branchesByConverter, this.selection);
    }
}
