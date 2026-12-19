/** Combine current model readiness and comparison evidence under stable forecast source IDs. */
import {money, when, dateLabel, optionLabel, percentage} from "./display.js";
import {appendSolarSelection, appendSolarTraining} from "./quality-solar-model.js";
import {message} from "./app-language.js";

const HISTORY_IMPORT_MESSAGES = {
    recorder_unavailable: "Home Assistant Recorder is unavailable. Check Recorder; the next background history check retries.",
    history_unavailable: "Home Assistant production history is not available yet. The next background history check retries.",
    unsupported_statistics: "The production meter does not provide supported energy statistics. Check its Home Assistant energy settings.",
    history_continuity_unavailable: "The production meter identity or accepted readings changed. Earlier history is retained. Restore the original meter history or choose Learning data from for a new production regime.",
    history_cache_unreadable: "Saved production history cannot be read. Check the saved database and restore a working backup if needed.",
};

/** Separate an incomplete comparison from an active choice made by the daily-total check. */
function solarReadiness(choice, training, calibration) {
    if (!choice) return calibration;
    const collectsAccuracy = choice.requested === "automatic" || choice.requested === "ml" && training?.status === "nonlinear_shadow";
    if (collectsAccuracy && choice.complete_days < choice.required_days) return "collecting_accuracy_evidence";
    return choice.issue && !choice.daily_total_comparison?.ml_held ? "comparison_unavailable" : "active";
}

/** Add configured solar sources and their current selection and history evidence. */
function addSolarModelRows(rows, solar) {
    for (const [index, source] of (solar.configuration?.sources || []).entries()) {
        const id = source.source_id;
        const choice = solar.source_selection?.[id];
        const training = solar.learning?.[id];
        const calibration = solar.calibration_status?.[id];
        rows.set(id, {
            id,
            scope: "solar",
            label: solar.source_names?.[id] || message("Solar {0}", index + 1),
            active: solar.source_model_labels?.[id] || solar.source_models?.[id],
            readiness: solarReadiness(choice, training, calibration),
            solarSelection: choice,
            solarLearning: calibration,
            solarTraining: training,
            solarWeatherService: solar.weather_service,
            solarHistory: solar.history_import?.[source.entity_id],
            solarLearningStart: source.learning_start,
            issue: solar.history_issues?.[source.entity_id] || solar.feedback_issues?.[source.curtailment_entity_id] || solar.issue,
        });
    }
}

/** Add available device forecasts, then add status rows for selected devices still waiting. */
function addDeviceModelRows(rows, consumers) {
    const result = consumers.result;
    const deviceLabel = id => consumers.options?.find(option => option.entity_id === id)?.name || id;
    for (const device of result?.devices || []) {
        const id = device.entity_id;
        rows.set(id, {
            id,
            scope: "devices",
            label: deviceLabel(id),
            active: device.forecast.model,
            readiness: device.status ?? result.status,
            temperature: device.weather_features_used,
            weatherLearning: device.weather_learning,
            dailySelection: device.model_selection,
        });
    }
    addWaitingDeviceRows(rows, consumers, deviceLabel);
}

/** Add selected devices that have no forecast row, preserving their specific readiness. */
function addWaitingDeviceRows(rows, consumers, deviceLabel) {
    const result = consumers.result;
    for (const selected of consumers.selected || []) {
        const id = selected.entity_id;
        if (rows.has(id)) continue;
        rows.set(id, {
            id,
            scope: "devices",
            label: deviceLabel(id),
            readiness: result?.status || "waiting_for_history",
            issue: consumers.history_issues?.[id] || result?.detail || consumers.issue || message("Waiting for usable historical evidence"),
        });
    }
}

/** Overlay selection evidence by stable ID and keep established names for configured solar sources. */
function applyModelSelections(rows, selection) {
    for (const model of selection.models || []) {
        const scope = model.scope;
        if (scope === "demand") {
            setModelSelection(rows, "household", "household", model, model.label);
        } else if (scope?.startsWith("solar:")) {
            const id = scope.slice("solar:".length);
            if (id) setModelSelection(rows, id, "solar", model, rows.get(id)?.label || model.label);
        }
    }
}

/** Attach a choice to its stable source while retaining any existing readiness evidence. */
function setModelSelection(rows, id, scope, model, label) {
    rows.set(id, {
        ...rows.get(id),
        id,
        scope,
        label,
        active: model.active_model_label || model.active_model,
        selection: model,
    });
}

/** Associate current readiness and selection with stable forecast IDs, never historical names. */
export function currentModelRows(current = {}, selection = {}) {
    const rows = new Map();
    const household = current.household;
    if (household) {
        rows.set("household", {
            id: "household",
            scope: "household",
            label: message("Household consumption"),
            active: household.model,
            readiness: household.status,
            issue: household.issue,
            dailySelection: household.model_selection,
        });
    }
    addSolarModelRows(rows, current.solar || {});
    addDeviceModelRows(rows, current.consumers || {});
    applyModelSelections(rows, selection);
    return rows;
}

/** Give explicit user choice and historical admission priority over captured-day progress. */
function solarSelectionReason(solar) {
    if (solar.issue) return solar.issue;
    if (solar.requested !== "automatic") return "Manually selected forecast source.";
    if (solar.admission_basis === "historical_forecast_backtest") return "Machine learning passed the historical forecast assessment.";
    if (solar.complete_days < solar.required_days) return "Collecting comparable forecast evidence before changing the active source.";
    return "Selected from forecasts compared on the same measured production hours.";
}

/** Explain the existing selection status without making a new model or metering decision. */
function selectionReason(row) {
    if (row.solarSelection) return message(solarSelectionReason(row.solarSelection));
    if (row.issue) return message(Object.hasOwn(HISTORY_IMPORT_MESSAGES, row.issue) ? HISTORY_IMPORT_MESSAGES[row.issue] : row.issue);
    const statuses = {training_history_required: "Collecting training history", learned_preferred: "Learned model has consistent decision benefit", collecting_decision_evidence: "Collecting realized decision evidence", no_consistent_decision_benefit: "Baseline retained: No consistent decision benefit"};
    return statuses[row.selection?.status]
        ? message(statuses[row.selection.status])
        : row.dailySelection
            ? message("Daily accuracy: {0}", message(optionLabel(row.dailySelection.status)))
            : message("Readiness: {0}", row.readiness ? message(optionLabel(row.readiness)) : message("Not known"));
}

/** Append text-only current evidence, explicitly separate from the chart's frozen midnight model. */
export function renderCurrentModel(parent, row, expanded = false) {
    const current = document.createElement("section"), active = document.createElement("p"), reason = document.createElement("p");
    current.className = "quality-current-summary"; current.setAttribute("aria-label", message("Current forecast model"));
    const activeLabel = message(row.scope === "solar" ? "Active forecast model now" : row.scope === "devices" ? "Component forecast model" : "Active forecast model");
    active.textContent = message("{0}: {1}", activeLabel, row.active ? message(row.active) : message("Waiting for forecast"));
    reason.textContent = selectionReason(row);
    current.append(active, reason);
    (parent.querySelector(".quality-original-model") || parent.querySelector("h2"))?.after(current);
    const details = document.createElement("details"), summary = document.createElement("summary");
    details.className = "quality-current-model"; details.dataset.modelSource = row.id; details.open = expanded;
    summary.textContent = message("Current model and learning"); details.append(summary);
    const paragraph = (value, parent = details) => { const node = document.createElement("p"); node.textContent = value; parent.append(node); };
    const comparison = title => {
        const section = document.createElement("section"), heading = document.createElement("h4");
        const translatedTitle = message(title);
        section.className = "quality-comparison"; section.setAttribute("aria-label", translatedTitle);
        heading.textContent = translatedTitle; section.append(heading); details.append(section); return section;
    };
    paragraph(message("Current status observed now. The graph retains the original model and forecast fixed at the selected day's midnight."));
    appendModelOverview(details, row, paragraph);
    appendCurrentWeather(row, paragraph, comparison);
    appendDailySelection(row, paragraph);
    appendSolarSelection(row, paragraph, comparison);
    appendSolarTraining(row, paragraph, comparison);
    appendModelWindows(row, paragraph);
    parent.append(details);
}

/** Report imported cumulative readings without treating availability as complete coverage. */
function recorderOverview(history) {
    return [
        [message("Recorder availability"), history.available_from_month ? message("From month {0}", history.available_from_month.slice(0, 7)) : message("Not yet discovered")],
        [message("Imported years"), history.loaded_years?.length ? history.loaded_years.join(", ") : message("None yet")],
        [message("Received cumulative readings"), history.hours == null ? message("Not known") : history.hours.toLocaleString()],
        [message("Import range ends"), history.loaded_through ? message("{0} (exclusive)", when(history.loaded_through)) : message("Not yet received")],
    ];
}

/** Summarize the preferred model and available comparison counts. */
function selectionOverview(model) {
    const preferences = {learned: message("Learned"), baseline: message("Baseline")};
    const complete = model.completed_windows != null && model.required_windows != null;
    return [
        [message("Selection preference"), Object.hasOwn(preferences, model.preferred) ? preferences[model.preferred] : message("Not known")],
        [message("Completed comparisons"), complete ? message("{0} of {1} required", model.completed_windows, model.required_windows) : message("Not known")],
    ];
}

/** Collect an overview from only the readiness and evidence present for a source. */
function modelOverview(row) {
    const values = [[message("Readiness"), row.readiness ? message(optionLabel(row.readiness)) : message("Not known")]];
    if (row.solarLearningStart) values.push([message("Learning data from"), when(row.solarLearningStart)]);
    if (row.solarHistory) values.push(...recorderOverview(row.solarHistory));
    if (row.selection) values.push(...selectionOverview(row.selection));
    if (row.temperature != null) values.push([message("Temperature features"), message(row.temperature ? "Used" : "Not used")]);
    return values;
}

/** Present retained history without interpreting availability as measured coverage. */
function appendRecorderStatus(history, paragraph) {
    paragraph(message("Recorder availability is month-level evidence, not the first complete measured hour. Missing production or weather hours remain unknown."));
    const issue = history.issue;
    if (issue) paragraph(message(Object.hasOwn(HISTORY_IMPORT_MESSAGES, issue) ? HISTORY_IMPORT_MESSAGES[issue] : "History import is temporarily unavailable. Last accepted history is retained."));
}

/** Render the source summary and explain Recorder limits where history is shown. */
function appendModelOverview(details, row, paragraph) {
    const fields = document.createElement("dl");
    fields.className = "model-selection-summary";
    for (const [label, value] of modelOverview(row)) {
        const field = document.createElement("div"), term = document.createElement("dt"), description = document.createElement("dd");
        term.textContent = label;
        description.textContent = value;
        field.append(term, description);
        fields.append(field);
    }
    details.append(fields);
    if (row.solarHistory) appendRecorderStatus(row.solarHistory, paragraph);
}

function appendCurrentWeather(row, paragraph, comparison) {
    if (row.solarWeatherService) {
        const weather = row.solarWeatherService, service = comparison("Current forecast weather");
        paragraph(message("Weather model: {0}. Selection: {1}.", message(weather.model === "ecmwf_ifs" ? "ECMWF IFS" : optionLabel(weather.model)), message(weather.selection === "latest_available" ? "Newest available forecast run" : optionLabel(weather.selection))), service);
        paragraph(message("Run initialized: {0}. Actual receipt: {1}.", weather.initialized_at ? when(weather.initialized_at) : message("Not supplied"), when(weather.received_at)), service);
        paragraph(message("Provider publication: {0}. Initialization and receipt do not establish a publication time.", weather.available_at ? when(weather.available_at) : message("Not known")), service);
    }
}

function appendDailySelection(row, paragraph) {
    if (row.dailySelection) {
        appendDailyAccuracy(row.dailySelection, paragraph);
        appendDailyComparisons(row.dailySelection, paragraph);
    }
    if (row.weatherLearning) appendWeatherLearning(row.weatherLearning, paragraph);
}

function appendDailyAccuracy(learning, paragraph) {
    if (learning.required_windows == null) {
        const historical = (learning.windows || []).filter(window => window.source === "historical_replay").length;
        const completed = learning.completed_windows;
        const status = message(optionLabel(learning.status));
        const accuracy = completed === 1
            ? historical === 1
                ? message("Daily accuracy: {0} complete local day, including {1} historical replay. Selection: {2}.", completed, historical, status)
                : message("Daily accuracy: {0} complete local day, including {1} historical replays. Selection: {2}.", completed, historical, status)
            : historical === 1
                ? message("Daily accuracy: {0} complete local days, including {1} historical replay. Selection: {2}.", completed, historical, status)
                : message("Daily accuracy: {0} complete local days, including {1} historical replays. Selection: {2}.", completed, historical, status);
        paragraph(accuracy);
        if (learning.historical_seasons) {
            const seasons = Object.entries(learning.historical_seasons);
            paragraph(message("Historical test days by season: {0}.", seasons.map(([season, count]) => message("{0}: {1}", message(optionLabel(season)), count)).join(", ")));
        }
        paragraph(message("The model with the lowest average hourly error is selected. Each comparison uses the same measured hours. Original forecasts replace replays for the same day when available."));
        if (learning.replay_issue) paragraph(message("Historical replay evidence is temporarily unavailable."));
    } else {
        paragraph(message("Daily accuracy: {0} of {1} complete local days. Selection: {2}.", learning.completed_windows, learning.required_windows, message(optionLabel(learning.status))));
        paragraph(message("Original forecasts are frozen before midnight in the Home Assistant timezone. Models use the same measured hours. Missing measurements do not count as zero consumption. A simpler profile remains active until another model consistently improves accuracy."));
        paragraph(message("Each compared day must improve the baseline by more than {0} and {1} kWh per hour.", percentage(learning.required_relative_benefit_percent), learning.required_absolute_benefit_kwh?.toLocaleString(undefined, {maximumFractionDigits: 3}) ?? message("Unknown")));
    }
}

/** Format per-model energy errors with the same locale and precision for both measures. */
function formatDailyModelErrors(errors) {
    return Object.entries(errors).map(([model, value]) => message("{0}: {1} kWh", message(optionLabel(model)), value.toLocaleString(undefined, {maximumFractionDigits: 4}))).join(", ");
}

/** Present retained comparison days in their supplied order, identifying historical replays. */
function appendDailyWindows(windows, paragraph) {
    for (const window of windows) {
        const errors = formatDailyModelErrors(window.mae_kwh);
        paragraph(message("{0}{1}: Mean absolute hourly error: {2}.", dateLabel(window.day), window.source === "historical_replay" ? message(" (historical replay)") : "", errors));
        const totals = formatDailyModelErrors(window.daily_energy_error_kwh || {});
        if (totals) paragraph(message("{0}: Absolute daily energy error: {1}.", dateLabel(window.day), totals));
    }
}

/** Show retained comparison windows and the reasons that other evidence is unavailable. */
function appendDailyComparisons(learning, paragraph) {
    if (learning.pending_until) paragraph(message("Pending measured day ends: {0}", when(learning.pending_until)));
    appendDailyWindows(learning.windows || [], paragraph);
    if (learning.excluded_reason === "controlled_use") paragraph(message("Days with planned device operation are excluded from spontaneous-use comparisons. A planned shift does not prove a behavior forecast was wrong."));
    if (learning.excluded_reason === "control_history_unavailable") paragraph(message("Published control history is unavailable. The simpler model remains active until intervention evidence can be checked."));
    if (learning.training_quality) {
        const quality = learning.training_quality;
        paragraph(message("Weather candidate training coverage: {0} of {1} measured hours have complete inputs.", quality.used_hours, quality.source_hours));
        for (const period of quality.excluded_periods || []) paragraph(message("Excluded training hours: {0} to {1}: {2}.", when(period.start), when(period.end), message(optionLabel(period.reason))));
    }
}

/** Distinguish measured training coverage from hours excluded for missing inputs. */
function appendWeatherTrainingQuality(quality, paragraph) {
    paragraph(message("Training coverage: {0} of {1} measured hours have complete inputs.", quality.used_hours, quality.source_hours));
    const exclusions = {previous_day_incomplete: "A complete preceding day of measurements is unavailable", temperature_unavailable: "Temperature was unavailable at training time"};
    for (const period of quality.excluded_periods || []) {
        paragraph(message("Excluded training hours: {0} to {1}: {2}.", when(period.start), when(period.end), message(exclusions[period.reason] || "Required input is unavailable")));
    }
}

/** Explain the candidate's readiness, fair comparisons and retained simpler model. */
function appendWeatherLearning(learning, paragraph) {
    const reasons = {training_history_required: "Collecting at least 28 days of complete device and temperature history.", model_runtime_unavailable: "The candidate model is unavailable. The simpler forecast remains in use.", weather_forecast_unavailable: "The candidate needs a complete temperature forecast within its observed training range. The simpler forecast remains in use.", forward_archive_required: "Waiting for saved forward comparisons.", comparison_evidence_unreadable: "Saved comparison evidence is unavailable. The simpler forecast remains in use.", collecting_forward_accuracy: "Collecting later measurements for predictions saved before the measured day.", no_consistent_accuracy_benefit: "The simpler model is retained because the candidate did not consistently improve accuracy.", accuracy_validated: "The nonlinear candidate improved all required forward comparisons. Household activation still requires the existing decision comparison."};
    paragraph(message("Weather candidate: Machine learning: {0} of {1} complete forward days.", learning.completed_windows, learning.required_windows));
    paragraph(message(reasons[learning.status] || "Waiting for candidate evidence."));
    if (learning.training_quality) appendWeatherTrainingQuality(learning.training_quality, paragraph);
    paragraph(message("Each comparison uses the same measured hours for the candidate, Ridge or the current simpler model, and the weekday profile. Missing measurements remain unknown. Cold spells and defrost peaks are not trimmed."));
    paragraph(message("The candidate must improve each simpler model by more than {0} and {1} kWh per hour in every required day.", percentage(learning.required_relative_benefit_percent), learning.required_absolute_benefit_kwh?.toLocaleString(undefined, {maximumFractionDigits: 3}) ?? message("Unknown")));
    if (learning.pending_until) paragraph(message("Pending measured day ends: {0}", when(learning.pending_until)));
    if (learning.excluded_window) paragraph(message("Excluded comparison: {0}: Complete measured hours are unavailable.", when(learning.excluded_window.start)));
    for (const window of learning.windows || []) paragraph(message("{0} to {1}: Mean absolute error per hour: Candidate {2} kWh: Simpler model {3} kWh: Weekday profile {4} kWh.", when(window.start), when(window.end), window.mae_kwh.candidate.toLocaleString(undefined, {maximumFractionDigits: 3}), window.mae_kwh.simpler.toLocaleString(undefined, {maximumFractionDigits: 3}), window.mae_kwh.profile.toLocaleString(undefined, {maximumFractionDigits: 3})));
    paragraph(message("This predicts consumption. Home Assistant retains control of operating mode, comfort and safety."));
}

/** Explain known evidence failures while preserving unrecognized diagnostic text. */
function selectionIssue(issue) {
    if (Object.hasOwn(HISTORY_IMPORT_MESSAGES, issue)) return message(HISTORY_IMPORT_MESSAGES[issue]);
    if (issue === "Available PV needs uncurtailed, independent production evidence") {
        return message("Model comparison needs independent evidence of available solar production, including production prevented by curtailment.");
    }
    return message(issue);
}

/** Show simulated costs and terminal-stock corrections as decision evidence. */
function appendDecisionCosts(window, currency, paragraph) {
    paragraph(message("{0} to {1}: Simulated baseline cost: {2} {6}: Candidate: {3} {6}: Baseline grid import: {4} kWh: Candidate: {5} kWh, including the existing terminal-stock correction. These are simulated decisions, not measured savings.", when(window.start), when(window.end), money(window.baseline.economic_cost), money(window.candidate.economic_cost), window.baseline.corrected_import_kwh.toLocaleString(), window.candidate.corrected_import_kwh.toLocaleString(), currency));
}

/** Show distinct selection issues and retained decision windows for the current model. */
function appendModelWindows(row, paragraph) {
    const model = row.selection;
    const issues = new Set([row.issue, model?.issue]);
    issues.delete(row.solarHistory?.issue);
    for (const issue of issues) {
        if (issue) paragraph(selectionIssue(issue));
    }
    for (const [label, value] of [[message("Pending comparison ends"), model?.pending_until], [message("Last evaluated"), model?.evaluated_at]]) {
        if (value) paragraph(message("{0}: {1}", label, when(value)));
    }
    for (const window of model?.windows || []) appendDecisionCosts(window, model.currency, paragraph);
}
