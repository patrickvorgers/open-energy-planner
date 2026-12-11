import {percentage} from "./display.js";
import {mountRouteInspector} from "./installation-energy-route.js";
import {inverterStages} from "./installation-power-stages.js";

const svgNamespace = "http://www.w3.org/2000/svg";
const formatting = {charge: "Charge", discharge: "Discharge"};
const dcRailInset = 6;
const dcArrowClearance = 14;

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

function diagramStages(value) {
    try {
        const stages = inverterStages({charge_stages:value("charge_stages"), discharge_stages:value("discharge_stages")});
        return {chargeStages:stages.charge_stages || [], dischargeStages:stages.discharge_stages || []};
    } catch {
        return {chargeStages:null, dischargeStages:null};
    }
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
            ratingWatts: 1000 * Number(value("rating") || (kind === "battery" ? Math.max(value("charge"), value("discharge")) : 0)),
            efficiency: ratio(value("efficiency")),
            ...diagramStages(value),
            charge: ratio(value("charge_efficiency_percent"), 100),
            discharge: ratio(value("discharge_efficiency_percent"), 100),
            entity: value(kind === "solar" ? "entity_id" : "energy_entity"),
        };
    });
}

/** Match the converter settings that Setup compares for solar sources that share an ID. */
function sameSolarConverter(converter, source) {
    return converter.hybrid === source.hybrid
        && Object.is(converter.ratingWatts, source.ratingWatts)
        && converter.efficiency === source.efficiency
        && JSON.stringify(converter.chargeStages) === JSON.stringify(source.chargeStages)
        && JSON.stringify(converter.dischargeStages) === JSON.stringify(source.dischargeStages);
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
    node.dataset.diagramDevice = deviceKey(device);
    return node;
}

function deviceKey(device) {
    return JSON.stringify([device.kind, device.index, device.entity]);
}

/** Present a directional stage with its configured efficiency or an unknown value. */
function efficiencyEdge(value, title, reverse) {
    const text = value === null ? title : `${percentage(value * 100)} ${title}`;
    const label = element("span", "", text);
    label.dataset.stageTitle = title;
    label.dataset.stageDefault = text;
    return element("div", `installation-diagram-edge${reverse ? " is-return" : ""}`,
        label);
}

/** Create parallel charge and discharge stages for one bidirectional connection. */
function doubleEdge(charge, discharge, labels = formatting) {
    return element("div", "installation-diagram-edges",
        efficiencyEdge(charge, labels.charge, false), efficiencyEdge(discharge, labels.discharge, true));
}

/** Highlight each selected conversion and the cards at the ends of the route. */
function highlightRoute(board, branches, steps, source, target) {
    for (const edge of board.querySelectorAll(".installation-diagram-edge.is-active")) {
        edge.classList.remove("is-active");
        const label = edge.firstElementChild;
        label.textContent = label.dataset.stageDefault;
    }
    for (const {port, edge, efficiency} of steps) {
        if (!port) continue;
        const branch = branches.get(port.converter);
        const batteryIndex = port.converter.batteries.findIndex(battery => battery.index === port.index);
        const edges = edge.startsWith("battery") ? branch?.batteryEdges[batteryIndex] : branch?.ac;
        const charging = edge === "batteryCharge" || edge === "inverterCharge";
        const activeEdge = edges?.children[charging ? 0 : Number(edges.children.length > 1)];
        if (!activeEdge) continue;
        activeEdge.classList.add("is-active");
        const label = activeEdge.firstElementChild;
        label.textContent = efficiency === null ? label.dataset.stageTitle
            : `${percentage(efficiency * 100)} ${label.dataset.stageTitle}`;
    }
    const selected = new Set([source, target].filter(port => port.entity !== undefined).map(deviceKey));
    for (const card of board.querySelectorAll("[data-diagram-device]")) {
        card.classList.toggle("is-route-endpoint", selected.has(card.dataset.diagramDevice));
    }
    const usesAc = steps.some(step => step.edge?.startsWith("inverter"))
        || [source, target].some(port => port.kind === "ac" || port.kind === "solar" && !port.converter.hybrid);
    board.querySelector(".installation-diagram-grid").classList.toggle("is-route-endpoint", steps.length > 0 && usesAc);
    const selectedSolar = source.kind === "solar" && steps.length ? String(source.index) : "";
    for (const wire of board.querySelectorAll("[data-solar-index]")) {
        wire.classList.toggle("is-active", wire.dataset.solarIndex === selectedSolar);
    }
}

/** Render one inverter and the batteries that share its DC side. */
function converterBranch(converter, navigate) {
    const bidirectional = converter.batteries.length > 0;
    const ac = bidirectional
        ? doubleEdge(converter.chargeStages?.length === 0 ? converter.efficiency : null,
            converter.dischargeStages?.length === 0 ? converter.efficiency : null,
            {charge:"AC to DC", discharge:"DC to AC"})
        : element("div", "installation-diagram-edges",
            efficiencyEdge(converter.dischargeStages?.length === 0 ? converter.efficiency : null, "DC to AC", true));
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
function solarWire(svg, {boardWidth, bounds, grid, maximumBottom, singleSource, dcSpacing, dcCount, dcEntries}, location, index) {
    const {node, target, source} = location;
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
        path = `M${start.center},${start.bottom} V${start.bottom + 4 + 4 * offset} H${rail} V${dcEntries.get(location)} H${targetX}`;
    }
    const line = wire(svg, path, true);
    line.dataset.solarIndex = String(source.index);
    line.classList.toggle("is-active", node.classList.contains("is-route-endpoint"));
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
    const wraps = firstY !== lastY;
    const paths = [`M${inverter.center},${inverter.bottom} V${firstY}`];
    if (wraps) paths.push(`M${rail},${firstY} V${lastY}`);
    for (const [top, ports] of branches) {
        const junction = top - 6;
        const ends = [...ports, wraps ? rail : inverter.center];
        paths.push(`M${Math.min(...ends)},${junction} H${Math.max(...ends)}`);
        for (const port of ports) paths.push(`M${port},${junction} V${top}`);
    }
    wire(svg, paths.join(" "), false).classList.add("installation-diagram-dc-wire");
}

/** Let users fix a missing converter link without showing a nonexistent electrical route. */
function unresolvedBatteries(batteries, navigate) {
    return element("div", "installation-diagram-unresolved", ...batteries.map(battery =>
        deviceCard(battery, "Converter connection unresolved", navigate)));
}

/** Use centered inverter inputs, separating paths that share the same row and side. */
function dcEntryHeights(sources, boardWidth, bounds) {
    const groups = new Map();
    for (const source of sources) {
        const {top, left} = bounds(source.target);
        const key = `${top}:${left < boardWidth / 2}`;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(source);
    }
    const entries = new Map();
    for (const group of groups.values()) {
        const cards = group.map(source => bounds(source.target));
        const top = cards[0].top;
        const bottom = Math.min(...cards.map(card => card.bottom));
        const spacing = Math.min(5, (bottom - top - 8) / group.length);
        group.forEach((source, index) => {
            entries.set(source, (top + bottom) / 2 + (index - (group.length - 1) / 2) * spacing);
        });
    }
    return entries;
}

/** Recompute wires from current card bounds after a render or resize. */
function drawWires(board, svg, grid, branches, sources) {
    svg.replaceChildren();
    addArrowMarker(svg);
    const connected = sources.filter(({target}) => target);
    const dcSources = connected.filter(({target}) => target !== grid);
    const dcCount = dcSources.length;
    const dcIntervals = Math.max(0, dcCount - 1);
    // Keep an approach into the inverter for the arrow, even on the innermost rail.
    const reservedSpace = dcRailInset + dcArrowClearance;
    board.style.setProperty("--installation-diagram-rail-space", `${dcCount ? reservedSpace + 3 * dcIntervals : 16}px`);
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
    const dcEntries = dcEntryHeights(dcSources, boardRect.width, bounds);
    const solarGeometry = {
        boardWidth:boardRect.width, bounds, grid, maximumBottom, singleSource:sources.length === 1, dcSpacing, dcCount, dcEntries,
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
            return {node, target: null, source};
        }
        const node = deviceCard(source,
            `${inverter.hybrid ? "Hybrid PV" : "Solar PV"}: ${source.boundary.toUpperCase()} meter`, navigate);
        const connectedToDc = inverter.hybrid;
        node.dataset.connection = connectedToDc ? "dc" : "ac";
        return {node, target: connectedToDc ? branches.get(inverter).node : grid, source};
    });
}

/** Read the same draft controls as the editor. The diagram does not own or persist a second topology. */
export class InstallationDiagram {
    /** Own the diagram and observe layout changes for accurate connections. */
    constructor(container, navigate) {
        this.container = container;
        this.navigate = navigate;
        this.selection = {};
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
        mountRouteInspector(this.container.querySelector("#installation-route"), topology, this.selection,
            (steps, source, target) => highlightRoute(board, branchesByConverter, steps, source, target));
    }
}
