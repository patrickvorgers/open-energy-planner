/** Present Solar forecast selection, training and backtest evidence without changing model decisions. */
import {when, dateLabel, optionLabel, percentage} from "./display.js";

/** Render each hourly error independently and leave absent scores unavailable. */
function appendModelErrors(parent, rows) {
    const table = document.createElement("table"), head = document.createElement("thead"), header = document.createElement("tr"), body = document.createElement("tbody");
    table.className = "quality-model-errors";
    for (const label of ["Prediction", "MAE (kWh/hour)"]) { const cell = document.createElement("th"); cell.scope = "col"; cell.textContent = label; header.append(cell); }
    head.append(header); table.append(head);
    for (const [label, error] of rows) {
        const line = document.createElement("tr"), name = document.createElement("th"), value = document.createElement("td");
        name.scope = "row"; name.textContent = label;
        value.textContent = error == null ? "Not yet available" : error.toLocaleString(undefined, {minimumFractionDigits: 3, maximumFractionDigits: 3});
        line.append(name, value); body.append(line);
    }
    table.append(body); parent.append(table);
}

const SOLAR_MODEL_NAMES = {automatic: "Automatic", pvwatts: "PVWatts", ha: "Home Assistant", ml: "Machine learning"};
const SOLAR_COMPARISON_EXCLUSIONS = {
    unreadable_capture: "Saved forecast evidence is unreadable.",
    missing_capture: "No comparable forecast was saved before this day.",
    missing_models: "The saved forecast lacks one or more current models.",
    ha_configuration_changed: "The Home Assistant forecast configuration has changed.",
    outside_learning_period: "Outside the configured learning period.",
    restricted_or_unverified_production: "Production was restricted or unrestricted production could not be verified.",
    missing_measurements: "Production measurements are incomplete.",
    inverter_limit_evidence: "Production may have been limited by the shared inverter.",
};

/** Show which captured days passed and display the daily totals separately from hourly MAE. */
function appendSolarComparisonEvidence(solar, paragraph, section) {
    if (solar.hourly_comparison_required_days) paragraph(`Hourly accuracy: ${solar.complete_days} of ${solar.hourly_comparison_required_days} comparable days.`, section);
    if (solar.comparison_days?.length) paragraph(`Matched days for hourly accuracy: ${solar.comparison_days.map(dateLabel).join(", ")}.`, section);
    const totals = solar.daily_total_comparison;
    if (totals) {
        /** Keep daily-total comparison values at the same display precision. */
        const energy = value => value.toLocaleString(undefined, {maximumFractionDigits: 2});
        paragraph(`Daily totals: ${totals.days.length} of ${totals.required_days} comparable days. Measured across those days: ${energy(totals.measured_kwh)} kWh.`, section);
        for (const [model, result] of Object.entries(totals.models)) {
            paragraph(`${SOLAR_MODEL_NAMES[model]}: ${energy(result.bias_kwh)} kWh total forecast difference. Sum of absolute daily errors: ${energy(result.absolute_error_kwh)} kWh. Days with material underestimation: ${result.materially_underestimated_days}.`, section);
        }
    }
    if (!solar.comparison_exclusions?.length) return;
    const details = document.createElement("details"), summary = document.createElement("summary"), list = document.createElement("ul");
    summary.textContent = "Why days were excluded";
    for (const {day, reason} of solar.comparison_exclusions) {
        const item = document.createElement("li");
        item.textContent = `${dateLabel(day)}: ${SOLAR_COMPARISON_EXCLUSIONS[reason] || "Comparable evidence was unavailable."}`;
        list.append(item);
    }
    details.append(summary, list);
    section.append(details);
}

/** Keep historical admission separate from scores of actual captured forecasts. */
function appendCapturedAccuracy(solar, section, paragraph) {
    if (solar.admission_basis === "historical_forecast_backtest") {
        paragraph("Historical admission scores are shown in the historical forecast backtest below. They are not real captured forecast scores.", section);
        return;
    }
    const errors = Object.entries(solar.mae_kwh || {});
    if (errors.length) {
        appendModelErrors(section, errors.map(([source, error]) => [SOLAR_MODEL_NAMES[source], error]));
    } else {
        paragraph("Captured comparison scores are unavailable. Check the historical assessment and usable production history below.", section);
    }
}

/** Explain the current provider choice and the separate captured comparison evidence. */
export function appendSolarSelection(row, paragraph, comparison) {
    const solar = row.solarSelection;
    if (!solar) return;
    const complete = comparison("Complete forecast comparison");
    paragraph(`Forecast source: ${SOLAR_MODEL_NAMES[solar.requested]}: Active: ${SOLAR_MODEL_NAMES[solar.active]}`, complete);
    const explanation = solar.admission_basis === "historical_forecast_backtest"
        ? "Machine learning passed the historical forecast assessment. Home Assistant forecasts retain their separate captured comparison."
        : "Forecasts saved before the measured day are compared on the same actual production hours. Historical forecast assessment can admit machine learning without waiting for new daily comparisons. Lower mean absolute error is better.";
    paragraph(explanation, complete);
    paragraph("Captured comparisons use real forecasts saved before their outcomes. PVWatts and Machine learning use the same captured ECMWF IFS weather forecast. The Home Assistant provider uses its own weather. This comparison includes the weather source and determines Automatic selection when a common captured cohort is available.", complete);
    appendCapturedAccuracy(solar, complete, paragraph);
    appendSolarComparisonEvidence(solar, paragraph, complete);
    if (solar.issue) paragraph(solar.issue, complete);
    if (row.solarLearning && !row.solarTraining) paragraph(`ML learning: ${optionLabel(row.solarLearning)}`, complete);
}

const TRAINING_STATES = {
    baseline_preferred: "PVWatts retained after historical validation",
    linear_preferred: "Simpler correction retained",
    insufficient_clean_history: "Collecting usable training history",
    insufficient_validation_history: "Collecting usable historical validation",
    training_failed: "Training temporarily unavailable",
    blocked: "Independent production evidence required",
};

/** Distinguish an active learned forecast from a shadow candidate using the selected provider. */
function trainingStatus(training, active) {
    if (training.status === "nonlinear_shadow") {
        return active === "ml" ? "Machine learning is active" : "Machine learning is learning in shadow mode";
    }
    return Object.hasOwn(TRAINING_STATES, training.status)
        ? TRAINING_STATES[training.status] : "Waiting for usable history";
}

/** Report daylight exposure while allowing historical evidence without a day count. */
function daylightHours(hours, days) {
    return `${hours} daylight hours${days == null ? "" : ` across ${days} days`}`;
}

/** Show training and held-out daylight periods with any shared measurement weighting. */
function appendTrainingPeriods(training, section, paragraph) {
    const trained = daylightHours(training.training_hours, training.training_days);
    const validated = daylightHours(training.validation_hours, training.validation_days);
    paragraph(`Training: ${trained}. Historical validation: ${validated}.`, section);
    if (training.training_samples != null) {
        paragraph(`Training samples: ${training.training_samples} forecast/measurement pairs across ${training.training_hours} unique production hours. Forecasts sharing an actual hour share that hour's total weight.`, section);
    }
    if (training.training_start && training.training_end) {
        paragraph(`Training period: ${when(training.training_start)} to ${when(training.training_end)} (end exclusive).`, section);
    }
    if (training.validation_start && training.validation_end) {
        paragraph(`Validation period: ${when(training.validation_start)} to ${when(training.validation_end)}`, section);
    }
}

/** Separate rejected training hours from statistical warnings that remain in training. */
function appendTrainingDiagnostics(training, section, paragraph) {
    for (const [reason, count] of Object.entries(training.excluded_counts || {})) {
        paragraph(`Excluded from learning: ${optionLabel(reason)}: ${count} ${count === 1 ? "hour" : "hours"}.`, section);
    }
    for (const [reason, count] of Object.entries(training.diagnostic_counts || {})) {
        paragraph(`Marked for review, still included: ${optionLabel(reason)}: ${count} ${count === 1 ? "hour" : "hours"}. A statistical difference does not prove a meter fault or curtailment.`, section);
    }
}

/** Explain remaining evidence needed to activate a shadow model and show training issues. */
function appendTrainingAdmission(training, active, section, paragraph) {
    if (training.status === "nonlinear_shadow" && active !== "ml" && training.historical_assessment?.status !== "eligible") {
        paragraph("Historical training alone does not activate it. Machine learning also needs a successful historical forecast backtest or complete forecasts captured before later measurements.", section);
    }
    if (training.issue) paragraph(training.issue, section);
}

/** Present the current learning evidence separately from forecasts used at midnight. */
export function appendSolarTraining(row, paragraph, comparison) {
    const training = row.solarTraining;
    if (!training) return;
    if (training.historical_assessment) appendHistoricalBacktest(training.historical_assessment, paragraph, comparison);
    const controlled = comparison("Model comparison");
    const active = row.solarSelection?.active;
    paragraph(`Solar learning: ${trainingStatus(training, active)}`, controlled);
    paragraph("Machine learning predicts production directly from weather, sun position and time. It does not multiply or depend on a PVWatts prediction.", controlled);
    paragraph("Historical validation compares PVWatts and Machine learning using the same archived weather forecasts and measured daylight hours from a later period held out of training. Reanalysis is not used for training or forecast admission. Equal weather inputs compare the models, not the weather source's own accuracy.", controlled);
    appendTrainingPeriods(training, controlled, paragraph);
    paragraph("Training and validation measurements all count equally. No fixed age discount is applied.", controlled);
    if (training.time_trend) appendSolarTrend(training.time_trend, controlled, paragraph);
    appendModelErrors(controlled, [["PVWatts", training.baseline_mae_kwh], ["Machine learning", training.tree_mae_kwh]]);
    paragraph("Reliable daylight measurements remain included at zero, low or unexpectedly high production. Original measurements are retained.", controlled);
    appendTrainingDiagnostics(training, controlled, paragraph);
    appendTrainingAdmission(training, active, controlled, paragraph);
}

/** Compare the model and served forecast with PVWatts at each simulated planning origin. */
function appendBacktestOrigins(origins, section, paragraph) {
    for (const origin of origins) {
        paragraph(`Planning origin: ${origin.origin_delay_hours} hours after initialization. ${origin.matched_hours} matched forecast/measurement pairs. Mean absolute error is in kWh per hour; both the model and served forecast must improve on PVWatts.`, section);
        appendModelErrors(section, [["PVWatts", origin.baseline_mae_kwh], ["Machine learning", origin.model_mae_kwh], ["Served forecast", origin.service_mae_kwh]]);
    }
}

/** Show simulated windows and distinguish provider lead time from planning lead time. */
function appendBacktestWindows(windows, section, paragraph) {
    const details = document.createElement("details"), label = document.createElement("summary");
    label.textContent = `Simulated planning windows: ${windows.length}`;
    details.append(label);
    for (const window of windows) {
        paragraph(`Run initialized: ${when(window.initialized_at)}. Simulated plan: ${when(window.origin)} to ${when(window.end)} (end exclusive). ${window.matched_hours} matched hours; provider lead starts at initialization, planning lead starts at the simulated origin.`, details);
    }
    section.append(details);
}

/** Explain forecast admission evidence without claiming actual historical publication. */
function appendHistoricalBacktest(assessment, paragraph, comparison) {
    const historical = comparison("Historical forecast backtest");
    const states = {eligible: "Accuracy requirements passed", insufficient_history: "More complete forecast and measurement history is needed", not_improved: "PVWatts retained: Accuracy did not improve enough", invalid_evidence: "Historical forecast evidence is unavailable"};
    paragraph(states[assessment.status] || "Waiting for historical forecast evidence", historical);
    const weather = assessment.weather_model === "ecmwf_ifs" ? "ECMWF IFS" : optionLabel(assessment.weather_model);
    paragraph(`Archived weather: ${weather}. ${assessment.run_initializations?.length || 0} predetermined weekly runs; two simulated 48-hour plans per run.`, historical);
    paragraph(`${assessment.matched_pairs} forecast/measurement pairs across ${assessment.unique_hours} unique production hours. The plans overlap; pairs are not independent measured hours.`, historical);
    paragraph("Origins at initialization and 24 hours later are simulations. They do not claim that a forecast was actually published then. Historical publication time is not known.", historical);
    appendBacktestOrigins(assessment.per_origin || [], historical, paragraph);
    if (assessment.windows?.length) appendBacktestWindows(assessment.windows, historical, paragraph);
    if (assessment.created_at) paragraph(`Assessment created: ${when(assessment.created_at)}. This actual creation time is not backdated.`, historical);
    if (assessment.issue) paragraph(assessment.issue, historical);
}

/** Format a signed annual yield change supplied as a fraction. */
function annualYield(change) {
    return `${change > 0 ? "+" : ""}${percentage(change * 100)} per year`;
}

/** Distinguish the annual change applied by the model from a tested candidate. */
function appendTrendComparison(trend, section, paragraph) {
    if (trend.status === "active") {
        if (trend.annual_change != null) paragraph(`Selected change in yield: ${annualYield(trend.annual_change)}.`, section);
    } else if (trend.candidate_annual_change != null) {
        paragraph(`Tested change in yield: ${annualYield(trend.candidate_annual_change)}. This trend is not applied.`, section);
    }
}

/** Show the retained seasonal validation windows and both error measurements. */
function appendTrendFolds(folds, section, paragraph) {
    const backtests = document.createElement("details"), heading = document.createElement("summary");
    heading.textContent = `Seasonal time-trend comparisons: ${folds.length}`;
    backtests.append(heading);
    for (const fold of folds) {
        paragraph(`Training ends: ${when(fold.training_end)}. Validation: ${when(fold.validation_start)} to ${when(fold.validation_end)}. Mean absolute error: Without trend ${fold.baseline_mae_kwh.toLocaleString(undefined, {maximumFractionDigits: 3})} kWh/hour. With trend ${fold.trend_mae_kwh.toLocaleString(undefined, {maximumFractionDigits: 3})} kWh/hour. Tested annual change: ${percentage(fold.annual_change * 100)}.`, backtests);
    }
    section.append(backtests);
}

/** Show the learned trend decision and the limits of interpreting it as panel degradation. */
function appendSolarTrend(trend, controlled, paragraph) {
    const states = {active: "Learned trend selected automatically for the candidate", insufficient_history: "No trend selected: More comparable seasonal history is needed", not_improved: "No trend selected: Seasonal comparisons did not improve enough", unstable: "No trend selected: The estimate did not meet the stability or safety checks"};
    paragraph(`Time trend: ${states[trend.status] || "Waiting for trend evidence"}`, controlled);
    appendTrendComparison(trend, controlled, paragraph);
    if (trend.reference) paragraph(`Trend reference: ${when(trend.reference)}`, controlled);
    if (trend.reason) paragraph(trend.reason, controlled);
    paragraph("A learned change in yield can include shading, soiling and weather bias. It does not establish physical panel degradation.", controlled);
    if (trend.folds?.length) appendTrendFolds(trend.folds, controlled, paragraph);
}
