/** A measured battery cash comparison, independent of Planning's economic forecasts. */
import {message as translate} from "./app-language.js";
import {currencySymbol, dateLabel, localDate, money, percentage, when} from "./display.js";
import {calendarDayStart} from "./chart_days.js";
import {createPeriodSelector, shiftDay} from "./period-selector.js";

const MAX_PARTIAL_COVERAGE_PERCENT = 99.9;
const VALUE_LABEL_FONT_PX = 13;
const COMPACT_LABEL_FONT_PX = 11;
const CHART_LABEL_GAP_PX = 8;
const TOOLTIP_VIEWPORT_MARGIN_PX = 12;
const MIN_LINKED_AXIS_WIDTH_PX = 62;
const DATE_TICK_WIDTH_PX = 72;
const ENERGY_LABEL = "Net battery energy (kWh)";
const STORAGE_UNAVAILABLE = "Battery inventory history is unavailable for this period.";
const BAR_COLORS = {positive: "#439884", negative: "#b76b4b"};
const unsignedKwhFormat = new Intl.NumberFormat(undefined, {maximumFractionDigits: 1});
const kwhFormat = new Intl.NumberFormat(undefined, {maximumFractionDigits: 1, signDisplay: "exceptZero"});

/** Use the same signed colors and date coordinates for both sets of bars. */
function barDataset(label, points) {
    return {label, data: points, backgroundColor: points.map(point => point.y < 0 ? BAR_COLORS.negative : BAR_COLORS.positive), borderRadius: 4, maxBarThickness: 64};
}

/** Explain gaps using the missing boundary and the known Home Assistant sensor. */
function inventoryExplanation(stock) {
    if (stock?.kwh != null) return kwhFormat.format(stock.kwh) + " kWh";
    if (!stock?.missing?.length) return translate(stock?.issue || STORAGE_UNAVAILABLE);
    const labels = {start: "Start measurement missing", end: "End measurement missing"};
    return stock.missing.flatMap(({name, edges}) => edges.map(edge => translate(labels[edge]) + ": " + name)).join("\n");
}

/** Give every Savings amount the same contract symbol and one separating space. */
function savingsMoney(currency) {
    if (!/^[A-Z]{3}$/.test(currency)) return money;
    const symbol = currencySymbol(currency);
    return value => symbol + " " + money(value);
}

/** Explain gaps in the meter series without substituting a stored-charge reading. */
function energyExplanation(energy) {
    if (energy?.kwh != null) return kwhFormat.format(energy.kwh) + " kWh";
    if (energy?.missing?.length) return translate("Battery meter history missing") + ": " + energy.missing.join(", ");
    return translate(energy?.issue || "Battery energy history is unavailable for this period.");
}

/** Show net, charge and discharge, and the optional independently measured stock change. */
function batteryDetails(bin) {
    const energy = bin.battery_energy, stock = bin.battery_inventory;
    const lines = [translate(ENERGY_LABEL) + ": " + energyExplanation(energy)];
    if (energy?.kwh != null) {
        const unsigned = value => unsignedKwhFormat.format(value) + " kWh";
        lines.push(translate("Battery in") + ": " + unsigned(energy.in_kwh));
        lines.push(translate("Battery out") + ": " + unsigned(energy.out_kwh));
        if (energy.estimated) lines.push(translate("Includes reconstructed measurements."));
    }
    if (stock?.kwh != null || stock?.missing?.length) {
        lines.push(translate("Measured change in battery inventory") + ": " + inventoryExplanation(stock));
    }
    return lines.join("\n");
}

/** Place values on visible bars when they fit without covering their neighbours. */
function barAmounts(points, format) {
    return {id: "savingsAmounts", afterDatasetsDraw(instance) {
        const context = instance.ctx, bars = instance.getDatasetMeta(0).data;
        const fontSize = instance.width < 500 ? COMPACT_LABEL_FONT_PX : VALUE_LABEL_FONT_PX;
        context.save(); context.font = `${fontSize}px ${Chart.defaults.font.family}`;
        context.textAlign = "center"; context.textBaseline = "bottom";
        let previousRight = -Infinity;
        points.forEach((point, index) => {
            if (point.y == null || !bars[index]) return;
            const bar = bars[index], label = format(point.y), half = context.measureText(label).width / 2;
            if (bar.x - half < instance.chartArea.left || bar.x + half > instance.chartArea.right || bar.x - half < previousRight + CHART_LABEL_GAP_PX) return;
            context.fillStyle = point.y < 0 ? "#a34e30" : getComputedStyle(instance.canvas).color;
            context.fillText(label, bar.x, Math.min(bar.y, bar.base) - CHART_LABEL_GAP_PX);
            previousRight = bar.x + half;
        });
        context.restore();
    }};
}

/** Detect unavailable backend cost components for the comparable period. */
function hasMissingComponents(cash) {
    return cash?.coverage_seconds > 0 && (!cash.breakdown?.actual || !cash.breakdown?.without_battery);
}

/** Describe the coverage of the same matched amounts used by the period summary. */
function resultStatus(cash, known, issue) {
    let message = translate("No savings estimate is available for this period.");
    if (known) {
        message = cash.coverage_seconds === cash.expected_seconds
            ? translate("All measured time in this period is included.")
            : translate("Partial period: Both costs include only the same available measured time. Missing intervals are excluded.");
        if (cash.estimated_seconds > 0) message += " " + translate("Includes reconstructed measurements.");
    }
    return issue ? `${message} ${translate(issue)}` : message;
}

/** Locate the earliest known gap across displayed daily settlement details. */
function firstRecordedGap(days) {
    const missing = days.flatMap(day =>
        ["actual", "without_battery"].flatMap(kind => day.scenarios?.[kind]?.missing || []));
    const first = missing.reduce((earliest, gap) =>
        !earliest || Date.parse(gap.start) < Date.parse(earliest.start) ? gap : earliest, null);
    if (!first) return "";
    const options = {year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", timeZoneName: "shortOffset"};
    return `${translate("First recorded gap")}: ${when(first.start, options)} – ${when(first.end, options)}.`;
}

/** Summarize known missing coverage without inventing timestamps for unretained days. */
function coverageStatus(data) {
    const cash = data.cash;
    if (!(cash?.expected_seconds > 0) || cash.coverage_seconds >= cash.expected_seconds) return "";
    const percent = Math.min(MAX_PARTIAL_COVERAGE_PERCENT, 100 * cash.coverage_seconds / cash.expected_seconds);
    const coverage = percent > 0 && percent < 0.05 ? `<${percentage(0.1)}` : percentage(percent);
    const details = [`${translate("Comparable measurement coverage")}: ${coverage}.`];
    const gap = firstRecordedGap(data.days ?? []);
    if (gap) details.push(gap);
    if (data.details_truncated) details.push(translate("Gap details cover only the displayed days."));
    return details.join(" ");
}

/** Let Chart.js measure actual tick text and share the wider fitted axis. */
function linkedYAxisFit() {
    const widths = new Map();
    let gutter = MIN_LINKED_AXIS_WIDTH_PX;
    return axis => {
        widths.set(axis.chart, axis.width);
        const required = Math.max(MIN_LINKED_AXIS_WIDTH_PX, ...widths.values());
        axis.width = required;
        if (required === gutter) return;
        gutter = required;
        queueMicrotask(() => {
            for (const chart of widths.keys()) {
                if (chart.canvas && chart.scales.y.width !== gutter) chart.update("none");
            }
        });
    };
}

/** Share date bounds and a fixed left gutter so both plots align at every viewport. */
function chartOptions(points, start, end, axisDate, fitYAxis) {
    return {
        responsive: true, maintainAspectRatio: false, animation: false,
        scales: {
            x: {
                type: "linear", min: calendarDayStart(start), max: calendarDayStart(shiftDay(end, 1)),
                afterBuildTicks: axis => {
                    const spacing = Math.max(1, Math.ceil(points.length / Math.max(1, Math.floor(axis.maxWidth / DATE_TICK_WIDTH_PX))));
                    axis.ticks = points.filter((_point, index) => index % spacing === 0).map(point => ({value: point.x}));
                },
                grid: {display: false},
                ticks: {maxRotation: 0, autoSkip: false, callback: axisDate},
            },
            y: {beginAtZero: true, afterFit: fitYAxis, ticks: {callback: money}},
        },
    };
}

/** Resolve Home, End and relative chart movements within the returned bins. */
function nextBin(key, current, count) {
    if (key === "Home") return 0;
    if (key === "End") return count - 1;
    return Math.max(0, Math.min(count - 1, current + (key === "ArrowRight" ? 1 : -1)));
}

/** Inspect the same date even when Chart.js omits a bar for its missing value. */
function closestBin(points, timestamp) {
    return points.reduce((nearest, point, index) =>
        Math.abs(point.x - timestamp) < Math.abs(points[nearest].x - timestamp) ? index : nearest, 0);
}

/** Keep selection, loading and failed reads coherent across all amounts and the daily chart. */
export function createSavingsView(host, api) {
    const find = id => host.querySelector(`#${id}`);
    const tooltip = document.createElement("div");
    tooltip.id = "savings-chart-tooltip"; tooltip.className = "chart-tooltip savings-tooltip";
    tooltip.hidden = true; tooltip.setAttribute("role", "tooltip"); host.append(tooltip);
    let keyboardTooltip = null;
    /** Remove both visible and accessible details when their selection is no longer inspected. */
    function hideTooltip() {
        keyboardTooltip = null;
        tooltip.hidden = true; tooltip.replaceChildren();
        for (const id of ["savings-chart", "savings-inventory-chart"]) find(id).removeAttribute("aria-describedby");
        document.removeEventListener("keydown", dismissTooltip);
        window.removeEventListener("scroll", dismissOnScroll, true);
        window.removeEventListener("wheel", dismissWheel, true);
    }
    /** Hover does not move focus, so Escape must also work outside the Savings section. */
    function dismissTooltip(event) { if (["Escape", "PageUp", "PageDown"].includes(event.key)) hideTooltip(); }
    /** Follow a keyboard-inspected bin across layout shifts while dismissing pointer-hover details. */
    function dismissOnScroll(event) {
        if (event.target instanceof Node && tooltip.contains(event.target)) return;
        if (keyboardTooltip && document.activeElement === keyboardTooltip.anchor) {
            positionTooltip(keyboardTooltip.anchor, keyboardTooltip.x, keyboardTooltip.y);
        } else hideTooltip();
    }
    /** Wheel scrolling inside the tooltip keeps its tall mobile breakdown usable. */
    function dismissWheel(event) {
        if (!(event.target instanceof Node && tooltip.contains(event.target))) hideTooltip();
    }
    /** Keep a fixed tooltip inside the viewport after reading its final contents. */
    function positionTooltip(anchor, x, y) {
        const bounds = anchor.getBoundingClientRect(), margin = TOOLTIP_VIEWPORT_MARGIN_PX;
        tooltip.style.left = Math.max(margin, Math.min(bounds.left + x + margin, innerWidth - tooltip.offsetWidth - margin)) + "px";
        tooltip.style.top = Math.max(margin, Math.min(bounds.top + y + margin, innerHeight - tooltip.offsetHeight - margin)) + "px";
    }
    const chartCanvases = [find("savings-chart"), find("savings-inventory-chart")];
    host.addEventListener("pointerdown", event => { if (!chartCanvases.includes(event.target) && !tooltip.contains(event.target)) hideTooltip(); });
    window.addEventListener("hashchange", hideTooltip);
    tooltip.onpointerleave = () => { if (!chartCanvases.includes(document.activeElement)) hideTooltip(); };
    let chart = null, inventoryChart = null, request = 0, initialized = false, selectedIndex = 0;
    const period = createPeriodSelector(find("savings-period"), {onChange: () => read()});
    /** Never leave an old period's money visible beneath a new selection. */
    function clear(message) {
        chart?.destroy(); chart = null;
        inventoryChart?.destroy(); inventoryChart = null;
        hideTooltip();
        for (const canvas of chartCanvases) {
            canvas.onkeydown = canvas.onpointermove = canvas.onpointerdown = null;
            canvas.tabIndex = -1;
        }
        find("savings-total").textContent = message;
        find("savings-total").classList.remove("savings-loss");
        find("savings-outcome").textContent = translate("Estimated battery saving");
        find("savings-bonus-basis").hidden = true;
        for (const id of ["savings-actual", "savings-without"]) find(id).textContent = translate("Unavailable");
        for (const id of ["savings-actual-bar", "savings-without-bar"]) find(id).style.width = "0%";
        find("savings-selected").textContent = "";
        renderBreakdown(null, money);
        find("savings-chart").setAttribute("aria-label", translate("Daily battery savings unavailable"));
    }
    /** Show only backend-verified components. Broader scenario coverage never explains a matched net cost. */
    function breakdownRows(body, cash, amount) {
        body.replaceChildren();
        for (const [key, label] of [["purchase", "Import cost"], ["sale", "Export income"], ["bonus", "Bonus income"], [null, translate("Net electricity cost")]]) {
            const row = document.createElement("tr"), heading = document.createElement("th");
            heading.scope = "row"; heading.textContent = translate(label); row.append(heading);
            for (const kind of ["actual", "without_battery"]) {
                const cell = document.createElement("td");
                const value = key ? cash?.breakdown?.[kind]?.[key] : cash?.[`${kind}_cost`];
                cell.textContent = value == null ? translate("Unavailable") : amount(value); row.append(cell);
            }
            body.append(row);
        }
    }
    /** Keep the period disclosure on the same backend components as each bar tooltip. */
    function renderBreakdown(cash, amount) {
        breakdownRows(find("savings-breakdown-values"), cash, amount);
        find("savings-breakdown-total").textContent = cash?.savings == null ? translate("Savings unavailable") : `${translate("Saving")}: ${amount(cash.savings)}`;
        find("savings-breakdown-status").textContent = hasMissingComponents(cash) ? translate("Some component details are unavailable for the same comparable time. The net costs and saving still use only matching measurements.") : "";
    }
    /** Initialize once in the confirmed HA timezone. Today is not a completed Savings day. */
    function initialize() {
        const yesterday = shiftDay(localDate(), -1);
        if (!initialized || !period.value.start) period.set({start: shiftDay(yesterday, -6), end: yesterday, max: yesterday, selection: "seven"});
        else period.set({max: yesterday});
        initialized = true;
    }
    /** Disable period selection and clear results until a measured day is complete. */
    function showEmptyCalendar() {
        period.set({start: null, end: null, enabled: false});
        clear(translate("Not available"));
        find("savings-status").textContent = translate("Savings become available after the first measured day has completed.");
    }
    /** Apply retained-day bounds and report whether clamping requires another read. */
    function updateCalendar(calendar, start, end) {
        if (!calendar) return false;
        period.set({min: calendar.min_day, max: calendar.max_day});
        return period.value.start !== start || period.value.end !== end;
    }
    /** Display signed comparable costs and scale both bars to the larger magnitude. */
    function renderCosts(cash, amount, known) {
        find("savings-total").textContent = known ? amount(Math.abs(cash.savings)) : translate("Not available");
        const loss = known && cash.savings < 0;
        find("savings-total").classList.toggle("savings-loss", loss);
        if (loss) find("savings-outcome").textContent = translate("Estimated extra electricity cost");
        find("savings-bonus-basis").hidden = !known;
        if (!known) return;

        const maximum = Math.max(Math.abs(cash.actual_cost), Math.abs(cash.without_battery_cost));
        for (const [id, cost] of [["actual", cash.actual_cost], ["without", cash.without_battery_cost]]) {
            find(`savings-${id}`).textContent = amount(cost);
            find(`savings-${id}-bar`).style.width = `${maximum ? Math.abs(cost) / maximum * 100 : 0}%`;
        }
    }
    /** Render comparable costs, coverage guidance and the retained chart bins. */
    function renderResults(data, start, end) {
        const cash = data.cash, currency = cash?.currency || data.currency || "";
        const amount = savingsMoney(currency);
        const known = cash?.savings != null && cash.coverage_seconds > 0;
        renderCosts(cash, amount, known);
        renderBreakdown(cash, amount);
        find("savings-status").textContent = [resultStatus(cash, known, data.issue), coverageStatus(data)].filter(Boolean).join(" ");
        draw(cash?.chart || [], amount, start, end, cash?.aggregation);
    }
    /** Read only stored results. Date changes never start a simulation or reset a bonus counter. */
    async function read(signal) {
        initialize();
        const current = ++request, {start, end} = period.value;
        clear(translate("Loading…")); find("savings-status").textContent = translate("Loading measured savings…");
        try {
            const query = new URLSearchParams({start: new Date(calendarDayStart(start)).toISOString(), end: new Date(calendarDayStart(shiftDay(end, 1))).toISOString()});
            const data = await api(`v1/savings?${query}`, signal);
            if (current !== request) return false;
            if (data.calendar?.has_completed_days === false) {
                showEmptyCalendar();
                return true;
            }
            if (updateCalendar(data.calendar, start, end)) return read(signal);
            renderResults(data, start, end);
            return true;
        } catch {
            if (current !== request) return false;
            clear(translate("Not available")); find("savings-status").textContent = translate("Savings could not be loaded. Check the connection and choose Refresh overview.");
            return false;
        }
    }
    /** Expose each signed daily/monthly amount through tooltips and native keyboard inspection. */
    function draw(bins, amount, start, end, aggregation) {
        const [canvas, stockCanvas] = chartCanvases;
        const points = bins.map(bin => ({x: (Date.parse(bin.start) + Date.parse(bin.end)) / 2, y: bin.savings, bin}));
        selectedIndex = 0;
        canvas.tabIndex = stockCanvas.tabIndex = points.length ? 0 : -1;
        const monthly = aggregation === "month";
        find("savings-daily-heading").textContent = monthly ? translate("Savings by month") : translate("Daily savings");
        find("savings-chart-basis").textContent = translate("Compared with without a battery");
        const yearsDiffer = start.slice(0, 4) !== end.slice(0, 4);
        const axisDate = value => when(value, monthly ? {month: "short", year: "numeric"} : {day: "numeric", month: "short", ...(yearsDiffer ? {year: "numeric"} : {})});
        canvas.setAttribute("aria-label", translate("Battery savings. Use Left and Right to inspect values."));
        const title = bin => `${dateLabel(localDate(bin.start))}${localDate(bin.start) === localDate(Date.parse(bin.end) - 1) ? "" : " – " + dateLabel(localDate(Date.parse(bin.end) - 1))}`;
        /** Present the selected bar's retained costs without calculating financial values in the browser. */
        function renderTooltip(bin) {
            const heading = document.createElement("p");
            heading.className = "chart-tooltip-title"; heading.textContent = title(bin);
            const table = document.createElement("table"), body = document.createElement("tbody");
            table.setAttribute("aria-label", translate("Savings breakdown for selected bar"));
            table.append(find("savings-breakdown").querySelector("thead").cloneNode(true), body);
            breakdownRows(body, bin, amount);
            const total = document.createElement("p"); total.className = "chart-tooltip-explanation";
            total.textContent = bin.savings == null ? translate("No comparable measurements") : `${translate("Saving")}: ${amount(bin.savings)}`;
            if (hasMissingComponents(bin)) total.textContent += "\n" + translate("Some component details are unavailable for the same comparable time.");
            if (bin.estimated_seconds) total.textContent += "\n" + translate("Includes reconstructed measurements.");
            if (bin.savings != null) total.textContent += "\n" + find("savings-bonus-basis").textContent;
            const inventory = document.createElement("p");
            inventory.className = "chart-tooltip-explanation";
            inventory.textContent = batteryDetails(bin);
            const timing = document.createElement("p");
            timing.className = "chart-tooltip-explanation";
            timing.textContent = translate("Charging counts when electricity is purchased. Stored energy may reduce costs later.");
            tooltip.replaceChildren(heading, table, total, inventory, timing);
        }
        /** Keep the tooltip open while it or its chart is hovered or the chart has focus. */
        function isInspectingTooltip() {
            if (tooltip.hidden) return false;
            return chartCanvases.some(element => element.matches(":hover") || document.activeElement === element) || tooltip.matches(":hover");
        }
        /** Position the shared tooltip for mouse, touch and keyboard inspection. */
        function showBin(anchor, bin, x, y, keyboard = false) {
            if (anchor.closest("[hidden]")) { hideTooltip(); return; }
            tooltip.hidden = false;
            keyboardTooltip = keyboard ? {anchor, x, y} : null;
            renderTooltip(bin);
            chartCanvases.forEach(element => element.removeAttribute("aria-describedby"));
            anchor.setAttribute("aria-describedby", tooltip.id);
            document.addEventListener("keydown", dismissTooltip);
            window.addEventListener("scroll", dismissOnScroll, true);
            window.addEventListener("wheel", dismissWheel, true);
            positionTooltip(anchor, x, y);
        }
        /** Adapt Chart.js cash-bar hover to the shared tooltip. */
        function showBreakdown({tooltip: state}) {
            if (canvas.closest("[hidden]")) { hideTooltip(); return; }
            if (!state.opacity) {
                if (!isInspectingTooltip()) hideTooltip();
                return;
            }
            if (!state.dataPoints?.length) { hideTooltip(); return; }
            showBin(canvas, state.dataPoints[0].raw.bin, state.caretX, state.caretY);
        }
        const options = chartOptions(points, start, end, axisDate, linkedYAxisFit());
        const stockPoints = points.map(point => ({...point, y: point.bin.battery_energy?.kwh ?? null}));
        const barLabelLayout = {padding: {top: VALUE_LABEL_FONT_PX + CHART_LABEL_GAP_PX}};
        inventoryChart = new Chart(stockCanvas, {
            type: "bar",
            data: {datasets: [barDataset(translate(ENERGY_LABEL), stockPoints)]},
            plugins: [barAmounts(stockPoints, value => kwhFormat.format(value))],
            options: {
                ...options,
                layout: barLabelLayout,
                scales: {...options.scales, y: {...options.scales.y, ticks: {maxTicksLimit: 5, callback: value => kwhFormat.format(value)}}},
                plugins: {legend: {display: false}, tooltip: {enabled: false}},
            },
        });
        chart = new Chart(canvas, {
            type: "bar", data: {datasets: [barDataset(translate("Battery saving"), points)]},
            plugins: [barAmounts(points, amount)],
            options: {
                ...options,
                layout: barLabelLayout,
                scales: {...options.scales, y: {...options.scales.y, ticks: {callback: amount}}, x: {...options.scales.x, border: {display: false}, ticks: {...options.scales.x.ticks, color: "transparent"}}},
                plugins: {legend: {display: false}, tooltip: {enabled: false, external: showBreakdown}},
            },
        });
        bindChartInspection(chart, points, (index, keyboard) => selectBin(index, chart, keyboard));
        bindChartInspection(inventoryChart, stockPoints, (index, keyboard) => selectBin(index, inventoryChart, keyboard), true);

        /** Keep one keyboard selection and expose each bin even when its value is missing. */
        function selectBin(index, instance, keyboard) {
            selectedIndex = index;
            const point = points[index];
            const active = [{datasetIndex: 0, index}];
            const bar = instance.getDatasetMeta(0).data[index];
            if (instance === chart) {
                chart.setActiveElements(active);
                chart.update("none");
            }
            const value = point.y == null ? translate("No comparable measurements") : amount(point.y);
            find("savings-selected").textContent = title(point.bin) + ": " + (instance === chart ? value : energyExplanation(point.bin.battery_energy));
            showBin(instance.canvas, point.bin, bar.x, Number.isFinite(bar.y) ? bar.y : instance.scales.y.getPixelForValue(0), keyboard);
        }

        /** Use date positions so a missing stock value is still inspectable. */
        function bindChartInspection(instance, series, select, stock = false) {
            const element = instance.canvas;
            element.onkeydown = event => {
                if (!series.length || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
                event.preventDefault();
                select(nextBin(event.key, selectedIndex, series.length), true);
            };
            element.onblur = () => {
                if (element.getAttribute("aria-describedby") === tooltip.id) hideTooltip();
            };
            element.onpointerleave = event => {
                if (event.pointerType === "touch" || element.getAttribute("aria-describedby") !== tooltip.id) return;
                if (!tooltip.contains(event.relatedTarget) && document.activeElement !== element) hideTooltip();
            };
            if (stock) element.onpointermove = element.onpointerdown = event => {
                if (series.length && event.offsetX >= instance.chartArea.left && event.offsetX <= instance.chartArea.right) {
                    const timestamp = instance.scales.x.getValueForPixel(event.offsetX);
                    select(closestBin(series, timestamp));
                }
            };
        }
    }
    return {read, initialize};
}
