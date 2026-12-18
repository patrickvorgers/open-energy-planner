import {message} from "./app-language.js";
import {percentage} from "./display.js";
import {mountRouteInspector, solarStartsOnDc} from "./installation-energy-route.js";
import {inverterStages, sharedSolarStagesRow} from "./installation-power-stages.js";

const svgNamespace = "http://www.w3.org/2000/svg";
const formatting = {charge: message("Charge"), discharge: message("Discharge")};
const dcRailInset = 6;
const dcArrowClearance = 14;
const junctionRise = 10;
const branchClearance = 14;
const solarApproach = 24;
const routeWires = new WeakMap();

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

function diagramStages(value, charge) {
    try {
        const stages = inverterStages(
            {charge_stages:value("charge_stages"), discharge_stages:value("discharge_stages")},
            undefined, {charge});
        return {chargeStages:stages.charge_stages || [], dischargeStages:stages.discharge_stages || []};
    } catch {
        return {chargeStages:null, dischargeStages:null};
    }
}

/** Convert configured kilowatts to watts. Missing or invalid input leaves the limit unbounded. */
function watts(value) {
    return value !== "" && value != null && Number(value) >= 0 ? 1000 * Number(value) : Infinity;
}

/** Read live editor rows and the matching device names from the installation selector. */
function readRows(kind, container, selector) {
    const choices = document.getElementById(selector).options;
    const rows = [...document.getElementById(container).children];
    return rows.map((row, index) => {
        const value = key => readValue(row, key);
        const inverter = kind === "solar" ? sharedSolarStagesRow(row, rows) : row;
        return {
            kind, index, name: choices[index]?.dataset.name || message(kind === "solar" ? "Solar source {0}" : "Battery {0}", index + 1),
            connection: value(kind === "solar" ? "inverter_id" : "connection")?.trim(),
            hybrid: value("hybrid"),
            standaloneInverter: row.dataset.standaloneInverter,
            chargeLimit: watts(value("charge")),
            dischargeLimit: watts(value("discharge")),
            ...readInverterConversion(value, inverter, kind === "battery"),
            charge: ratio(value("charge_efficiency_percent"), 100),
            discharge: ratio(value("discharge_efficiency_percent"), 100),
            entity: value(kind === "solar" ? "entity_id" : "energy_entity"),
        };
    });
}

/** Read the converter controls and their implicit rating fallback separately from the device. */
function readInverterConversion(value, inverter, battery) {
    const stage = key => readValue(inverter, key);
    const fallbackRating = battery ? Math.max(value("charge"), value("discharge")) : 0;
    return {
        ratingWatts: 1000 * Number(value("rating") || fallbackRating),
        efficiency: ratio(stage("efficiency")),
        ...diagramStages(stage, battery || value("hybrid")),
    };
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
    battery.dcEfficiency = dcEfficiency;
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
function collectTopology(config, names) {
    const solar = readRows("solar", "solar-rows", "installation-solar");
    const batteries = readRows("battery", "battery-rows", "installation-battery");
    const converters = solarConverters(solar, config.solar?.sources || []);
    const {standalone, unresolved} = addBatteries(converters, batteries, config.installation);
    const branches = [...converters, ...standalone].map(([id, converter]) =>
        ({...converter, displayName: names.get(converter.standaloneInverter ?? id)}));
    const gridImport = watts(document.getElementById("import").value);
    const gridExport = document.getElementById("allow-feed-in").checked
        ? watts(document.getElementById("export").value) : 0;
    return {solar, converters: branches, unresolved, gridImport, gridExport};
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

/** Look up the diagram edge corresponding to one conversion step. */
function routeEdge({port, edge}, branches) {
    const branch = branches.get(port?.converter);
    if (!branch) return null;
    const batteryIndex = port.converter.batteries.findIndex(battery => battery.index === port.index);
    const group = edge.startsWith("battery") ? branch.batteryEdges[batteryIndex] : branch.ac;
    const charging = edge === "batteryCharge" || edge === "inverterCharge";
    return group?.children[charging ? 0 : group.children.length - 1];
}

/** Keep the moving trace in sync with its solid route line, including after a redraw. */
function showRouteWire(node, active, watts) {
    const flowing = active && Number.isFinite(watts) && watts > 0;
    node.classList.toggle("is-flowing", flowing);
    const line = routeWires.get(node)?.line;
    line?.classList.toggle("is-active", active);
    line?.classList.toggle("is-flowing", flowing);
}

function showRouteEdge(edge, active, efficiency, watts) {
    edge.classList.toggle("is-active", active);
    showRouteWire(edge, active, watts);
    const label = edge.firstElementChild;
    label.textContent = active
        ? efficiency === null ? label.dataset.stageTitle : `${percentage(efficiency * 100)} ${label.dataset.stageTitle}`
        : label.dataset.stageDefault;
}

/** Fill all device cards and shared electrical boundaries used by the route. */
function highlightRouteCards(board, branches, steps, endpoints) {
    const devices = new Set(endpoints.map(deviceKey));
    for (const card of board.querySelectorAll("[data-diagram-device]")) {
        card.classList.toggle("is-on-route", devices.has(card.dataset.diagramDevice));
    }
    const converters = new Set(steps.map(step => step.port?.converter));
    for (const [converter, {node}] of branches) {
        node.classList.toggle("is-on-route", converters.has(converter));
    }
    const usesAc = steps.some(step => step.edge?.startsWith("inverter"))
        || endpoints.some(port => port.kind === "ac" || port.kind === "solar" && !port.converter.hybrid);
    board.querySelector(".installation-diagram-grid").classList.toggle("is-on-route", usesAc);
}

/** Highlight selected devices, directional lines and the actual conversion efficiencies. */
function highlightRoute(board, branches, wiring, steps, source, target) {
    const watts = steps[0]?.watts;
    if (watts > 0) {
        // Use the source power for every trace, approaching a fixed maximum speed.
        board.style.setProperty("--installation-flow-duration", `${560 + 1240 / (1 + watts / 1000)}ms`);
    } else {
        board.style.removeProperty("--installation-flow-duration");
    }
    for (const edge of board.querySelectorAll(".installation-diagram-edge.is-active")) showRouteEdge(edge, false);
    for (const step of steps) {
        const edge = routeEdge(step, branches);
        if (edge) showRouteEdge(edge, true, step.efficiency, step.watts);
    }
    highlightRouteCards(board, branches, steps, steps.length ? [source, target] : []);
    updateBusTraces(board);
    for (const {node} of wiring) {
        showRouteWire(node, node.classList.contains("is-on-route"), watts);
    }
}

function converterAcEdges(converter, bidirectional) {
    const discharge = converter.dischargeStages?.length === 0 ? converter.efficiency : null;
    if (!bidirectional) {
        return element("div", "installation-diagram-edges", efficiencyEdge(discharge, message("DC to AC"), true));
    }
    const charge = converter.chargeStages?.length === 0 ? converter.efficiency : null;
    return doubleEdge(charge, discharge, {charge:message("AC to DC"), discharge:message("DC to AC")});
}

/** Render one inverter and the batteries that share its DC side. */
function converterBranch(converter, navigate) {
    const bidirectional = converter.batteries.length > 0;
    const ac = converterAcEdges(converter, bidirectional);
    const identity = converter.sources[0] ? message("{0} inverter", converter.sources[0].name)
        : message(bidirectional ? "Battery inverter" : "Solar inverter");
    const detail = message(converter.hybrid ? "Hybrid inverter: DC bus" : bidirectional ? "Battery inverter: DC bus" : "Solar inverter");
    const node = diagramNode("inverter", converter.displayName || identity, detail);
    node.classList.add("installation-diagram-converter");
    const branch = element("div", "installation-diagram-branch", ac, node);
    const batteryEdges = [];
    if (bidirectional) {
        const batteries = converter.batteries.map(battery => {
            const edges = doubleEdge(battery.charge, battery.discharge);
            batteryEdges.push(edges);
            return element("div", "installation-diagram-battery", edges,
                deviceCard(battery, message("Battery storage"), navigate));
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

/** Overlay a trace on the same geometry without replacing the solid stroke or its arrow. */
function bindRouteWire(svg, node, line, bus, points) {
    line.classList.toggle("is-flowing", node.classList.contains("is-flowing"));
    const path = line.getAttribute("d");
    const track = wire(svg, path, false);
    track.classList.add("installation-diagram-flow-track");
    line.before(track);
    const trace = wire(svg, path, false);
    trace.classList.add("installation-diagram-flow-wire");
    trace.classList.toggle("is-return", node.classList.contains("is-return"));
    routeWires.set(node, {line, track, trace, bus, points});
}

/** Write board-relative pixel coordinates as one continuous SVG path. */
function tracePath(points) {
    return points.map(([x, y], index) => (index ? "L" : "M") + x + "," + y).join(" ");
}

/** Give each animated pulse a continuous contrasting track along the same route. */
function setTracePath({track, trace}, points) {
    const path = tracePath(points);
    track.setAttribute("d", path);
    trace.setAttribute("d", path);
}

/** Advance to the first bend two orthogonal paths share, even inside a longer span. */
function sharedBend([origin, first], [, second]) {
    const axis = origin[0] === first[0] ? 1 : 0;
    const fixed = 1 - axis;
    if (origin[fixed] !== second[fixed]) return null;
    const a = first[axis] - origin[axis];
    const b = second[axis] - origin[axis];
    if (a * b <= 0) return null;
    return Math.abs(a) <= Math.abs(b) ? first : second;
}

/** Remove the common approach when a route joins two ports on the same bus. */
function trimCommonApproach(routes) {
    const paths = routes.map(route => route.points.slice());
    while (paths.every(path => path.length > 1)) {
        const [first, second] = paths;
        if (first[0][0] !== second[0][0] || first[0][1] !== second[0][1]) break;
        const bend = sharedBend(first, second);
        if (!bend) break;
        for (const path of paths) {
            if (path[1][0] === bend[0] && path[1][1] === bend[1]) path.shift();
            else path[0] = bend;
        }
    }
    paths.forEach((path, index) => setTracePath(routes[index], path));
}

/** Refresh the overlay geometry and remove the common approach of two flowing ports on one bus. */
function updateBusTraces(board) {
    const active = new Map();
    for (const edge of board.querySelectorAll(".installation-diagram-edge")) {
        const route = routeWires.get(edge);
        if (!route?.points) continue;
        setTracePath(route, route.points);
        if (!edge.classList.contains("is-flowing")) continue;
        if (!active.has(route.bus)) active.set(route.bus, []);
        active.get(route.bus).push(route);
    }
    for (const routes of active.values()) {
        if (routes.length === 2) trimCommonApproach(routes);
    }
}

/** Connect a source to its AC or DC endpoint using geometry relative to the board. */
function solarWire(svg, {boardWidth, bounds, grid, maximumBottom, singleSource, dcSpacing, dcCount, dcEntries}, location, index) {
    const {node, target} = location;
    const ac = target === grid;
    const start = bounds(node);
    const destination = bounds(target);
    let path;
    if (ac && singleSource) {
        path = `M${destination.center},${start.bottom} V${destination.top - 1}`;
    } else if (ac) {
        const junction = destination.top - solarApproach;
        // Keep the wrapped AC route clear of the DC exit lane and side rails.
        const entry = start.bottom === maximumBottom
            ? `M${start.center},${start.bottom} V${junction}`
            : `M${start.center},${start.bottom} V${start.bottom + 22} H3 V${junction}`;
        path = `${entry} H${destination.center} V${destination.top - 1}`;
    } else {
        const gutter = dcRailInset + index * dcSpacing;
        const left = destination.left < boardWidth / 2;
        const rail = left ? gutter : boardWidth - gutter;
        const targetX = left ? destination.left - 1 : destination.right + 1;
        const offset = index / dcCount;
        const exit = start.bottom + branchClearance + (dcCount > 1 ? 4 * offset - 2 : 0);
        path = `M${start.center},${start.bottom} V${exit} H${rail} V${dcEntries.get(location)} H${targetX}`;
    }
    const line = wire(svg, path, true);
    line.classList.toggle("is-active", node.classList.contains("is-on-route"));
    line.setAttribute("marker-end", "url(#installation-diagram-arrow)");
    bindRouteWire(svg, node, line);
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

/** Use one continuous SVG stroke from the junction through the directional port. */
function directionWire(svg, edge, bounds, {junction, bus, approach = [], ac = false}) {
    const {center, top, bottom} = bounds(edge);
    const line = wire(svg, `M${center},${junction ?? top} V${bottom}`, false);
    line.classList.add("installation-diagram-direction-wire");
    if (ac) line.classList.add("installation-diagram-ac-wire");
    line.classList.toggle("is-active", edge.classList.contains("is-active"));
    const topPoint = [center, junction ?? top];
    const points = [...approach, topPoint, [center, bottom]].filter((point, index, path) =>
        index === 0 || point[0] !== path[index - 1][0] || point[1] !== path[index - 1][1]);
    bindRouteWire(svg, edge, line, bus, points);
}

/** Join converter AC ports with one trunk and route separately when cards stack. */
function drawAcBus(boardWidth, svg, grid, branches, bounds) {
    const rows = new Map();
    for (const {ac} of branches) {
        const {top} = bounds(ac);
        if (!rows.has(top)) rows.set(top, []);
        rows.get(top).push(...ac.children);
    }
    const ordered = [...rows.entries()].sort(([first], [second]) => first - second);
    const rail = boardWidth - 4;
    if (ordered.length === 0) return;
    acWire(svg, `M${grid.center},${grid.bottom} V${ordered[0][0] - junctionRise}`);
    if (ordered.length > 1) {
        const lastY = ordered.at(-1)[0] - junctionRise;
        acWire(svg, `M${grid.right},${grid.bottom - 8} H${rail} V${lastY}`);
    }
    ordered.forEach(([top, edges], index) => {
        const junction = top - junctionRise;
        const approach = index === 0
            ? [[grid.center, grid.bottom], [grid.center, junction]]
            : [[grid.right, grid.bottom - 8], [rail, grid.bottom - 8], [rail, junction]];
        drawAcRow(svg, edges, bounds, {junction, bus:grid, approach, ac:true});
    });
}

/** Connect the row's AC ports to the end of their approach, in board-relative pixels. */
function drawAcRow(svg, edges, bounds, route) {
    const {junction, approach} = route;
    const ports = [approach.at(-1)[0], ...edges.map(edge => bounds(edge).center)];
    const left = Math.min(...ports);
    const right = Math.max(...ports);
    if (left < right) acWire(svg, `M${left},${junction} H${right}`);
    for (const edge of edges) directionWire(svg, edge, bounds, route);
}

function batteryPortsByRow(batteryEdges, bounds) {
    const rows = new Map();
    for (const edges of batteryEdges) {
        const top = bounds(edges).top;
        if (!rows.has(top)) rows.set(top, []);
        rows.get(top).push(...edges.children);
    }
    return rows;
}

/** Fan out from one side rail so batteries on later grid rows stay connected to their inverter. */
function drawBatteryBus(svg, {node, batteryEdges}, bounds) {
    if (batteryEdges.length < 2) {
        for (const edge of batteryEdges[0]?.children || []) directionWire(svg, edge, bounds, {bus:node});
        return;
    }
    const inverter = bounds(node);
    const rail = inverter.left + 5;
    const branches = batteryPortsByRow(batteryEdges, bounds);
    const firstY = Math.min(...branches.keys()) - junctionRise;
    const lastY = Math.max(...branches.keys()) - junctionRise;
    const wraps = firstY !== lastY;
    const paths = [`M${inverter.center},${inverter.bottom} V${firstY}`];
    if (wraps) paths.push(`M${rail},${firstY} V${lastY}`);
    for (const [top, edges] of branches) {
        const junction = top - junctionRise;
        const ends = [...edges.map(edge => bounds(edge).center), wraps ? rail : inverter.center];
        paths.push(`M${Math.min(...ends)},${junction} H${Math.max(...ends)}`);
        const approach = batteryBusApproach(inverter, firstY, rail, junction);
        for (const edge of edges) directionWire(svg, edge, bounds, {junction, bus:node, approach});
    }
    wire(svg, paths.join(" "), false).classList.add("installation-diagram-dc-wire");
}

/** Return board-relative points from the inverter to the battery row junction. */
function batteryBusApproach(inverter, firstY, rail, junction) {
    const approach = [[inverter.center, inverter.bottom], [inverter.center, firstY]];
    if (junction !== firstY) approach.push([rail, firstY], [rail, junction]);
    return approach;
}

/** Let users fix a missing converter link without showing a nonexistent electrical route. */
function unresolvedBatteries(batteries, navigate) {
    return element("div", "installation-diagram-unresolved", ...batteries.map(battery =>
        deviceCard(battery, message("Inverter connection unresolved"), navigate)));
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
    connected.forEach(source => {
        solarWire(svg, solarGeometry, source, source.target === grid ? 0 : dcIndex++);
        const start = bounds(source.node);
        drawSolarForecastLabel(board, source, solarGeometry.singleSource ? bounds(grid).center : start.center, start.bottom);
    });
    updateBusTraces(board);
}

/** Label the forecast conversion on its departure from the AC-metered PV card. */
function solarForecastEfficiency(inverter) {
    const stages = inverter.dischargeStages;
    if (!stages) return message("Unavailable");
    if (stages.length > 1) return message("Curve");
    const efficiency = stages[0]?.efficiency ?? inverter.efficiency;
    return efficiency === null ? message("Unavailable") : percentage(efficiency * 100);
}

/** Position the annotation on its own branch, without adding a route conversion. */
function drawSolarForecastLabel(board, location, center, bottom) {
    if (!location.forecastLabel) return;
    const label = location.forecastLabel;
    label.style.left = `${center}px`;
    label.style.top = `${bottom + 12}px`;
    board.append(label);
}

/** Keep the PV card focused on its output, with shared inverter names where useful. */
function solarSourceCard(source, inverter, connectedToDc, navigate) {
    const type = message(inverter.hybrid ? "Hybrid PV" : "Solar PV");
    const output = message(connectedToDc ? "DC output" : "AC output");
    const node = deviceCard(source, message("{0}: {1}", type, output), navigate);
    node.dataset.connection = connectedToDc ? "dc" : "ac";
    if (!connectedToDc && inverter.displayName && inverter.sources.length > 1) {
        node.querySelector(".installation-diagram-label").append(element("small", "", inverter.displayName));
    }
    return node;
}

/** Explain the forecast conversion separately from an AC source's physical output. */
function solarForecastBadge(inverter) {
    return element("span", "installation-diagram-forecast-label", message("DC to AC: {0}", solarForecastEfficiency(inverter)));
}

/** Connect each source card to its physical AC or hybrid DC destination. */
function solarConnections(topology, branches, grid, navigate) {
    return topology.solar.map(source => {
        const inverter = topology.converters.find(candidate => candidate.sources.includes(source));
        if (!inverter) {
            const node = deviceCard(source, message("Conflicting inverter settings"), navigate);
            node.dataset.connection = "unresolved";
            return {node, target: null};
        }
        const connectedToDc = solarStartsOnDc(source, inverter);
        const node = solarSourceCard(source, inverter, connectedToDc, navigate);
        const forecastLabel = connectedToDc ? null : solarForecastBadge(inverter);
        const target = connectedToDc ? branches.get(inverter).node : grid;
        return {node, forecastLabel, target};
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
        const board = container.querySelector(".installation-diagram-board");
        this.visibilityObserver = new IntersectionObserver(([entry]) => {
            board.classList.toggle("has-visible-flow", entry.isIntersecting);
        });
        this.visibilityObserver.observe(board);
    }

    /** Rebuild the diagram from current controls, including presentation drafts. */
    render(config, names = new Map(Object.entries(config.inverter_names?.names || {}))) {
        if (this.container.hidden) return;
        const board = this.container.querySelector(".installation-diagram-board");
        const active = document.activeElement;
        const focusedDevice = board.contains(active) ? active.dataset.diagramDevice : undefined;
        const topology = collectTopology(config, names);
        const svg = document.createElementNS(svgNamespace, "svg");
        svg.setAttribute("aria-hidden", "true");
        const grid = diagramNode("home", message("Home and grid"), message("Shared AC bus"));
        grid.classList.add("installation-diagram-grid");
        const converters = topology.converters.filter(converter => converter.batteries.length
            || converter.sources.some(source => solarStartsOnDc(source, converter)));
        const branchesByConverter = new Map(converters.map(converter =>
            [converter, converterBranch(converter, this.navigate)]));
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
            (steps, source, target) => highlightRoute(board, branchesByConverter, wiring, steps, source, target));
    }
}
