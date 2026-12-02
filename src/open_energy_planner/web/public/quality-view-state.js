/** Keep local calendar selection and optional browser preferences independent of evidence loading. */
import {shiftDay} from "./period-selector.js";

const SUBJECTS = ["household", "solar", "devices"];

/** Keep the selected day and prefer yesterday or earlier only for the initial selection. */
export function qualityCalendarPage(days, retainedDays, selected, today) {
    const availableDays = [...new Set([...days, ...retainedDays])];
    if (selected && !availableDays.includes(selected)) availableDays.push(selected);
    availableDays.sort().reverse();
    const yesterday = shiftDay(today, -1);
    const initialDay = availableDays.find(day => day <= yesterday) || availableDays[0] || null;
    return {
        start: selected || initialDay,
        availableDays,
        min: availableDays.at(-1),
        max: availableDays[0],
        enabled: availableDays.length > 0,
    };
}

/** Read optional presentation preferences, falling back when storage is disabled or unreadable. */
export function readQualitySelection(key) {
    const defaults = {subject: "household", selections: {}};
    let saved;
    try {
        saved = JSON.parse(localStorage.getItem(key));
    } catch {
        return defaults;
    }
    if (SUBJECTS.includes(saved?.subject)) defaults.subject = saved.subject;
    if (saved?.selections && typeof saved.selections === "object") defaults.selections = saved.selections;
    return defaults;
}

/** Keep selections usable when the browser refuses optional storage. */
export function saveQualitySelection(key, selection) {
    try {
        localStorage.setItem(key, JSON.stringify(selection));
        return true;
    } catch {
        return false;
    }
}
