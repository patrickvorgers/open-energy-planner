import {percentage} from "./display.js";

const svgNamespace = "http://www.w3.org/2000/svg";
const formatting = {charge: "Charge", discharge: "Discharge"};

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
            connection: value(kind === "solar" ? "inverter_id" : "connection"),
            hybrid: value("hybrid"),
            efficiency: ratio(value("efficiency")),
            charge: ratio(value("charge_efficiency_percent"), 100),
            discharge: ratio(value("discharge_efficiency_percent"), 100),
            entity: value(kind === "solar" ? "entity_id" : "energy_entity"),
        };
    });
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
    return converters;
}

/** Reuse a saved standalone converter unless the draft is leaving its previous hybrid. */
function batteryConverterKey(battery, saved, converters) {
    if (battery.connection === "standalone") {
        const savedKey = saved?.inverter_id;
        return savedKey && !converters.get(savedKey)?.hybrid ? savedKey : battery;
    }
    return battery.connection || battery;
}

/** Attach draft batteries to the converter map and apply each saved DC connection factor once. */
function addBatteries(converters, batteries, savedBatteries) {
    const savedByEntity = new Map(savedBatteries.map(battery => [battery.energy_entity, battery]));
    for (const battery of batteries) {
        const saved = savedByEntity.get(battery.entity);
        const dcEfficiency = saved?.dc_efficiency ?? 1;
        if (battery.charge !== null) battery.charge *= dcEfficiency;
        if (battery.discharge !== null) battery.discharge *= dcEfficiency;
        const key = batteryConverterKey(battery, saved, converters);
        if (!converters.has(key)) converters.set(key, {...battery, connection: null, sources: [], batteries: []});
        converters.get(key).batteries.push(battery);
    }
}

/** Build topology from current controls and use saved configuration for meter boundaries and DC factors. */
function collectTopology(config) {
    const solar = readRows("solar", "solar-rows", "installation-solar");
    const batteries = readRows("battery", "battery-rows", "installation-battery");
    const converters = solarConverters(solar, config.solar?.sources || []);
    addBatteries(converters, batteries, config.installation?.batteries || []);
    return {solar, converters: [...converters.values()]};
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

/** Render the inspector and retain the user's route and battery while those choices remain available. */
function updateRoute(container, topology, branches, selection) {
    const options = topology.converters.flatMap(converter => converter.batteries.map(battery => ({battery, converter})));
    const heading = element("h3", "", "Inspect an energy route");
    if (!options.length) {
        container.replaceChildren(heading, element("p", "installation-note", "No battery routes are configured."));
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
                diagramNode("battery", battery.name, "Battery storage", () => navigate(battery)));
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
function solarWire(svg, {boardWidth, bounds, grid, maximumBottom, singleSource}, location, index) {
    const {node, target} = location;
    const ac = target === grid;
    const start = bounds(node);
    const destination = bounds(target);
    const gutter = 3 + index % 4 * 3;
    const exit = start.bottom + 5;
    let path;
    if (ac && singleSource) {
        path = `M${destination.center},${start.bottom} V${destination.top - 1}`;
    } else if (ac) {
        const junction = destination.top - 10;
        const entry = start.bottom === maximumBottom
            ? `M${start.center},${start.bottom} V${junction}`
            : `M${start.center},${start.bottom} V${exit} H${gutter} V${junction}`;
        path = `${entry} H${destination.center} V${destination.top - 1}`;
    } else {
        const left = destination.left < boardWidth / 2;
        const rail = left ? gutter : boardWidth - gutter;
        const targetX = left ? destination.left - 1 : destination.right + 1;
        path = `M${start.center},${start.bottom} V${exit} H${rail} V${destination.top + 16} H${targetX}`;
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

/** Recompute wires from current card bounds after a render or resize. */
function drawWires(board, svg, grid, branches, sources) {
    svg.replaceChildren();
    addArrowMarker(svg);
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
    const maximumBottom = Math.max(...sources.map(({node}) => bounds(node).bottom));
    const solarGeometry = {boardWidth:boardRect.width, bounds, grid, maximumBottom, singleSource:sources.length === 1};
    sources.forEach((source, index) => solarWire(svg, solarGeometry, source, index));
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
        const topology = collectTopology(config);
        const svg = document.createElementNS(svgNamespace, "svg");
        svg.setAttribute("aria-hidden", "true");
        const grid = diagramNode("home", "Shared AC bus", "Home and grid");
        grid.classList.add("installation-diagram-grid");
        const branchesByConverter = new Map(topology.converters.filter(converter => converter.hybrid || converter.batteries.length)
            .map(converter => [converter, converterBranch(converter, this.navigate)]));
        const branches = [...branchesByConverter.values()];
        const wiring = [];
        const solar = topology.solar.map(source => {
            const index = topology.converters.findIndex(converter => converter.sources.includes(source));
            const inverter = topology.converters[index];
            const node = diagramNode("solar", source.name,
                `${inverter.hybrid ? "Hybrid PV" : "Solar PV"}: ${source.boundary.toUpperCase()} meter`,
                () => this.navigate(source));
            const connectedToDc = inverter.hybrid;
            node.dataset.connection = connectedToDc ? "dc" : "ac";
            wiring.push({node, target: connectedToDc ? branchesByConverter.get(inverter).node : grid});
            return node;
        });
        board.replaceChildren(svg);
        if (solar.length) board.append(element("div", "installation-diagram-solar", ...solar));
        board.append(grid);
        if (branches.length) board.append(element("div", "installation-diagram-branches",
            ...branches.map(converter => converter.branch)));
        this.draw = () => drawWires(board, svg, grid, branches, wiring);
        this.draw();
        updateRoute(this.container.querySelector("#installation-route"), topology, branchesByConverter, this.selection);
    }
}
