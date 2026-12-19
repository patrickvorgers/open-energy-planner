/** Present Solar forecast selection, training and backtest evidence without changing model decisions. */
import {when, dateLabel, optionLabel, percentage} from "./display.js";
import {message} from "./app-language.js";

/** Render each hourly error independently and leave absent scores unavailable. */
function appendModelErrors(parent, rows) {
    const table = document.createElement("table"), head = document.createElement("thead"), header = document.createElement("tr"), body = document.createElement("tbody");
    table.className = "quality-model-errors";
    for (const label of [message("Prediction"), message("MAE (kWh/hour)")]) { const cell = document.createElement("th"); cell.scope = "col"; cell.textContent = label; header.append(cell); }
    head.append(header); table.append(head);
    for (const [label, error] of rows) {
        const line = document.createElement("tr"), name = document.createElement("th"), value = document.createElement("td");
        name.scope = "row"; name.textContent = message(label);
        value.textContent = error == null ? message("Not yet available") : error.toLocaleString(undefined, {minimumFractionDigits: 3, maximumFractionDigits: 3});
        line.append(name, value); body.append(line);
    }
    table.append(body); parent.append(table);
}

const SOLAR_MODEL_NAMES = {automatic: message("Automatic"), pvwatts: "PVWatts", ha: "Home Assistant", ml: message("Machine learning")};
const SOLAR_COMPARISON_EXCLUSIONS = {
    unreadable_capture: message("Saved forecast evidence is unreadable."),
    missing_capture: message("No comparable forecast was saved before this day."),
    missing_models: message("The saved forecast lacks one or more current models."),
    ha_configuration_changed: message("The Home Assistant forecast configuration has changed."),
    outside_learning_period: message("Outside the configured learning period."),
    restricted_or_unverified_production: message("Production was restricted or unrestricted production could not be verified."),
    missing_measurements: message("Production measurements are incomplete."),
    inverter_limit_evidence: message("Production may have been limited by the shared inverter."),
};

/** Show which captured days passed and display the daily totals separately from hourly MAE. */
function appendSolarComparisonEvidence(solar, paragraph, section) {
    if (solar.hourly_comparison_required_days) paragraph(message("Hourly accuracy: {0} of {1} comparable days.", solar.complete_days, solar.hourly_comparison_required_days), section);
    if (solar.comparison_days?.length) paragraph(message("Matched days for hourly accuracy: {0}.", solar.comparison_days.map(dateLabel).join(", ")), section);
    const totals = solar.daily_total_comparison;
    if (totals) {
        /** Keep daily-total comparison values at the same display precision. */
        const energy = value => value.toLocaleString(undefined, {maximumFractionDigits: 2});
        paragraph(message("Daily totals: {0} of {1} comparable days. Measured across those days: {2} kWh.", totals.days.length, totals.required_days, energy(totals.measured_kwh)), section);
        for (const [model, result] of Object.entries(totals.models)) {
            paragraph(message("{0}: {1} kWh total forecast difference. Sum of absolute daily errors: {2} kWh. Days with material underestimation: {3}.", SOLAR_MODEL_NAMES[model], energy(result.bias_kwh), energy(result.absolute_error_kwh), result.materially_underestimated_days), section);
        }
    }
    if (!solar.comparison_exclusions?.length) return;
    const details = document.createElement("details"), summary = document.createElement("summary"), list = document.createElement("ul");
    summary.textContent = message("Why days were excluded");
    for (const {day, reason} of solar.comparison_exclusions) {
        const item = document.createElement("li");
        item.textContent = message("{0}: {1}", dateLabel(day), SOLAR_COMPARISON_EXCLUSIONS[reason] || message("Comparable evidence was unavailable."));
        list.append(item);
    }
    details.append(summary, list);
    section.append(details);
}

/** Keep historical admission separate from scores of actual captured forecasts. */
function appendCapturedAccuracy(solar, section, paragraph) {
    if (solar.admission_basis === "historical_forecast_backtest") {
        paragraph(message("Historical admission scores are shown in the historical forecast backtest below. They are not real captured forecast scores."), section);
        return;
    }
    const errors = Object.entries(solar.mae_kwh || {});
    if (errors.length) {
        appendModelErrors(section, errors.map(([source, error]) => [SOLAR_MODEL_NAMES[source], error]));
    } else {
        paragraph(message("Captured comparison scores are unavailable. Check the historical assessment and usable production history below."), section);
    }
}

/** Explain the current provider choice and the separate captured comparison evidence. */
export function appendSolarSelection(row, paragraph, comparison) {
    const solar = row.solarSelection;
    if (!solar) return;
    const complete = comparison("Complete forecast comparison");
    paragraph(message("Forecast source: {0}: Active: {1}", SOLAR_MODEL_NAMES[solar.requested], SOLAR_MODEL_NAMES[solar.active]), complete);
    const explanation = message(solar.admission_basis === "historical_forecast_backtest"
        ? "Machine learning passed the historical forecast assessment. Home Assistant forecasts retain their separate captured comparison."
        : "Forecasts saved before the measured day are compared on the same actual production hours. Historical forecast assessment can admit machine learning without waiting for new daily comparisons. Lower mean absolute error is better.");
    paragraph(explanation, complete);
    paragraph(message("Captured comparisons use real forecasts saved before their outcomes. PVWatts and Machine learning use the same captured ECMWF IFS weather forecast. The Home Assistant provider uses its own weather. This comparison includes the weather source and determines Automatic selection when a common captured cohort is available."), complete);
    appendCapturedAccuracy(solar, complete, paragraph);
    appendSolarComparisonEvidence(solar, paragraph, complete);
    if (solar.issue) paragraph(message(solar.issue), complete);
    if (row.solarLearning && !row.solarTraining) paragraph(message("ML learning: {0}", message(optionLabel(row.solarLearning))), complete);
}

const TRAINING_STATES = {
    baseline_preferred: message("PVWatts retained after historical validation"),
    linear_preferred: message("Simpler correction retained"),
    insufficient_clean_history: message("Collecting usable training history"),
    insufficient_validation_history: message("Collecting usable historical validation"),
    training_failed: message("Training temporarily unavailable"),
    blocked: message("Independent production evidence required"),
};

/** Distinguish an active learned forecast from a shadow candidate using the selected provider. */
function trainingStatus(training, active) {
    if (training.status === "nonlinear_shadow") {
        return message(active === "ml" ? "Machine learning is active" : "Machine learning is learning in shadow mode");
    }
    return Object.hasOwn(TRAINING_STATES, training.status)
        ? TRAINING_STATES[training.status] : message("Waiting for usable history");
}

/** Report daylight exposure while allowing historical evidence without a day count. */
function daylightHours(hours, days) {
    return days == null ? message("{0} daylight hours", hours) : message("{0} daylight hours across {1} days", hours, days);
}

/** Show training and held-out daylight periods with any shared measurement weighting. */
function appendTrainingPeriods(training, section, paragraph) {
    const trained = daylightHours(training.training_hours, training.training_days);
    const validated = daylightHours(training.validation_hours, training.validation_days);
    paragraph(message("Training: {0}. Historical validation: {1}.", trained, validated), section);
    if (training.training_samples != null) {
        paragraph(message("Training samples: {0} forecast/measurement pairs across {1} unique production hours. Forecasts sharing an actual hour share that hour's total weight.", training.training_samples, training.training_hours), section);
    }
    if (training.training_start && training.training_end) {
        paragraph(message("Training period: {0} to {1} (end exclusive).", when(training.training_start), when(training.training_end)), section);
    }
    if (training.validation_start && training.validation_end) {
        paragraph(message("Validation period: {0} to {1}", when(training.validation_start), when(training.validation_end)), section);
    }
}

/** Separate rejected training hours from statistical warnings that remain in training. */
function appendTrainingDiagnostics(training, section, paragraph) {
    for (const [reason, count] of Object.entries(training.excluded_counts || {})) {
        paragraph(count === 1
            ? message("Excluded from learning: {0}: {1} hour.", message(optionLabel(reason)), count)
            : message("Excluded from learning: {0}: {1} hours.", message(optionLabel(reason)), count), section);
    }
    for (const [reason, count] of Object.entries(training.diagnostic_counts || {})) {
        paragraph(count === 1
            ? message("Marked for review, still included: {0}: {1} hour. A statistical difference does not prove a meter fault or curtailment.", message(optionLabel(reason)), count)
            : message("Marked for review, still included: {0}: {1} hours. A statistical difference does not prove a meter fault or curtailment.", message(optionLabel(reason)), count), section);
    }
}

/** Explain remaining evidence needed to activate a shadow model and show training issues. */
function appendTrainingAdmission(training, active, section, paragraph) {
    if (training.status === "nonlinear_shadow" && active !== "ml" && training.historical_assessment?.status !== "eligible") {
        paragraph(message("Historical training alone does not activate it. Machine learning also needs a successful historical forecast backtest or complete forecasts captured before later measurements."), section);
    }
    if (training.issue) paragraph(message(training.issue), section);
}

/** Present the current learning evidence separately from forecasts used at midnight. */
export function appendSolarTraining(row, paragraph, comparison) {
    const training = row.solarTraining;
    if (!training) return;
    if (training.historical_assessment) appendHistoricalBacktest(training.historical_assessment, paragraph, comparison);
    const controlled = comparison("Model comparison");
    const active = row.solarSelection?.active;
    paragraph(message("Solar learning: {0}", trainingStatus(training, active)), controlled);
    paragraph(message("Machine learning predicts production directly from weather, sun position and time. It does not multiply or depend on a PVWatts prediction."), controlled);
    paragraph(message("Historical validation compares PVWatts and Machine learning using the same archived weather forecasts and measured daylight hours from a later period held out of training. Reanalysis is not used for training or forecast admission. Equal weather inputs compare the models, not the weather source's own accuracy."), controlled);
    appendTrainingPeriods(training, controlled, paragraph);
    paragraph(message("Training and validation measurements all count equally. No fixed age discount is applied."), controlled);
    if (training.time_trend) appendSolarTrend(training.time_trend, controlled, paragraph);
    appendModelErrors(controlled, [["PVWatts", training.baseline_mae_kwh], ["Machine learning", training.tree_mae_kwh]]);
    paragraph(message("Reliable daylight measurements remain included at zero, low or unexpectedly high production. Original measurements are retained."), controlled);
    appendTrainingDiagnostics(training, controlled, paragraph);
    appendTrainingAdmission(training, active, controlled, paragraph);
}

/** Compare the model and served forecast with PVWatts at each simulated planning origin. */
function appendBacktestOrigins(origins, section, paragraph) {
    for (const origin of origins) {
        paragraph(message("Planning origin: {0} hours after initialization. {1} matched forecast/measurement pairs. Mean absolute error is in kWh per hour; both the model and served forecast must improve on PVWatts.", origin.origin_delay_hours, origin.matched_hours), section);
        appendModelErrors(section, [["PVWatts", origin.baseline_mae_kwh], ["Machine learning", origin.model_mae_kwh], [message("Served forecast"), origin.service_mae_kwh]]);
    }
}

/** Show simulated windows and distinguish provider lead time from planning lead time. */
function appendBacktestWindows(windows, section, paragraph) {
    const details = document.createElement("details"), label = document.createElement("summary");
    label.textContent = message("Simulated planning windows: {0}", windows.length);
    details.append(label);
    for (const window of windows) {
        paragraph(message("Run initialized: {0}. Simulated plan: {1} to {2} (end exclusive). {3} matched hours; provider lead starts at initialization, planning lead starts at the simulated origin.", when(window.initialized_at), when(window.origin), when(window.end), window.matched_hours), details);
    }
    section.append(details);
}

/** Explain forecast admission evidence without claiming actual historical publication. */
function appendHistoricalBacktest(assessment, paragraph, comparison) {
    const historical = comparison("Historical forecast backtest");
    const states = {eligible: message("Accuracy requirements passed"), insufficient_history: message("More complete forecast and measurement history is needed"), not_improved: message("PVWatts retained: Accuracy did not improve enough"), invalid_evidence: message("Historical forecast evidence is unavailable")};
    paragraph(states[assessment.status] || message("Waiting for historical forecast evidence"), historical);
    const weather = assessment.weather_model === "ecmwf_ifs" ? "ECMWF IFS" : message(optionLabel(assessment.weather_model));
    paragraph(message("Archived weather: {0}. {1} predetermined weekly runs; two simulated 48-hour plans per run.", weather, assessment.run_initializations?.length || 0), historical);
    paragraph(message("{0} forecast/measurement pairs across {1} unique production hours. The plans overlap; pairs are not independent measured hours.", assessment.matched_pairs, assessment.unique_hours), historical);
    paragraph(message("Origins at initialization and 24 hours later are simulations. They do not claim that a forecast was actually published then. Historical publication time is not known."), historical);
    appendBacktestOrigins(assessment.per_origin || [], historical, paragraph);
    if (assessment.windows?.length) appendBacktestWindows(assessment.windows, historical, paragraph);
    if (assessment.created_at) paragraph(message("Assessment created: {0}. This actual creation time is not backdated.", when(assessment.created_at)), historical);
    if (assessment.issue) paragraph(message(assessment.issue), historical);
}

/** Format a signed annual yield change supplied as a fraction. */
function annualYield(change) {
    return message("{0}{1} per year", change > 0 ? "+" : "", percentage(change * 100));
}

/** Distinguish the annual change applied by the model from a tested candidate. */
function appendTrendComparison(trend, section, paragraph) {
    if (trend.status === "active") {
        if (trend.annual_change != null) paragraph(message("Selected change in yield: {0}.", annualYield(trend.annual_change)), section);
    } else if (trend.candidate_annual_change != null) {
        paragraph(message("Tested change in yield: {0}. This trend is not applied.", annualYield(trend.candidate_annual_change)), section);
    }
}

/** Show the retained seasonal validation windows and both error measurements. */
function appendTrendFolds(folds, section, paragraph) {
    const backtests = document.createElement("details"), heading = document.createElement("summary");
    heading.textContent = message("Seasonal time-trend comparisons: {0}", folds.length);
    backtests.append(heading);
    for (const fold of folds) {
        paragraph(message("Training ends: {0}. Validation: {1} to {2}. Mean absolute error: Without trend {3} kWh/hour. With trend {4} kWh/hour. Tested annual change: {5}.", when(fold.training_end), when(fold.validation_start), when(fold.validation_end), fold.baseline_mae_kwh.toLocaleString(undefined, {maximumFractionDigits: 3}), fold.trend_mae_kwh.toLocaleString(undefined, {maximumFractionDigits: 3}), percentage(fold.annual_change * 100)), backtests);
    }
    section.append(backtests);
}

/** Show the learned trend decision and the limits of interpreting it as panel degradation. */
function appendSolarTrend(trend, controlled, paragraph) {
    const states = {active: message("Learned trend selected automatically for the candidate"), insufficient_history: message("No trend selected: More comparable seasonal history is needed"), not_improved: message("No trend selected: Seasonal comparisons did not improve enough"), unstable: message("No trend selected: The estimate did not meet the stability or safety checks")};
    paragraph(message("Time trend: {0}", states[trend.status] || message("Waiting for trend evidence")), controlled);
    appendTrendComparison(trend, controlled, paragraph);
    if (trend.reference) paragraph(message("Trend reference: {0}", when(trend.reference)), controlled);
    if (trend.reason) paragraph(message(trend.reason), controlled);
    paragraph(message("A learned change in yield can include shading, soiling and weather bias. It does not establish physical panel degradation."), controlled);
    if (trend.folds?.length) appendTrendFolds(trend.folds, controlled, paragraph);
}
