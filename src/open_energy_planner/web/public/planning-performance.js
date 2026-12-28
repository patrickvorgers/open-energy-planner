import {BROWSER_SIGN_IN_EVENT, onBrowserSignOut} from "./browser-session-events.js";
import {createPeriodSelector} from "./period-selector.js";
/** Read-only measured calculation history. Missing progress never becomes a fictional first plan. */
import "./chart_theme.js";
import {when, dateLabel, optionLabel, money, percentage, localDate, nextDate, useHomeAssistantTimezone} from "./display.js";
import {calendarDayStart} from "./chart_days.js";
import {bindSettingsActions} from "./settings-actions.js";
import {bindSolverCapture} from "./solver-capture.js";
import {message} from "./app-language.js";
bindSettingsActions();
const find = id => document.getElementById(id);
const performanceDay = createPeriodSelector(find("performance-period"), {dayOnly: true, label: message("Calculation day"), describedBy: "performance-retention", onChange: load});
const base = document.querySelector('meta[name="oep-api-base"]').content;
const seconds = value => Number.isFinite(value) ? `${value.toLocaleString(undefined,{maximumFractionDigits:1})} s` : message("Not recorded");
const MINUTE_MILLISECONDS = 60 * 1000;
let clockOccurrences = new Map();
/** Distinguish repeated installation-local minutes without displaying timezone names. */
const occurrence = value => clockOccurrences.get(Math.floor(new Date(value).getTime()/MINUTE_MILLISECONDS)) || "";
const clock = value => when(value,{hour:"2-digit",minute:"2-digit",hourCycle:"h23"}) + occurrence(value);
const bottomLegend = {id:"performanceBottomLegend",beforeLayout(chart){chart.options.plugins.legend.position="bottom";}};
const QUARTER_MILLISECONDS = 15 * MINUTE_MILLISECONDS;
const chartStart = row => row.quarterStart ?? Date.parse(row.started_at);
const archivedCalculation = id => rows.find(row => row.id === id) || (precedingCalculation?.id === id ? precedingCalculation : null);
const quarterStart = start => Math.floor(start / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS;
const MAX_TIME_LABELS = 8;
const CALCULATION_READ_TIMEOUT_MILLISECONDS = 5000;
const CAPTURE_LINK_RETRY_MS = 2000;
const CAPTURE_LINK_READS = 4;
const pendingReads = new Map();
/** Identify only the app-owned authentication failure, never arbitrary exception messages. */
class ConnectionRequiredError extends Error {}
/** Identify an expired or removed observation without displaying any server payload. */
class CalculationUnavailableError extends Error {}
/** Present only owned read failures and expose Connect only for an actual authentication failure. */
function reportReadFailure(target, error, fallback = "Calculation history could not be loaded. Try Refresh.") {
 if (error instanceof ConnectionRequiredError) {
  find("connect").hidden = false;
  find(target).textContent = message("Connect to read calculation history.");
 } else {
  find(target).textContent = error instanceof CalculationUnavailableError
   ? message("These calculation details are no longer available. Refresh history and choose a recent day.")
   : message(fallback);
 }
}
let token = "", chart = null, detailChart = null, rows = [], requestVersion = 0, detailVersion = 0, plottedRows = [], loading = false, selectedId = null, selectedIndex = 0, detailId = null, loadedDay = null;
let manualDetailId = null, availableCaptureId = null, activeRefresh = null, precedingCalculation = null;
onBrowserSignOut(() => {
 token = "";
 for (const read of pendingReads.values()) {
  read.token = "";
  read.controller.abort();
 }
 pendingReads.clear();
});
const solverCapture = bindSolverCapture(base, {
 onChange(identity) {
  availableCaptureId = identity;
  refreshCaptureMarker();
 },
 onRecorded: correlateCapture,
 onView: inspectCapturedCalculation,
});

/** Map an unsuccessful status to the page-owned failure categories. */
function rejectRead(status, context) {
 if (status === 401) throw new ConnectionRequiredError();
 if (context === "detail" && [404, 410].includes(status)) {
  throw new CalculationUnavailableError();
 }
 throw new Error();
}

/** Use the new read's deadline after its cancelled predecessor releases the request. */
async function fetchCalculationRead(current, context, previous) {
 if (previous) await previous.promise.catch(() => {});
 const {signal} = current.controller;
 signal.throwIfAborted();
 const deadline = setTimeout(() => current.controller.abort(), CALCULATION_READ_TIMEOUT_MILLISECONDS);
 try {
  const response = await fetch(base + current.path, {
   headers: current.token ? {Authorization: `Bearer ${current.token}`} : {},
   redirect: "error", cache: "no-store", signal,
  });
  if (!response.ok) {
   // Sign-out can already have aborted the body of this unauthorized response.
   await response.body?.cancel().catch(() => {});
   rejectRead(response.status, context);
  }
  return await response.json();
 } finally {
  clearTimeout(deadline);
 }
}

/** Share identical reads and settle cancelled predecessors before replacing their evidence context. */
async function api(path, context) {
 const previous = pendingReads.get(context);
 if (previous?.path === path && previous.token === token && !previous.controller.signal.aborted) {
  return previous.promise;
 }
 previous?.controller.abort();
 const current = {path, token, controller: new AbortController()};
 current.promise = fetchCalculationRead(current, context, previous);
 pendingReads.set(context, current);
 try {
  return await current.promise;
 } finally {
  if (pendingReads.get(context) === current) pendingReads.delete(context);
 }
}

const INPUT_TRANSITION_MARKERS = ["changed", "expired", "unavailable"];
const REJECTED_CANDIDATES = new Set(["candidate_rejected", "consumption_objective_rejected"]);
/** State facts only. Solver termination does not establish the cause of a slow calculation. */
function outcome(row) {
 if (row.reason === "published") {
  return row.stop_reason === "time_limit" ? "Plan available: Time budget reached" : "Plan available";
 }
 if (INPUT_TRANSITION_MARKERS.some(marker => row.reason.includes(marker))) {
  return "Not published: Inputs changed or became unavailable";
 }
 if (REJECTED_CANDIDATES.has(row.reason)) return "No plan published";
 const timeBudgetReached = row.stop_reason?.includes("time_limit") || row.stop_reason === "worker_timeout";
 return timeBudgetReached ? "No plan published: Time budget reached" : "No plan published";
}

/** Remove the current detail and cancel its now irrelevant request. */
function clearDetail() {
 detailVersion++;
 detailId = null;
 pendingReads.get("detail")?.controller.abort();
 detailChart?.destroy();
 detailChart = null;
 find("calculation-detail").hidden = true;
 find("calculation-selection").hidden = true;
}

/** Reflect the inspected calculation independently of the focused keyboard bar. */
function prepareDetail(row, reveal) {
 detailId = row.id;
 detailChart?.destroy();
 detailChart = null;
 find("calculation-content").hidden = true;
 find("calculation-retry").hidden = true;
 find("calculation-cost").open = false;
 find("calculation-technical").open = false;
 find("calculation-summary").textContent = message("Loading calculation details.");
 find("calculation-heading").textContent = message("Calculation");
 find("calculation-time").textContent = `${dateLabel(localDate(row.started_at))}, ${clock(row.started_at)}`;
 find("calculation-selection").textContent = message("Selected calculation {0}", clock(row.started_at));
 find("calculation-selection").hidden = false;
 find("calculation-detail").hidden = false;
 chart?.draw();
 if (reveal && matchMedia("(max-width:640px)").matches) find("calculation-heading").focus();
}

/** Fill a description list using only text nodes for archived values. */
function fillFacts(list, entries) {
 list.replaceChildren();
 for (const [label, value] of entries) {
  const group = document.createElement("div"), term = document.createElement("dt"), description = document.createElement("dd");
  term.textContent = message(label);
  description.textContent = value;
  group.append(term, description);
  list.append(group);
 }
}

/** Keep unrecorded optional diagnostics out of the default summary. */
function renderCalculationFacts(row, attempts) {
 const values = [[message("Strategy"), message(row.strategy === "minimize consumption" ? "Minimize consumption" : "Minimize cost")]];
 if (Number.isFinite(row.intervals)) values.push([message("Calculation intervals"), row.intervals]);
 if (Number.isFinite(row.build_seconds)) values.push([message("Preparation"), seconds(row.build_seconds)]);
 if (Number.isFinite(row.first_candidate_seconds)) values.push([message("First candidate observed"), seconds(row.first_candidate_seconds)]);
 for (const [label, , , , , reserve] of attempts) {
  if (!Number.isInteger(reserve?.checkpoint) || !Number.isInteger(reserve.native_proved) || !Number.isInteger(reserve.reused)) continue;
  const name = message(label.startsWith("Fallback") ? "Fallback reserve checks" : "Primary reserve checks");
  values.push([name, message("Reached check {0}. Solver proved {1}. Reused {2}.", reserve.checkpoint, reserve.native_proved, reserve.reused)]);
 }
 fillFacts(find("calculation-facts"), values);
}

const STOP_LABELS = {
 ev_service_time_limit: "EV charging time limit reached",
 ev_service_unproven: "EV charging schedule could not be verified",
 reserve_recovery_time_limit: "Battery reserve time limit reached",
 battery_calibration_time_limit: "Battery calibration time limit reached",
};

/** Give each completed attempt its own duration, budget and stop reason. */
function calculationAttempts(row) {
 const attempt = row.ev_fallback_attempt;
 if (!attempt) {
  return [["Primary calculation", row.duration_seconds, row.time_limit_seconds, row.stop_reason,
   row.timeout_progress, row.reserve_proof]];
 }
 return [
  ["Primary calculation with EV scheduling", attempt.primary_seconds, attempt.primary_budget_seconds, attempt.primary_reason, attempt.primary_timeout_progress, attempt.primary_reserve_proof],
  ["Fallback calculation without EV scheduling", attempt.fallback_seconds, attempt.fallback_budget_seconds, attempt.fallback_reason, attempt.fallback_timeout_progress, attempt.fallback_reserve_proof],
 ];
}

const WORKER_PHASES = {
 worker_startup: "worker startup", model_build: "model preparation", reserve: "battery reserve recovery",
 thermal: "thermal planning", appliances: "appliance scheduling", ev: "EV charging",
 calibration: "battery calibration", consumption: "consumption optimization", financial: "cost optimization",
 result_assembly: "result preparation", ere_comparison: "ERE comparison", result_return: "result transfer",
};

/** Refine a generic worker timeout only when the last reported phase is known. */
function stopLabel(reason, progress) {
 if (reason !== "worker_timeout") return message(STOP_LABELS[reason] ?? optionLabel(reason));
 const phase = WORKER_PHASES[progress?.phase];
 return phase ? message("Worker time limit reached. Last reported phase was {0}.", message(phase)) : message("Worker time limit reached");
}

/** Present the recorded attempt before any optional diagnostics. */
function renderCalculationAttempts(attempts) {
 const container = find("calculation-attempts");
 container.replaceChildren();
 for (const [label, elapsed, budget, reason, progress] of attempts) {
  const section = document.createElement("section"), header = document.createElement("header");
  const title = document.createElement("h4"), status = document.createElement("p"), facts = document.createElement("dl");
  section.className = "calculation-attempt";
  title.textContent = message(label);
  if (reason) status.textContent = stopLabel(reason, progress);
  status.classList.toggle("failure", reason === "worker_timeout" || Boolean(reason?.includes("time_limit")));
  header.append(title, status);
  const values = [];
  if (Number.isFinite(elapsed)) values.push([message("Elapsed"), seconds(elapsed)]);
  if (Number.isFinite(budget)) values.push([message("Solver budget"), seconds(budget)]);
  fillFacts(facts, values);
  section.append(header, facts);
  container.append(section);
 }
}

/** Give only the checks supported by the recorded phases. */
function renderCalculationAdvice(attempts) {
 const reasons = attempts.map(([, , , reason, progress]) => (
  reason === "worker_timeout" ? progress?.phase : reason
 ));
 const ev = reasons.some(reason => ["ev", "ev_service_time_limit", "ev_service_unproven"].includes(reason));
 const reserve = reasons.some(reason => ["reserve", "reserve_recovery_time_limit"].includes(reason));
 const hasAdvice = ev || reserve;
 const list = find("calculation-checks");
 list.replaceChildren();
 find("calculation-advice").hidden = !hasAdvice;
 find("calculation-action").hidden = !ev;
 const checks = [];
 if (ev) checks.push(message("In Settings → Appliances, verify the vehicle and charge point power limits against your equipment."));
 if (reserve) checks.push(message("Compare the battery charge reported in Home Assistant with your inverter. In Settings → Installation, verify the planning reserve and battery charging limit."));
 if (hasAdvice) checks.push(message("In Settings → Installation, verify that Maximum grid import matches your permitted connection limit."));
 for (const check of checks) {
  const item = document.createElement("li");
  item.textContent = check;
  list.append(item);
 }
}

/** Report the model's bound only when the last sample supplies one. */
function improvementBound(last, unit) {
 if (last?.best_bound == null) return message("Remaining possible improvement was not recorded.");
 const absoluteGap = Math.max(0, last.objective - last.best_bound);
 const relativeGap = Math.abs(last.objective) > 0
  ? ` (${percentage(100 * absoluteGap / Math.abs(last.objective))})`
  : "";
 return message("Remaining possible improvement according to the model: Up to {0} {1}{2}. This is a quality bound, not percentage completed. Physical checks remain separate.", money(absoluteGap), unit, relativeGap);
}

/** Keep the originally observed candidate costs distinct from the optional bound series. */
function createImprovementChart(samples, unit) {
 return new Chart(find("improvement-chart"), {
  plugins: [bottomLegend], type: "line",
  data: {datasets: [
   {label: message("Candidate cost ({0})", unit), data: samples.map(sample => ({x: sample.elapsed_seconds, y: sample.objective})),
    borderColor: "#087f8c", backgroundColor: "#087f8c", stepped: "before", pointRadius: 2},
   {label: message("Best possible bound ({0})", unit), data: samples.map(sample => ({x: sample.elapsed_seconds, y: sample.best_bound})),
    borderColor: "#b7791f", borderDash: [6, 4], stepped: "before", pointRadius: 0, spanGaps: false},
  ]},
  options: {
   responsive: true, maintainAspectRatio: false, animation: false,
   scales: {x: {type: "linear", min: 0, title: {display: true, text: message("Elapsed seconds")}}, y: {ticks: {callback: money}}},
   plugins: {tooltip: {callbacks: {
    title: items => seconds(items[0].parsed.x),
    label: item => `${item.dataset.label}: ${money(item.parsed.y)}`,
   }}},
  },
 });
}

/** Expose each observed sample as accessible elapsed time, cost and bound cells. */
function renderSampleTable(samples) {
 const table = find("calculation-samples");
 table.replaceChildren();
 for (const sample of samples) {
  const item = document.createElement("tr");
  for (const value of [seconds(sample.elapsed_seconds), money(sample.objective), money(sample.best_bound)]) {
   const cell = document.createElement("td");
   cell.textContent = value;
   item.append(cell);
  }
  table.append(item);
 }
}

/** A chart requires a measured cost change at a later timestamp. */
function hasCostHistory(samples) {
 const first = samples.find(sample => Number.isFinite(sample.elapsed_seconds) && Number.isFinite(sample.objective));
 return Boolean(first && samples.some(sample => Number.isFinite(sample.elapsed_seconds)
  && Number.isFinite(sample.objective) && sample.elapsed_seconds > first.elapsed_seconds
  && sample.objective !== first.objective));
}

/** Keep uninformative cost plots out of the calculation details. */
function renderCostHistory(row) {
 const details = find("calculation-cost"), samples = row.progress || [];
 details.hidden = !hasCostHistory(samples);
 details.ontoggle = null;
 if (details.hidden) return;
 const first = samples[0], last = samples.at(-1), unit = row.currency || message("contract currency");
 find("calculation-cost-note").textContent = message("Observed cost reduction: {0} {1}.", money(Math.max(0, first.objective - last.objective)), unit);
 find("calculation-proof").textContent = improvementBound(last, unit);
 renderSampleTable(samples);
 details.ontoggle = () => {
  if (details.open && !details.hidden && !detailChart) detailChart = createImprovementChart(samples, unit);
 };
}

/** Surface plan publication before explaining stages and optional measurements. */
function renderDetail(row) {
 const fallbackPublished = row.reason === "published" && row.ev_fallback_attempt?.used;
 const [result, qualifier] = outcome(row).split(": ");
 find("calculation-heading").textContent = fallbackPublished ? message("Fallback plan published") : message(result);
 const explanation = fallbackPublished ? message("EV scheduling deferred") : qualifier ? message(qualifier) : "";
 const elapsed = message("Total calculation {0}.", seconds(row.duration_seconds));
 find("calculation-summary").textContent = explanation ? message("{0}. {1}", explanation, elapsed) : elapsed;
 const attempts = calculationAttempts(row);
 renderCalculationAttempts(attempts);
 renderCalculationAdvice(attempts);
 renderCalculationFacts(row, attempts);
 renderCostHistory(row);
 find("calculation-content").hidden = false;
}

/** Ignore late results from a previously selected calculation or day. */
async function detail(row, reveal = true) {
 const version = ++detailVersion;
 prepareDetail(row, reveal);
 try {
  const observation = await api(`v1/planning-performance/${encodeURIComponent(row.id)}`, "detail");
  if (version === detailVersion) renderDetail(observation);
 } catch (error) {
  if (version !== detailVersion) return;
  reportReadFailure("calculation-summary", error, "Calculation details could not be loaded. Try again.");
  find("calculation-retry").hidden = error instanceof CalculationUnavailableError || error instanceof ConnectionRequiredError;
 }
}

/** Expose the selected archived calculation directly on the interactive chart. */
function renderSelection() {
 const canvas = find("performance-chart");
 selectedIndex = Math.max(0, plottedRows.findIndex(row => row.id === selectedId));
 const disabled = loading || !plottedRows.length;
 canvas.tabIndex = disabled ? -1 : 0;
 canvas.setAttribute("aria-disabled", String(disabled));
 canvas.setAttribute("aria-valuemax", Math.max(0, plottedRows.length - 1));
 canvas.setAttribute("aria-valuenow", selectedIndex);
 const row = plottedRows[selectedIndex];
 selectedId = row?.id || null;
 canvas.setAttribute("aria-valuetext", row ? message("Calculation {0} of {1}: {2}: {3}: {4}", selectedIndex + 1, plottedRows.length, clock(row.started_at), message(outcome(row)), seconds(row.duration_seconds)) : message("No calculation selected."));
 find("performance-selected").textContent = row ? message("{0}{1}: {2}: Total {3}: {4}", when(row.started_at), occurrence(row.started_at), message(outcome(row)), seconds(row.duration_seconds), row.first_candidate_seconds == null ? message("First candidate time not recorded.") : message("First candidate {0}: Further calculation {1}", seconds(row.first_candidate_seconds), seconds(Math.max(0,row.duration_seconds-row.first_candidate_seconds)))) : message("No calculation selected.");
}
/** Highlight only visible bands and leave detail access available when the legend hides them. */
function showActiveHistoryTooltip(index) {
 const active = chart.getSortedVisibleDatasetMetas()
  .filter(meta => meta.type === "bar" && Number.isFinite(chart.data.datasets[meta.index].data[index]?.y))
  .map(meta => ({datasetIndex: meta.index, index}));
 const first = active[0];
 const point = first ? chart.getDatasetMeta(first.datasetIndex).data[index] : null;
 chart.setActiveElements(active);
 chart.tooltip.setActiveElements(active, {x: point?.x || 0, y: point?.y || 0});
 chart.update();
}

/** Reflect the selection in the slider before exposing its grouped tooltip. */
function showSelection() {
 if (loading || !chart || !plottedRows.length) return;
 const index = selectedIndex;
 selectedId = plottedRows[index]?.id || null;
 renderSelection();
 showActiveHistoryTooltip(index);
}

/** Open exactly the selected recorded calculation, including when all plotted series are hidden. */
function openSelection() {
 const row = plottedRows[selectedIndex];
 if (!loading && row) inspectCalculation(row);
}

/** Number repeated wall-clock minutes in chronological order across a DST fallback. */
function repeatedClockOccurrences(historyRows) {
 const clocks = new Map(), occurrences = new Map();
 const minutes = [...new Set(historyRows.map(row => Math.floor(Date.parse(row.started_at) / MINUTE_MILLISECONDS)))];
 for (const minute of minutes.sort((left, right) => left - right)) {
  const label = when(minute * MINUTE_MILLISECONDS, {hour: "2-digit", minute: "2-digit"});
  const instants = clocks.get(label) || [];
  instants.push(minute);
  clocks.set(label, instants);
 }
 for (const instants of clocks.values()) {
  if (instants.length <= 1) continue;
  instants.forEach((minute, index) => occurrences.set(minute, message(" ({0} of {1})", index + 1, instants.length)));
 }
 return occurrences;
}

/** Record chart widths on the quarter-hour scale, regardless of optional recorded starts. */
function quarterWidths(minimum) {
 return {
  id: "quarterWidths",
  afterDatasetsUpdate(source) {
   for (const meta of source.getSortedVisibleDatasetMetas()) {
    if (meta.type !== "bar") continue;
    const axis = source.scales.x;
    const width = Math.abs(axis.getPixelForValue(minimum + QUARTER_MILLISECONDS) - axis.getPixelForValue(minimum)) * 0.9;
    for (const bar of meta.data) bar.width = width;
   }
  },
 };
}

/** Mark the bar whose details are shown, even if its data series is hidden. */
function inspectedCalculationMarker() {
 return {
  id: "inspectedCalculationMarker",
  beforeDatasetsDraw(source) {
   const row = plottedRows.find(item => item.id === detailId);
   if (!row) return;
   const {ctx, chartArea, scales: {x}} = source;
   const center = x.getPixelForValue(chartStart(row));
   const width = Math.max(6, Math.abs(x.getPixelForValue(x.min + QUARTER_MILLISECONDS) - x.getPixelForValue(x.min)));
   const left = Math.max(chartArea.left, center - width / 2);
   const right = Math.min(chartArea.right, center + width / 2);
   ctx.save();
   ctx.fillStyle = "#dceffa";
   ctx.strokeStyle = "#006da6";
   ctx.fillRect(left, chartArea.top, right - left, chartArea.bottom - chartArea.top);
   ctx.strokeRect(left, chartArea.top, right - left, chartArea.bottom - chartArea.top);
   ctx.restore();
  },
 };
}

/** Mark only the calculation whose capture is still stored locally. */
function hasCapture(row) {
 if (loading || activeRefresh) return false;
 return Boolean(availableCaptureId && row.capture_id === availableCaptureId);
}

/** Draw a small marker at the top of the matching visible bar. */
function solverCaptureMarker() {
 return {
  id: "solverCaptureMarker",
  afterDatasetsDraw(source) {
   const index = plottedRows.findIndex(hasCapture);
   if (index < 0) return;
   const points = source.getSortedVisibleDatasetMetas()
    .filter(meta => meta.type === "bar" && Number.isFinite(source.data.datasets[meta.index].data[index]?.y))
    .map(meta => meta.data[index]);
   if (!points.length) return;
   const {ctx, chartArea} = source;
   const top = Math.min(...points.map(point => point.y));
   ctx.save();
   ctx.fillStyle = "#21836d";
   ctx.strokeStyle = "#fff";
   ctx.beginPath();
   ctx.arc(points[0].x, Math.max(chartArea.top + 6, top - 7), 5, 0, 2 * Math.PI);
   ctx.fill();
   ctx.stroke();
   ctx.restore();
  },
 };
}

/** Keep the accessible legend and capture action aligned with the visible day. */
function refreshCaptureMarker() {
 solverCapture.match(loading || activeRefresh ? [] : rows);
 find("solver-capture-legend").hidden = !plottedRows.some(hasCapture);
 chart?.draw();
}

/** Retry a few times while the queued archive write catches up to the saved file. */
function correlateCapture(identity, day = performanceDay.value.start, reads = CAPTURE_LINK_READS) {
 if (identity !== availableCaptureId || day !== performanceDay.value.start) return;
 if (day === loadedDay && rows.some(row => row.capture_id === identity)) return;
 if (!loading) load();
 if (reads > 1) setTimeout(() => correlateCapture(identity, day, reads - 1), CAPTURE_LINK_RETRY_MS);
}

/** Keep explicit selection across future refreshes. */
function inspectCalculation(row, reveal = true) {
 manualDetailId = row.id;
 selectedId = row.id;
 renderSelection();
 return detail(row, reveal);
}

/** Show the captured calculation even when additional rounds were filtered out. */
function inspectCapturedCalculation(row) {
 if (loading) return;
 if (!plottedRows.some(item => item.id === row.id)) {
  find("performance-extra").checked = true;
  render();
 }
 inspectCalculation(row, false);
 find("calculation-heading").focus();
 find("calculation-detail").scrollIntoView({block: "start"});
}

/** Build whole-quarter ticks over the actual installation-local day length. */
function historyTimeAxis(minimum, maximum) {
 return {
  type: "linear", offset: false, min: minimum, max: maximum, stacked: true,
  afterBuildTicks(scale) {
   const stride = Math.ceil((maximum - minimum) / QUARTER_MILLISECONDS / (MAX_TIME_LABELS - 1)) * QUARTER_MILLISECONDS;
   scale.ticks = [];
   for (let time = minimum; time <= maximum; time += stride) scale.ticks.push({value: time});
  },
  ticks: {
   maxTicksLimit: MAX_TIME_LABELS, maxRotation: 0, minRotation: 0,
   callback: value => when(value, {hour: "2-digit", minute: "2-digit", hourCycle: "h23"}),
  },
 };
}

/** Describe the complete observation in the focused timestamp tooltip. */
function historyTooltip() {
 return {
  mode: "index", intersect: true,
  filter: item => item.dataset.type !== "line" && Number.isFinite(item.parsed.y),
  callbacks: {
   title: items => {
    const row = plottedRows[items[0]?.dataIndex];
    return row ? when(row.started_at, {year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit"}) + occurrence(row.started_at) : "";
   },
   label: item => `${item.dataset.label}: ${seconds(item.parsed.y)}`,
   afterBody: items => {
    if (!items.length) return [];
    const row = plottedRows[items[0].dataIndex];
    const missingTime = row.first_candidate_seconds == null ? [message("First candidate time not recorded.")] : [];
    const capture = hasCapture(row) ? [message("Solver capture available")] : [];
    const timing = row.quarterStart == null ? [] : [message(
     Date.parse(row.started_at) < row.quarterStart
      ? "Started before the quarter-hour boundary"
      : "Started after the quarter-hour boundary"
    )];
    return [message("Total calculation: {0}", seconds(row.duration_seconds)), ...missingTime, message(outcome(row)), ...capture, ...timing];
   },
  },
 };
}

/** Mark a solid projected bar with a contrasting dotted overlay. */
function quarterPattern(context, color) {
 const tile = document.createElement("canvas");
 tile.width = tile.height = 5;
 const dots = tile.getContext("2d");
 dots.fillStyle = color;
 dots.fillRect(0, 0, tile.width, tile.height);
 dots.fillStyle = "rgba(255,255,255,0.8)";
 dots.beginPath();
 dots.arc(2.5, 2.5, 1.1, 0, 2 * Math.PI);
 dots.fill();
 return context.createPattern(tile, "repeat");
}

/** Keep unknown first-candidate measurements visible as their own recorded duration. */
function historyBands() {
 const series = [
  [message("First candidate observed"), "#0072b2", row => row.first_candidate_seconds],
  [message("Further calculation"), "#b45f00", row => row.first_candidate_seconds == null ? null : Math.max(0, row.duration_seconds - row.first_candidate_seconds)],
  [message("First time unknown"), "#73528d", row => row.first_candidate_seconds == null ? row.duration_seconds : null],
 ];
 const context = find("performance-chart").getContext("2d");
 return series.map(([label, color, value]) => {
  const pattern = quarterPattern(context, color);
  return {
   label, borderColor: color,
   backgroundColor: ({dataIndex}) => plottedRows[dataIndex]?.quarterStart == null ? color : pattern,
   data: plottedRows.map(row => ({x: chartStart(row), y: value(row)})),
   barPercentage: 0.9, categoryPercentage: 1,
  };
 });
}

/** Select the archived ID behind a visible bar, never the solver budget guide. */
function openClickedCalculation(_event, [element]) {
 if (loading || !element) return;
 if (chart.data.datasets[element.datasetIndex].type === "line") return;
 const row = plottedRows[element.index];
 selectedId = row.id;
 renderSelection();
 inspectCalculation(row);
}

/** A single guide represents the recorded budget only when it was uniform that day. */
function renderBudgetGuide(minimum, maximum) {
 const budgets = [...new Set(rows.map(row => row.time_limit_seconds).filter(Number.isFinite))];
 if (budgets.length !== 1) return;
 const budget = budgets[0];
 chart.data.datasets.push( {
  type: "line", label: message("Solver budget: {0}", seconds(budget)), data: [{x: minimum, y: budget}, {x: maximum, y: budget}],
  borderColor: "#6b7785", borderWidth: 1, borderDash: [4, 4], pointRadius: 0, stack: "budget",
 });
 chart.update();
}

/** Expose the chart bands as accessible switches without changing their order. */
function renderHistoryLegend() {
 const legend = find("performance-legend");
 legend.replaceChildren();
 chart.data.datasets.forEach((dataset, index) => {
  const label = document.createElement("label"), input = document.createElement("input"), swatch = document.createElement("span");
  input.type = "checkbox";
  input.checked = true;
  input.addEventListener("change", () => {
   chart.setDatasetVisibility(index, input.checked);
   chart.update();
  });
  swatch.className = "series-swatch";
  swatch.style.backgroundColor = dataset.borderColor;
  swatch.setAttribute("aria-hidden", "true");
  label.append(input, swatch, document.createTextNode(dataset.label));
  legend.append(label);
 });
}

/** Show a chart message only when there is nothing to inspect. */
function renderDaySummary() {
 const summary = find("performance-summary");
 summary.hidden = Boolean(plottedRows.length);
 summary.textContent = message("No completed calculations were recorded for this day. History begins after this feature is installed.");
}

/** Fill unrepresented quarters with their first actual start, regardless of outcome. */
function markLateStarts(history, occupied, markers, projected) {
 for (const row of history) {
  const quarter = quarterStart(Date.parse(row.started_at));
  if (occupied.has(quarter) || markers.has(quarter) || projected.has(row.id)) continue;
  markers.set(quarter, {...row, quarterStart: quarter});
  projected.add(row.id);
 }
}

/** Prefer a regular start, then a round already running, then a later start. */
function quarterRows(history, minimum, maximum) {
 const regular = row => Date.parse(row.started_at) - quarterStart(Date.parse(row.started_at)) < MINUTE_MILLISECONDS;
 const occupied = new Set(history.filter(regular).map(row => quarterStart(Date.parse(row.started_at))));
 const crossing = new Map();
 if (precedingCalculation && !occupied.has(minimum)) {
  crossing.set(minimum, {...precedingCalculation, quarterStart: minimum});
 }
 for (const row of history) {
  const next = quarterStart(Date.parse(row.started_at)) + QUARTER_MILLISECONDS;
  if (!regular(row) && next < maximum && !occupied.has(next) && Date.parse(row.finished_at) > next) {
   crossing.set(next, {...row, quarterStart: next});
  }
 }
 const projected = new Set([...crossing.values()].map(row => row.id));
 markLateStarts(history, occupied, crossing, projected);
 const visible = history.filter(row => !projected.has(row.id) && (regular(row) || row === history.at(-1)));
 return [...visible, ...crossing.values()].sort((left, right) => chartStart(left) - chartStart(right));
}

/** Render the complete selected day and retain its original archived calculation identities. */
function render() {
 chart?.destroy();
 clockOccurrences = repeatedClockOccurrences(rows);
 const day = performanceDay.value.start || localDate();
 const minimum = calendarDayStart(day), maximum = calendarDayStart(nextDate(day));
 if (maximum <= minimum) {
  chart = null;
  plottedRows = [];
  clearDetail();
  renderSelection();
  find("performance-legend").replaceChildren();
  find("performance-summary").hidden = false;
  find("performance-summary").textContent = message("The selected calendar day does not exist in the Home Assistant installation timezone.");
  return;
 }
 plottedRows = find("performance-extra").checked ? rows : quarterRows(rows, minimum, maximum);
 if (detailId && !archivedCalculation(detailId)) clearDetail();
 renderDaySummary();
 chart = new Chart(find("performance-chart"), {
  plugins: [quarterWidths(minimum), inspectedCalculationMarker(), solverCaptureMarker()], type: "bar", data: {datasets: historyBands()},
  options: {
   responsive: true, maintainAspectRatio: false, animation: false, onClick: openClickedCalculation,
   scales: {x: historyTimeAxis(minimum, maximum), y: {stacked: true, min: 0, title: {display: true, text: message("Seconds")}}},
   plugins: {legend: {display: false}, tooltip: historyTooltip()},
  },
 });
 renderBudgetGuide(minimum, maximum);
 renderHistoryLegend();
 renderSelection();
 refreshCaptureMarker();
}

/** Use the archive response's day and installation timezone to bound the selector. */
function applyRetention(data) {
 useHomeAssistantTimezone(data.timezone);
 const period = data.retention;
 performanceDay.set({start: data.day, min: period.min_day, max: period.max_day});
 find("performance-retention").textContent = message("Calculations are kept for {0} days, including today. Select a date from {1} to {2}. Older calculations are automatically deleted.", period.days, dateLabel(period.min_day), dateLabel(period.max_day));
}

/** Consume a detail deep link after loading its retained day, leaving the rest of the address intact. */
function openLinkedCalculation() {
 const address = new URL(location.href), linkedId = address.searchParams.get("calculation");
 if (!linkedId) return false;
 address.searchParams.delete("calculation");
 history.replaceState(null, "", address);
 const row = rows.find(candidate => candidate.id === linkedId);
 if (!row) return false;
 if (!plottedRows.some(candidate => candidate.id === row.id)) {
  find("performance-extra").checked = true;
  render();
 }
 inspectCalculation(row, false);
 return true;
}

/** Use a linked or explicitly selected calculation before defaulting to the newest one. */
function openDayDetail() {
 if (openLinkedCalculation()) return;
 const row = archivedCalculation(manualDetailId) || rows.at(-1) || plottedRows.at(-1);
 if (!row) return;
 selectedId = row.id;
 renderSelection();
 detail(row, false);
}

/** Ignore late responses after a day change. Failed reads clear stale data rather than misdate it. */
async function load() {
 const version = ++requestVersion;
 if (performanceDay.value.start !== loadedDay) {
  manualDetailId = null;
  clearDetail();
 }
 loading = true;
 renderSelection();
 refreshCaptureMarker();
 find("performance-status").textContent = message("Loading calculation history.");
 try {
  const selected = performanceDay.value.start;
  const query = selected ? `?day=${encodeURIComponent(selected)}` : "";
  const data = await api(`v1/planning-performance${query}`, "history");
  if (version !== requestVersion) return;
  applyRetention(data);
  if (performanceDay.value.start !== data.day) {
   await load();
   return;
  }
  rows = data.calculations;
  precedingCalculation = data.preceding_calculation ?? null;
  loadedDay = data.day;
  loading = false;
  render();
  find("performance-status").textContent = "";
  openDayDetail();
 } catch (error) {
  if (version !== requestVersion) return;
  rows = [];
  precedingCalculation = null;
  loading = false;
  render();
  find("performance-summary").textContent = message("Calculation history is unavailable for the selected day.");
  reportReadFailure("performance-status", error);
 }
}

/** Keep capture matching paused until the parallel capture and history reads have settled. */
async function refreshView() {
 if (activeRefresh) {
  if (!activeRefresh.retry && solverCapture.statusReadFailed()) {
   const retry = activeRefresh.status.then(solverCapture.refresh, solverCapture.refresh);
   activeRefresh.retry = Promise.allSettled([retry]);
  }
  return;
 }
 const refresh = {status: null, retry: null};
 activeRefresh = refresh;
 refreshCaptureMarker();
 try {
  const history = loading ? undefined : load();
  refresh.status = solverCapture.refresh();
  await Promise.allSettled([history, refresh.status]);
  await refresh.retry;
 } finally {
  activeRefresh = null;
  refreshCaptureMarker();
 }
}

/** Stop startup discovery from replacing a day or status after a history request takes over. */
async function initializeSession() {
 const initialDay = new URLSearchParams(location.search).get("day"), version = requestVersion;
 performanceDay.set({start:initialDay, enabled:false});
 try {
  const session = await api("setup/session", "session");
  if (version !== requestVersion) return;
  useHomeAssistantTimezone(session.timezone);
  performanceDay.set({start:initialDay || localDate(), enabled:false});
  const authenticated = session.ingress || session.authenticated;
  find("connect").hidden = Boolean(authenticated);
  if (authenticated) await refreshView();
  else find("performance-status").textContent = message("Connect to read calculation history.");
 } catch (error) {
  if (version === requestVersion) reportReadFailure("performance-status", error);
 }
}
const CHART_KEY_STEPS = new Map([["ArrowLeft", -1], ["ArrowDown", -1], ["ArrowRight", 1], ["ArrowUp", 1]]);
const CHART_NAVIGATION_KEYS = new Set(["Home", "End", ...CHART_KEY_STEPS.keys()]);
/** Preserve the slider's endpoint and clamped step keys. */
function movedSelection(key) {
 if (key === "Home") return 0;
 const last = plottedRows.length - 1;
 if (key === "End") return last;
 return Math.max(0, Math.min(last, selectedIndex + CHART_KEY_STEPS.get(key)));
}

/** Leave modified shortcuts to the browser or assistive technology. */
function handleChartKey(event) {
 if (loading || !plottedRows.length) return;
 if ([event.altKey, event.ctrlKey, event.metaKey, event.shiftKey].some(Boolean)) return;
 if (CHART_NAVIGATION_KEYS.has(event.key)) {
  event.preventDefault();
  selectedIndex = movedSelection(event.key);
  showSelection();
 } else if (event.key === "Enter" || event.key === " ") {
  event.preventDefault();
  openSelection();
 }
}

find("performance-chart").addEventListener("focus", showSelection);
find("performance-chart").addEventListener("keydown", handleChartKey);

find("calculation-back").addEventListener("click", () => find("performance-chart").focus());
find("calculation-detail").addEventListener("keydown", event => {
 if (event.key === "Escape") find("performance-chart").focus();
});
find("calculation-retry").addEventListener("click", () => {
 const row = archivedCalculation(detailId);
 if (row) detail(row, false);
});
find("performance-extra").addEventListener("change", () => {
 if (!loading) render();
});
find("performance-refresh").addEventListener("click", refreshView);
find("connect").addEventListener("submit",event=>{event.preventDefault();token=find("token").value;find("token").value="";find("connect").hidden=true;load();});
window.addEventListener(BROWSER_SIGN_IN_EVENT, load);
initializeSession();
