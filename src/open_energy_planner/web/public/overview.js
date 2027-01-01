import {onBrowserSignOut} from "./browser-session-events.js";
import {createSavingsView} from "./savings-view.js";
// Read-only views never activate an archived plan or reset the reference scenario.
import {updateCharts} from "./chart_theme.js";
import {calendarDays, calendarTime, calendarDayStart} from "./chart_days.js";
import {money, configuredRate, when, dateLabel, localDate, localInstant, nextDate, percentage, optionLabel, planName, useHomeAssistantTimezone, watchSourceNames} from "./display.js";
import {BATTERY_FLOW_GROUPS, batteryPlanSeries, batteryRouteValues, energyBalances, householdForecastEnergy, quarterBalanceSeries, balancePeriodEnergy, QUARTER_MILLISECONDS} from "./balance.js";
import {createPlanningCosts} from "./planning-costs.js";
import {bindBatterySimulation, simulationBands} from "./battery-simulation.js";
import {planningQuarterReadouts, recordedGridDirection} from "./planning-quarter.js";
import {message} from "./app-language.js";
import {bindSettingsActions, sessionResponse} from "./settings-actions.js";
import {islandPlanEnd, islandPlanMarker, renderIslandPlanWindow} from "./island-plan.js";
import {gridModeStrip, GRID_MODE_STRIP_HEIGHT_PX, ZERO_GRID_LABEL} from "./grid-mode-strip.js";
bindSettingsActions();
const $ = (id) => document.getElementById(id);
const savingsPage = createSavingsView($("savings-view"), api);
const CONNECTED_MESSAGE = message("Connected");
const PLAN_REFRESH_MILLISECONDS = 15000;
const PLAN_READ_TIMEOUT_MILLISECONDS = 5000;
const PLAN_PUBLICATION_FAILURE_THRESHOLD = 2;
const base = document.querySelector('meta[name="oep-api-base"]').content;
let requestedPlan = new URL(location.href).searchParams.get("plan");
let pinnedOriginalPlan = false;
let token = "", cursor = null, selectionRequest = 0, periodRequest = 0;
onBrowserSignOut(() => { token = ""; });
let planRefreshEnabled = false, planRefreshBusy = false, overviewLoads = 0, renderedPlanId = null;
let planPublicationFailures = 0;
let overviewLoadRequest = 0;
let planReadPending = false;
let simulationReadPending = false;
let evidenceRequest = null;
let priceRefreshPending = false;
let overviewSessionReady = false, overviewIngress = false;
let sourceNamesGeneration = 0, planSourceNamesGeneration = 0;
const isMoneyUnit = (unit) => /^[A-Z]{3}(\/kWh)?$/.test(unit || "");
const number = (value) => typeof value === "number" && Number.isFinite(value) ? value.toLocaleString(undefined, {maximumFractionDigits: 3}) : "-";
/** Share numeric precision across evidence cards, tooltip columns and chart axes. Units remain separate. */
const valueText = (value, unit) => unit === "%" ? percentage(value, false) : unit === "W" ? Math.round(value).toLocaleString() : (isMoneyUnit(unit) ? money : number)(value);
const periodCosts = createPlanningCosts({
    api, number, positionDayTooltip,
    /** Switch to the full-horizon range and open the selected archived plan. */
    openOriginal(id) { selectPlanningRange(0); selectOriginal(id); }
});
/** Use the session route for bootstrap; ordinary reads use the current token. */
function overviewResponse(path, signal) {
    if (path === "setup/session") return sessionResponse(base, signal);
    const headers = token ? {Authorization: `Bearer ${token}`} : {};
    return fetch(base + path, {headers, redirect: "error", cache: "no-store", signal});
}

/** Reject a response addressed to a different frozen plan before rendering its contents. */
function requirePlanIdentity(actual, requested) {
    if (actual !== requested) throw new Error("Cannot read this view: The plan identity does not match. Please retry.");
}

/** Read JSON with owned guidance and a default deadline. An explicit signal owns its request group. */
async function api(path, signal = AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS)) {
    let response;
    try {
        response = await overviewResponse(path, signal);
    } catch (error) {
        throw new Error(signal?.aborted || error?.name === "TimeoutError" ? "This view took too long to load. Please retry." : "Cannot read this view: Check the connection and retry.");
    }
    if (!response.ok) throw new Error(response.status === 401 ? message("Enter the app administration token to continue.") : message("Cannot read this view ({0}).", response.status));
    try { return await response.json(); }
    catch { throw new Error("Cannot read this view: The response is unreadable. Please retry."); }
}
/** Render text cells without interpreting source labels as markup. */
function row(parent, values) {
    const tr = document.createElement("tr");
    for (const value of values) {
        const td = document.createElement("td");
        td.textContent = value;
        tr.append(td);
    }
    parent.append(tr);
}
const charts = new Map();
const batteryPlanPanel = $("battery-plan-panel");
let pendingBatterySeries = null;
const syncChartLegends = new WeakMap();
const DEVICE_ROUNDING_KW = 0.1;
// Absorb only machine-precision addition error at the display threshold.
const DEVICE_ROUNDING_TOLERANCE_KW = DEVICE_ROUNDING_KW * Number.EPSILON;
const palette = ["#078b80", "#e49b38", "#5d70bc", "#d56788", "#399bc1", "#8a65ad"];
const INTERVAL_BAR_FILL = 0.9;
const BATTERY_FLOW_DISPLAY_MIN = 0.0005;
const TOOLTIP_VIEWPORT_MARGIN_PX = 12;
const MILLISECONDS_PER_MINUTE = 60000;
const MILLISECONDS_PER_HOUR = 60 * MILLISECONDS_PER_MINUTE;
const MAX_TIME_AXIS_LABELS = 6;
const DAILY_DATE_LABEL_MIN_WIDTH_PX = 120;
const FORECAST_PRICE_DASH = [2, 4];
const CALIBRATION_HOLD_COLOR = "#b02673";
const PRICE_EXTREME_COLORS = {cheapest: "#16816b", most_expensive: "#bf5c32"};
const DAILY_PRICE_NOTES = {
    cheapest: message("One of this day's cheapest spot-price quarters"),
    most_expensive: message("One of this day's most expensive spot-price quarters")
};
const LINKED_CHART_IDS = ["plan-chart", "price-chart"];
const INTERVAL_POINTER_EVENTS = new Set(["mousemove", "touchstart", "touchmove"]);
const LINKED_LEFT_AXIS_PX = 64;
const LINKED_RIGHT_AXIS_PX = 58;
const FULL_SOC_PERCENT = 100;
const SOC_AXIS_MARGIN_PERCENTAGE_POINTS = 5;
const SOC_TICK_STEP_PERCENTAGE_POINTS = 10;
const PRICE_SERIES = {
    spot: {name: message("Spot market rate"), color: "#d9a300"},
    buy: {name: message("Import rate"), color: "#d56788"},
    sell: {name: message("Export rate"), color: "#399bc1"},
    bonus: {name: message("Export rate incl. bonus"), color: "#9255b7"},
    ere: {name: message("Import rate incl. ERE"), color: "#2452d6", borderDash: [4, 3]},
};
const hiddenPriceSeries = new Set();
let linkedInterval = null;
let planningQuarters = new Map();
const isLinkedChart = id => LINKED_CHART_IDS.includes(id);
const DEVICE_PATTERN_SIZE_PX = 8;
let simulationFrame = null;
let inspectSteps = [], planningHours = 0, planEvidence = null, currentPriceWindow = null, priceRequest = 0, priceInputPlanId = null;

const batterySimulation = bindBatterySimulation({
    async request(id, body, signal) {
        const headers = {"Content-Type": "application/json", ...(token ? {Authorization: `Bearer ${token}`} : {})};
        const response = await fetch(base + `v1/plans/${encodeURIComponent(id)}/battery-simulation`, {
            method: "POST", headers, body: JSON.stringify(body), redirect: "error", cache: "no-store", signal
        });
        if (!response.ok) throw new Error("Battery simulation request failed.");
        return response.json();
    },
    renderCharts(plan, frame) {
        simulationFrame = {...frame, showingAlternative: plan === frame.alternative};
        drawSimulationCharts(plan);
    },
    restoreCharts(plan) {
        simulationFrame = null;
        drawSimulationCharts(plan);
        applyRange();
        inspect();
    }
});

/** Render the same linked Optimizer and Price inputs at full horizon within the dialog. */
function drawSimulationCharts(plan) {
    const {balance, points, bonusRules} = prepareOriginalPlanEvidence(plan, plan.currency || "");
    renderOptimizerCharts(plan, balance, points, {currency: plan.currency || "", bonusRules, samePlan: true});
    if (simulationFrame) {
        const start = Math.floor(inspectSteps[0].start / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS;
        const end = Math.ceil(inspectSteps.at(-1).end / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS;
        for (const id of LINKED_CHART_IDS) {
            const instance = charts.get(id);
            instance.options.scales.x.min = start;
            instance.options.scales.x.max = end;
            syncChartLegends.get(instance)?.(instance);
            instance.update("none");
        }
    }
}

/** Stripe reserved device use while concrete schedules retain the same device's solid color. */
function deviceFill(color, state) {
    if (state !== "expected") return color;
    const tile = document.createElement("canvas");
    tile.width = tile.height = DEVICE_PATTERN_SIZE_PX;
    const brush = tile.getContext("2d");
    brush.fillStyle = `${color}55`; brush.fillRect(0, 0, tile.width, tile.height);
    brush.strokeStyle = color; brush.lineWidth = 2;
    brush.beginPath(); brush.moveTo(0, tile.height); brush.lineTo(tile.width, 0); brush.stroke();
    return brush.createPattern(tile, "repeat");
}

const EVIDENCE_TITLE_SUFFIXES = [": Whole-period forecast", ": Starting conditions", ": Remaining energy valuation", ": Whole-period plan", ": Planned battery", ": Solar"];
const GENERATED_EVIDENCE_NAME = /^(Solar|Battery|Inverter|Export bonus)(?: (\d+))?(: \d+)?$/;
/** Translate only names that the evidence payload explicitly marks as app-generated. */
function evidenceGeneratedName(value, generated) {
    if (!generated) return value;
    const match = GENERATED_EVIDENCE_NAME.exec(value);
    if (!match) return message(value);
    const label = match[2] ? message(`${match[1]} {0}`, match[2]) : message(match[1]);
    return label + (match[3] || "");
}
/** Separate product title text from an archived or explicitly generated name prefix. */
function evidenceTitle(title, generated = false) {
    const suffix = EVIDENCE_TITLE_SUFFIXES.find(item => title.endsWith(item));
    if (suffix) return evidenceGeneratedName(title.slice(0, -suffix.length), generated) + message(suffix);
    return generated ? evidenceGeneratedName(title, true) : message(title);
}
/** Create one labelled inverter group in the order its first fact card appears. */
function evidenceGroup(parent, {title, id, localized, generated_name: generated}, groups) {
    if (groups.has(id)) return groups.get(id);
    const section = document.createElement("section"), heading = document.createElement("h4"), grid = document.createElement("div"), text = localized ? title : evidenceTitle(title, generated);
    section.className = "evidence-inverter-group";
    section.setAttribute("aria-label", text);
    heading.textContent = text; grid.className = "evidence-grid";
    section.append(heading, grid); parent.append(section); groups.set(id, grid);
    return grid;
}

/** Retain original evidence precision, including the special wear coefficient. */
function evidenceFactValue(fact) {
    if (fact.value == null) return message("Not recorded");
    if (typeof fact.value !== "number") return message(fact.value);
    const formatted = fact.key === "wear_cost_per_kwh" ? configuredRate(fact.value) : valueText(fact.value, fact.unit);
    return `${formatted} ${message(fact.unit)}`.trim();
}

/** Draw a card without interpreting domain labels or observations as markup. */
function evidenceCard(card) {
    const article = document.createElement("article"), heading = document.createElement(card.group ? "h5" : "h4"), list = document.createElement("dl");
    article.className = "evidence-card"; heading.textContent = card.localized ? card.title : evidenceTitle(card.title, card.generated_name); article.append(heading);
    for (const fact of card.facts) {
        const term = document.createElement("dt"), value = document.createElement("dd");
        term.textContent = card.localized ? fact.label : message(fact.label); value.textContent = evidenceFactValue(fact);
        list.append(term, value);
    }
    article.append(list);
    for (const observation of card.observations) {
        const text = document.createElement("p"); text.className = "evidence-observation"; text.textContent = card.localized ? observation : message(observation); article.append(text);
    }
    return article;
}

/** Render app-owned factual cards in their source order and separate inverter groups. */
function evidenceCards(parent, cards) {
    parent.replaceChildren();
    const groups = new Map();
    for (const card of cards) {
        const target = card.group ? evidenceGroup(parent, card.group, groups) : parent;
        target.append(evidenceCard(card));
    }
}

/** Explain when a quarter shows the mean of only the covered portion. */
function balanceNotes(bar, axisTime) {
    return bar.coveredStart !== bar.start || bar.coveredEnd !== bar.end
        ? [message("Partial quarter: Mean power covers {0} to {1} only.", axisTime(bar.coveredStart), axisTime(bar.coveredEnd))] : [];
}
/** Name battery and vehicle states without repeating the state axis in each row. */
function tooltipSeriesLabel(item) {
    const {label, calibration, tooltipGroup} = item.dataset;
    if (item.raw?.reserveRecovery) return message("{0} (reserve recovery)", label);
    if (tooltipGroup !== "Battery state") return label;
    const name = label.replace(/: SoC$/, "");
    if (!calibration) return name;
    const end = Date.parse(calibration.hold_until);
    if (Number.isFinite(end) && item.parsed.x >= end) return name;
    const hold = Number.isFinite(calibration.hold_hours)
        ? `, ${message("{0}hr hold", calibration.hold_hours.toLocaleString())}` : "";
    return `${name} (${message("Calibration")}${hold})`;
}

/** Display one visible dataset with its original swatch and unit. */
function tooltipItemRow(item) {
    const line = document.createElement("tr"), label = document.createElement("td"), value = document.createElement("td"), unit = document.createElement("td");
    const swatch = document.createElement("span"); swatch.className = "series-swatch"; swatch.style.backgroundColor = item.dataset.swatchColor || item.dataset.backgroundColor;
    swatch.classList.toggle("series-swatch-expected", item.dataset.deviceState === "expected");
    label.append(swatch, document.createTextNode(tooltipSeriesLabel(item)));
    value.className = "chart-tooltip-value";
    value.textContent = valueText(item.parsed.y, item.dataset.unit);
    unit.className = "chart-tooltip-unit"; unit.textContent = item.dataset.unit;
    line.append(label, value, unit);
    return line;
}

/** Display a grouped total only when every archived contribution is known. */
function tooltipTotalRow(flows, name, dayTotals) {
    const total = flows.every(item => Number.isFinite(item.parsed.y)) ? flows.reduce((sum, item) => sum + item.parsed.y, 0) : null;
    const line = document.createElement("tr"), label = document.createElement("td"), value = document.createElement("td"), unit = document.createElement("td");
    line.className = "chart-tooltip-total";
    label.textContent = message("Total {0}", message(name).toLowerCase());
    if (dayTotals) {
        label.textContent = message(name === "Consumption" ? "Total expected energy use" : "Total expected production");
    }
    value.className = "chart-tooltip-value"; value.textContent = valueText(total, flows[0].dataset.unit);
    unit.className = "chart-tooltip-unit"; unit.textContent = flows[0].dataset.unit;
    line.append(label, value, unit);
    return line;
}

/** Retain a category heading and the total of every flow even if some rows are hidden. */
function tooltipSection(name, items, flows, dayTotals) {
    const section = document.createElement("section"), table = document.createElement("table");
    if (name) {
        const heading = document.createElement("h4");
        heading.textContent = message(name); section.append(heading);
        if (name === "Battery state") section.className = "chart-tooltip-state";
    }
    for (const item of items) table.append(tooltipItemRow(item));
    if (flows.length) table.append(tooltipTotalRow(flows, name, dayTotals));
    section.append(table);
    return section;
}

/** Render the visible rows and the totals of all flows separately. */
function tooltipSections(items, totalItems, groupedBalance, dayTotals) {
    const sections = document.createElement("div"); sections.className = groupedBalance ? "balance-tooltip-groups" : "";
    if (!groupedBalance) {
        sections.append(tooltipSection(null, items, totalItems.filter(item => item.dataset.tooltipGroup === null), dayTotals));
        return sections;
    }
    for (const name of ["Production", "Consumption", "Battery state"]) {
        const visible = items.filter(item => item.dataset.tooltipGroup === name);
        const flows = totalItems.filter(item => item.dataset.tooltipGroup === name);
        if (visible.length || flows.length) sections.append(tooltipSection(name, visible, flows, dayTotals));
    }
    return sections;
}

/** Render separate title and period lines without interpreting evidence as markup. */
function tooltipHeading(node, tooltip, interval) {
    const title = document.createElement("p"); title.className = "chart-tooltip-title";
    title.textContent = interval ? message("From {0} to {1}", when(interval.start), when(interval.end)) : tooltip.title.join(" - "); node.append(title);
    if (tooltip.periodLabel) {
        const period = document.createElement("p");
        period.className = "chart-tooltip-period";
        period.textContent = tooltip.periodLabel;
        node.append(period);
    }
}

/** Attach only visible, recorded start states to a flow interval; never interpolate missing SoC. */
function appendTooltipStartStates(instance, interval, items) {
    instance.data.datasets.forEach((dataset, index) => {
        if (dataset.tooltipGroup !== "Battery state" || !instance.isDatasetVisible(index)) return;
        const point = dataset.data.find(point => point.x === (interval.coveredStart ?? interval.start) && point.y != null);
        if (point && !items.some(item => item.dataset === dataset)) {
            items.push({dataset, parsed: point});
        }
    });
}

/** Totals retain all original flow bars even when the legend hides a series. */
function intervalTooltipTotals(instance, interval) {
    return instance.data.datasets.filter(dataset => dataset.type === "bar").map(dataset => {
        const point = dataset.data.find(point => point.start === interval.start && point.end === interval.end);
        return {dataset, parsed: {y: point?.y}};
    });
}

/** Show the archived grid mode and any ERE notes for the covered quarter. */
function planningQuarterNotes(start) {
    const quarter = planningQuarterAt(start);
    const status = quarter?.gridModeStatus ?? "Not recorded";
    const direction = quarter?.gridDirection;
    const mode = direction ? message("{0}: {1}", message(status), message(direction)) : message(status);
    return [`${message(ZERO_GRID_LABEL)}: ${mode}`, ...(quarter?.ereNotes ?? [])];
}

/** Keep explanations specific to the selected flow interval and chart. */
function appendTooltipNotes(node, {tooltip, interval, totalItems, chartId}) {
    const notes = [...(interval ? balanceNotes(interval, when) : tooltip.afterBody)];
    const linked = interval && chartId === "plan-chart";
    if (linked) notes.push(...planningQuarterNotes(interval.start));
    else if (totalItems.length) {
        notes.push(message("Totals include all flows, including hidden series. Supply is positive. Use is negative."));
    }
    if (notes.length) {
        const explanation = document.createElement("p"); explanation.className = "chart-tooltip-explanation";
        explanation.textContent = notes.join("\n"); node.append(explanation);
    }
}

/** Keep labels, right-aligned numbers and units in distinct columns without interpreting provider text as HTML. */
function renderTooltip(context, node, balance = false, balanceTime = null) {
    const {chart: instance, tooltip} = context;
    node.classList.remove("chart-tooltip-day", "chart-tooltip-linked"); node.style.maxHeight = "";
    node.hidden = !tooltip.opacity || Boolean(instance.canvas.closest("[hidden]"));
    if (node.hidden) return;
    node.replaceChildren();
    renderTooltipContent(context, node, balance, balanceTime);
    positionChartTooltip(node, instance.canvas, tooltip.caretX, tooltip.caretY);
}

/** Populate the tooltip with interval balance or point evidence before positioning it. */
function renderTooltipContent({chart: instance, tooltip}, node, balance, balanceTime) {
    const batteryPlan = instance.canvas.id === "battery-plan-chart";
    const {items: pointItems, interval} = balance
        ? balanceTooltipData(instance, tooltip, balanceTime) : {items: tooltip.dataPoints, interval: null};
    const items = [...pointItems];
    tooltipHeading(node, tooltip, interval);
    if (interval) appendTooltipStartStates(instance, interval, items);

    const displayed = batteryPlan ? items.filter(visibleBatteryFlowItem) : items;
    const totalItems = interval && !batteryPlan ? intervalTooltipTotals(instance, interval) : tooltip.balanceItems || [];
    const groupedBalance = balance && !batteryPlan;
    node.classList.toggle("chart-tooltip-balance", groupedBalance);
    node.append(tooltipSections(displayed, totalItems, groupedBalance, tooltip.balanceItems));
    appendTooltipNotes(node, {tooltip, interval, totalItems, chartId: instance.canvas.id});
}

/** Hide negligible battery-flow bars while preserving other readouts such as state of charge. */
function visibleBatteryFlowItem(item) {
    return item.dataset.type !== "bar" || Math.abs(item.parsed.y) >= BATTERY_FLOW_DISPLAY_MIN;
}

/** Distinguish a selected balance interval from inspection of a single SoC point. */
function balanceTooltipData(chart, {dataPoints, interval: pinnedInterval}, time) {
    const pointReadout = {items: dataPoints, interval: dataPoints.find(item => item.raw.start != null)?.raw};
    if (!Number.isFinite(time)) return pointReadout;
    const bars = chart.data.datasets.flatMap((dataset, index) => {
        if (dataset.type !== "bar" || !chart.isDatasetVisible(index)) return [];
        const point = dataset.data.find(point => point.start <= time && time < point.end && point.y != null);
        return point ? [{dataset, raw: point, parsed: point}] : [];
    });
    const interval = bars[0]?.raw ?? optimizerQuarter(chart, time) ?? pinnedInterval;
    return interval ? {items: bars, interval} : pointReadout;
}
/** Show quarter cash estimates using the original plan rates before the bonus volume cap. Missing evidence remains unknown. */
function linkedCostTable({imports, exports, currency, spotRate, buyRate, sellRate, bonusRate, includesBonus, erePrice}) {
    const table = document.createElement("table");
    table.className = "chart-linked-cost";
    for (const [label, {energy, rate, cost, varies}, amountLabel] of [
        [message("Grid import"), imports, message("Cost")],
        [message("Grid export"), exports, message(includesBonus ? "Revenue incl. bonus" : "Revenue")],
    ]) {
        const group = table.createTBody();
        const heading = document.createElement("th");
        heading.scope = "rowgroup";
        heading.colSpan = 3;
        heading.textContent = message(label);
        group.insertRow().append(heading);
        appendCostRow(group, message("Energy"), energy, number, "kWh");
        appendCostRow(group, message(varies ? "Effective rate" : "Rate"), rate, money, `${currency}/kWh`);
        appendCostRow(group, amountLabel, cost, money, currency);
    }
    const rates = table.createTBody();
    rates.className = "chart-linked-rates";
    const unit = `${currency}/kWh`;
    const appendRate = (series, amount) => appendCostRow(rates, series.name, amount, money, unit, series);
    appendRate(PRICE_SERIES.spot, spotRate);
    appendRate(PRICE_SERIES.buy, buyRate);
    if (erePrice) appendRate(PRICE_SERIES.ere, erePrice.importRate - erePrice.creditRate);
    appendRate(PRICE_SERIES.sell, sellRate);
    if (includesBonus) appendRate(PRICE_SERIES.bonus, bonusRate);
    return table;
}

/** Use the same numeric and unit columns as the energy table. */
function appendCostRow(group, name, amount, format, symbol, {color} = {}) {
    const row = group.insertRow();
    const label = document.createElement("th");
    label.scope = "row";
    if (color) label.append(overviewSeriesSwatch(color));
    label.append(message(name));
    row.append(label);
    const value = row.insertCell(), unit = row.insertCell();
    value.className = "chart-tooltip-value";
    unit.className = "chart-tooltip-unit";
    const known = Number.isFinite(amount);
    value.textContent = known ? format(amount) : message("Unavailable");
    unit.textContent = known ? symbol : "";
}

/** Redraw one timestamp across both plots without changing their scales or datasets. */
function selectLinkedInterval(interval) {
    if (interval === linkedInterval) return;
    for (const id of LINKED_CHART_IDS) {
        const tooltip = $(`${id}-tooltip`);
        if (!tooltip?.classList.contains("chart-tooltip-linked")) continue;
        tooltip.hidden = true;
        tooltip.classList.remove("chart-tooltip-linked");
    }
    $("linked-chart-reading").textContent = "";
    linkedInterval = interval;
    for (const id of LINKED_CHART_IDS) charts.get(id)?.draw();
}

/** Discard the cursor and its announced values when a different interval set replaces the plan. */
function clearLinkedInspection() {
    selectLinkedInterval(null);
    $("linked-chart-reading").textContent = "";
}

/** Find the Optimizer's plotted coverage even when all flow series are hidden. */
function optimizerQuarter(chart, time) {
    if (chart.canvas.id !== "plan-chart") return null;
    return chart.data.datasets.find(dataset => dataset.type === "bar")
        ?.data.find(point => point.start <= time && time < point.end);
}

/** Render the selected quarter for the chart that received the input. */
function renderLinkedTooltip(chart, tooltip, interval, y, pinned = true) {
    const {start, end} = interval;
    const time = (start + end) / 2;
    const x = chart.scales.x.getPixelForValue(time);
    if (chart.canvas.id === "plan-chart") {
        renderTooltip({chart, tooltip: {opacity: 1, dataPoints: [], interval, caretX: x, caretY: y}}, tooltip, true, time);
    } else {
        const title = document.createElement("p");
        title.className = "chart-tooltip-title";
        title.textContent = message("From {0} to {1}", when(interval.coveredStart), when(interval.coveredEnd));
        tooltip.replaceChildren(title, linkedCostTable(interval));
        for (const text of dailyPriceNotes(time, interval)) {
            const note = document.createElement("p");
            note.className = "chart-tooltip-explanation";
            note.textContent = text;
            tooltip.append(note);
        }
        tooltip.hidden = false;
        positionChartTooltip(tooltip, chart.canvas, x, y);
    }
    tooltip.classList.toggle("chart-tooltip-linked", pinned);
}

/** Find the displayed quarter for an epoch-millisecond cursor. */
function planningQuarterAt(time) {
    return planningQuarters.get(Math.floor(time / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS) ?? null;
}

/** Link both charts by displayed quarters and keep the original interval inspector separate. */
function linkedChartInteraction(canvas, tooltip, hideTooltip, signal) {
    const intervalAt = (chart, pixel) => {
        const time = chart.scales.x.getValueForPixel(pixel);
        return planningQuarterAt(time);
    };
    const inspectInterval = (chart, interval, y) => {
        selectLinkedInterval(interval);
        hideTooltip();
        if (!interval) return;
        if (!simulationFrame) batterySimulation.select(interval.start);
        const peerTooltip = $(`${LINKED_CHART_IDS.find(id => id !== canvas.id)}-tooltip`);
        if (peerTooltip && !peerTooltip.classList.contains("chart-tooltip-day")) peerTooltip.hidden = true;
        tooltip.classList.remove("chart-tooltip-balance", "chart-tooltip-day");
        tooltip.style.maxHeight = "";
        renderLinkedTooltip(chart, tooltip, interval, y);
        $("linked-chart-reading").textContent = tooltip.innerText.replace(/\s+/g, " ").trim();
        $("inspect-time").value = inspectSteps.indexOf(interval.firstStep);
        inspect();
    };
    /** Repaint a changed price quarter even when Chart.js reports the same active points. */
    const updateLinkedHover = (chart, event, inChartArea) => {
        const interval = inChartArea ? intervalAt(chart, event.x) : null;
        const changedPrice = canvas.id === "price-chart" && interval && interval !== linkedInterval;
        const refreshPrice = changedPrice && !tooltip.hidden && !tooltip.classList.contains("chart-tooltip-linked");
        selectLinkedInterval(interval);
        if (refreshPrice) renderLinkedTooltip(chart, tooltip, interval, chart.tooltip.caretY, false);
    };
    canvas.tabIndex = 0;
    canvas.addEventListener("keydown", event => {
        const chart = charts.get(canvas.id);
        if (event.key === "Escape") { selectLinkedInterval(null); hideTooltip(); return; }
        const visible = [...planningQuarters.values()].filter(interval => interval.end > chart.scales.x.min && interval.start < chart.scales.x.max);
        if (!priceInputPlanId || !visible.length) return;
        const index = visible.indexOf(linkedInterval);
        const next = {ArrowLeft: index < 0 ? 0 : index - 1, ArrowRight: index + 1, Home: 0, End: visible.length - 1}[event.key];
        if (next === undefined) return;
        event.preventDefault();
        inspectInterval(chart, visible[Math.min(visible.length - 1, Math.max(0, next))], chart.chartArea.top);
    }, {signal});
    canvas.addEventListener("blur", () => { hideTooltip(); selectLinkedInterval(null); }, {signal});
    return {
        id: "linkedPlanCursor",
        beforeEvent(chart, {event, inChartArea, replay}) {
            if (replay || !priceInputPlanId) return;
            if (INTERVAL_POINTER_EVENTS.has(event.type)) updateLinkedHover(chart, event, inChartArea);
            if (event.type === "mouseout" && !tooltip.classList.contains("chart-tooltip-linked")) selectLinkedInterval(null);
        },
        afterEvent(chart, {event, inChartArea, replay}) {
            if (replay || !priceInputPlanId) return;
            if (inChartArea && event.type === "click") inspectInterval(chart, intervalAt(chart, event.x), event.y);
        },
        afterDraw(chart) {
            if (!linkedInterval || !priceInputPlanId || !chart.chartArea) return;
            const {ctx, chartArea: {top, bottom, left, right}, scales: {x}} = chart;
            const start = Math.max(left, x.getPixelForValue(linkedInterval.start));
            const end = Math.min(right, x.getPixelForValue(linkedInterval.end));
            if (end <= start) return;
            const pixel = (start + end) / 2;
            ctx.save(); ctx.fillStyle = "#3a637b26";
            ctx.fillRect(start, top, end - start, bottom - top);
            ctx.strokeStyle = "#3a637b"; ctx.setLineDash([4, 3]);
            ctx.beginPath(); ctx.moveTo(pixel, top); ctx.lineTo(pixel, bottom); ctx.stroke();
            ctx.restore();
        }
    };
}

/** Keep pointer and keyboard interval cards within the viewport. */
function positionChartTooltip(node, canvas, x, y) {
    const bounds = canvas.getBoundingClientRect(), margin = TOOLTIP_VIEWPORT_MARGIN_PX;
    const anchor = bounds.left + x;
    const width = node.getBoundingClientRect().width;
    const right = anchor + margin;
    const left = right + width + margin <= innerWidth ? right : anchor - margin - width;
    node.style.left = `${Math.max(margin, Math.min(left, innerWidth - width - margin))}px`;
    node.style.top = `${Math.max(margin, Math.min(bounds.top + y + margin, innerHeight - node.offsetHeight - margin))}px`;
}
/**
 * Place daily totals in viewport CSS pixels without covering their owning date.
 * @param {HTMLElement} tooltip Visible rendered summary. Mutates top, left and maxHeight styles.
 * @param {HTMLButtonElement} button Date control anchoring the summary.
 */
function positionDayTooltip(tooltip, button) {
    const bounds = button.getBoundingClientRect(), margin = TOOLTIP_VIEWPORT_MARGIN_PX;
    const below = innerHeight - bounds.bottom - margin, above = bounds.top - margin;
    const placeBelow = below >= above;
    tooltip.style.maxHeight = `${Math.max(0, placeBelow ? below : above)}px`;
    tooltip.style.top = `${placeBelow ? bounds.bottom : bounds.top - tooltip.offsetHeight}px`;
    tooltip.style.left = `${Math.max(margin, Math.min(bounds.left + (bounds.width - tooltip.offsetWidth) / 2, innerWidth - tooltip.offsetWidth - margin))}px`;
}

/** Project a day's clipped energy in the original interval coverage and installation calendar. */
function planningDayTotals(instance, series, {date, start, end}) {
    const intervals = series.find(entry => entry.type === "bar" && entry.intervals.length)?.intervals;
    if (!intervals) return null;
    const from = Math.max(start, intervals[0].coveredStart ?? intervals[0].start);
    const to = Math.min(end, intervals.at(-1).coveredEnd ?? intervals.at(-1).end);
    if (to <= from) return null;
    const balanceItems = series.flatMap((entry, index) => entry.type !== "bar" ? [] : [{
        dataset: {...instance.data.datasets[index], unit: "kWh"}, datasetIndex: index, raw: {},
        parsed: {y: balancePeriodEnergy(entry.intervals, from, to)}
    }]);
    const items = balanceItems.filter(item => instance.isDatasetVisible(item.datasetIndex));
    return {from, to, items, balanceItems, ...planningDayCoverage(date, from, to, balanceItems)};
}

/** Explain truncated or incomplete daily totals without reinterpreting their projected energy. */
function planningDayCoverage(date, from, to, balanceItems) {
    const nextDayStart = calendarDayStart(nextDate(date));
    const partial = from > calendarDayStart(date) || to < nextDayStart;
    const endDay = to === nextDayStart ? message(" (next day)") : "";
    const notes = [message(partial ? "Partial day. Totals cover only the shown planned period." : "Totals cover this complete calendar day.")];
    if (balanceItems.some(item => item.parsed.y == null)) notes.push(message("A dash means that energy is unavailable because interval evidence is missing or inconsistent."));
    const periodLabel = partial ? message("From {0} to {1}{2}.", calendarTime(from), calendarTime(to), endDay) : null;
    return {notes, periodLabel};
}

/** Install the same exclusive date-tooltip interaction on both linked charts. */
function chartDayHeading({tooltip, summary, heading, label, render}) {
    const button = document.createElement("button");
    button.type = "button"; button.className = "chart-day-summary";
    button.setAttribute("aria-label", label);
    button.append(...heading.childNodes); heading.append(button); heading.removeAttribute("title");
    let hovered = false, focused = false, dismissed = false;
    /** A late blur from the previous date must not dismiss its successor's content. */
    const hide = () => {
        button.removeAttribute("aria-describedby");
        if (summary.owner !== button) return;
        summary.owner = null; summary.pinned = false; tooltip.hidden = true;
        tooltip.classList.remove("chart-tooltip-day");
        tooltip.style.maxHeight = "";
    };
    /** Read current visible flows and transfer the accessible description to this date only. */
    const show = () => {
        if (dismissed) return;
        if (!render(button)) return;
        if (summary.owner !== button) {
            summary.owner?.removeAttribute("aria-describedby");
            summary.owner = button; summary.pinned = false;
        }
        tooltip.classList.add("chart-tooltip-day");
        button.setAttribute("aria-describedby", tooltip.id);
        positionDayTooltip(tooltip, button);
        tooltip.onmouseleave = event => { if (!focused && !button.contains(event.relatedTarget)) hide(); };
    };
    button.addEventListener("mouseenter", () => { hovered = true; dismissed = false; show(); });
    button.addEventListener("mouseleave", event => {
        hovered = false;
        if (!focused && !tooltip.contains(event.relatedTarget)) hide();
    });
    button.addEventListener("focus", () => { focused = true; dismissed = false; show(); });
    button.addEventListener("blur", () => { focused = false; if (!hovered) hide(); });
    button.addEventListener("click", () => {
        dismissed = summary.owner === button && summary.pinned && !tooltip.hidden;
        if (dismissed) hide();
        else { show(); summary.pinned = true; }
    });
    button.addEventListener("keydown", event => { if (event.key === "Escape") { dismissed = true; hide(); } });
}
/** Render energy flows and the original scenario benefit for this date. */
function renderPlanningDay(instance, series, tooltip, button, day) {
    const totals = planningDayTotals(instance, series, day);
    if (!totals) return false;
    const {from, to, items, balanceItems, notes, periodLabel} = totals;
    const bounds = button.getBoundingClientRect(), canvas = instance.canvas.getBoundingClientRect();
    renderTooltip({chart: instance, tooltip: {opacity: 1, dataPoints: items, balanceItems,
        title: [message("Expected energy totals: {0}", dateLabel(day.date))], periodLabel, afterBody: notes,
        caretX: bounds.left + bounds.width / 2 - canvas.left, caretY: bounds.bottom - canvas.top}}, tooltip, true);
    const scenario = {"plan-chart": "optimizer", "self-consumption-chart": "self_consumption"}[instance.canvas.id];
    if (simulationFrame?.showingAlternative) appendSimulationDayCostNote(tooltip);
    else if (scenario) periodCosts.showDay(tooltip, button, scenario, from, to);
    return true;
}

/** Render the visible coverage and request archived money for those same bounds. */
function renderPriceDay(tooltip, button, owner, {date, start, end}) {
    const from = Math.max(start, owner.start), to = Math.min(end, owner.end);
    if (!(to > from)) return false;
    const {periodLabel, notes} = planningDayCoverage(date, from, to, []);
    tooltip.hidden = false;
    tooltip.classList.remove("chart-tooltip-balance", "chart-tooltip-linked");
    tooltip.replaceChildren();
    tooltipHeading(tooltip, {title: [message("Expected electricity costs: {0}", dateLabel(date))], periodLabel});
    appendTooltipNotes(tooltip, {tooltip: {afterBody: notes}, interval: null, totalItems: [], chartId: "price-chart"});
    if (simulationFrame?.showingAlternative) appendSimulationDayCostNote(tooltip);
    else periodCosts.showPriceDay(tooltip, button, owner, from, to);
    return true;
}

/** Archived day prices do not value the simulated flows. */
function appendSimulationDayCostNote(tooltip) {
    const note = document.createElement("p");
    note.textContent = message("Simulated day costs are unavailable. See the full-plan comparison.");
    tooltip.append(note);
}

/** Linear time spacing needs interval-specific widths: an hour must occupy four quarter-hour widths. */
const intervalWidths = {id: "intervalWidths", afterDatasetsUpdate(instance) {
    instance.data.datasets.forEach((dataset, datasetIndex) => {
        if (dataset.type !== "bar") return;
        const metadata = instance.getDatasetMeta(datasetIndex);
        metadata.data.forEach((element, pointIndex) => {
            const point = dataset.data[pointIndex];
            element.width = Math.abs(metadata.xScale.getPixelForValue(point.end) - metadata.xScale.getPixelForValue(point.start)) * INTERVAL_BAR_FILL;
        });
    });
}};
/** Paint backend-selected quarters. Placement and labels distinguish the two sets without color. */
const dailyPriceExtremes = {id: "dailyPriceExtremes", beforeDatasetsDraw(instance) {
    const {ctx, chartArea, scales: {x}} = instance;
    ctx.save();
    ctx.beginPath(); ctx.rect(chartArea.left, chartArea.top, chartArea.width, chartArea.height); ctx.clip();
    for (const quarter of instance.dailyPriceQuarters || []) {
        const left = x.getPixelForValue(quarter.start), right = x.getPixelForValue(quarter.end);
        ctx.fillStyle = PRICE_EXTREME_COLORS[quarter.extreme];
        ctx.globalAlpha = 0.10; ctx.fillRect(left, chartArea.top, right - left, chartArea.height);
        ctx.globalAlpha = 1;
        ctx.fillRect(left, quarter.extreme === "cheapest" ? chartArea.bottom - 5 : chartArea.top, right - left, 5);
    }
    ctx.restore();
}};
/** Read daily selections separately from immutable plan prices. Discard responses for replaced charts. */
async function loadDailyPrices(instance) {
    const timestamps = instance.data.datasets.flatMap(dataset => dataset.data.map(point => point.x)).filter(Number.isFinite);
    const status = $("price-daily-status");
    if (instance.dailyPricePending) return;
    if (!timestamps.length) { status.textContent = message("Whole-day price rankings unavailable."); return; }
    instance.dailyPricePending = true;
    try {
        const start = new Date(Math.min(...timestamps)).toISOString(), end = new Date(Math.max(...timestamps)).toISOString();
        const data = await api(`v1/prices/daily?${new URLSearchParams({start, end})}`);
        if (charts.get("price-chart") !== instance) return;
        updateMarketRankings(instance, status, data.days || []);
    } catch {
        if (charts.get("price-chart") === instance) status.textContent = message("Whole-day price rankings could not be loaded. Refresh to retry.");
    } finally {
        instance.dailyPricePending = false;
    }
}
/** Project only the quarters named by the backend's ranking, preserving its order. */
function marketRankingDescription(day, extreme, label, marks) {
    const intervals = [];
    for (const selected of day[extreme] || []) {
        const quarter = day.quarters.find(quarter => quarter.start === selected);
        if (!quarter) continue;
        marks.push({start: Date.parse(quarter.start), end: Date.parse(quarter.end), extreme, status: day.status});
        intervals.push(message("From {0} to {1}: {2} {3}/kWh", when(quarter.start), when(quarter.end), money(quarter.market_price), day.currency));
    }
    const status = message(day.status === "final" ? "Final" : "Provisional");
    return `${dateLabel(day.day)}: ${message(label)}: ${status}: ${intervals.join(": ")}`;
}

/** Describe which complete-day rankings can change and which days have no ranking. */
function marketRankingStatus(days, descriptions) {
    const provisional = days.some(day => day.status === "provisional"), incomplete = !days.length || days.some(day => day.status === "incomplete");
    return `${message("Spot market prices ranked across each complete installation day, including elapsed quarters. Includes all quarters tied at the cutoff price.")} ${provisional ? message("Provisional selections can change with new prices.") + " " : ""}${days.some(day => day.status === "final") ? message("Final selections are retained.") + " " : ""}${incomplete ? message("Incomplete days have no ranking.") + " " : ""}${descriptions.join(": ")}`;
}

/** Project the shared whole-day selections and their accessible explanation. */
function updateMarketRankings(instance, status, days) {
    const dailyDocument = JSON.stringify(days);
    if (dailyDocument === instance.dailyPriceDocument) { status.textContent = instance.dailyPriceStatus; return; }
    const descriptions = [];
    instance.dailyPriceQuarters = [];
    for (const day of days) {
        if (day.status === "incomplete") continue;
        descriptions.push(marketRankingDescription(day, "cheapest", "Cheapest spot-price quarters", instance.dailyPriceQuarters));
        descriptions.push(marketRankingDescription(day, "most_expensive", "Most expensive spot-price quarters", instance.dailyPriceQuarters));
    }
    status.textContent = marketRankingStatus(days, descriptions);
    instance.dailyPriceDocument = dailyDocument;
    instance.dailyPriceStatus = status.textContent;
    instance.update("none");
}

/** Show a retained market rank only when it covers the selected time or full interval. */
function dailyPriceNotes(time, interval = null) {
    const marks = charts.get("price-chart")?.dailyPriceQuarters ?? [];
    return marks.filter(({start, end}) => interval
        ? start <= interval.coveredStart && end >= interval.coveredEnd
        : start <= time && time < end)
        .map(mark => `${DAILY_PRICE_NOTES[mark.extreme]}: ${message(optionLabel(mark.status))}`);
}

/** Supply interval evidence and identify any retained whole-day market ranking. */
function chartTooltipNotes(items, {id, balance, axisTime, priceHoverTime}) {
    if (balance && items.length) {
        const bar = items.find(item => item.raw.start != null)?.raw;
        if (!bar) return [];
        return balanceNotes(bar, axisTime);
    }
    if (!items.length || ["forecast-chart", "reference-chart", "self-consumption-chart"].includes(id)) return "";
    if (id === "energy-chart") return monthlyPeakTooltip(items);
    if (id === "price-chart") return dailyPriceNotes(
        Number.isFinite(priceHoverTime) ? priceHoverTime : items[0].parsed.x
    );
    return [];
}

/** Device rows remain eligible for unknown evidence and powers above the display threshold. */
function eligibleDeviceBars(instance, indexes, minimum, maximum) {
    const bars = new Map();
    let unknown = false;
    for (const index of indexes) for (const point of instance.data.datasets[index].data) {
        if (!(point.start < maximum && point.end > minimum)) continue;
        if (!Number.isFinite(point.y)) { unknown = true; continue; }
        const key = `${point.start}:${point.end}`;
        bars.set(key, (bars.get(key) || 0) + Math.abs(point.y));
    }
    return unknown || [...bars.values()].some(power => DEVICE_ROUNDING_KW - power <= DEVICE_ROUNDING_TOLERANCE_KW);
}

/** Use the same solid color key in tooltips, legends and series controls. */
function overviewSeriesSwatch(color) {
    const swatch = document.createElement("span");
    swatch.className = "series-swatch";
    swatch.style.backgroundColor = color;
    swatch.setAttribute("aria-hidden", "true");
    return swatch;
}

/** Show the actual visible datasets and keep checkbox choices in the shared series menu. */
function createOverviewLegend(id, series, {preserveVisibility, signal, gridSteps, legend}) {
    const planComparison = ["plan-chart", "reference-chart", "self-consumption-chart"].includes(id);
    // A retained immutable plan has the same legend group identities even after its labels change.
    const previousVisibility = preserveVisibility ? new Map([...legend.querySelectorAll("input")].map(input => [input.dataset.legendIdentity, input.checked])) : new Map();
    const seriesOpen = legend.querySelector("details")?.open;
    legend.classList.add("compact-planning-legend");
    legend.replaceChildren();
    let seriesHost = legend;
    const chartKeys = [];
    if (series.length) {
        const disclosure = document.createElement("details");
        const summary = document.createElement("summary");
        const panel = document.createElement("div");
        seriesHost = document.createElement("div");
        disclosure.name = "planning-chart-series";
        disclosure.open = Boolean(seriesOpen);
        summary.textContent = message("Chart series");
        panel.className = "planning-series-options";
        seriesHost.className = "chart-legend";
        panel.append(seriesHost);
        disclosure.append(summary, panel); legend.append(disclosure);
        disclosure.addEventListener("keydown", event => {
            if (event.key === "Escape") { disclosure.open = false; summary.focus(); }
        });
        document.addEventListener("pointerdown", event => {
            if (disclosure.open && !disclosure.contains(event.target)) disclosure.open = false;
        }, {signal});
    }
    const legendEntries = [];
    let deviceKey = null, selectAll = null;
    /** Apply a choice the same way for a single checkbox and the bulk action. */
    function setLegendVisibility(result, {name, input, indexes}, checked) {
        if (id === "price-chart") {
            if (checked) hiddenPriceSeries.delete(name); else hiddenPriceSeries.add(name);
        }
        input.checked = checked;
        for (const index of indexes) result.setDatasetVisibility(index, checked);
    }
    /** Keep rounding eligibility separate from the user's checkbox selection. */
    function syncDeviceVisibility(instance) {
        const minimum = instance.options.scales.x.min ?? -Infinity;
        const maximum = instance.options.scales.x.max ?? Infinity;
        for (const {label, input, indexes, device} of legendEntries) {
            if (!device) continue;
            label.hidden = !eligibleDeviceBars(instance, indexes, minimum, maximum);
            for (const index of indexes) instance.setDatasetVisibility(index, input.checked && !label.hidden);
        }
    }

    /** Match all visible labels and bulk choices to the range and dataset state. */
    function syncLegend(instance) {
        syncDeviceVisibility(instance);
        if (deviceKey) deviceKey.hidden = !legendEntries.some(({label, device}) => device && !label.hidden);
        if (selectAll) {
            const eligible = legendEntries.filter(({label}) => !label.hidden);
            selectAll.disabled = !eligible.length;
            selectAll.textContent = eligible.every(({input}) => input.checked) ? message("Deselect all") : message("Select all");
        }
        chartKeys.forEach((item, index) => { item.hidden = !instance.isDatasetVisible(index); });
    }
    /** The bulk control applies only to series eligible in the current time range. */
    function appendBulkLegendControl(result) {
        if (!series.length) return;
        selectAll = document.createElement("button");
        selectAll.type = "button"; selectAll.className = "secondary";
        selectAll.setAttribute("aria-controls", id);
        selectAll.addEventListener("click", () => {
            const eligible = legendEntries.filter(({label}) => !label.hidden);
            const checked = !eligible.every(({input}) => input.checked);
            for (const entry of eligible) setLegendVisibility(result, entry, checked);
            applyRange();
        });
        seriesHost.append(selectAll);
    }

    /** Group controls by stable identity; labels can change without changing visibility choices. */
    function appendLegendEntries(result) {
        const {datasets} = result.data;
        const legendGroups = new Map();
        series.forEach((s, index) => {
            const identity = s.legendId ?? index;
            if (!legendGroups.has(identity)) legendGroups.set(identity, {series: s, indexes: []});
            legendGroups.get(identity).indexes.push(index);
        });
        for (const [identity, {series: s, indexes}] of legendGroups) {
            const label = document.createElement("label"), input = document.createElement("input");
            input.type = "checkbox"; input.dataset.legendIdentity = String(identity);
            input.checked = previousVisibility.get(String(identity)) ?? indexes.every(index => result.isDatasetVisible(index));
            for (const index of indexes) result.setDatasetVisibility(index, input.checked);
            if (s.deviceState != null) input.setAttribute("aria-describedby", `${id}-device-key`);
            const entry = {name: s.name, label, input, indexes, device: s.deviceState != null};
            input.addEventListener("change", () => {
                setLegendVisibility(result, entry, input.checked);
                applyRange();
            });
            const swatch = overviewSeriesSwatch(s.legendColor || datasets[indexes[0]].swatchColor);
            label.append(input, swatch, document.createTextNode(s.legendName || s.name)); seriesHost.append(label);
            legendEntries.push(entry);
        }
    }

    /** Display visible series and the independently rendered Grid mode key. */
    function appendLegendKeys(datasets) {
        const disclosure = legend.querySelector("details");
        datasets.forEach((dataset, index) => {
            if (dataset.legendKey === false) return;
            const item = document.createElement("span");
            const swatch = overviewSeriesSwatch(dataset.swatchColor);
            item.className = "planning-series";
            swatch.classList.toggle("series-swatch-expected", dataset.deviceState === "expected");
            item.append(swatch, dataset.label);
            legend.insertBefore(item, disclosure);
            chartKeys[index] = item;
        });
        if (gridSteps) {
            const item = document.createElement("span"), swatch = document.createElement("span");
            item.className = "grid-mode-legend";
            swatch.className = "grid-mode-swatch";
            swatch.setAttribute("aria-hidden", "true");
            item.append(swatch, message(ZERO_GRID_LABEL));
            legend.insertBefore(item, disclosure);
        }
        if (series.some(s => s.deviceState != null)) {
            const key = document.createElement("p"); key.id = `${id}-device-key`; deviceKey = key;
            key.className = "chart-device-key";
            key.textContent = message("Striped bars show expected use. Solid bars show scheduled use.");
            seriesHost.append(key);
        }
        if (!datasets.some((d) => d.data.length)) {
            const empty = document.createElement("p"); empty.textContent = message("No covered data available."); legend.append(empty);
        }
    }

    /** Attach controls only after Chart.js has created the datasets. */
    function renderLegend(result) {
        appendBulkLegendControl(result);
        appendLegendEntries(result);
        appendLegendKeys(result.data.datasets);
    }
    return {planningLegend: planComparison, syncLegend, renderLegend};
}

/** Keep the grid comparison's existing shortcut to detailed plan evidence. */
function inspectGridExchange(datasets, element) {
    if (!element) return;
    const time = datasets[element.datasetIndex].data[element.index].x;
    const index = inspectSteps.findIndex(interval => interval.start <= time && time < interval.end);
    if (index < 0) return;
    $("inspect-time").value = index;
    inspect();
    $("plan-evidence-panel").open = true;
    $("interval-evidence-panel").open = true;
    $("evidence-time").scrollIntoView({block: "nearest"});
}

/** Use calendar dates for daily totals and quarter boundaries for planning charts. */
function buildOverviewTimeTicks(scale, canvas, datasets, calendarDates) {
    if (calendarDates) {
        const boundaries = [...new Set(datasets.flatMap(dataset => dataset.data.map(point => point.x)))].sort((left, right) => left - right);
        const labels = Math.max(2, Math.min(MAX_TIME_AXIS_LABELS, Math.floor((scale.maxWidth || canvas.clientWidth) / DAILY_DATE_LABEL_MIN_WIDTH_PX)));
        scale.ticks = [...new Set(Array.from({length: labels}, (_entry, index) => boundaries[Math.round(index * (boundaries.length - 1) / (labels - 1))]))].filter(Number.isFinite).map(value => ({value}));
        return;
    }
    const first = Math.ceil(scale.min / QUARTER_MILLISECONDS);
    const last = Math.floor(scale.max / QUARTER_MILLISECONDS);
    const stride = Math.max(1, Math.ceil((last - first) / (MAX_TIME_AXIS_LABELS - 1)));
    scale.ticks = [];
    for (let quarter = first; quarter <= last; quarter += stride) scale.ticks.push({value: quarter * QUARTER_MILLISECONDS});
}

/** Configure the primary value scale and the optional battery state scale. */
function overviewValueAxes({id, unit, minimum, balance, hasSoc, linked}) {
    return {
        y: {min: minimum ?? undefined, suggestedMin: balance ? 0 : undefined, stacked: balance, beginAtZero: id === "price-chart", title: {display: Boolean(unit), text: unit}, afterFit: linked ? scale => { scale.width = LINKED_LEFT_AXIS_PX; } : undefined, grid: {color: (context) => context.tick.value === 0 ? "#455d70" : "#edf1f5", lineWidth: (context) => context.tick.value === 0 ? 2 : 1}, ticks: {maxTicksLimit: 6, callback: (value) => unit === "W" ? number(value) : valueText(value, unit)}},
        ...(hasSoc ? {soc: {position: "right", min: -SOC_AXIS_MARGIN_PERCENTAGE_POINTS, max: FULL_SOC_PERCENT + SOC_AXIS_MARGIN_PERCENTAGE_POINTS,
            stacked: false, afterFit: linked ? scale => { scale.width = LINKED_RIGHT_AXIS_PX; } : undefined, title: {display: true, text: message("SoC (%)")}, afterBuildTicks(scale) {
            const count = FULL_SOC_PERCENT / SOC_TICK_STEP_PERCENTAGE_POINTS + 1;
            scale.ticks = Array.from({length: count}, (_, index) => ({value: index * SOC_TICK_STEP_PERCENTAGE_POINTS}));
        }, ticks: {callback: (value) => percentage(value, false)}, grid: {drawOnChartArea: false}}} : {})
    };
}

/** Re-anchor a pinned quarter only while its chart still intersects the viewport. */
function repositionLinkedTooltip(id, tooltip) {
    if (!linkedInterval || !tooltip.classList.contains("chart-tooltip-linked") || tooltip.hidden) return false;
    const chart = charts.get(id), bounds = chart.canvas.getBoundingClientRect();
    if (!(bounds.bottom > 0 && bounds.top < innerHeight)) return false;
    const time = (linkedInterval.start + linkedInterval.end) / 2;
    positionChartTooltip(tooltip, chart.canvas, chart.scales.x.getPixelForValue(time), chart.chartArea.top);
    return true;
}

/** Keep native focus scrolling from dismissing the visible date that owns a summary. */
function repositionFocusedDaySummary(tooltip, owner, target) {
    if (!owner || owner !== document.activeElement || tooltip.hidden) return false;
    if (!scrollMovesDayHeading(target, owner)) return false;
    if (!dayHeadingIsVisible(owner)) return false;
    positionDayTooltip(tooltip, owner);
    return true;
}

/** Reposition a focused date summary only when the scrolled container can move its owner. */
function scrollMovesDayHeading(target, owner) {
    if (target === document || target === window) return true;
    return target instanceof Element && target.contains(owner);
}

/** Check that the summary's date heading still intersects the viewport. */
function dayHeadingIsVisible(owner) {
    const bounds = owner.getBoundingClientRect();
    return bounds.bottom > 0 && bounds.top < innerHeight
        && bounds.right > 0 && bounds.left < innerWidth;
}

/** Own one chart's tooltip, scroll positioning, and keyboard dismissal. */
function createOverviewTooltip(id) {
    $(`${id}-tooltip`)?.remove();
    const tooltip = document.createElement("div"); tooltip.id = `${id}-tooltip`; tooltip.className = "chart-tooltip chart-tooltip-point";
    tooltip.hidden = true; tooltip.setAttribute("role", "tooltip");
    ($(id).closest("dialog") || document.body).append(tooltip);
    const daySummary = {owner: null, pinned: false};
    /** Shared dismissal also revokes date ownership when scrolling or interval inspection replaces it. */
    const hideTooltip = () => {
        tooltip.hidden = true; tooltip.classList.remove("chart-tooltip-linked");
        daySummary.owner?.removeAttribute("aria-describedby");
        daySummary.owner = null; daySummary.pinned = false;
    };
    const tooltipEvents = new AbortController();
    document.addEventListener("keydown", event => {
        if (event.key === "Escape") hideTooltip();
    }, {signal: tooltipEvents.signal});
    window.addEventListener("scroll", event => {
        if (event.target instanceof Node && tooltip.contains(event.target)) return;
        if (repositionLinkedTooltip(id, tooltip)) return;
        if (!repositionFocusedDaySummary(tooltip, daySummary.owner, event.target)) hideTooltip();
    }, {capture: true, signal: tooltipEvents.signal});
    return {tooltip, daySummary, hideTooltip, tooltipEvents};
}

/** Keep timed points, segment breaks, and interval coverage from the source series. */
function overviewPoints(entry) {
    const values = [];
    for (const segment of entry.segments || [entry.points || []]) {
        if (values.length) values.push({x: segment[0][0], y: null});
        values.push(...segment.map(([x, y, priceKind]) => ({x, y, priceKind})));
    }
    if (entry.intervals) values.push(...entry.intervals.map(({start, end, value, coveredStart, coveredEnd, reserveRecovery}) => ({x: (start + end) / 2, y: value, start, end, coveredStart, coveredEnd, reserveRecovery})));
    return values;
}

/** Draw a sharp color change when the hold boundary falls between chart points. */
function calibrationHoldGradient(ctx, firstPixel, lastPixel, left, right, normalColor) {
    const gradient = ctx.createLinearGradient(firstPixel, 0, lastPixel, 0);
    if (left > 0) gradient.addColorStop(left, normalColor);
    gradient.addColorStop(left, CALIBRATION_HOLD_COLOR);
    gradient.addColorStop(right, CALIBRATION_HOLD_COLOR);
    if (right < 1) gradient.addColorStop(right, normalColor);
    return gradient;
}

/** Color the exact recorded hold, including a hold boundary inside a plotted interval. */
function calibrationHoldBorder(calibration, normalColor) {
    const end = Date.parse(calibration?.hold_until);
    const hours = calibration?.hold_hours;
    if (!Number.isFinite(end) || !Number.isFinite(hours) || hours <= 0) return undefined;
    const start = end - hours * MILLISECONDS_PER_HOUR;
    return ({chart, p0, p1}) => {
        const first = p0.raw.x, last = p1.raw.x;
        const holdStart = Math.max(first, start);
        const holdEnd = Math.min(last, end);
        if (holdStart >= holdEnd) return undefined;
        if (holdStart === first && holdEnd === last) return CALIBRATION_HOLD_COLOR;
        return calibrationHoldGradient(
            chart.ctx, p0.x, p1.x, (holdStart - first) / (last - first), (holdEnd - first) / (last - first), normalColor,
        );
    };
}

/** Convert the projected evidence and presentation settings into one Chart.js dataset. */
function overviewDataset(entry, index, id, unit) {
    const style = overviewDatasetStyle(entry, palette[index % palette.length]);
    return {
        label: entry.name,
        data: overviewPoints(entry),
        hidden: entry.defaultHidden || (id === "price-chart" && hiddenPriceSeries.has(entry.name)),
        type: entry.type || "line",
        stack: entry.stack,
        yAxisID: entry.axis || "y",
        unit: entry.unit || unit,
        tooltipGroup: entry.tooltipGroup,
        peakMonths: entry.peakMonths,
        calibration: entry.calibration,
        legendKey: entry.legendKey,
        deviceState: entry.deviceState,
        ...style,
        borderDash: entry.borderDash ?? (entry.reference ? [6, 4] : []),
        segment: {
            borderColor: calibrationHoldBorder(entry.calibration, style.borderColor),
            borderDash: ({p0}) => p0.raw.priceKind === "forecast" ? FORECAST_PRICE_DASH : undefined,
        },
        pointRadius: 0,
        pointHitRadius: 10,
        spanGaps: false,
        order: entry.axis === "soc" ? 0 : entry.stackOrder ?? 1,
    };
}

/** Styling reflects device state without changing the archived data points. */
function overviewDatasetStyle(entry, paletteColor) {
    const color = entry.color || paletteColor;
    const fill = {swatchColor: color, backgroundColor: deviceFill(color, entry.deviceState)};
    if (!entry.outlineColor) {
        return {...fill, borderColor: color, borderWidth: entry.type === "bar" ? 0 : 2, borderSkipped: undefined};
    }
    return {
        ...fill,
        borderColor: entry.outlineColor,
        borderWidth: ({raw}) => raw?.y ? {top: 1, bottom: 1} : 0,
        borderSkipped: false,
    };
}

/** Own the mouse position and readout policy for a single chart instance. */
function overviewChartInspection({id, balance, axisTime, tooltip, hideTooltip}) {
    let balanceTime = null, priceHoverTime = null;
    const batteryPlan = id === "battery-plan-chart";
    const onHover = (event, _elements, instance) => {
        if (id === "price-chart") priceHoverTime = instance.scales.x.getValueForPixel(event.x);
        if (balance) {
            const hits = instance.getElementsAtEventForMode(event, "nearest", {axis: "xy", intersect: true}, false);
            balanceTime = id !== "plan-chart" && !batteryPlan && hits.some(hit => instance.data.datasets[hit.datasetIndex].tooltipGroup === "Battery state")
                ? null : instance.scales.x.getValueForPixel(event.x);
        }
    };
    const external = (context) => {
        if (!context.tooltip.opacity && tooltip.classList.contains("chart-tooltip-linked")) return;
        hideTooltip();
        const time = balanceTime; balanceTime = null;
        if (id === "price-chart" && priceInputPlanId) {
            if (!context.tooltip.opacity) return;
            const cursorTime = priceHoverTime ?? context.tooltip.dataPoints?.[0]?.parsed.x;
            const quarter = linkedInterval ?? planningQuarterAt(cursorTime);
            if (!quarter) return;
            renderLinkedTooltip(context.chart, tooltip, quarter, context.tooltip.caretY, false);
        } else renderTooltip(context, tooltip, balance, time);
    };
    const callbacks = {
        title: (items) => !items.length ? "" : items[0].raw.start != null ? message("From {0} to {1}", axisTime(items[0].raw.start), axisTime(items[0].raw.end)) : axisTime(items[0].parsed.x),
        label: (item) => `${item.dataset.label}: ${valueText(item.parsed.y, item.dataset.unit)} ${item.dataset.unit}`,
        afterBody: items => chartTooltipNotes(items, {id, balance, axisTime, priceHoverTime})
    };
    return {onHover, readout: {enabled: false, external, callbacks}};
}

/** Keep a Battery plan touch reading until another input takes ownership. */
function batteryPlanTouchInspection(canvas, hideTooltip, signal) {
    let touchReading = false;
    const dismissOutside = (event) => {
        if (touchReading && event.target !== canvas) hideTooltip();
        touchReading = false;
    };
    document.addEventListener("pointerdown", (event) => {
        dismissOutside(event);
        touchReading = event.target === canvas && event.pointerType === "touch";
    }, {signal});
    document.addEventListener("pointermove", (event) => {
        if (touchReading && event.pointerType === "mouse") dismissOutside(event);
    }, {signal});
    return {
        id: "batteryPlanTouchInspection",
        beforeEvent(_chart, {event}) {
            if (touchReading && event.type === "mouseout") return false;
        }
    };
}

/** Install chart overlays in drawing order and dispose every listener with its owner. */
function overviewPlugins({canvas, id, calendarDates, gridSteps, islandEnd, linked, syncLegend, tooltip, tooltipEvents, hideTooltip}) {
    const plugins = [intervalWidths];
    if (id === "plan-chart" && simulationFrame) plugins.push(simulationBands(simulationFrame));
    if (id === "price-chart") plugins.push(dailyPriceExtremes);
    if (!calendarDates) plugins.push(calendarDays);
    if (gridSteps) plugins.push(gridModeStrip(gridSteps, positionDayTooltip));
    if (Number.isFinite(islandEnd)) plugins.push(islandPlanMarker(islandEnd));
    if (linked) plugins.push(linkedChartInteraction(canvas, tooltip, hideTooltip, tooltipEvents.signal));
    if (id === "battery-plan-chart") plugins.push(batteryPlanTouchInspection(canvas, hideTooltip, tooltipEvents.signal));
    plugins.push(
        {id: "deviceLegend", beforeUpdate: syncLegend},
        {id: "ownedTooltip", afterDestroy() { hideTooltip(); tooltipEvents.abort(); tooltip.remove(); }}
    );
    return plugins;
}

/** Choose calendar-day or installation-clock formatting independently of the axis layout. */
function overviewAxisTime(utcDays, calendarDates) {
    if (calendarDates) return value => dateLabel(localDate(value));
    if (utcDays) return value => dateLabel(new Date(value).toISOString().slice(0, 10));
    return value => when(value);
}

/** Use original interval ticks and the installation-local or explicit calendar labels. */
function overviewTimeAxis({id, canvas, datasets, utcDays, calendarDates, axisTime}) {
    return {type: "linear", offset: false, grid: {display: false}, display: id !== "plan-chart",
        afterBuildTicks: utcDays ? undefined : scale => buildOverviewTimeTicks(scale, canvas, datasets, calendarDates),
        ticks: {maxTicksLimit: MAX_TIME_AXIS_LABELS, maxRotation: 0, callback: value => utcDays || calendarDates ? axisTime(value) : calendarTime(value)},
        title: {display: utcDays || calendarDates, text: message("Calendar date")}};
}

/** Attach a heading only where the chart has original-plan day evidence. */
function overviewDayHeading({id, unit, series, planningLegend, tooltip, daySummary, hideTooltip}) {
    const priceOwner = id === "price-chart" && priceInputPlanId ? {
        id: priceInputPlanId, currency: unit.split("/")[0], windows: new Map(),
        start: inspectSteps[0]?.start, end: inspectSteps.at(-1)?.end
    } : null;
    if (!planningLegend && !priceOwner) return null;
    return (instance, heading, day) => {
        hideTooltip();
        chartDayHeading({tooltip, summary: daySummary, heading,
            label: message(priceOwner ? "Expected electricity costs for {0}" : "Expected energy totals for {0}", day.full),
            render: priceOwner ? button => renderPriceDay(tooltip, button, priceOwner, day)
                : button => renderPlanningDay(instance, series, tooltip, button, day)
        });
    };
}

/** Configure layout, axes and the chart's read-only input handlers. */
function overviewChartOptions({
    id, canvas, series, datasets, unit, minimum, balance, linked, hasSoc, gridSteps,
    utcDays, calendarDates, axisTime, planningLegend, onHover, readout,
    tooltip, daySummary, hideTooltip
}) {
    const onHeading = overviewDayHeading({
        id, unit, series, planningLegend, tooltip, daySummary, hideTooltip
    });
    return {
        responsive: true, maintainAspectRatio: false, animation: false, parsing: false,
        layout: {padding: {right: linked && !hasSoc ? LINKED_RIGHT_AXIS_PX : 0, bottom: gridSteps ? GRID_MODE_STRIP_HEIGHT_PX : 0}},
        interaction: {mode: "nearest", axis: "x", intersect: false},
        onHover,
        plugins: {calendarDays: {utc: utcDays, onHeading}, valueAxisHeadroom: {group: null}, legend: {display: false}, tooltip: readout},
        scales: {x: overviewTimeAxis({id, canvas, datasets, utcDays, calendarDates, axisTime}),
            ...overviewValueAxes({id, unit, minimum, balance, hasSoc, linked})},
        onClick: id === "energy-chart" ? (_event, elements) => inspectGridExchange(datasets, elements[0]) : undefined
    };
}

/**
 * Render series into canvas id, destroying its previous chart, removing its tooltip
 * and rebuilding its accessible legend. Current-price series retain their visibility.
 * Same-plan callers retain explicit checkbox choices by immutable legend group identity.
 * Points/segments are timed lines with null
 * gaps. Price points retain their published/forecast kind for interval-specific strokes.
 * Balance intervals are projected onto quarter-hour bars with explicit coverage.
 * axis: "soc" uses the right-hand percentage axis with clearance at both limits. utcDays selects UTC date labels.
 * Calendar headings, alternating bands and midnight separators follow installation
 * time unless utcDays selects UTC. Timestamped charts reserve heading space and
 * remove their headings on destruction. Clock ticks show installation time
 * without timezone names while the headings supply the weekday and date.
 * unit names the default y unit. Minimum fixes a physical y baseline. balance stacks series
 * sharing a stack and includes zero. Rendering applies the selected planning range
 * without category-style end padding. Interval timestamps already determine bar widths.
 */
function chart(id, series, {utcDays = false, calendarDates = false, unit = "", minimum = null, balance = false, preserveVisibility = false, deferRange = false, gridSteps = null, islandEnd} = {}) {
    if (balance) series = quarterBalanceSeries(series);
    charts.get(id)?.destroy();
    const {tooltip, daySummary, hideTooltip, tooltipEvents} = createOverviewTooltip(id);
    const canvas = $(id), legend = $(`${id}-legend`);
    const linked = isLinkedChart(id);
    const hasSoc = series.some(entry => entry.axis === "soc");
    const {planningLegend, syncLegend, renderLegend} = createOverviewLegend(id, series, {preserveVisibility, signal: tooltipEvents.signal, gridSteps, legend});
    const axisTime = overviewAxisTime(utcDays, calendarDates);
    const datasets = series.map((entry, index) => overviewDataset(entry, index, id, unit));
    const {onHover, readout} = overviewChartInspection({id, balance, axisTime, tooltip, hideTooltip});
    const result = new Chart(canvas, {
        type: "line", data: {datasets: planningLegend ? [] : datasets}, plugins: overviewPlugins({canvas, id, calendarDates, gridSteps, islandEnd, linked, syncLegend, tooltip, tooltipEvents, hideTooltip}),
        options: overviewChartOptions({
            id, canvas, series, datasets, unit, minimum, balance, linked, hasSoc, gridSteps,
            utcDays, calendarDates, axisTime, planningLegend, onHover, readout,
            tooltip, daySummary, hideTooltip
        })
    });
    // Complete scenario data before the owner applies one shared range for this batch.
    if (planningLegend) {
        result.data.datasets = datasets;
        result.options.plugins.valueAxisHeadroom.group = "planning-comparison";
    }
    charts.set(id, result);
    syncChartLegends.set(result, syncLegend);
    renderLegend(result);
    if (!deferRange) applyRange();
    if (id === "price-chart") loadDailyPrices(result);
}

/** Give the standalone price preview its own coverage when no plan is linked. */
function pricePreviewBounds(currentQuarter) {
    const start = currentPriceWindow ? Math.max(currentPriceWindow.start, currentQuarter) : undefined;
    const end = currentPriceWindow ? Math.max(currentPriceWindow.end, start + QUARTER_MILLISECONDS) : undefined;
    return [start, planningHours && start != null ? start + planningHours * MILLISECONDS_PER_HOUR : end];
}

/** Use the admitted plan window or, before it exists, the original chart bar edges. */
function planChartBounds(instance, start, end) {
    const bars = instance.data.datasets.find(dataset => dataset.type === "bar")?.data;
    const fullEnd = end == null ? bars?.at(-1)?.end : Math.max(
        Math.ceil(end / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS,
        start + QUARTER_MILLISECONDS
    );
    return [
        start ?? bars?.[0]?.start,
        planningHours && start != null ? start + planningHours * MILLISECONDS_PER_HOUR : fullEnd
    ];
}

/**
 * Set shared axes without changing frozen data: the latest plan starts at the
 * current quarter, including after its last interval. Historical advice starts at its original containing quarter.
 * Partial bars keep their actual timestamps. End after the selected hours or at the
 * original last endpoint for full horizon. All labels fall on quarter boundaries.
 * Savings and realization charts keep their independent date ranges.
 */
function applyRange() {
    if (simulationFrame) {
        refreshPlanningChartVisibility(LINKED_CHART_IDS.map(id => charts.get(id)));
        return;
    }
    const range = visiblePlanningRange();
    updatePlanningChartWindows(range);
    showChartRangeCosts(range);
}

/** Return the selected plan's display bounds and the current quarter for independent price previews. */
function visiblePlanningRange() {
    const first = inspectSteps[0]?.start, end = inspectSteps.at(-1)?.end;
    const now = Date.now();
    const currentQuarter = Math.floor(now / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS;
    return {start: planningRangeStart(first, now, currentQuarter), end, currentQuarter};
}

/** Start an active plan at the current quarter and a retained or future plan at its original quarter. */
function planningRangeStart(first, now, currentQuarter) {
    if (first == null) return undefined;
    if (!pinnedOriginalPlan && $("plan-version").selectedIndex === 0 && first <= now) return currentQuarter;
    return Math.floor(first / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS;
}

/** Set all chart windows and visible series before recomputing shared comparison scales. */
function updatePlanningChartWindows({start, end, currentQuarter}) {
    for (const [id, instance] of charts) {
        const [minimum, maximum] = id === "price-chart" && !priceInputPlanId
            ? pricePreviewBounds(currentQuarter)
            : planChartBounds(instance, start, end);
        instance.options.scales.x.min = minimum;
        instance.options.scales.x.max = maximum;
    }
    // Set all windows and rounding visibility before computing the shared comparison axes.
    refreshPlanningChartVisibility([...charts.values()]);
}

function refreshPlanningChartVisibility(instances) {
    for (const instance of instances) syncChartLegends.get(instance)?.(instance);
    updateCharts(instances);
}

/** Give valuation the existing selected time window after chart geometry is current. */
function showChartRangeCosts({start, end}) {
    if (start == null || end == null) return;
    const right = planningHours
        ? start + planningHours * MILLISECONDS_PER_HOUR
        : Math.max(end, start + QUARTER_MILLISECONDS);
    periodCosts.showPeriod(start, right);
}
/** Use the same labelled facts as the original-plan evidence, without parsing command prose. */
function intervalCard(title, rows, group) {
    return {title, localized: true, facts: rows.map(([label, value, unit = ""]) => ({label, value, unit})), observations: [], ...(group ? {group} : {})};
}
/** Present archived interval values and group technical evidence by inverter identity. */
function renderIntervalValues(step, evidence) {
    const parent = $("inspect-values");
    if (!step) { parent.textContent = message("No planned intervals available."); return; }
    let values = parent.querySelector("#interval-evidence");
    if (!values) {
        parent.replaceChildren();
        const period = document.createElement("p");
        values = document.createElement("div");
        period.className = "interval-values-period";
        values.id = "interval-evidence"; values.className = "evidence-grid"; values.setAttribute("aria-label", message("Selected interval evidence"));
        parent.append(period, values);
    }
    const period = parent.querySelector(".interval-values-period");
    period.hidden = Boolean(evidence); period.textContent = message("From {0} to {1}", when(step.start), when(step.end));
    const cards = evidence?.cards?.length ? [...evidence.cards, ...step.applianceValues] : step.values;
    evidenceCards(values, [...cards, ...step.balances, ...step.batteryFlowValues]);
}

/** Explain exact interval advice with keyboard/touch access independent of canvas tooltips. */
function inspect() {
    const step = inspectSteps[Number($("inspect-time").value)];
    const evidence = planEvidence?.intervals?.find((interval) => Date.parse(interval.start) === step?.start);
    renderIntervalValues(step, evidence);
    $("evidence-time").textContent = evidence ? message("From {0} to {1}: {2} minutes: Energy quantities apply to this interval. Prices are rates per kWh.", when(evidence.start), when(evidence.end), number((Date.parse(evidence.end) - Date.parse(evidence.start)) / MILLISECONDS_PER_MINUTE)) : "";
    $("evidence-issue").textContent = message(evidence?.issue || planEvidence?.issue || "") || (!planEvidence ? $("plan-evidence-status").textContent : !evidence ? message("Original interval evidence is unavailable.") : "");
}
/** Keep view labels and same-origin workspace navigation in sync. */
function renderOverviewNavigation(selected) {
    const title = selected === "savings" ? "Savings" : "Planning";
    $("page-title").textContent = message(title);
    $("page-icon").src = base + `setup/icons/${selected}.svg`;
    document.title = `Open Energy Planner: ${message(title)}`;
    for (const name of ["planning", "savings"]) {
        $(`${name}-view`).hidden = name !== selected;
        document.querySelector(`[data-view="${name}"]`).setAttribute("aria-current", name === selected ? "page" : "false");
    }
    notifyWorkspaceNavigation();
}

/** Synchronize navigation only with the same-origin workspace that owns this frame. */
function notifyWorkspaceNavigation() {
    if (parent === window) return;
    let host;
    try {
        host = parent.document.getElementById("workspace-content");
    } catch (error) {
        if (error.name === "SecurityError") return;
        throw error;
    }
    if (host?.contentWindow === window) host.dispatchEvent(new Event("oep-view-change"));
}

/** Re-read the same visible plan when Home Assistant source names changed. */
function needsSourceNameRefresh() {
    return renderedPlanId && renderedPlanId === $("plan-version").value
        && planSourceNamesGeneration !== sourceNamesGeneration;
}

/** Reconcile the selected view without discarding its existing result. */
function refreshVisibleOverview(selected) {
    if (!overviewSessionReady || (!overviewIngress && !token)) return;
    if (selected === "savings") savings();
    else if (needsSourceNameRefresh()) showPlan();
    else if (!planRefreshEnabled && !pinnedOriginalPlan) load();
}

/** Switch focused functional pages. Keep forms, selected versions and chart data in memory. */
function view() {
    const selected = location.hash === "#savings" ? "savings" : "planning";
    renderOverviewNavigation(selected);
    if (selected === "savings") setPublicationFailures(0);
    for (const instance of charts.values()) instance.resize();
    for (const tooltip of document.querySelectorAll(".chart-tooltip")) tooltip.hidden = true;
    refreshVisibleOverview(selected);
}
window.addEventListener("hashchange", view);
$("inspect-time").addEventListener("input", inspect);
/** Keep the selected range and its controls aligned before rendering or opening original advice. */
function selectPlanningRange(hours) {
    planningHours = hours;
    for (const button of document.querySelectorAll("[data-hours]")) button.setAttribute("aria-pressed", String(Number(button.dataset.hours) === hours));
}
for (const button of document.querySelectorAll("[data-hours]")) button.addEventListener("click", () => {
    selectPlanningRange(Number(button.dataset.hours));
    applyRange();
});
view();
/** Draw the selected plan's battery chart once the disclosure is open and measurable. */
function drawBatteryPlan(deferRange = false) {
    if (!batteryPlanPanel.open || !pendingBatterySeries) return;
    chart("battery-plan-chart", pendingBatterySeries, {unit: "kW", balance: true, preserveVisibility: true, deferRange});
    pendingBatterySeries = null;
}

/** Remove figures and legend choices before showing a different plan or a plan without batteries. */
function clearBatteryPlan() {
    pendingBatterySeries = null;
    batteryPlanPanel.hidden = true;
    batteryPlanPanel.open = false;
    charts.get("battery-plan-chart")?.destroy();
    charts.delete("battery-plan-chart");
    $("battery-plan-chart-legend").replaceChildren();
}

$("battery-plan-chart").addEventListener("click", event => {
    const instance = charts.get("battery-plan-chart");
    if (!instance) return;
    const pixel = event.clientX - instance.canvas.getBoundingClientRect().left;
    if (pixel >= instance.chartArea.left && pixel <= instance.chartArea.right) {
        batterySimulation.select(instance.scales.x.getValueForPixel(pixel));
    }
});

batteryPlanPanel.addEventListener("toggle", () => {
    if (batteryPlanPanel.open) drawBatteryPlan();
    else {
        const tooltip = $("battery-plan-chart-tooltip");
        if (tooltip) tooltip.hidden = true;
    }
});

for (const {title, routes} of BATTERY_FLOW_GROUPS) {
    const key = document.createElement("div"), heading = document.createElement("strong");
    heading.textContent = message(title);
    key.append(heading);
    for (const [, label, color] of routes) {
        const item = document.createElement("span"), swatch = document.createElement("i");
        swatch.className = "series-swatch";
        swatch.style.backgroundColor = color;
        swatch.setAttribute("aria-hidden", "true");
        item.append(swatch, document.createTextNode(label));
        key.append(item);
    }
    $("battery-flow-key").append(key);
}

/** Clear supplementary values as soon as a different original plan is displayed. */
function clearPlanComparisons() {
    evidenceRequest = null;
    simulationReadPending = false;
    periodCosts.replacePlan(null);
    for (const chartId of ["reference-chart", "self-consumption-chart"]) {
        chart(chartId, [], {unit: "kW", balance: true, deferRange: true});
        $(chartId).closest(".chart-wrap").hidden = true;
    }
    $("reference-issue").textContent = $("self-consumption-issue").textContent = "";
    periodCosts.render(null, null, "", message("Loading simulations and expected costs…"));
    $("expected-benefit").textContent = message("Loading simulation comparisons…");
    planEvidence = null;
    $("evidence-period").textContent = "";
    $("plan-evidence-status").textContent = message("Open this panel to load original plan evidence.");
    evidenceCards($("plan-evidence"), []);
}
/** Admit only the shared read that still belongs to the charted original. */
function ownsEvidenceRead(pending, id) {
    return evidenceRequest === pending && id === renderedPlanId;
}

/** Display evidence admitted for the selected original while retaining the inspected interval. */
function renderOriginalEvidence(evidence) {
    planEvidence = evidence;
    $("evidence-period").textContent = planEvidence?.period ? message("From {0} to {1}: {2} hours: All totals below cover this whole period.", when(planEvidence.period.start), when(planEvidence.period.end), number(planEvidence.period.duration_h)) : "";
    $("plan-evidence-status").textContent = message(planEvidence?.issue || "");
    evidenceCards($("plan-evidence"), planEvidence?.summary || []);
    inspect();
}

/** Render only an admitted evidence response for the still-visible original. */
function acceptOriginalEvidence(data, pending, id) {
    if (!ownsEvidenceRead(pending, id)) return;
    requirePlanIdentity(data.plan_id, id);
    renderOriginalEvidence(data.evidence);
}

/** Leave the current plan usable and make a failed disclosure read retryable. */
function showOriginalEvidenceFailure(pending, id) {
    if (!ownsEvidenceRead(pending, id)) return;
    planEvidence = null;
    const text = message("Original plan evidence is unavailable. Close and reopen this panel to retry.");
    $("plan-evidence-status").textContent = $("evidence-issue").textContent = text;
}

/**
 * Load evidence for an open disclosure, sharing completion through rendering and recovery.
 * Callers joining a pending read await the same lifecycle without issuing another fetch.
 */
function loadPlanEvidence() {
    if (evidenceRequest) return evidenceRequest;
    if (!$("plan-evidence-panel").open || !renderedPlanId || planEvidence) return Promise.resolve();
    const id = renderedPlanId;
    $("plan-evidence-status").textContent = message("Loading original plan evidence…");
    $("evidence-issue").textContent = message("Loading original plan evidence…");
    const pending = api(`v1/plans/${encodeURIComponent(id)}/comparison?view=evidence`)
        .then(data => acceptOriginalEvidence(data, pending, id))
        .catch(() => showOriginalEvidenceFailure(pending, id))
        .finally(() => {
            // A newer selection owns its separate evidence read.
            if (evidenceRequest === pending) evidenceRequest = null;
        });
    evidenceRequest = pending;
    return pending;
}
$("plan-evidence-panel").addEventListener("toggle", loadPlanEvidence);
$("interval-evidence-panel").addEventListener("toggle", loadPlanEvidence);
/** Plot one reference's signed net grid power over the original interval width. */
function appendReferenceExchange(points, interval, duration, start, end) {
    if (!interval) return;
    const power = (interval.import_kwh - interval.export_kwh) / duration * 1000;
    points.push([start, power], [end, power]);
}

/** Project original grid flows and optional references using the already rendered interval boundaries. */
function gridExchangeSeries(plan, comparison = null, baseline = null) {
    const intervals = plan.input_snapshot?.problem?.intervals || [];
    const ems = [], reference = [], bareReference = [];
    intervals.forEach((step, index) => {
        const flow = plan.expected_flows?.[index] || {}, ref = comparison?.reference?.[index], bare = baseline?.reference?.[index];
        const start = inspectSteps[index].start, end = inspectSteps[index].end;
        const {imported, exported} = intervalGridTotals(flow);
        const power = imported != null && exported != null ? (imported - exported) / step.duration_h * 1000 : null;
        ems.push([start, power], [end, power]);
        appendReferenceExchange(reference, ref, step.duration_h, start, end);
        appendReferenceExchange(bareReference, bare, step.duration_h, start, end);
    });
    const series = [{name: $("optimizer-heading").textContent, legendId: "optimizer", points: ems}];
    if (reference.length) series.push({name: $("self-consumption-heading").textContent, legendId: "self-consumption", points: reference, color: palette[2]});
    if (bareReference.length) series.push({name: $("reference-heading").textContent, legendId: "without-battery", points: bareReference, color: palette[1]});
    renderMonthlyPeakDetails(plan.monthly_peaks || []);
    const peak = monthlyPeakSeries(plan.monthly_peaks);
    if (peak) series.push(peak);
    return series;
}

/** Draw the conditional peak ceiling as a step line across the original forecast. */
function monthlyPeakSeries(months) {
    if (!months?.length || !inspectSteps.length) return null;
    const points = [], end = inspectSteps.at(-1).end, start = inspectSteps[0].start;
    for (const month of months) for (const [at, kw] of month.limit_changes) {
        const time = Math.max(start, Date.parse(at));
        if (points.length) points.push([time, points.at(-1)[1]]);
        points.push([time, kw * 1000]);
    }
    points.push([end, points.at(-1)[1]]);
    return {name: message("Monthly peak limit"), legendId: "monthly-peak", points,
        color: "#99530c", borderDash: [6, 4], peakMonths: months};
}

/** Explain the applicable month and distinguish the expected peak from measured evidence. */
function monthlyPeakTooltip(items) {
    const {chart: instance, parsed: {x: time}} = items[0];
    const threshold = instance.data.datasets.find((dataset, index) => dataset.peakMonths && instance.isDatasetVisible(index));
    if (!threshold) return [];
    const row = threshold.peakMonths.findLast(month => Date.parse(month.limit_changes[0][0]) <= time);
    return row ? monthlyPeakLabels(row) : [];
}

/** Keep the chart tooltip and its accessible text presentation consistent. */
function monthlyPeakLabels(row) {
    const kw = value => value == null ? message("Unavailable") : number(value) + " kW";
    return [
        message("Peak target") + ": " + kw(row.target_kw),
        message("Measured peak") + ": " + kw(row.measured_kw),
        message("Planned peak") + ": " + kw(row.planned_kw),
        ...monthlyPeakExplanations(row),
    ];
}

/** Present the available months as readable text inside the grid exchange chart. */
function renderMonthlyPeakDetails(months) {
    const details = $("monthly-peak-details");
    details.hidden = !months.length;
    const elements = months.map(row => {
        const description = document.createElement("p");
        const month = when(row.month + "-01T00:00:00Z", {month: "long", year: "numeric"}, "UTC");
        description.textContent = [month, ...monthlyPeakLabels(row)].join(": ");
        return description;
    });
    $("monthly-peak-detail-values").replaceChildren(...elements);
}

/** Explain which measured or planned condition changed the monthly limit. */
function monthlyPeakExplanations(row) {
    const descriptions = [
        [row.effective_kw > row.target_kw, "This month already has a higher measured peak. Planning can use that headroom."],
        [row.partial_quarter, "The planned peak for the current quarter uses its remaining time."],
        [row.exceeds_target && row.ev_sessions.length, "The planned peak exceeds the limit while EV charging is scheduled. Review the departure time and charge target."],
        [row.exceeds_target && !row.ev_sessions.length, "The planned peak exceeds the limit after meeting device needs and connection limits."],
    ];
    return descriptions.filter(([visible]) => visible).map(([, text]) => message(text));
}

/** Display each independently supplied reference chart and its original issue together. */
function renderComparisonCharts({withoutBattery, selfConsumption}, plan, samePlan) {
    for (const [chartId, entry, issueId] of [["reference-chart", withoutBattery, "reference-issue"], ["self-consumption-chart", selfConsumption, "self-consumption-issue"]]) {
        const balance = entry?.chart ? energyBalances(entry.chart, new Map(Object.entries(plan.comparison_names || {})))[0] : null;
        $(chartId).closest(".chart-wrap").hidden = !balance;
        chart(chartId, balance?.series || [], {unit: "kW", balance: true, preserveVisibility: samePlan, deferRange: true});
        $(issueId).textContent = message(entry?.issue || "") || (balance?.missing ? message("{0} interval(s) have incomplete physical evidence.", balance.missing) : "");
    }
}

/** Keep comparison warnings independent of the date and chart visibility controls. */
function comparisonMessage(data, comparison) {
    const messages = [];
    if (data.valuation) messages.push(message("Contract updated. Self-consumption costs were repriced without re-optimization."));
    if (data.valuation_status?.issue) messages.push(message("Repricing unavailable: {0}.", message(data.valuation_status.issue)));
    if (comparison?.reference_start?.status === "provisional_common_start") messages.push(message("Self-consumption reference initialization is provisional."));
    if (comparison?.reference_start?.estimated) messages.push(message("Self-consumption reference start is estimated."));
    return messages.join(" ").trim();
}

/** Retain the original comparison coverage for subsequent financial window reads. */
function originalComparisonPeriod(plan) {
    return inspectSteps.length ? {
        start: new Date(inspectSteps[0].start).toISOString(),
        end: new Date(inspectSteps.at(-1).end).toISOString(),
        duration_h: (plan.input_snapshot?.problem?.intervals || []).reduce((total, interval) => total + interval.duration_h, 0)
    } : null;
}

/** Add same-plan simulations and server-owned costs without rebuilding the user's plan charts. */
function renderPlanComparisons(data, plan, {deferRange = false} = {}) {
    const id = plan.plan_id, currency = plan.currency || "";
    const samePlan = renderedPlanId === id;
    const comparison = data.comparison || data.scenarios?.self_consumption?.comparison;
    const confirmedProjection = periodCosts.plan?.projection === data;
    const withoutBattery = data.scenarios?.without_battery;
    const selfConsumption = data.scenarios?.self_consumption;
    if (!confirmedProjection) renderComparisonCharts({withoutBattery, selfConsumption}, plan, samePlan);
    const baseline = withoutBattery?.comparison;
    const period = originalComparisonPeriod(plan);
    $("expected-benefit").textContent = comparisonMessage(data, comparison);
    if (!confirmedProjection) {
        chart("energy-chart", gridExchangeSeries(plan, comparison, baseline), {unit: "W", preserveVisibility: samePlan, deferRange: true});
        periodCosts.replacePlan({id, currency, projection: data, scenarios: data.scenarios, period, start: inspectSteps[0]?.start, end: inspectSteps.at(-1)?.end, windows: new Map()});
    }
    inspect(); if (!deferRange) applyRange();
}

/** Read compiled bonus rates only for intervals covered by the archived tariff evidence. */
function compiledExportRateWithBonus({plan, bonusRules, index, start, end, sellPrice}) {
    // Frozen compiled rates already include rule/window eligibility. Intentionally ignore quota.
    const rates = bonusRules.map(rule => rule.rates?.[index]);
    const tariffs = plan.input_snapshot?.tariff_evidence || [];
    const covered = !tariffs.length || tariffs.some(tariff => Date.parse(tariff.start) <= start && Date.parse(tariff.end) >= end);
    const known = covered && Number.isFinite(sellPrice) && rates.every(rate => Number.isFinite(rate) && rate >= 0);
    return known ? sellPrice + rates.reduce((sum, rate) => sum + rate, 0) : null;
}

/** Preserve frozen base and bonus-inclusive rates as distinct interval values. */
function intervalContractRates({plan, bonusRules, index, start, end, prices, tariff, bonusSell}) {
    let exportWithBonus = null;
    if (bonusRules.length) {
        exportWithBonus = compiledExportRateWithBonus({plan, bonusRules, index, start, end, sellPrice: prices.sell_price});
        bonusSell.push([start, exportWithBonus, tariff?.price_kind], [end, exportWithBonus, tariff?.price_kind]);
    }
    const buyRate = tariff ? tariff.buy_price : prices.buy_price;
    const sellRate = tariff ? tariff.sell_price : prices.sell_price;
    return {spotRate: tariff?.market_price, buyRate, sellRate, exportWithBonus};
}

/** Clear only chart data owned by the prior plan; a running standalone preview can stay. */
function clearSelectedPlanCharts(clearPrices) {
    batterySimulation.setPlan(null);
    for (const chartId of ["plan-chart", "reference-chart", "self-consumption-chart", "energy-chart", "forecast-chart", "price-chart"]) {
        if (chartId === "price-chart" && !clearPrices) continue;
        if (charts.has(chartId)) chart(chartId, [], {deferRange: true});
    }
}

/** Show pending or empty comparison and evidence state until the selected original arrives. */
function resetSelectedPlanDetails(id) {
    $("reference-issue").textContent = $("self-consumption-issue").textContent = "";
    for (const caption of document.querySelectorAll(".scenario-period")) caption.textContent = message(id ? "Loading original plan comparison…" : "No plan selected.");
    periodCosts.clearTotals();
    renderIslandPlanWindow($("island-plan-window"), null);
    $("expected-benefit").textContent = "";
    planEvidence = null;
    $("inspect-time").disabled = true;
    $("inspect-values").textContent = message(id ? "Loading original interval values…" : "No plan selected.");
    $("evidence-period").textContent = ""; $("plan-evidence-status").textContent = message(id ? "Loading original whole-plan evidence…" : "No plan selected.");
    evidenceCards($("plan-evidence"), []);
    $("evidence-time").textContent = ""; $("evidence-issue").textContent = message(id ? "Loading original plan evidence…" : "No plan selected.");
}

/** Clear display state before reading a different plan or the live price preview. */
function resetPlanSelection(id) {
    periodCosts.replacePlan(null);
    const clearPrices = Boolean(id || priceInputPlanId);
    if (clearPrices) {
        priceInputPlanId = currentPriceWindow = null;
        priceRequest++;
        $("current-price-status").textContent = message(id ? "Loading selected plan prices…" : "Loading current price preview…");
        $("price-chart").closest(".chart-wrap").hidden = true;
    }
    renderedPlanId = null;
    planReadPending = false;
    simulationReadPending = false;
    $("overview-status").textContent = id ? message("Loading selected plan…") : CONNECTED_MESSAGE;
    $("plan-description").textContent = message(id ? "Loading selected plan…" : "No plan selected.");
    inspectSteps = [];
    planningQuarters = new Map();
    clearLinkedInspection();
    clearBatteryPlan();
    clearSelectedPlanCharts(clearPrices);
    renderMonthlyPeakDetails([]);
    resetSelectedPlanDetails(id);
}

/** Preserve the loaded original and any previous comparison during a failed supplement. */
function showSimulationReadFailure() {
    simulationReadPending = true;
    const text = message(periodCosts.plan ? "Simulation update is unavailable. Showing the previously loaded comparisons. Use Refresh overview to retry." : "Simulations are unavailable. Use Refresh overview to retry.");
    $("overview-status").textContent = message("Plan loaded. {0}", text);
    for (const caption of document.querySelectorAll(".scenario-period")) caption.textContent = text;
}

/** Settle evidence opened before or during this plan's simulation read. */
async function settlePlanEvidence(evidenceRead, request, simulationsLoaded) {
    if (request === selectionRequest && simulationsLoaded && evidenceRequest) {
        $("overview-status").textContent = message("Plan loaded. Loading original plan evidence…");
    }
    await evidenceRead;
    // A disclosure can start its shared read while the simulations are still loading.
    if (request !== selectionRequest) return;
    await evidenceRequest;
    if (request === selectionRequest && simulationsLoaded) {
        $("overview-status").textContent = CONNECTED_MESSAGE;
    }
}

/** Settle independently loaded simulations and evidence for the still-selected plan. */
async function finishPlanSupplements(simulationRead, plan, id, request) {
    const evidenceRead = loadPlanEvidence();
    let simulationsLoaded = false;
    try {
        const result = await simulationRead;
        if (result.error) throw result.error;
        const supplementary = result.value;
        if (request !== selectionRequest) return false;
        requirePlanIdentity(supplementary.plan_id, id);
        renderPlanComparisons(supplementary, plan);
        simulationReadPending = false;
        simulationsLoaded = true;
        return true;
    } catch {
        if (request !== selectionRequest) return false;
        showSimulationReadFailure();
        return true;
    } finally {
        await settlePlanEvidence(evidenceRead, request, simulationsLoaded);
    }
}

/** Keep a gap between separately covered native intervals and retain publication provenance. */
function appendNativeRate(points, start, end, value, kind) {
    const previousEnd = points.at(-1)?.[0];
    if (previousEnd != null && start > previousEnd) points.push([previousEnd, null], [start, null]);
    const price = typeof value === "number" ? value : null;
    points.push([start, price, kind], [end, price, kind]);
}

/** Replace interval prices with their original native rates and explicit gaps when available. */
function applyIntervalTariffEvidence(plan, {spot, buy, sell}) {
    const tariffEvidence = plan.input_snapshot?.tariff_evidence || [];
    if (!tariffEvidence.length) return;
    buy.length = 0; sell.length = 0;
    for (const tariff of tariffEvidence) {
        const start = Date.parse(tariff.start), end = Date.parse(tariff.end);
        if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;
        appendNativeRate(spot, start, end, tariff.market_price, tariff.price_kind);
        appendNativeRate(buy, start, end, tariff.buy_price, tariff.price_kind);
        appendNativeRate(sell, start, end, tariff.sell_price, tariff.price_kind);
    }
}

/** Use recorded grid totals or both recorded directional flows. */
function intervalGridTotals(flow) {
    const imported = flow.grid_import ?? (flow.grid_to_load != null && flow.grid_to_battery != null ? flow.grid_to_load + flow.grid_to_battery : null);
    const exported = flow.grid_export ?? (flow.pv_to_grid != null && flow.battery_to_grid != null ? flow.pv_to_grid + flow.battery_to_grid : null);
    return {imported, exported};
}

/** Add solar control inspector cards in their declared order. */
function appendIntervalSolarEvidence(plan, step, command, inverterGroups, deviceValues) {
    for (const [index, [source]] of (step.pv_sources || []).entries()) {
        const enabled = command?.devices?.[source]?.enabled;
        const name = plan.comparison_names?.[source] || message("Solar {0}", index + 1);
        const production = message(enabled === false ? "Curtailment requested" : enabled === true ? "Production allowed" : "Fixed production");
        const inverter = plan.input_snapshot?.problem?.pv_sources?.find((unit) => unit.source_id === source)?.inverter_id;
        deviceValues.push(intervalCard(name, [[message("Solar production"), production]], inverterGroups.get(inverter)));
    }
}

/** Add battery commands, stored energy, and attributed routes for one inspected interval. */
function appendIntervalBatteryEvidence({plan, flow, command, intervalIndex, batteryLabels, identities, inverterGroups}, {deviceValues, batteryFlowValues}) {
    for (const [index, battery] of (flow.batteries || []).entries()) {
        const name = batteryLabels.get(battery.device_id) || message("Battery {0}", index + 1);
        const target = command?.devices?.[battery.device_id];
        const text = target?.mode === "follow_grid_target" ? message("Zero on the meter (local regulation)") : target?.power_w != null ? message("{0} W fixed power (+ discharge)", Math.round(target.power_w)) : message("No command");
        const inverter = identities.find((unit) => unit.device_id === battery.device_id)?.inverter_id;
        const group = inverterGroups.get(inverter);
        deviceValues.push(intervalCard(name, [[message("Control"), text], [message("Stored energy"), battery.end_kwh, "kWh"]], group));
        const attribution = plan.battery_flow_attribution?.[intervalIndex]?.[battery.device_id];
        for (const {key, title, routes} of BATTERY_FLOW_GROUPS) {
            const values = batteryRouteValues(battery, attribution, key);
            const facts = routes.filter(([route]) => values?.[route] >= BATTERY_FLOW_DISPLAY_MIN)
                .map(([route, label]) => [label, values[route], "kWh"]);
            if (facts.length) batteryFlowValues.push(intervalCard(`${name}: ${title}`, facts, group));
        }
    }
}

/** Update labels for the original plan and retain a matching comparison. */
function renderOriginalPlanHeader(plan, id) {
    const samePlan = renderedPlanId === id;
    renderIslandPlanWindow($("island-plan-window"), plan);
    if (!samePlan) clearPlanComparisons();
    const selectedOption = [...$("plan-version").options].find(option => option.value === id);
    if (selectedOption) selectedOption.textContent = planName(plan);
    $("inspect-time").disabled = false;
    const currency = plan.currency || "";
    $("reference-description").textContent = message(plan.reference_policy === "unoptimized-loads-v1"
        ? "Without battery or price-based load shifting. Both references charge vehicles as soon as permitted, start ready cycles and maintain heating targets within physical limits."
        : "Archived comparison: Without battery storage, retaining the original EV and heating schedule. Ready appliance cycles start at their earliest allowed time.");
    $("plan-description").textContent = "";
    if (plan.consumption_objective) {
        const objective = plan.consumption_objective;
        $("plan-description").textContent = message("Primary objective: {0} kWh grid import + {1} kWh hypothetical stock replacement = {2} kWh: Replacement is an end-of-horizon correction, not measured consumption or a charging command.", number(objective.grid_import_kwh), number(objective.terminal_replacement_kwh), number(objective.corrected_import_kwh));
    }
    return {samePlan, currency};
}

/** Name archived batteries without merging devices that share a display name. */
function originalBatteryLabels(plan) {
    const batteryLabels = new Map();
    const identities = plan.input_snapshot?.problem?.batteries || plan.expected_flows?.[0]?.batteries || [];
    const names = identities.map((battery, index) => plan.comparison_names?.[battery.device_id] || message("Battery {0}", index + 1));
    identities.forEach((battery, index) => {
        // Names are presentation, not identity. Only duplicate names need a readable ordinal.
        const label = names.filter((name) => name === names[index]).length > 1 ? `${names[index]}: ${index + 1}` : names[index];
        batteryLabels.set(battery.device_id, label);
    });
    return {batteryLabels, identities};
}

/** Project original tariff and forecast traces using recorded interval boundaries. */
function appendOriginalIntervalPrices(plan, step, index, command, {intervals, bonusRules, points}) {
    const {buy, sell, bonusSell, demandForecast, solarForecast} = points;
    const time = new Date(step.start).getTime();
    // Use the recorded boundary. Rebuilding microsecond durations can exceed Date's millisecond endpoint.
    const boundary = intervals[index + 1]?.start ?? command?.end;
    const end = boundary ? Date.parse(boundary) : Math.floor(time + step.duration_h * 3600000);
    const prices = plan.input_snapshot?.problem?.intervals?.[index] || step;
    const tariff = plan.input_snapshot?.tariff_evidence?.find((t) => Date.parse(t.start) <= time && Date.parse(t.end) > time);
    const add = (list, value, priceKind) => { if (value != null) list.push([time, value, priceKind], [end, value, priceKind]); };
    add(buy, prices.buy_price, tariff?.price_kind); add(sell, prices.sell_price, tariff?.price_kind);
    const rates = intervalContractRates({plan, bonusRules, index, start: time, end, prices, tariff, bonusSell});
    const originalDemand = householdForecastEnergy(plan, prices);
    add(demandForecast, prices.duration_h > 0 && originalDemand != null ? originalDemand / prices.duration_h : null);
    add(solarForecast, prices.duration_h > 0 && typeof prices.pv_kwh === "number" ? prices.pv_kwh / prices.duration_h : null);
    return {time, end, prices, tariff, rates};
}

/** Include the frozen cycle quantities associated with this specific archived interval. */
function originalApplianceValues(plan, index) {
    const applianceValues = [];
    for (const task of plan.appliance_schedule || []) {
        const energy = task.interval_kwh[index];
        if (energy > 0) {
            const name = plan.comparison_names?.[task.entity_id] || message("Appliance");
            applianceValues.push(intervalCard(name, [[message("Planned energy"), energy, "kWh"], [message("Cycle starts"), when(task.start)], [message("Cycle ends"), when(task.end)]]));
        }
    }
    return applianceValues;
}

/** Associate ERE timing and conditional prices with participating charging in the frozen plan. */
function intervalEreEvidence(plan, flow, {time, end, index, rates, currency}) {
    const period = plan.ere?.periods?.find(row => Date.parse(row.start) <= time && end <= Date.parse(row.end));
    const charging = (flow.ev || []).filter(row => row.ac_kwh > 0 && period?.sessions?.includes(row.session_id));
    if (!charging.length) return {};
    return {
        ereNotes: intervalEreNotes(plan.ere, charging),
        erePrice: currency === "EUR" ? intervalErePrice(plan.ere.interval_credits?.[index], rates.buyRate) : null,
    };
}

/** Express the server's allocated ERE estimate per participating EV kWh. */
function intervalErePrice(credit, importRate) {
    if (!credit || !Number.isFinite(importRate)) return null;
    const {charging_kwh: chargingKwh, estimated_income: income} = credit;
    if (!(chargingKwh > 0) || !Number.isFinite(income)) return null;
    return {importRate, creditRate: income / chargingKwh, chargingKwh};
}

/** Describe the booked period's plan comparison only for participating EV charging. */
function intervalEreNotes(ere, charging) {
    const timing = ere.timing || {};
    const descriptions = {
        changed: message("ERE changed the charging time compared with the tariff-only plan."),
        same: message("The tariff-only comparison used the same charging time."),
        unconfirmed: message(ere.expected_income > 0
            ? "ERE was included. Its effect on charging time could not be established."
            : "No additional ERE compensation is estimated for this plan."),
    };
    return charging.map(row => descriptions[timing[row.session_id] || "unconfirmed"]);
}

/** Keep every archived interval in the inspector even when its physical evidence is missing. */
function originalIntervalEvidence(plan, step, index, context) {
    const {currency, batteryLabels, identities, inverterGroups} = context;
    // Keep every declared interval in the inspector. Absent evidence must not shift later values.
    const flow = plan.expected_flows?.[index] || {};
    const {imported, exported} = intervalGridTotals(flow);
    const command = plan.steps.find((entry) => new Date(entry.start) <= new Date(step.start) && new Date(entry.end) > new Date(step.start));
    const {time, end, prices, tariff, rates} = appendOriginalIntervalPrices(plan, step, index, command, context);
    const deviceValues = [], batteryFlowValues = [];
    const applianceValues = originalApplianceValues(plan, index);
    appendIntervalBatteryEvidence(
        {plan, flow, command, intervalIndex: index, batteryLabels, identities, inverterGroups},
        {deviceValues, batteryFlowValues}
    );
    appendIntervalSolarEvidence(plan, step, command, inverterGroups, deviceValues);
    return {start: time, end,
        gridControlMode: command?.grid_control_mode,
        gridDirection: recordedGridDirection(command),
        gridImport: imported, gridExport: exported, currency,
        ...intervalEreEvidence(plan, flow, {time, end, index, rates, currency}),
        ...rates,
        values: [
            intervalCard(message("Energy flows"), [[message("Grid import"), imported, "kWh"], [message("Grid export"), exported, "kWh"], [message("Household demand: AC"), step.load_kwh, "kWh"], [message("Available solar: DC"), step.pv_kwh, "kWh"]]),
            intervalCard(message("Electricity rates"), [
                [message("Import"), prices.buy_price, `${currency}/kWh`],
                [message("Export"), prices.sell_price, `${currency}/kWh`],
                [message("Market price evidence"), tariff ? message(optionLabel(tariff.price_kind || "unknown")) : null],
                [message("Native resolution"), tariff?.native_resolution_minutes, message("minutes")],
            ]),
            ...applianceValues, ...deviceValues
        ],
        applianceValues, batteryFlowValues,
        balances: []};
}

/** Attach local physical flows without repeating the installation chart or battery SoC. */
function attachOriginalBalanceCards(intervals, balances, inverterGroups) {
    for (const group of balances) {
        const inverter = inverterGroups.get(group.id);
        intervals.forEach((step, index) => {
            const recorded = group.series.filter(series => series.type === "bar")
                .map(series => [series.name, series.intervals[index]?.value, "kW"]);
            const facts = recorded.filter(([, value]) => Number.isFinite(value) && Math.abs(value) >= BATTERY_FLOW_DISPLAY_MIN);
            if (recorded.every(([, value]) => value == null)) facts.push([message("Physical evidence"), null]);
            if (facts.length) step.balances.push(intervalCard(message("AC/DC flows and losses"), facts, inverter));
        });
    }
}

/**
 * Prepare each frozen interval's inspector evidence, series, and physical balance.
 * Reset the interval inspector and clear linked chart selection before building the new evidence.
 */
function prepareOriginalPlanEvidence(plan, currency) {
    const buy = [], sell = [], spot = [], bonusSell = [], demandForecast = [], solarForecast = [];
    const bonusRules = plan.input_snapshot?.problem?.export_bonuses || [];
    const {batteryLabels, identities} = originalBatteryLabels(plan);
    inspectSteps = [];
    planningQuarters = new Map();
    clearLinkedInspection();
    const intervals = plan.input_snapshot?.problem?.intervals || [];
    const inverterGroups = new Map((plan.input_snapshot?.problem?.inverters || []).map((inverter, index) =>
        [inverter.inverter_id, {id: inverter.inverter_id, localized: true, title: plan.comparison_names?.[inverter.inverter_id] || message("Inverter {0}", index + 1)} ]));
    const points = {buy, sell, spot, bonusSell, demandForecast, solarForecast};
    const context = {intervals, currency, bonusRules, batteryLabels, identities, inverterGroups, points};
    intervals.forEach((step, index) => inspectSteps.push(originalIntervalEvidence(plan, step, index, context)));
    const balances = energyBalances(plan, new Map([...Object.entries(plan.comparison_names || {}), ...batteryLabels]), {allConverters: true});
    planningQuarters = planningQuarterReadouts(inspectSteps);
    attachOriginalBalanceCards(inspectSteps, balances.slice(1), inverterGroups);
    return {
        balance: balances[0], batteryLabels, bonusRules,
        points
    };
}

/** Draw conditional prices only over the original fragments that schedule ERE charging. */
function plannedErePriceSegments(steps) {
    const segments = [];
    for (const {start, end, erePrice} of steps) {
        if (!erePrice || !(end > start)) continue;
        const price = erePrice.importRate - erePrice.creditRate;
        const current = segments.at(-1);
        if (current?.at(-1)?.[0] === start) current.push([start, price], [end, price]);
        else segments.push([[start, price], [end, price]]);
    }
    return segments;
}

/** Draw the original or simulated Optimizer and Price inputs using the same linked charts. */
function renderOptimizerCharts(plan, balance, points, {currency, samePlan, bonusRules}) {
    const {spot, buy, sell, bonusSell} = points;
    chart("plan-chart", balance.series, {unit: "kW", balance: true, preserveVisibility: samePlan, deferRange: true, gridSteps: plan.steps, islandEnd: islandPlanEnd(plan)});
    if (balance.missing) {
        const warning = document.createElement("p"); warning.className = "balance-warning";
        warning.textContent = message("{0} interval(s) have missing or inconsistent physical evidence. Their balance bars are unavailable. No losses or flows are invented.", balance.missing);
        $("plan-chart-legend").append(warning);
    }
    applyIntervalTariffEvidence(plan, {spot, buy, sell});
    const priceSeries = [{...PRICE_SERIES.spot, points: spot}, {...PRICE_SERIES.buy, points: buy}, {...PRICE_SERIES.sell, points: sell}];
    if (bonusRules.length) priceSeries.push({...PRICE_SERIES.bonus, points: bonusSell});
    const ereSegments = plannedErePriceSegments(inspectSteps);
    if (ereSegments.length) priceSeries.push({...PRICE_SERIES.ere, segments: ereSegments});
    priceInputPlanId = plan.plan_id;
    currentPriceWindow = null;
    $("price-chart").closest(".chart-wrap").hidden = false;
    $("current-price-status").textContent = "";
    chart("price-chart", priceSeries, {unit: `${currency}/kWh`, deferRange: true});
}

/** Render the selected plan's original charts together on the active range. */
function renderOriginalPlanCharts(plan, balance, batteryLabels, points, {currency, samePlan, bonusRules}) {
    const {demandForecast, solarForecast} = points;
    renderOptimizerCharts(plan, balance, points, {currency, samePlan, bonusRules});
    pendingBatterySeries = batteryPlanSeries(plan, batteryLabels);
    if (pendingBatterySeries.length) {
        batteryPlanPanel.hidden = false;
        drawBatteryPlan(true);
    } else clearBatteryPlan();
    chart("energy-chart", gridExchangeSeries(plan, periodCosts.plan?.projection.comparison || periodCosts.plan?.scenarios?.self_consumption?.comparison, periodCosts.plan?.scenarios?.without_battery?.comparison), {unit: "W", preserveVisibility: samePlan, deferRange: true});
    chart("forecast-chart", [{name: message("Household demand forecast: AC"), points: demandForecast, color: "#23965e"}, {name: message("Available solar forecast: DC"), points: solarForecast, color: "#b58900"}], {unit: "kW", minimum: 0, preserveVisibility: samePlan, deferRange: true});
    if (samePlan && periodCosts.plan) renderPlanComparisons(periodCosts.plan.projection, plan, {deferRange: true});
    $("inspect-time").max = Math.max(0, inspectSteps.length - 1); $("inspect-time").value = 0; inspect(); applyRange();
}

/** Rebuild rendering for the admitted original before any supplemental transition. */
function renderSelectedOriginal(plan, id) {
    batterySimulation.setPlan(plan);
    if (batterySimulation.viewingResult()) return;
    const {samePlan, currency} = renderOriginalPlanHeader(plan, id);
    const {balance, batteryLabels, points, bonusRules} = prepareOriginalPlanEvidence(plan, currency);
    renderOriginalPlanCharts(plan, balance, batteryLabels, points, {currency, samePlan, bonusRules});
}

/** Keep an already displayed plan on failed refresh, or show a failed explicit selection. */
function showOriginalReadFailure(error, retained) {
    if (retained) {
        planReadPending = true;
        $("overview-status").textContent = message("{0} Showing the previously loaded plan. The update is not available yet.", message(error.message));
        return;
    }
    for (const caption of document.querySelectorAll(".scenario-period")) caption.textContent = message("Original plan comparison unavailable.");
    renderedPlanId = null;
    $("current-price-status").textContent = message("Selected plan prices could not be loaded. {0}", message(error.message));
    $("overview-status").textContent = message(error.message);
    $("plan-description").textContent = message("Selected plan could not be loaded.");
    $("plan-evidence-status").textContent = $("evidence-issue").textContent = message("Original evidence could not be loaded. {0}", message(error.message));
    $("inspect-values").textContent = message("Original interval values could not be loaded.");
}

/** Retain a same-plan update, or clear a previously selected original before changing identity. */
function prepareOriginalRead(id, retainDisplayedPlan) {
    if (retainDisplayedPlan) {
        $("overview-status").textContent = message("Loading plan update. Showing the previously loaded plan until the update is available.");
        return true;
    }
    resetPlanSelection(id);
    if (id) return true;
    $("overview-status").textContent = CONNECTED_MESSAGE;
    return false;
}

/** Install only verified original advice and record which source labels it used. */
function installOriginal(plan, id, sourceNamesAtRequest) {
    requirePlanIdentity(plan?.plan_id, id);
    renderSelectedOriginal(plan, id);
    renderedPlanId = id;
    planSourceNamesGeneration = sourceNamesAtRequest;
    if (requestedPlan === id) requestedPlan = null;
    planReadPending = false;
    $("overview-status").textContent = message("Plan loaded. Loading simulations…");
}

/**
 * Fetch frozen advice and separate valuations, ignoring stale selection responses.
 * Read plan and simulations concurrently, displaying the original as soon as it arrives. Evidence loads only on disclosure.
 * Preserve frozen reference balances and server-owned costs without optimization. Retain complete evidence during background refresh,
 * but clear it when explicitly selecting another plan. Version
 * requests so late responses cannot overwrite newer selections.
 * Retain every declared interval position even without expected flow. Absent values
 * remain unknown rather than zero. Net watts are (import - export) / duration_h *
 * 1000, positive import and negative export. Missing grid evidence leaves null EMS
 * line gaps. Rebuild tables, inspector and charts without changing active commands.
 * Original-plan success is independent of supplemental availability. Complete the
 * relevant supplemental reads before releasing the caller's shared loading state.
 */
async function showPlan(signal, background = false) {
    const selector = $("plan-version"), request = ++selectionRequest, id = selector.value;
    if (!followsLatestPlan(selector)) setPublicationFailures(0);
    const sourceNamesAtRequest = sourceNamesGeneration;
    const retainDisplayedPlan = renderedPlanId && (background || renderedPlanId === id);
    if (!prepareOriginalRead(id, retainDisplayedPlan)) return true;
    const simulationController = new AbortController();
    try {
        const planRead = api(`v1/plans/${encodeURIComponent(id)}/comparison?view=plan`, signal);
        const simulationRead = api(`v1/plans/${encodeURIComponent(id)}/comparison?view=simulations`, AbortSignal.any([simulationController.signal, AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS)]))
            .then(value => ({value}), error => ({error}));
        const data = await planRead;
        if (request !== selectionRequest) { simulationController.abort(); return false; }
        const plan = data.plan;
        installOriginal(plan, id, sourceNamesAtRequest);
        return await finishPlanSupplements(simulationRead, plan, id, request);
    } catch (error) {
        simulationController.abort();
        if (request === selectionRequest) showOriginalReadFailure(error, retainDisplayedPlan);
        return false;
    }
}
/** Use the original plan's opaque ID as the option identity. */
function planVersionOption(plan) {
    const option = document.createElement("option");
    option.value = plan.plan_id;
    option.textContent = planName(plan);
    return option;
}

/** Drop the saved placeholder when its actual page supplies the same plan. */
function removePagedPlanPlaceholder(selector, entries) {
    const retained = selector.querySelector("option[data-retained-plan]");
    if (retained && entries.some(plan => plan.plan_id === retained.value)) retained.remove();
}

/** Keep an explicitly selected original even when absent from the returned page. */
function restorePlanVersion(selector, selected) {
    if (!selected) return;
    if (![...selector.options].some(option => option.value === selected.value)) {
        selected.dataset.retainedPlan = "";
        selector.append(selected);
    }
    selector.value = selected.value;
}

/** Refresh or extend the picker while retaining the selected original when appropriate. */
function installPlanVersions(selector, entries, older) {
    const selected = selector.selectedOptions[0];
    if (older) removePagedPlanPlaceholder(selector, entries);
    else selector.replaceChildren();
    for (const plan of entries) selector.append(planVersionOption(plan));
    if (older || pinnedOriginalPlan) restorePlanVersion(selector, selected);
}

/** Page original plan identities without activating them. */
async function plans(older = false, signal) {
    planRefreshEnabled = true;
    const selectionGeneration = selectionRequest;
    const linkedPlan = requestedPlan;
    const data = await api(`v1/plans?limit=20${older && cursor ? `&before=${encodeURIComponent(cursor)}` : ""}`, signal);
    if (selectionGeneration !== selectionRequest) return false;
    if (!older) setPublicationFailures(0);
    const selector = $("plan-version"), previous = selector.options[0]?.value;
    installPlanVersions(selector, data.plans, older);
    refreshReadinessForPublication(previous, selector.options[0]?.value);
    cursor = data.next_before; $("older-plans").hidden = !cursor;
    if (older) return;
    return linkedPlan ? loadLinkedOriginal(linkedPlan) : showPlan();
}

/** Retry an unavailable direct link while leaving all other options unselected. */
async function loadLinkedOriginal(linkedPlan) {
    const loading = selectOriginal(linkedPlan), request = selectionRequest;
    const loaded = await loading;
    if (request !== selectionRequest) return false;
    if (loaded) requestedPlan = null;
    else $("overview-status").textContent = message("The linked plan could not be loaded. Check the connection and choose Refresh to retry. No other plan has been selected.");
    return loaded;
}
/** Avoid polling during explicit reads, hidden pages and the independent Savings view. */
function canPollPlans() {
    return planRefreshEnabled && !planRefreshBusy && !overviewLoads && !document.hidden && location.hash !== "#savings";
}

/** Install a newer publication in the list without selecting it for a linked historical view. */
function prependPublishedPlan(selector, latest, selected) {
    [...selector.options].find(option => option.value === latest.plan_id)?.remove();
    selector.prepend(planVersionOption(latest));
    selector.value = selected;
}

/** Retry incomplete original and supplemental reads even if no new plan has been published. */
function needsPlanRefresh(identity) {
    return renderedPlanId !== identity || planReadPending || simulationReadPending;
}

/** Reject a poll superseded by explicit listing or changed latest selection. */
function isCurrentPublication(latest, selector, previousLatest) {
    return latest && !overviewLoads && previousLatest === (selector.options[0]?.value || "");
}

/** A link to original advice stays historical even when it points to the latest publication. */
function followsLatestPlan(selector, latest = selector.options[0]?.value || "") {
    return !pinnedOriginalPlan && selector.value === latest;
}

/** Keep background availability separate from connection, plan and simulation messages. */
function setPublicationFailures(count) {
    planPublicationFailures = count;
    const status = $("plan-publication-status"), hidden = count < PLAN_PUBLICATION_FAILURE_THRESHOLD;
    if (status.hidden !== hidden) status.hidden = hidden;
}

/** Count failures only for the live Planning view that still owns this listing read. */
function ownsPublicationStatus(selector, poll) {
    return !document.hidden && location.hash !== "#savings" && !overviewLoads
        && poll.selection === selectionRequest && poll.load === overviewLoadRequest
        && poll.latest === (selector.options[0]?.value || "") && followsLatestPlan(selector, poll.latest);
}

/** Report repeated listing failures without dropping the selected plan or interrupting retries. */
async function readLatestPublication(selector, poll) {
    try {
        const data = await api("v1/plans?limit=1", AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS));
        const latest = data.plans[0];
        if (ownsPublicationStatus(selector, poll)) setPublicationFailures(0);
        return latest;
    } catch {
        if (renderedPlanId && ownsPublicationStatus(selector, poll)) {
            setPublicationFailures(Math.min(planPublicationFailures + 1, PLAN_PUBLICATION_FAILURE_THRESHOLD));
        }
        return null;
    }
}

/** A failed preview can retry independently while no explicit archive read owns the view. */
function retryPendingPricePreview() {
    if (priceRefreshPending && !overviewLoads) {
        return currentPrices(AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS));
    }
}

/** Track a publication and its price retry without stealing a selected historical plan. */
async function acceptPublication(latest, selector, poll) {
    if (!isCurrentPublication(latest, selector, poll.latest)) return;
    const selected = selector.value, followingLatest = followsLatestPlan(selector, poll.latest);
    if (latest.plan_id !== poll.latest) {
        poll.priceRead = currentPrices(AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS));
        prependPublishedPlan(selector, latest, followingLatest ? latest.plan_id : selected);
        refreshReadinessForPublication(poll.latest, latest.plan_id);
    }
    if (!followingLatest || !needsPlanRefresh(latest.plan_id)) return;
    const signal = AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS);
    await Promise.all([showPlan(signal, true), poll.priceRead ??= currentPrices(signal)]);
}

/** Release a completed poll only after its independent price reads settle. */
async function finishPublicationPoll(poll) {
    poll.priceRead ||= retryPendingPricePreview();
    await Promise.allSettled([poll.priceRead]);
    const priceChart = charts.get("price-chart");
    if (!overviewLoads && priceChart) await loadDailyPrices(priceChart);
}

/** Follow completed publications while preserving a deliberately selected historical plan. */
async function refreshLatestPlan() {
    if (!canPollPlans()) return;
    void readPlanningReadiness();
    planRefreshBusy = true;
    const selector = $("plan-version");
    const poll = {selection: selectionRequest, load: overviewLoadRequest, latest: selector.options[0]?.value || "", priceRead: null};
    try {
        const latest = await readLatestPublication(selector, poll);
        await acceptPublication(latest, selector, poll);
    } catch {
        if (renderedPlanId && ownsPublicationStatus(selector, poll)) {
            setPublicationFailures(Math.min(planPublicationFailures + 1, PLAN_PUBLICATION_FAILURE_THRESHOLD));
        }
    } finally {
        await finishPublicationPoll(poll);
        planRefreshBusy = false;
    }
}
/** Read the selected cash comparison without changing Planning state. */
async function savings(signal) { ++periodRequest; return savingsPage.read(signal); }
/** Open original advice only. Do not issue a control or planning request. */
function selectOriginal(id, signal) {
    if (![...$("plan-version").options].some((o) => o.value === id)) {
        const option = document.createElement("option"); option.value = id; option.textContent = message("Selected archived plan"); $("plan-version").append(option);
    }
    pinnedOriginalPlan = true;
    $("plan-version").value = id; location.hash = "planning"; view();
    const loaded = showPlan(signal);
    $("planning-view").scrollIntoView({behavior: "smooth"});
    return loaded;
}
/** Project the live tariff service's actual intervals, keeping unknown prices as gaps. */
function tariffPreviewSeries(intervals, hasBonus) {
    const buy = [], sell = [], market = [], total = [];
    for (const interval of intervals) {
        const start = Date.parse(interval.start), end = Date.parse(interval.end);
        for (const [points, value] of [[buy, interval.buy_price], [sell, interval.sell_price], [market, interval.market_price], [total, interval.total_export_price]]) points.push([start, value, interval.price_kind], [end, value, interval.price_kind]);
    }
    const series = [{...PRICE_SERIES.spot, points: market}, {...PRICE_SERIES.buy, points: buy}, {...PRICE_SERIES.sell, points: sell}];
    if (hasBonus) series.push({...PRICE_SERIES.bonus, points: total});
    return series;
}

/** Report availability, bonus coverage and partial market data for the current saved tariff. */
function tariffPreviewStatus(data, intervals) {
    if (data.issue) return message("Current price preview unavailable: {0}", message(optionLabel(data.issue)));
    if (!intervals.length) return message("Current price preview unavailable: No price intervals available.");
    const bonus = message(intervals.some(interval => interval.bonus_issue)
        ? "Bonus eligibility unavailable: Missing values remain gaps."
        : data.has_bonus ? "Bonus volume is not applied in this preview." : "No bonus applies in this period.");
    const coverage = data.coverage === "shortened_horizon" ? " " + message("Market-price coverage ends early.") : "";
    return message("No plan available: Current tariff preview: Saved contract rates as of: {0}: {1}{2}", when(data.as_of), bonus, coverage);
}

/** Draw a successful live preview only after request ownership has been checked. */
function renderCurrentTariffPreview(data) {
    const intervals = data.intervals || [];
    const series = tariffPreviewSeries(intervals, data.has_bonus);
    currentPriceWindow = intervals.length ? {start: Math.floor(Date.parse(data.as_of) / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS, end: Date.parse(intervals.at(-1).end)} : null;
    $("price-chart").closest(".chart-wrap").hidden = !intervals.length;
    chart("price-chart", series, {unit: `${data.currency || "EUR"}/kWh`});
    $("current-price-status").textContent = tariffPreviewStatus(data, intervals);
}

/**
 * Read current saved tariffs only without a selected plan. Late preview reads never replace plan prices.
 * @param {AbortSignal} [signal] Aborting the newest request follows the read failure path.
 * @returns {Promise<boolean|undefined>} True after drawing or when a plan supplies prices, false after hiding the chart and
 * showing a read error, or undefined when superseded. Superseded reads leave chart and status
 * unchanged, including when aborted.
 */
async function currentPrices(signal) {
    if ($("plan-version").value) { priceRefreshPending = false; return true; }
    const request = ++priceRequest;
    try {
        const data = await api("v1/prices/inputs", signal);
        if (request !== priceRequest || $("plan-version").value) return;
        renderCurrentTariffPreview(data);
        priceRefreshPending = false;
        return true;
    } catch (error) {
        if (request !== priceRequest || $("plan-version").value) return;
        priceRefreshPending = true;
        currentPriceWindow = null;
        $("price-chart").closest(".chart-wrap").hidden = true;
        chart("price-chart", [], {unit: "EUR/kWh"});
        $("current-price-status").textContent = message(error.message);
        return false;
    }
}
let readinessRequest = 0;

/** Show live planning progress independently of archived plans and chart errors. */
async function readPlanningReadiness() {
    const request = ++readinessRequest;
    let readiness;
    try {
        ({message: readiness} = await api("v1/planning-readiness"));
    } catch {
        readiness = null;
    }
    if (request !== readinessRequest || location.hash === "#savings") return;
    const latestPlan = $("plan-version").options[0]?.value;
    renderPlanningReadiness(readiness?.active_plan && readiness.plan_id !== latestPlan ? null : readiness);
}

/** Discard an older readiness read as soon as the newest archive identity changes. */
function refreshReadinessForPublication(previous, current) {
    if (previous === current) return;
    renderPlanningReadiness(null);
    void readPlanningReadiness();
}

/** Translate fixed readiness text while retaining a dynamic timeout stage. */
function translatedReadinessTitle(title) {
    const prefix = "Planning timed out during ";
    return title?.startsWith(prefix) ? message("Planning timed out during {0}", message(title.slice(prefix.length))) : message(title);
}

/** Keep a failure detail translated when the server appended the current confirmation state. */
function translatedReadinessDetail(detail) {
    for (const confirmation of ["The current plan remains confirmed by Home Assistant.", "Home Assistant has yet to confirm the current plan."]) {
        if (detail?.endsWith(" " + confirmation)) {
            return `${message(detail.slice(0, -(confirmation.length + 1)))} ${message(confirmation)}`;
        }
    }
    return message(detail);
}

/** Update only changed announcement text to keep periodic polls quiet. */
function renderPlanningReadiness(readiness) {
    const notice = $("planning-readiness");
    notice.hidden = !readiness;
    if (!readiness) return;
    const title = $("planning-readiness-title"), detail = $("planning-readiness-detail");
    const titleText = translatedReadinessTitle(readiness.title);
    const explanation = [translatedReadinessDetail(readiness.detail), readiness.active_plan ? "" : message("No active plan.")].filter(Boolean).join(" ");
    if (title.textContent !== titleText) title.textContent = titleText;
    const detailText = explanation ? " " + explanation : "";
    if (detail.textContent !== detailText) detail.textContent = detailText;
    $("planning-readiness-history").hidden = readiness.phase !== "retry";
}

/** Always attempt the price preview after the original listing settles, with its own deadline. */
function overviewPlanningReads(signal) {
    void readPlanningReadiness();
    const planRead = plans(false, signal);
    const previewRead = planRead.catch(() => {}).then(
        () => currentPrices(AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS))
    );
    return Promise.allSettled([planRead, previewRead]);
}

/** Finish a manual Savings load only if the tab, selected plan and cash period are still current. */
function ownsSavingsConnection(period, selection) {
    return period === periodRequest && selection === selectionRequest && location.hash === "#savings";
}

/** Finish only the current Savings read with its own status. */
async function loadSavingsStatus(signal, request, selection) {
    const read = savings(signal), period = periodRequest;
    if (await read && request === overviewLoadRequest && ownsSavingsConnection(period, selection)) {
        $("overview-status").textContent = CONNECTED_MESSAGE;
    }
}

/** Own a manual planning refresh until both independent original and price reads settle. */
async function loadPlanningStatus(signal) {
    const results = await overviewPlanningReads(signal);
    const failure = results.find(result => result.status === "rejected");
    if (failure) throw failure.reason;
}

/** Refresh the active view, preserving errors owned by a newer selection or period. */
async function load() {
    if (!overviewSessionReady && !await initializeOverview()) return;
    overviewLoads++;
    const request = ++overviewLoadRequest, selection = selectionRequest;
    const savingsView = location.hash === "#savings";
    try {
        const signal = AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS);
        if (savingsView) await loadSavingsStatus(signal, request, selection);
        else await loadPlanningStatus(signal);
    } catch (error) {
        if (request === overviewLoadRequest && selection === selectionRequest
            && savingsView === (location.hash === "#savings")) {
            $("overview-status").textContent = message(error.message);
        }
    } finally { overviewLoads--; }
}
let planRefreshTimer, quarterRefreshTimer;
/** Advance live axes at UTC quarter boundaries, independently of solver completion. */
function advancePlanningWindow() {
    if (!document.hidden) applyRange();
    quarterRefreshTimer = setTimeout(advancePlanningWindow, QUARTER_MILLISECONDS - Date.now() % QUARTER_MILLISECONDS);
}
/** Keep one publication poll and one aligned clock after a back-forward cache restore. */
function startPlanRefresh() {
    clearInterval(planRefreshTimer); clearTimeout(quarterRefreshTimer);
    planRefreshTimer = setInterval(refreshLatestPlan, PLAN_REFRESH_MILLISECONDS);
    quarterRefreshTimer = setTimeout(advancePlanningWindow, QUARTER_MILLISECONDS - Date.now() % QUARTER_MILLISECONDS);
}
startPlanRefresh();
document.addEventListener("visibilitychange", () => { if (!document.hidden) { applyRange(); refreshLatestPlan(); } });
window.addEventListener("pagehide", () => { clearInterval(planRefreshTimer); clearTimeout(quarterRefreshTimer); });
window.addEventListener("pageshow", event => {
    if (!event.persisted) return;
    startPlanRefresh(); applyRange(); refreshLatestPlan();
});
$("overview-connect").addEventListener("submit", (event) => { event.preventDefault(); token = $("overview-token").value; $("overview-token").value = ""; load(); });
$("plan-version").addEventListener("change", event => {
    requestedPlan = null;
    pinnedOriginalPlan = event.currentTarget.selectedIndex > 0;
    showPlan();
});
$("older-plans").addEventListener("click", () => plans(true).catch((error) => { $("overview-status").textContent = message(error.message); }));
$("overview-refresh").addEventListener("click", load);
/** Initialize once after a confirmed read/render. Explicit Connect/Refresh can retry a failed attempt. */
async function initializeOverview() {
    const signal = AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS);
    try {
        const session = await api("setup/session", signal);
        if (overviewSessionReady) return session;
        useHomeAssistantTimezone(session.timezone);
        savingsPage.initialize();
        watchSourceNames(() => api("setup/session", AbortSignal.timeout(PLAN_READ_TIMEOUT_MILLISECONDS)), () => {
            sourceNamesGeneration++;
            return location.hash === "#savings" ? savings() : showPlan();
        }, session.source_names_revision);
        overviewIngress = Boolean(session.ingress || session.authenticated);
        $("overview-connect").hidden = overviewIngress;
        if (!overviewIngress) $("overview-status").textContent = message("Connect to view your plans and savings.");
        overviewSessionReady = true;
        return session;
    } catch (error) {
        $("overview-status").textContent = message(signal.aborted || error?.message === "This view took too long to load. Please retry." ? "This view took too long to load. Please retry." : "Cannot initialize this view: Check the connection and retry.");
        return null;
    }
}
initializeOverview().then(session => { if (session?.ingress || session?.authenticated) load(); });
