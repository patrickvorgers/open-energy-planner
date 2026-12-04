import {createPeriodSelector} from "./period-selector.js";
/** Read-only measured calculation history. Missing progress never becomes a fictional first plan. */
import "./chart_theme.js";
import {when, dateLabel, optionLabel, money, percentage, localDate, nextDate, useHomeAssistantTimezone} from "./display.js";
import {calendarDayStart} from "./chart_days.js";
import {bindSettingsActions} from "./settings-actions.js";
bindSettingsActions();
const find = id => document.getElementById(id);
const performanceDay = createPeriodSelector(find("performance-period"), {dayOnly: true, label: "Calculation day", describedBy: "performance-retention", onChange: load});
const base = document.querySelector('meta[name="oep-api-base"]').content;
const seconds = value => Number.isFinite(value) ? `${value.toLocaleString(undefined,{maximumFractionDigits:1})} s` : "Not recorded";
const MINUTE_MILLISECONDS = 60 * 1000;
let clockOccurrences = new Map();
/** Distinguish repeated installation-local minutes without displaying timezone names. */
const occurrence = value => clockOccurrences.get(Math.floor(new Date(value).getTime()/MINUTE_MILLISECONDS)) || "";
const clock = value => when(value,{hour:"2-digit",minute:"2-digit"}) + occurrence(value);
const bottomLegend = {id:"performanceBottomLegend",beforeLayout(chart){chart.options.plugins.legend.position="bottom";}};
const QUARTER_MILLISECONDS = 15 * MINUTE_MILLISECONDS;
const MAX_TIME_LABELS = 8;
const CALCULATION_READ_TIMEOUT_MILLISECONDS = 5000;
const pendingReads = new Map();
/** Identify only the app-owned authentication failure, never arbitrary exception messages. */
class ConnectionRequiredError extends Error {}
/** Identify an expired or removed observation without displaying any server payload. */
class CalculationUnavailableError extends Error {}
/** Present only owned read failures and expose Connect only for an actual authentication failure. */
function reportReadFailure(target, error, fallback = "Calculation history could not be loaded. Try Refresh.") {
 if (error instanceof ConnectionRequiredError) {
  find("connect").hidden = false;
  find(target).textContent = "Connect to read calculation history.";
 } else {
  find(target).textContent = error instanceof CalculationUnavailableError
   ? "These calculation details are no longer available. Refresh history and choose a recent day."
   : fallback;
 }
}
let token = "", chart = null, detailChart = null, rows = [], requestVersion = 0, detailVersion = 0, plottedRows = [], loading = false, selectedId = null, selectedIndex = 0;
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
   await response.body?.cancel();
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

/** Reset the previous observation before fetching the new details. */
function prepareDetail(row, dialog) {
 detailChart?.destroy();
 detailChart = null;
 find("calculation-summary").textContent = "Loading calculation details.";
 find("calculation-time").textContent = when(row.started_at) + occurrence(row.started_at);
 for (const id of ["calculation-facts", "calculation-cost-note", "calculation-proof", "calculation-samples"]) {
  find(id).replaceChildren();
 }
 if (!dialog.open) dialog.showModal();
}

/** Keep the timing and result facts in their existing reading order. */
function renderCalculationFacts(row) {
 const priorities = row.financial_started_seconds == null
  ? "Not separately recorded"
  : seconds(Math.max(0, row.financial_started_seconds - row.build_seconds));
 const strategy = row.strategy === "minimize consumption" ? "Minimize consumption" : "Minimize cost";
 const values = [
  ["Preparation", seconds(row.build_seconds)],
  ["Service priorities", priorities],
  ["Strategy", strategy],
  ["Calculation intervals", row.intervals],
  ...solverAttemptFacts(row),
  ["Result", outcome(row)],
 ];
 const facts = find("calculation-facts");
 facts.replaceChildren();
 for (const [label, value] of values) {
  const group = document.createElement("div"), term = document.createElement("dt"), description = document.createElement("dd");
  term.textContent = label;
  description.textContent = value;
  group.append(term, description);
  facts.append(group);
 }
}

/** Give both attempts their own elapsed duration, solver budget and final reason. */
function solverAttemptFacts(row) {
 const attempt = row.ev_fallback_attempt;
 if (!attempt) return [["Solver time budget", seconds(row.time_limit_seconds)]];
 const reason = {
  ev_service_time_limit: "EV charging time limit reached",
  ev_service_unproven: "EV charging schedule could not be verified",
 };
 return [
  ["Primary attempt", `${seconds(attempt.primary_seconds)} elapsed · ${seconds(attempt.primary_budget_seconds)} solver budget`],
  ["Primary stop reason", reason[attempt.primary_reason] || "Unavailable"],
  ["Fallback attempt", `${seconds(attempt.fallback_seconds)} elapsed · ${seconds(attempt.fallback_budget_seconds)} solver budget`],
  ["Fallback stop reason", optionLabel(attempt.fallback_reason)],
 ];
}

/** Report the model's bound only when the last sample supplies one. */
function improvementBound(last, unit) {
 if (last?.best_bound == null) return "Remaining possible improvement was not recorded.";
 const absoluteGap = Math.max(0, last.objective - last.best_bound);
 const relativeGap = Math.abs(last.objective) > 0
  ? ` (${percentage(100 * absoluteGap / Math.abs(last.objective))})`
  : "";
 return `Remaining possible improvement according to the model: Up to ${money(absoluteGap)} ${unit}${relativeGap}. This is a quality bound, not percentage completed. Physical checks remain separate.`;
}

/** Keep the originally observed candidate costs distinct from the optional bound series. */
function createImprovementChart(samples, unit) {
 return new Chart(find("improvement-chart"), {
  plugins: [bottomLegend], type: "line",
  data: {datasets: [
   {label: `Candidate cost (${unit})`, data: samples.map(sample => ({x: sample.elapsed_seconds, y: sample.objective})),
    borderColor: "#087f8c", backgroundColor: "#087f8c", stepped: "before", pointRadius: 2},
   {label: `Best possible bound (${unit})`, data: samples.map(sample => ({x: sample.elapsed_seconds, y: sample.best_bound})),
    borderColor: "#b7791f", borderDash: [6, 4], stepped: "before", pointRadius: 0, spanGaps: false},
  ]},
  options: {
   responsive: true, maintainAspectRatio: false, animation: false,
   scales: {x: {type: "linear", min: 0, title: {display: true, text: "Elapsed seconds"}}, y: {ticks: {callback: money}}},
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

/** Render the retained facts and measurements in the current dialog. */
function renderDetail(row) {
 const samples = row.progress || [], first = samples[0], last = samples.at(-1);
 const firstTime = row.first_candidate_seconds == null
  ? "First candidate time was not recorded."
  : `First candidate observed after ${seconds(row.first_candidate_seconds)}.`;
 find("calculation-time").textContent = when(row.started_at) + occurrence(row.started_at);
 find("calculation-summary").textContent = `${outcome(row)}: Total ${seconds(row.duration_seconds)}. ${firstTime}`;
 renderCalculationFacts(row);
 const unit = row.currency || "contract currency";
 find("calculation-cost-note").textContent = samples.length > 1
  ? `Observed improvement within this calculation: ${money(Math.max(0, first.objective - last.objective))} ${unit}.`
  : "No sequence of improvements was recorded. A single point does not establish when the first candidate was found.";
 find("calculation-proof").textContent = improvementBound(last, unit);
 detailChart?.destroy();
 detailChart = createImprovementChart(samples, unit);
 renderSampleTable(samples);
}

/** Native dialog preserves focus, Escape dismissal and background inertness. */
async function detail(row) {
 const version = ++detailVersion, dialog = find("calculation-detail");
 prepareDetail(row, dialog);
 try {
  const observation = await api(`v1/planning-performance/${encodeURIComponent(row.id)}`, "detail");
  if (version === detailVersion && dialog.open) renderDetail(observation);
 } catch (error) {
  if (version === detailVersion && dialog.open) {
   reportReadFailure("calculation-summary", error, "Calculation details could not be loaded. Close this popup and try again.");
  }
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
 canvas.setAttribute("aria-valuetext", row ? `Calculation ${selectedIndex + 1} of ${plottedRows.length}: ${clock(row.started_at)}: ${outcome(row)}: ${seconds(row.duration_seconds)}` : "No calculation selected.");
 find("performance-selected").textContent = row ? `${when(row.started_at)}${occurrence(row.started_at)}: ${outcome(row)}: Total ${seconds(row.duration_seconds)}: ${row.first_candidate_seconds == null ? "First candidate time not recorded." : `First candidate ${seconds(row.first_candidate_seconds)}: Further calculation ${seconds(Math.max(0,row.duration_seconds-row.first_candidate_seconds))}`}` : "No calculation selected.";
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
 if (!loading && row) detail(row);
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
  instants.forEach((minute, index) => occurrences.set(minute, ` (${index + 1} of ${instants.length})`));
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
   title: items => items.length ? when(items[0].parsed.x) + occurrence(items[0].parsed.x) : "",
   label: item => `${item.dataset.label}: ${seconds(item.parsed.y)}`,
   afterBody: items => {
    if (!items.length) return [];
    const row = plottedRows[items[0].dataIndex];
    const missingTime = row.first_candidate_seconds == null ? ["First candidate time not recorded."] : [];
    return [`Total calculation: ${seconds(row.duration_seconds)}`, ...missingTime, outcome(row)];
   },
  },
 };
}

/** Keep unknown first-candidate measurements visible as their own recorded duration. */
function historyBands() {
 const series = [
  ["First candidate observed", "#0072b2", row => row.first_candidate_seconds],
  ["Further calculation", "#b45f00", row => row.first_candidate_seconds == null ? null : Math.max(0, row.duration_seconds - row.first_candidate_seconds)],
  ["First time unknown", "#73528d", row => row.first_candidate_seconds == null ? row.duration_seconds : null],
 ];
 return series.map(([label, color, value]) => ({
  label, backgroundColor: color,
  data: plottedRows.map(row => ({x: Date.parse(row.started_at), y: value(row)})),
  barPercentage: 0.9, categoryPercentage: 1,
 }));
}

/** Select the archived ID behind a visible bar, never the solver budget guide. */
function openClickedCalculation(_event, [element]) {
 if (loading || !element) return;
 if (chart.data.datasets[element.datasetIndex].type === "line") return;
 const row = plottedRows[element.index];
 selectedId = row.id;
 renderSelection();
 detail(row);
}

/** A single guide represents the recorded budget only when it was uniform that day. */
function renderBudgetGuide(minimum, maximum) {
 const budgets = [...new Set(rows.map(row => row.time_limit_seconds).filter(Number.isFinite))];
 if (budgets.length !== 1) return;
 const budget = budgets[0];
 chart.data.datasets.push({
  type: "line", label: `Solver budget: ${seconds(budget)}`, data: [{x: minimum, y: budget}, {x: maximum, y: budget}],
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
  swatch.style.backgroundColor = dataset.backgroundColor || dataset.borderColor;
  swatch.setAttribute("aria-hidden", "true");
  label.append(input, swatch, document.createTextNode(dataset.label));
  legend.append(label);
 });
}

/** Report the unfiltered day while distinguishing a day with only additional runs. */
function renderDaySummary() {
 if (!rows.length) {
  find("performance-summary").textContent = "No completed calculations were recorded for this day. History begins after this feature is installed.";
  return;
 }
 const longest = seconds(Math.max(...rows.map(row => row.duration_seconds)));
 const extraAdvice = plottedRows.length ? "" : " Enable additional calculations to view this day's recorded runs.";
 find("performance-summary").textContent = `${rows.length} completed calculations: Longest ${longest}.${extraAdvice}`;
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
  renderSelection();
  find("performance-legend").replaceChildren();
  find("performance-summary").textContent = "The selected calendar day does not exist in the Home Assistant installation timezone.";
  return;
 }
 // Recorded starts identify quarter-minute runs, not their unrecorded trigger cause.
 const showAdditional = find("performance-extra").checked;
 plottedRows = rows.filter(row => showAdditional || new Date(row.started_at).getUTCMinutes() % 15 === 0);
 renderDaySummary();
 chart = new Chart(find("performance-chart"), {
  plugins: [quarterWidths(minimum)], type: "bar", data: {datasets: historyBands()},
  options: {
   responsive: true, maintainAspectRatio: false, animation: false, onClick: openClickedCalculation,
   scales: {x: historyTimeAxis(minimum, maximum), y: {stacked: true, min: 0, title: {display: true, text: "Seconds"}}},
   plugins: {legend: {display: false}, tooltip: historyTooltip()},
  },
 });
 renderBudgetGuide(minimum, maximum);
 renderHistoryLegend();
 renderSelection();
}

/** Use the archive response's day and installation timezone to bound the selector. */
function applyRetention(data) {
 useHomeAssistantTimezone(data.timezone);
 const period = data.retention;
 performanceDay.set({start: data.day, min: period.min_day, max: period.max_day});
 find("performance-retention").textContent = `Calculations are kept for ${period.days} days, including today. Select a date from ${dateLabel(period.min_day)} to ${dateLabel(period.max_day)}. Older calculations are automatically deleted.`;
}

/** Consume a detail deep link after loading its retained day, leaving the rest of the address intact. */
function openLinkedCalculation() {
 const address = new URL(location.href), linkedId = address.searchParams.get("calculation");
 if (!linkedId) return;
 address.searchParams.delete("calculation");
 history.replaceState(null, "", address);
 const row = rows.find(candidate => candidate.id === linkedId);
 if (row && !find("calculation-detail").open) detail(row);
}

/** Ignore late responses after a day change. Failed reads clear stale data rather than misdate it. */
async function load() {
 const version = ++requestVersion;
 loading = true;
 renderSelection();
 find("performance-status").textContent = "Loading calculation history.";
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
  loading = false;
  render();
  find("performance-status").textContent = "";
  openLinkedCalculation();
 } catch (error) {
  if (version !== requestVersion) return;
  rows = [];
  loading = false;
  render();
  find("performance-summary").textContent = "Calculation history is unavailable for the selected day.";
  reportReadFailure("performance-status", error);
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
  find("connect").hidden = Boolean(session.ingress);
  if (session.ingress) load();
  else find("performance-status").textContent = "Connect to read calculation history.";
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

find("calculation-detail").addEventListener("close",()=>{if(find("calculation-detail").open)return;detailVersion++;pendingReads.get("detail")?.controller.abort();detailChart?.destroy();detailChart=null;});
find("calculation-close").addEventListener("click",()=>find("calculation-detail").close());
find("performance-extra").addEventListener("change",render);
find("performance-refresh").addEventListener("click",load);
find("connect").addEventListener("submit",event=>{event.preventDefault();token=find("token").value;find("token").value="";find("connect").hidden=true;load();});
initializeSession();
