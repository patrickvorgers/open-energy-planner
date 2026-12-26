/** Show each day's frozen forecast evidence separately from current model status. */
import {onBrowserSignOut} from "./browser-session-events.js";
import {createPeriodSelector} from "./period-selector.js";
import "./chart_theme.js";
import {qualityChart} from "./quality-chart.js";
import {when, dateLabel, localDate, useHomeAssistantTimezone, watchSourceNames} from "./display.js";
import {bindSettingsActions, sessionResponse} from "./settings-actions.js";
import {currentModelRows, renderCurrentModel} from "./quality-models.js";
import {qualityCalendarPage, readQualitySelection, saveQualitySelection} from "./quality-view-state.js";
import {message} from "./app-language.js";
bindSettingsActions();

const base = document.querySelector('meta[name="oep-api-base"]').content;
const find = (id) => document.getElementById(id);
let qualityDays = [];
const qualityDay = createPeriodSelector(find("quality-period"), {dayOnly: true, label: message("Forecast day"), onChange: show});
let token = "", cursor = null, requestVersion = 0, historyVersion = 0, charts = [], displayedDay = null;
onBrowserSignOut(() => { token = ""; });
/** Show missing or non-numeric measurements as unavailable instead of zero. */
const quantity = (value) => typeof value === "number" && Number.isFinite(value) ? value.toLocaleString(undefined, {maximumFractionDigits: 3}) : message("Unavailable");
let currentRows = new Map(), indexData = null;
const expandedModels = new Set();
const selectionKey = `forecast-quality-selection:${base}`;
let {subject, selections} = readQualitySelection(selectionKey), solarIds = new Set();

/** Store presentation preferences only, never credentials or source evidence. */
function remember() {
    saveQualitySelection(selectionKey, {subject, selections});
}

/** Never persist credentials or let an API error display stale evidence as current. */
async function api(path) {
    const response = await fetch(base + path, {headers: token ? {Authorization: `Bearer ${token}`} : {}, redirect: "error", cache: "no-store"});
    if (!response.ok) throw new Error(message("Cannot read forecast quality ({0}).", response.status));
    return response.json();
}
/** Render all HA/model text through textContent, never HTML. */
function paragraph(parent, value, className = "") {
    const node = document.createElement("p"); node.textContent = value; node.className = className; parent.append(node); return node;
}
/** Dispose previous graphs before presenting a new day or device. */
function clearGraphs() { for (const detail of document.querySelectorAll(".quality-current-model")) { if (detail.open) expandedModels.add(detail.dataset.modelSource); else expandedModels.delete(detail.dataset.modelSource); } for (const chart of charts) chart.destroy(); charts = []; find("quality-charts").replaceChildren(); }
/** Remove stale evidence while a new request is pending or failed. */
function clear() { clearGraphs(); displayedDay = null; find("quality-source").disabled = true; currentRows = new Map(); for (const id of ["quality-models", "quality-model-issue"]) find(id).replaceChildren(); }

/** Show current status without pretending the selected day has an archived graph. */
function renderModelWithoutArchive(row) {
    const article = document.createElement("article");
    const heading = document.createElement("h2");
    article.className = "chart-card";
    heading.textContent = row.label;
    article.append(heading);
    paragraph(article, message("Current model status: No midnight graph is available for this device on the selected day."));
    renderCurrentModel(article, row, expandedModels.has(row.id));
    find("quality-models").append(article);
}

/** Filter the same frozen daily evidence without changing the date or fetching a newer prediction. */
function renderSources() {
    clearGraphs();
    find("quality-models").replaceChildren();
    const selected = find("quality-source").value;
    const sources = (displayedDay?.series || []).filter(source => subjectOf(source) === subject && source.id === selected);
    const inProgress = displayedDay && Date.parse(displayedDay.as_of) < Date.parse(displayedDay.end);
    sources.forEach((source, index) => graph(source, index, inProgress));
    if (sources.length) return;
    const row = currentRows.get(selected);
    if (row && subjectOf(row) === subject) renderModelWithoutArchive(row);
    if (displayedDay) paragraph(find("quality-charts"), message("No midnight forecast was recorded for this day. New forecasts are captured automatically at the next midnight."));
}

/** Resolve stable source families independently of display labels. */
function subjectOf(source) {return source.scope || (source.id === "household" ? "household" : source.measurement_boundary || source.solarSelection || solarIds.has(source.id) ? "solar" : "devices");}

/** Translate app-owned titles while retaining configured source names. */
function sourceTitle(source) {
    if (subjectOf(source) === "household") return message(source.title || source.label);
    const match = source.generated_name ? /^Solar (\d+)$/.exec(source.title) : null;
    return match ? message("Solar {0}", match[1]) : source.title || source.label;
}

/** Identify the model fixed for a solar chart independently of the active model. */
function showOriginalSolarModel(article, source, day) {
    if (subjectOf(source) === "solar") paragraph(article, message("Forecast used on {0}: {1}", dateLabel(day), message(source.model_label)), "quality-original-model");
}

/** Keep one selection per subject while the calendar day remains shared. */
function devices(data) {
    const input = find("quality-source");
    const available = new Map([...currentRows.values(), ...(data.series || [])].filter(source => subjectOf(source) === subject).map(source => [source.id, sourceTitle(source)]));
    input.replaceChildren();
    for (const [value, label] of available) {const option = document.createElement("option"); option.value = value; option.textContent = label; input.append(option);}
    input.value = available.has(selections[subject]) ? selections[subject] : available.keys().next().value || "";
    selections[subject] = input.value;
    input.disabled = !available.size;
    find("quality-source-label").hidden = subject === "household";
    find("quality-appliance-settings").hidden = subject === "solar";
    find("quality-source-title").textContent = message(subject === "solar" ? "Solar source" : "Device");
    input.setAttribute("aria-label", find("quality-source-title").textContent);
    for (const button of document.querySelectorAll("#quality-subjects button")) button.setAttribute("aria-pressed", String(button.dataset.subject === subject));
}

/** Identify repeated local times consistently across chart endpoints. */
function evidenceTimeFor(rows) {
    // Unique instants share occurrence labels across table rows and tooltip endpoints.
    const localHours = new Map(), hourOccurrences = new Map();
    const instants = [...new Set(rows.flatMap(row => [Date.parse(row.start), Date.parse(row.end)]))].sort((left, right) => left - right);
    for (const instant of instants) {
        const label = when(instant), hours = localHours.get(label) || [];
        hours.push(instant); localHours.set(label, hours);
    }
    for (const hours of localHours.values()) {
        if (hours.length > 1) hours.forEach((instant, occurrence) => hourOccurrences.set(instant, message(" ({0} of {1})", occurrence + 1, hours.length)));
    }
    /** Keep endpoint formatting while identifying repeated local wall times without timezone names. */
    return (value, options = {}) => when(value, options) + (hourOccurrences.get(Date.parse(value)) || "");
}

/** Describe the archived daily totals and whether the measurements can be compared. */
function renderDailyTotals(article, daily) {
    const totals = document.createElement("dl"); totals.className = "quality-daily quality-summary";
    const complete = daily.measured_kwh != null && !daily.evaluation_issue;
    for (const [label, value] of [
        [message("Day forecast"), `${quantity(daily.predicted_kwh)} kWh`],
        [message("Measured"), daily.measured_kwh == null ? message("Awaiting complete day") : `${quantity(daily.measured_kwh)} kWh`],
        [message("Difference"), complete ? `${quantity(daily.error_kwh)} kWh` : message("Not scored yet")],
    ]) {
        const item = document.createElement("div"), term = document.createElement("dt"), description = document.createElement("dd");
        term.textContent = label; description.textContent = value; item.append(term, description); totals.append(item);
    }
    article.append(totals);
}

/** Explain the completeness of the archived measurement intervals. */
function renderDailyCoverage(article, source, inProgress) {
    const measuredDay = source.coverage.hours > 0 && source.coverage.measured_hours === source.coverage.hours;
    paragraph(article, !inProgress && measuredDay
        ? message("Complete day: {0} of {1} hours measured.", source.coverage.measured_hours, source.coverage.hours)
        : message("{0}: {1} of {2} hours measured. Daily accuracy waits for complete comparable evidence.", message(inProgress ? "Day in progress" : "Incomplete measurements"), source.coverage.measured_hours, source.coverage.hours), "quality-coverage");
    const issue = source.daily.evaluation_issue;
    if (issue) paragraph(article, message(issue), "balance-warning");
}

/** Compare the original forecast model with alternatives for the same day. */
function modelComparison(source) {
    const comparison = document.createElement("div"); comparison.className = "table-scroll quality-comparison"; comparison.tabIndex = 0; comparison.setAttribute("role", "region"); comparison.setAttribute("aria-label", message("Model comparison for this day"));
    const modelsTable = document.createElement("table"), caption = document.createElement("caption"); caption.textContent = message("Model comparison for this day"); modelsTable.append(caption);
    const modelHead = document.createElement("tr");
    for (const label of [message("Model"), message("Day forecast (kWh)"), message("Difference (kWh)"), message("MAE (kWh/hour)")]) {const cell = document.createElement("th"); cell.scope = "col"; cell.textContent = label; modelHead.append(cell);}
    const modelHeader = document.createElement("thead"); modelHeader.append(modelHead); modelsTable.append(modelHeader);
    const modelBody = document.createElement("tbody");
    for (const [index, model] of [source, ...(source.alternatives || [])].entries()) {const line = document.createElement("tr"); for (const value of [message(model.model_label) + (index ? "" : message(": Original choice")), quantity(model.daily?.predicted_kwh), quantity(model.daily?.error_kwh), quantity(model.metrics.mae_kwh)]) {const cell = document.createElement("td"); cell.textContent = value; line.append(cell);} modelBody.append(line);}
    modelsTable.append(modelBody); comparison.append(modelsTable);
    return comparison;
}

/** Plot archived numeric evidence. Null actuals remain gaps instead of measured zeros.
 * Measured bars and forecast lines retain their hourly kWh values. Lines never bridge missing hours.
 * Accessible responsive controls toggle each series independently. Tooltips list each series once.
 * The physical lower bound is zero. Only the upper end receives clearance.
 */
function graph(source, index, inProgress) {
    const evidenceTime = evidenceTimeFor(source.rows);
    const title = sourceTitle(source);
    const article = document.createElement("article"), heading = document.createElement("h2"), wrap = document.createElement("div"), canvas = document.createElement("canvas");
    article.className = "chart-card"; heading.textContent = title; article.append(heading);
    showOriginalSolarModel(article, source, displayedDay.day);
    renderDailyTotals(article, source.daily);
    renderDailyCoverage(article, source, inProgress);
    canvas.id = `quality-chart-${index}`; canvas.setAttribute("role", "img"); canvas.setAttribute("aria-label", message("{0}: Original predicted and measured hourly energy", title));
    const plot = document.createElement("div"); plot.className = "chart-plot";
    wrap.className = "chart-wrap"; wrap.append(canvas); plot.append(wrap); article.append(plot); find("quality-charts").append(article);
    charts.push(qualityChart(canvas, plot, source, displayedDay, evidenceTime, title));
    article.append(modelComparison(source));
    const current = currentRows.get(source.id);
    if (current) renderCurrentModel(article, current, expandedModels.has(source.id));
}

/** Describe archived evidence status separately from the available current-model rows. */
function dailyStatus(data, day) {
    if (!day) {
        return currentRows.size
            ? message("No daily forecasts available yet. Current model status is shown below.")
            : message("No daily forecasts or current model status available yet.");
    }
    const recorded = message(data.captured_at ? "Recorded" : "Unavailable");
    const issues = data.issues.length ? `: ${data.issues.map(issue => message(issue)).join(": ")}` : "";
    return message("Day {0}: Midnight forecast: {1}: Evidence checked: {2}{3}", dateLabel(data.day), recorded, when(data.as_of), issues);
}

/** Install one consistent day response and refresh the source choices in its timezone. */
function applyDayEvidence(data, selection, day) {
    useHomeAssistantTimezone(data.timezone);
    currentRows = currentModelRows(data.current_models, selection);
    find("quality-model-issue").textContent = selection.issue === "model_selection_archive_unreadable"
        ? message("Model selection archive is unreadable. Baseline retained. Inspect application logs.")
        : selection.issue ? message(selection.issue) : "";
    solarIds = new Set((data.current_models?.solar?.configuration?.sources || []).map(source => source.source_id));
    displayedDay = day ? data : null;
    devices(data);
    renderSources();
    find("quality-status").textContent = dailyStatus(data, day);
}

/** Discard evidence from the previous day before showing a load failure. */
function showError(error) {
    clear();
    find("quality-status").textContent = message(error.message);
}

/** Load the selected day and model choices while ignoring any superseded response. */
async function show() {
    const version = ++requestVersion;
    const day = qualityDay.value.start;
    clear();
    find("quality-status").textContent = message("Loading daily forecast evidence…");
    try {
        const [data, selection] = await Promise.all([
            day ? api(`v1/forecast-quality/days/${encodeURIComponent(day)}`) : Promise.resolve(indexData),
            api("v1/models"),
        ]);
        if (version !== requestVersion) return false;
        applyDayEvidence(data, selection, day);
        return true;
    } catch (error) {
        if (version === requestVersion) showError(error);
        return false;
    }
}

/** Merge available dates while keeping the selected day and older-page cursor. */
function applyCalendarPage(page, previous, older) {
    if (page.timezone) useHomeAssistantTimezone(page.timezone);
    const calendar = qualityCalendarPage(page.days, older ? qualityDays : [], previous, localDate());
    qualityDays = calendar.availableDays;
    qualityDay.set(calendar);
    indexData = page;
    cursor = page.next_before;
    find("quality-older").disabled = !cursor;
    find("quality-older").hidden = !cursor;
}

/** Report failures only while this calendar request still owns the status. */
function ownsCalendarError(version, dayVersion) {
    return version === historyVersion && (!qualityDay.value.start || dayVersion === requestVersion);
}

/** Load available forecast days without overriding a newer evidence request. */
async function load(older = false) {
    const version = ++historyVersion;
    const dayVersion = ++requestVersion;
    clear();
    find("quality-status").textContent = message("Loading forecast days…");
    try {
        const page = await api("v1/forecast-quality/days" + (older && cursor ? `?before=${encodeURIComponent(cursor)}` : ""));
        if (version !== historyVersion) return;
        const previous = qualityDay.value.start;
        applyCalendarPage(page, previous, older);
        // Keep a newer selection's evidence while adding the returned dates to its calendar.
        if (!previous || dayVersion === requestVersion) await show();
    } catch (error) {
        if (ownsCalendarError(version, dayVersion)) showError(error);
    }
}
find("connect").onsubmit = (event) => { event.preventDefault(); token = find("token").value; load(); };
find("quality-source").onchange = () => {selections[subject] = find("quality-source").value; remember(); renderSources();};
for (const button of document.querySelectorAll("#quality-subjects button")) button.onclick = () => {subject = button.dataset.subject; devices(displayedDay || {}); remember(); renderSources();};
find("quality-refresh").onclick = () => load(); find("quality-older").onclick = () => load(true);
sessionResponse(base).then((response) => response.json()).then((session) => { useHomeAssistantTimezone(session.timezone); watchSourceNames(() => sessionResponse(base).then(response => response.json()), show, session.source_names_revision); const authenticated = session.ingress || session.authenticated; find("connect").hidden = Boolean(authenticated); if (authenticated) load(); }).catch((error) => { find("quality-status").textContent = message(error.message); });
