/** Edit and chart one daily battery-terminal power window. */
import {message} from "./app-language.js";

export const batterySectionTitles = Object.freeze({
    measurements: "Measurements",
    capacity: "Capacity and reserve",
    power: "Charge and discharge power",
    efficiency: "Efficiency",
    maintenance: "Wear and calibration",
});

/** Use the same open sections in the saved and editable Installation views. */
export function batterySection(key, editable = false) {
    const section = document.createElement("section");
    section.className = "installation-battery-section";
    section.dataset.batterySection = key;
    const title = document.createElement("h3");
    title.textContent = message(batterySectionTitles[key]);
    const body = document.createElement(editable ? "div" : "dl");
    body.className = editable ? "settings-fields" : "settings-summary";
    section.append(title, body);
    return {section, body};
}

/** Format local minutes since midnight as HH:MM for the time input. */
function clockText(minute) {
    return [Math.floor(minute / 60), minute % 60].map(value => String(value).padStart(2, "0")).join(":");
}

/** Convert the HH:MM display or input value to local minutes since midnight. */
function minuteOfDay(time) {
    const [hour, minute] = time.split(":").map(Number);
    return 60 * hour + minute;
}

/** Add a daily window below the battery's ordinary and SoC power limits. */
export function addBatteryPowerSchedule(parent, field, schedule, limits, addOverride) {
    const editor = document.createElement("div");
    editor.className = "battery-power-schedule";
    const title = document.createElement("h4");
    title.textContent = message("Power limits by time");
    editor.append(title);
    const enabled = field(editor, "Limit battery power at set times", "schedule_enabled", Boolean(schedule), {type: "checkbox"});
    const fields = document.createElement("fieldset");
    fields.className = "settings-fields";
    editor.append(fields);
    const start = field(fields, "Start", "schedule_start", clockText(schedule?.start_minute ?? 1320), {type: "time"});
    const end = field(fields, "End", "schedule_end", clockText(schedule?.end_minute ?? 420), {type: "time"});
    const charge = field(fields, "Scheduled charge limit (kW)", "schedule_charge", schedule?.charge_limit_w == null ? "" : schedule.charge_limit_w / 1000, {type: "number"});
    const discharge = field(fields, "Scheduled discharge limit (kW)", "schedule_discharge", schedule?.discharge_limit_w == null ? "" : schedule.discharge_limit_w / 1000, {type: "number"});
    addOverride(fields, schedule?.override_entity);
    const note = document.createElement("small");
    note.textContent = message("Repeats daily in local time. Blank uses the normal battery limit. Enter 0 to disable a direction.");
    fields.append(note);
    start.step = end.step = "900";
    charge.step = discharge.step = "0.001";
    charge.dataset.emptyAsNull = discharge.dataset.emptyAsNull = "true";
    /** Validate the enabled window with the same maxima as the battery editor. */
    function sync() {
        fields.hidden = fields.disabled = !enabled.checked;
        start.required = end.required = enabled.checked;
        charge.max = limits.charge.value || "0";
        discharge.max = limits.discharge.value || "0";
        end.setCustomValidity(enabled.checked && start.value === end.value ? message("Choose a different end time.") : "");
        charge.setCustomValidity(enabled.checked && charge.value === "" && discharge.value === "" ? message("Enter a charge or discharge limit.") : "");
    }
    for (const control of [enabled, start, end, charge, discharge, limits.charge, limits.discharge]) {
        control.addEventListener("input", sync);
    }
    parent.append(editor);
    sync();
}

/** Preserve exact saved watts and normalize a new kW entry to whole watts. */
function scheduledWatts(value, saved) {
    if (value == null) return null;
    return saved != null && value === saved / 1000 ? saved : Math.round(value * 1000);
}

/** Return null for an explicitly disabled schedule, preserving omitted directions. */
export function batteryPowerSchedule(draft, saved) {
    if (!draft.schedule_enabled) return null;
    return {
        start_minute: minuteOfDay(draft.schedule_start),
        end_minute: minuteOfDay(draft.schedule_end),
        charge_limit_w: scheduledWatts(draft.schedule_charge, saved?.charge_limit_w),
        discharge_limit_w: scheduledWatts(draft.schedule_discharge, saved?.discharge_limit_w),
        ...(draft.schedule_override ? {override_entity: draft.schedule_override} : {}),
    };
}

/** Display the stored window and both configured overrides. */
export function batteryPowerScheduleText(schedule) {
    if (!schedule) return message("Off");
    const format = new Intl.NumberFormat(undefined, {maximumFractionDigits:3});
    const power = watts => watts == null ? message("Normal limit") : format.format(watts / 1000) + " kW";
    return message("Daily {0}–{1}, charge {2}, discharge {3}",
        clockText(schedule.start_minute), clockText(schedule.end_minute),
        power(schedule.charge_limit_w), power(schedule.discharge_limit_w));
}

/** Treat the closing boundary as outside the window, including a midnight wrap. */
function isScheduledMinute(schedule, minute) {
    const {start_minute: start, end_minute: end} = schedule;
    return start < end ? minute >= start && minute < end : minute >= start || minute < end;
}

/** Read the immutable schedule and timezone from the archived battery plan. */
export function batteryTimeLimitSeries(unit, intervals, name, color) {
    const schedule = unit.power_schedule;
    const clock = schedule && unit.schedule_timezone && !unit.power_schedule_overridden
        ? new Intl.DateTimeFormat("en-GB", {timeZone: unit.schedule_timezone,
            hour: "2-digit", minute: "2-digit", hourCycle: "h23"}) : null;
    return [
        ["charge_limit_w", "Charge limit", -1],
        ["discharge_limit_w", "Discharge limit", 1],
    ].flatMap(([key, title, direction]) => {
        const rating = unit.battery?.[key];
        if (!Number.isFinite(rating)) return [];
        const points = intervals.flatMap(interval => {
            const start = Date.parse(interval.start);
            const end = start + interval.duration_h * 3600000;
            const inside = clock && isScheduledMinute(schedule, minuteOfDay(clock.format(start)));
            const watts = inside && schedule[key] != null ? Math.floor(schedule[key]) : rating;
            return [[start, direction * watts / 1000], [end, direction * watts / 1000]];
        });
        return [{name: name + ": " + message(title), color, points, defaultHidden: !schedule,
            borderDash: [4, 4], stack: `${unit.device_id}:limit:${key}`, legendKey: false, type: "line", unit: "kW"}];
    });
}
