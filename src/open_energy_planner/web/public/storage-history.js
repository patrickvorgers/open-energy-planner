import {message} from "./app-language.js";
import {createPeriodSelector} from "./period-selector.js";
/** Share the latest daily observation or an explicitly refreshed live snapshot with the card. */
import "./chart_theme.js";
import {dateLabel, localDate, nextDate, useHomeAssistantTimezone, when} from "./display.js";

const READ_TIMEOUT_MILLISECONDS = 35000;
const MILLISECONDS_PER_DAY = 86400000;
const HOURS_PER_DAY = 24;
const MINIMUM_AVERAGE_INTERVAL_DAYS = 1;
const BYTES_PER_MIB = 1024 ** 2;
const BACKENDS = {sqlite: "SQLite", postgresql: "PostgreSQL", mysql: "MySQL", mariadb: "MariaDB"};

/** Keep the entire requested calendar axis, including dates without a measurement. */
function historyPoints(samples, start, end) {
    const byDay = new Map(samples.map(row => [row.day, row]));
    const points = [];
    for (let day = start; day <= end; day = nextDate(day)) {
        const row = byDay.get(day);
        points.push({x: Date.parse(day + "T00:00:00Z"), y: row?.database_bytes == null ? null : row.database_bytes / BYTES_PER_MIB, row});
    }
    return points;
}

/** Use the card's observation in the chart and omit any later observations. */
function chartWindow(history, measurement, live, selectedStart) {
    if (!measurement) return {start: selectedStart, samples: history.samples};
    const day = measurement.day || localDate(measurement.observed_at);
    const start = live && history.period === "all" && day < history.start ? day : selectedStart;
    const samples = history.samples.filter(row => row.day < day);
    if (day >= start && day <= history.end) samples.push({...measurement, day});
    return {start, samples};
}

/** Own request ordering, keyboard inspection and chart teardown for this read-only page. */
export function bindStorageHistory(readToken, bytes, showDatabase) {
    const find = id => document.getElementById(id);
    const base = document.querySelector('meta[name="oep-api-base"]').content;
    let explicitPeriod = false;
    const period = createPeriodSelector(find("storage-period"), {label: message("Database history period"), onChange: () => {explicitPeriod = true; load();}});
    let chart = null, requestVersion = 0, samples = [], selected = 0, keyboardSelection = false, currentUsage = null, measurement = null, live = false;
    /** Expose the same measurement to pointer, keyboard and assistive readers. */
    function inspect(index) {
        selected = index;
        const row = samples[index];
        find("storage-history-selected").textContent = row ? message("{0}{1}: {2}{3}: {4}", row.current ? message("Current: ") : "", when(row.observed_at), bytes(row.database_bytes), row.database_estimated ? message(" (estimated)") : "", BACKENDS[row.backend] || message("Unknown backend")) : "";
    }
    /** Compare only known sizes with a common database backend. */
    function historySummary(known, start, end) {
        if (!samples.length) return message("No database size measurements in this period.");
        if (!known.length) return message("Database size is unavailable for the observations in this period. Missing sizes remain gaps.");
        if (known.length === 1) return "";
        const first = known[0], last = known.at(-1);
        const change = last.database_bytes - first.database_bytes;
        const sameBackend = samples.every(row => row.backend === first.backend);
        const elapsedDays = (Date.parse(last.observed_at) - Date.parse(first.observed_at)) / MILLISECONDS_PER_DAY;
        const prefix = message("{0} – {1}: Measurements: {2}: ", dateLabel(start), dateLabel(end), known.length);
        if (!sameBackend) {
            return prefix + message("Growth is not compared across different database backends.");
        }
        const estimated = known.some(row => row.database_estimated) ? message(" (estimated)") : "";
        const sizeChange = message(change < 0 ? "Decrease: {0}" : "Increase: {0}", bytes(Math.abs(change)));
        const average = elapsedDays >= MINIMUM_AVERAGE_INTERVAL_DAYS
            ? message(": Average: {0}{1} per day{2}", change < 0 ? "−" : "+", bytes(Math.abs(change) / elapsedDays), estimated)
            : message("{0}: Daily average requires {1} hours between measurements.", estimated, MINIMUM_AVERAGE_INTERVAL_DAYS * HOURS_PER_DAY);
        return prefix + sizeChange + average;
    }

    /** Expose observations through a selector when all chart values are missing. */
    function renderObservationPicker() {
        if (!samples.length) return;
        const observation = find("storage-observation");
        observation.replaceChildren(...samples.map((row, index) => new Option(when(row.observed_at), String(index))));
        find("storage-observation-field").hidden = false;
        observation.value = String(samples.length - 1);
        inspect(samples.length - 1);
    }

    /** Draw a gap-aware timeline and share the observation details with its tooltips. */
    function renderChart(points) {
        find("storage-history-plot").hidden = false;
        chart = new Chart(find("storage-history-chart"), {
            type: "line",
            data: {datasets: [{
                label: message("Database size"), data: points, borderColor: "#087f8c", backgroundColor: "#087f8c",
                borderWidth: 2, pointRadius: 2, pointHitRadius: 12, spanGaps: false,
                segment: {borderColor: context => points[context.p0DataIndex].row?.backend !== points[context.p1DataIndex].row?.backend ? "transparent" : undefined},
            }]},
            options: {
                responsive: true, maintainAspectRatio: false, animation: false,
                onHover: (_event, elements) => {if (!keyboardSelection && elements[0]) inspect(samples.indexOf(points[elements[0].index].row));},
                scales: {
                    x: {
                        type: "linear", min: points[0].x,
                        max: points.at(-1).x + (points.length === 1 ? MILLISECONDS_PER_DAY : 0),
                        afterBuildTicks: scale => {
                            const limit = scale.chart.width < 500 ? 3 : 5;
                            const stride = Math.max(1, Math.ceil((points.length - 1) / (limit - 1)));
                            scale.ticks = points.filter((_point, index) => index % stride === 0 && index < points.length - 1).map(point => ({value: point.x}));
                            scale.ticks.push({value: points.at(-1).x});
                        },
                        ticks: {maxRotation: 0, callback: value => dateLabel(new Date(value).toISOString().slice(0, 10))},
                    },
                    y: {title: {display: true, text: "MiB"}, ticks: {callback: value => value.toLocaleString(undefined, {maximumFractionDigits: 2})}},
                },
                plugins: {legend: {display: false}, tooltip: {callbacks: {
                    title: items => `${items[0].raw.row.current ? message("Current: ") : ""}${when(items[0].raw.row.observed_at)}`,
                    label: item => `${bytes(item.raw.row.database_bytes)}${item.raw.row.database_estimated ? message(" (estimated)") : ""}: ${BACKENDS[item.raw.row.backend] || message("Unknown backend")}`,
                }}},
            },
        });
    }

    /** Render the summary and one inspection view for the admitted observations. */
    function renderHistory(start, end) {
        const known = samples.filter(row => Number.isFinite(row.database_bytes));
        find("storage-history-summary").textContent = historySummary(known, start, end);
        if (!known.length) return renderObservationPicker();
        renderChart(historyPoints(samples, start, end));
        inspect(samples.length - 1);
    }

    /** Remove prior-period evidence before a read or after its current request fails. */
    function clearHistory() {
        chart?.destroy(); chart = null; samples = [];
        find("storage-history-plot").hidden = true;
        find("storage-observation-field").hidden = true;
        find("storage-history-selected").textContent = "";
    }

    /** Use a live measurement only when the page explicitly requested a refresh. */
    function applyUsage(usage, current) {
        currentUsage = usage;
        live = current;
        measurement = current ? {...usage, current: true} : null;
        showDatabase(measurement || {...usage, database_bytes: null});
    }

    /** Align the selector to the installation calendar and signal a clamped explicit period. */
    function acceptPeriod(history) {
        useHomeAssistantTimezone(history.timezone);
        if (!history.timezone) return true;
        period.set({start: history.start, end: history.end, min: history.calendar?.min_day, max: history.calendar?.max_day || localDate()});
        return !explicitPeriod || (period.value.start === history.start && period.value.end === history.end);
    }

    /** Use the card's measurement in the chart, including a live refresh across local midnight. */
    function renderResponse(history) {
        samples = history.samples;
        if (!live) {
            measurement = history.latest;
            showDatabase(measurement || {...currentUsage, database_bytes: null});
        }
        if (!history.timezone) {
            find("storage-history-summary").textContent = message("Waiting for the Home Assistant installation timezone. Refresh after the connection is restored.");
            return;
        }
        const window = chartWindow(history, measurement, live, period.value.start);
        samples = window.samples;
        renderHistory(window.start, history.end);
    }

    /** Replace the period only after confirming the asynchronous result still owns the view. */
    async function load(usage, current = false) {
        if (usage) applyUsage(usage, current);
        const version = ++requestVersion;
        clearHistory();
        find("storage-observation").replaceChildren();
        find("storage-history-summary").textContent = message("Loading database history…");
        try {
            const selected = period.value;
            const query = explicitPeriod ? new URLSearchParams({start: selected.start, end: selected.end}) : new URLSearchParams({period: "month"});
            const response = await fetch(base + `v1/storage/history?${query}`, {headers: {Authorization: `Bearer ${readToken()}`}, redirect: "error", cache: "no-store", signal: AbortSignal.timeout(READ_TIMEOUT_MILLISECONDS)});
            if (!response.ok) throw new Error();
            const history = await response.json();
            if (version !== requestVersion) return;
            if (!acceptPeriod(history)) return load();
            renderResponse(history);
        } catch {
            if (version !== requestVersion) return;
            clearHistory();
            find("storage-history-summary").textContent = message("Database history unavailable. Check the connection and choose Refresh to try again.");
        }
    }
    find("storage-observation").addEventListener("change", event => inspect(Number(event.target.value)));
    find("storage-history-chart").addEventListener("keydown", event => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key) || !samples.length || !chart) return;
        event.preventDefault();
        keyboardSelection = true;
        inspect(event.key === "Home" ? 0 : event.key === "End" ? samples.length - 1 : Math.max(0, Math.min(samples.length - 1, selected + (event.key === "ArrowRight" ? 1 : -1))));
        const index = chart.data.datasets[0].data.findIndex(point => point.row === samples[selected]);
        const point = chart.getDatasetMeta(0).data[index];
        const active = [{datasetIndex: 0, index}];
        chart.setActiveElements(active);
        chart.tooltip.setActiveElements(active, {x: point.x, y: point.y});
        chart.update();
    });
    find("storage-history-chart").addEventListener("pointerdown", () => { keyboardSelection = false; });
    find("storage-history-chart").addEventListener("pointermove", () => { keyboardSelection = false; });
    return load;
}
