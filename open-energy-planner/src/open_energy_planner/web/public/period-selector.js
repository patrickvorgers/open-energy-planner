/** Shared Energy-style calendar selection. Page owners retain their data and date limits. */
import {message} from "./app-language.js";
import {dateLabel, localDate, when} from "./display.js";

const DAY_MILLISECONDS = 86400000;
const CALENDAR_COLUMNS = 7;
/** Calendar arithmetic uses nominal UTC dates. Page owners convert selections into HA-local instants. */
export function shiftDay(day, count) {
    return new Date(Date.parse(day + "T00:00:00Z") + count * DAY_MILLISECONDS).toISOString().slice(0, 10);
}
/** Reject rollover dates as well as non-calendar values before comparing ISO keys. */
function validDate(value) {
    return typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)
        && Number.isFinite(Date.parse(value + "T00:00:00Z"))
        && new Date(value + "T00:00:00Z").toISOString().slice(0, 10) === value;
}
/** A calendar range needs two real, ordered dates before its page limits can apply. */
function validRange(first, last) {
    return validDate(first) && validDate(last) && first <= last;
}
/** Check the inclusive date bounds published by the page, if present. */
function withinBounds(first, last, minimum, maximum) {
    return (!minimum || first >= minimum) && (!maximum || last <= maximum);
}
/** Make each control with its original classes, text and explicit keyboard semantics. */
function make(tag, className, text) {
    const element = document.createElement(tag);
    element.className = className;
    if (text) element.textContent = message(text);
    return element;
}
/** Buttons keep their visible caption separate from the full accessible label. */
function button(text, name, action) {
    const element = make("button", "secondary", text);
    element.type = "button";
    element.setAttribute("aria-label", message(name));
    element.onclick = action;
    return element;
}
/** Choose day or period wording for the shared modal controls. */
function unitLabels(dayOnly) {
    return dayOnly
        ? {choose: "Choose day", select: "Select day", standard: "Standard days", apply: "Apply day", previous: "Previous day", next: "Next day"}
        : {choose: "Choose period", select: "Select period", standard: "Standard periods", apply: "Apply period", previous: "Previous period", next: "Next period"};
}
/** Assemble the modal once. The selector keeps ownership of draft dates and callbacks. */
function buildDialog(dayOnly, describedBy, moveMonth, editDate) {
    const labels = unitLabels(dayOnly);
    const dialog = make("dialog", "period-dialog");
    dialog.setAttribute("aria-label", message(labels.choose));
    const heading = make("header", "period-dialog-heading");
    heading.append(make("h2", "", labels.select), button("×", "Close date selector", () => dialog.close()));
    const layout = make("div", "period-dialog-layout"), shortcuts = make("div", "period-shortcuts");
    shortcuts.setAttribute("role", "group");
    shortcuts.setAttribute("aria-label", message(labels.standard));
    const calendar = make("div", "period-calendar"), monthHeading = make("div", "period-month"), monthTitle = make("strong");
    const previousMonth = button("‹", "Previous month", () => moveMonth(-1)), nextMonth = button("›", "Next month", () => moveMonth(1));
    monthHeading.append(previousMonth, monthTitle, nextMonth);
    const weekdays = make("div", "period-weekdays");
    weekdays.setAttribute("aria-hidden", "true");
    for (let index = 0; index < CALENDAR_COLUMNS; index++) {
        weekdays.append(make("span", "", when(shiftDay("2026-11-16", index) + "T00:00:00Z", {weekday: "narrow"}, "UTC")));
    }
    const days = make("div", "period-days");
    days.setAttribute("role", "group");
    days.setAttribute("aria-label", message("Calendar dates"));
    const instruction = make("p", "period-instruction", dayOnly ? "Choose one whole day." : "Choose a start date and an end date.");
    const form = make("form", "period-custom"), from = make("input"), to = make("input"), error = make("p", "period-error");
    error.setAttribute("role", "alert");
    for (const [input, title] of [[from, dayOnly ? "Day" : "From"], [to, "To"]]) {
        input.type = "date";
        input.required = true;
        const field = make("label", "", title);
        field.append(input);
        form.append(field);
        input.oninput = () => editDate(input.value);
    }
    if (describedBy) from.setAttribute("aria-describedby", describedBy);
    to.closest("label").hidden = dayOnly;
    to.required = !dayOnly;
    const apply = make("button", "", labels.apply);
    apply.type = "submit";
    form.append(error, apply);
    calendar.append(monthHeading, weekdays, days, instruction, form);
    layout.append(shortcuts, calendar);
    dialog.append(heading, layout);
    document.body.append(dialog);
    return {dialog, shortcuts, monthTitle, previousMonth, nextMonth, days, instruction, form, from, to, error};
}
/** Constrain a parsed date to retained bounds. A missing date remains absent. */
function clampDate(date, minimum, maximum) {
    if (!date) return date;
    if (minimum && date < minimum) date = minimum;
    return maximum && date > maximum ? maximum : date;
}
/** Translate a calendar range by a complete UTC month or year before clipping it. */
function shiftCalendarUnit(start, direction, yearly) {
    const date = new Date(start + "T00:00:00Z");
    const year = date.getUTCFullYear() + (yearly ? direction : 0);
    const monthIndex = yearly ? 0 : date.getUTCMonth() + direction;
    const first = new Date(Date.UTC(year, monthIndex, 1));
    const last = new Date(Date.UTC(year, yearly ? 12 : monthIndex + 1, 0));
    return {start: first.toISOString().slice(0, 10), end: last.toISOString().slice(0, 10)};
}
/** Find Monday using calendar dates, independent of physical DST day length. */
function monday(day) {
    return shiftDay(day, -((new Date(day + "T00:00:00Z").getUTCDay() + 6) % 7));
}
/** Keep range positions ordered after applying the published calendar limits. */
function orderedStart(first, last) {
    return first && last && first > last ? last : first;
}

/** Clamp real calendar dates to retained history and choose an available fallback day. */
function normalizeDates(first, last, {dayOnly, minimum, maximum, available}) {
    const firstDate = validDate(first) ? first : null;
    const lastDate = dayOnly || !validDate(last) ? firstDate : last;
    const start = clampDate(firstDate, minimum, maximum);
    const end = clampDate(lastDate, minimum, maximum);
    if (available && !available.has(start)) {
        const latest = [...available].sort().at(-1) || null;
        return {start: latest, end: latest};
    }
    return {start: orderedStart(start, end), end};
}

/** Week steps use seven days. Custom ranges derive their length from selected dates. */
function periodLength(dayOnly, preset, start, end) {
    if (dayOnly) return 1;
    if (["week", "seven"].includes(preset)) return 7;
    return Math.round((Date.parse(end) - Date.parse(start)) / DAY_MILLISECONDS) + 1;
}

/** Assemble the date navigation and trigger before the selection state is published. */
function buildPeriodControl(host, {dayOnly, label, describedBy}, {navigate, open}) {
    const labels = unitLabels(dayOnly);
    const choose = message(labels.choose);
    const control = make("div", "period-control");
    control.setAttribute("role", "group");
    control.setAttribute("aria-label", message(label));
    const previous = button("‹", labels.previous, () => navigate(-1));
    const next = button("›", labels.next, () => navigate(1));
    const trigger = button(choose, labels.choose, open);
    trigger.classList.add("period-trigger");
    trigger.setAttribute("aria-haspopup", "dialog");
    if (describedBy) trigger.setAttribute("aria-describedby", describedBy);
    for (const element of [previous, trigger, next]) element.disabled = true;
    control.append(previous, trigger, next);
    host.replaceChildren(control);
    return {choose, previous, next, trigger};
}

/** Offer range shortcuts only when the page accepts a multi-day selection. */
function periodPresets(dayOnly) {
    if (dayOnly) return [["today", "Today"], ["yesterday", "Yesterday"], ["custom", "Choose day"]];
    return [["today", "Today"], ["yesterday", "Yesterday"], ["week", "This week"], ["seven", "Last 7 days"],
        ["month", "This month"], ["year", "This year"], ["all", "All history"], ["custom", "Custom period"]];
}

/** Mount the allowed shortcuts and give the selector their individual controls. */
function buildPresetButtons(shortcuts, definitions, selectPreset) {
    return new Map(definitions.map(([key, title]) => {
        const element = button(title, title, () => selectPreset(key));
        shortcuts.append(element);
        return [key, element];
    }));
}

/** Own the compact trigger, presets and native modal. Single-day pages never emit a range. */
export function createPeriodSelector(host, {dayOnly = false, onChange, label = "Period", describedBy} = {}) {
    let start = null, end = null, minimum = null, maximum = null, available = null, preset = "custom";
    let month = null, anchor = null, disabled = true, openingPreset = "custom", committed = false;
    let draftEdited = false;
    const {choose, previous, next, trigger} = buildPeriodControl(host, {dayOnly, label, describedBy}, {navigate, open});
    const {dialog, shortcuts, monthTitle, previousMonth, nextMonth, days, instruction, form, from, to, error}
        = buildDialog(dayOnly, describedBy, moveMonth, editDate);
    const presets = buildPresetButtons(shortcuts, periodPresets(dayOnly), selectPreset);
    /** Start a manual draft or commit only a shortcut within the current page bounds. */
    function selectPreset(key) {
        if (key === "custom") {
            preset = key;
            from.focus();
            draw();
            return;
        }
        const range = presetRange(key);
        if (!allowed(range.start, range.end)) return;
        preset = key;
        commit(range.start, range.end);
        dialog.close();
    }
    /** Keep availability checks at every entry, including stale dialog drafts and page refreshes. */
    function allowed(first, last) {
        if (disabled || !validRange(first, last) || !withinBounds(first, last, minimum, maximum)) return false;
        if (available) return first === last && available.has(first);
        return !dayOnly || first === last;
    }
    /** Bound current-calendar shortcuts at the latest permitted date, never at the browser timezone. */
    function presetRange(key) {
        const today = localDate(), latest = maximum && maximum < today ? maximum : today;
        if (key === "today") return {start: today, end: today};
        if (key === "yesterday") return {start: shiftDay(today, -1), end: shiftDay(today, -1)};
        if (key === "all") return {start: minimum, end: maximum};
        const first = key === "seven" ? shiftDay(latest, -6)
            : key === "week" ? monday(today)
            : key === "year" ? today.slice(0, 4) + "-01-01" : today.slice(0, 7) + "-01";
        return boundPeriod(first, latest);
    }
    /** Calendar month/year steps retain complete period units where data allow them. */
    function shifted(direction) {
        if (!start) return {};
        if (!dayOnly && ["month", "year"].includes(preset)) {
            const range = shiftCalendarUnit(start, direction, preset === "year");
            return boundPeriod(range.start, range.end);
        }
        if (dayOnly && available) {
            const values = [...available].sort(), index = values.indexOf(start) + direction;
            return {start: values[index], end: values[index]};
        }
        const length = periodLength(dayOnly, preset, start, end);
        const origin = preset === "week" ? monday(start) : start;
        const first = shiftDay(origin, direction * length);
        return preset === "week" ? boundPeriod(first, shiftDay(first, 6)) : {start: first, end: shiftDay(first, length - 1)};
    }
    /** Return to a partially elapsed current calendar period after visiting a complete earlier one. */
    function boundPeriod(first, last) {return {start: minimum && first < minimum ? minimum : first, end: maximum && last > maximum ? maximum : last};}
    function navigate(direction) {const range = shifted(direction); if (allowed(range.start, range.end)) commit(range.start, range.end);}
    function commit(first, last) {start = first; end = last; committed = true; refresh(); onChange?.({start, end});}
    /** Publish only a confirmed selection. A cancelled dialog never changes the page's filter. */
    function refresh() {
        trigger.textContent = start ? `${dateLabel(start)}${start === end ? "" : " – " + dateLabel(end)} ⌄` : choose;
        trigger.setAttribute("aria-label", choose + (start ? ": " + trigger.textContent : ""));
        trigger.disabled = disabled;
        const before = shifted(-1);
        previous.disabled = !allowed(before.start, before.end);
        const after = shifted(1);
        next.disabled = !allowed(after.start, after.end);
    }
    function open() {
        if (disabled) return;
        openingPreset = preset; committed = false;
        draftEdited = false;
        instruction.textContent = message(dayOnly ? "Choose one whole day." : "Choose a start date and an end date.");
        from.value = start || maximum || localDate(); to.value = end || from.value; month = (end || from.value).slice(0, 7); anchor = null; error.textContent = "";
        draw(); dialog.showModal();
    }
    function moveMonth(direction) {month = new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5)) - 1 + direction, 1)).toISOString().slice(0, 7); draw();}
    /** Manual date edits update the draft and display its month without committing it. */
    function editDate(value) {
        draftEdited = true;
        preset = "custom";
        anchor = null;
        error.textContent = "";
        if (validDate(value)) month = value.slice(0, 7);
        draw();
    }
    /** A day commits immediately. A range waits for two endpoints and explicit Apply. */
    function selectDate(value) {
        preset = "custom";
        if (dayOnly) {
            if (allowed(value, value)) {commit(value, value); dialog.close();}
            return;
        }
        draftEdited = true;
        if (!anchor) {
            anchor = value;
            from.value = value;
            to.value = value;
            instruction.textContent = message("Now choose the end date.");
        } else {
            from.value = value < anchor ? value : anchor;
            to.value = value > anchor ? value : anchor;
            anchor = null;
            instruction.textContent = message("Select Apply period to show these dates.");
        }
        draw();
    }
    /** Build real date buttons with the same inclusive edges and interior range styling. */
    function drawDates(first, last, leading) {
        days.replaceChildren();
        const draftStart = from.value, draftEnd = dayOnly ? draftStart : to.value;
        for (let index = 0; index < leading; index++) days.append(make("span"));
        for (let day = first; day <= last; day = shiftDay(day, 1)) {
            const element = button(String(Number(day.slice(-2))), dateLabel(day), () => selectDate(day));
            element.dataset.date = day;
            element.disabled = !allowed(day, day);
            element.classList.toggle("period-edge", day === draftStart || day === draftEnd);
            element.classList.toggle("period-inside", day > draftStart && day < draftEnd);
            element.setAttribute("aria-pressed", String(day >= draftStart && day <= draftEnd));
            days.append(element);
        }
    }
    /** Refresh shortcuts after date buttons so all entry points share the active limits. */
    function drawShortcuts() {
        const activePreset = draftEdited ? "custom" : preset;
        for (const [key, element] of presets) {const range = key === "custom" ? null : presetRange(key); element.disabled = Boolean(range && !allowed(range.start, range.end)); element.setAttribute("aria-pressed", String(key === activePreset));}
    }
    /** Restore the user's date focus after replacing the month, falling back to an enabled date. */
    function restoreCalendarFocus(focusedDate) {
        if (!focusedDate) return;
        const target = days.querySelector(`[data-date="${focusedDate}"]:not(:disabled)`)
            || days.querySelector("button:not(:disabled)") || from;
        target.focus({preventScroll: true});
    }
    /** Update month boundaries, available dates and shortcuts without committing the draft. */
    function draw() {
        const focusedDate = days.contains(document.activeElement) ? document.activeElement.dataset.date : null;
        const first = month + "-01", monthDate = new Date(first + "T00:00:00Z");
        monthTitle.textContent = when(first + "T00:00:00Z", {year: "numeric", month: "long"}, "UTC");
        const last = new Date(Date.UTC(monthDate.getUTCFullYear(), monthDate.getUTCMonth() + 1, 0)).toISOString().slice(0, 10);
        previousMonth.disabled = Boolean(minimum && first <= minimum.slice(0, 7) + "-01");
        nextMonth.disabled = Boolean(maximum && last >= maximum);
        drawDates(first, last, (monthDate.getUTCDay() + 6) % CALENDAR_COLUMNS);
        drawShortcuts();
        for (const input of [from, to]) {input.min = minimum || ""; input.max = maximum || "";}
        restoreCalendarFocus(focusedDate);
    }
    form.onsubmit = event => {
        event.preventDefault();
        const first = from.value, last = dayOnly ? first : to.value;
        if (!allowed(first, last)) {error.textContent = message("Choose available dates in increasing order."); return;}
        preset = "custom"; commit(first, last); dialog.close();
    };
    dialog.addEventListener("click", event => {if (event.target !== dialog) return; const bounds = dialog.getBoundingClientRect(); if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();});
    dialog.addEventListener("close", () => {if (!committed) preset = openingPreset;});
    return {
        get value() {return {start, end};},
        /** Update server-owned bounds and dates without causing a second network request. */
        set({start: first = start, end: last = end, min = minimum, max = maximum, availableDays, enabled = true, selection = preset} = {}) {
            minimum = min; maximum = max; available = availableDays ? new Set(availableDays) : available; disabled = !enabled; preset = selection;
            ({start, end} = normalizeDates(first, last, {dayOnly, minimum, maximum, available}));
            refresh();
            if (dialog.open) {
                if (!draftEdited) {
                    from.value = start || "";
                    to.value = end || "";
                }
                draw();
            }
        },
    };
}
