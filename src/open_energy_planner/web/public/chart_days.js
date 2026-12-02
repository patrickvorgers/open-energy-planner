/** Calendar bands share the installation timezone without changing timestamps or series. */
import {localDate, localInstant, nextDate, when} from "./display.js";

// Heading height and width thresholds use CSS pixels.
const HEADER_HEIGHT = 36;
const FULL_HEADING_WIDTH = 90;
const COMPACT_HEADING_WIDTH = 40;
const MIN_HEADING_WIDTH = 22;
const MILLISECONDS_PER_DAY = 86400000;
const bands = new WeakMap();

/** Day headings supply the date. Compact clock ticks use installation time without timezone names. */
export function calendarTime(value) {
    return when(value, {hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
}

/** Empty charts keep their original layout until at least one real timestamp is present. */
function hasTimestamps(chart) {
    return chart.data.datasets.some(dataset => dataset.data.some(point => Number.isFinite(point?.x)));
}

/** Find the first existing instant of a calendar date without accepting nonexistent input wall times. */
export function calendarDayStart(date) {
    try {
        return Date.parse(localInstant(date));
    } catch {
        // A clock jump can remove midnight. Locate the actual date boundary instead of assuming 24 hours.
        const nominal = Date.parse(date + "T00:00:00Z");
        let lower = nominal - MILLISECONDS_PER_DAY, upper = nominal + MILLISECONDS_PER_DAY;
        while (upper - lower > 1) {
            const middle = Math.floor((lower + upper) / 2);
            if (localDate(middle) < date) lower = middle;
            else upper = middle;
        }
        return upper;
    }
}

/** Find the next local date even where a timezone transition skips midnight or a whole date. */
function dayEnd(maximum, date, utc) {
    const next = nextDate(date);
    return Math.min(maximum, utc ? Date.parse(next + "T00:00:00Z") : calendarDayStart(next));
}

/** Describe relative dates independently from available header width. */
function relativeDay(date, today, tomorrow) {
    if (date === today) return "Today";
    return date === tomorrow ? "Tomorrow" : null;
}

/** Shorten visible dates progressively while keeping the accessible date intact. */
function compactDayParts(width) {
    if (width >= COMPACT_HEADING_WIDTH) {
        return {weekday: {weekday: "short"}, dateParts: {day: "numeric", month: "short"}};
    }
    return {weekday: {day: "numeric"}, dateParts: {month: "short"}};
}

/** Keep the full accessible description even when a clipped day has no room for text. */
function dayHeadingText({date, start, today, tomorrow}, width, utc) {
    const instant = Date.parse(date + "T12:00:00Z");
    const format = parts => when(utc ? instant : start, parts, utc ? "UTC" : undefined);
    const relative = relativeDay(date, today, tomorrow);
    const full = `${relative ? relative + ": " : ""}${format({weekday: "long", year: "numeric", month: "long", day: "numeric"})}`;
    if (!(width >= MIN_HEADING_WIDTH)) return {full};
    const {weekday, dateParts} = compactDayParts(width);
    return {
        full,
        title: width >= FULL_HEADING_WIDTH && relative ? relative : format(weekday),
        caption: format(dateParts)
    };
}

/** Render the accessible day header and attach its existing keyboard and tooltip owner. */
function appendDayHeading(chart, headings, options, day) {
    const {date, start, end, left, right, alternate} = day;
    const width = right - left;
    const text = dayHeadingText(day, width, options.utc);
    const heading = document.createElement("span");
    heading.style.cssText = `left:${left}px;width:${width}px;background:${alternate ? "#edf5fa" : "#edf6f2"}`;
    heading.setAttribute("role", "listitem");
    heading.setAttribute("aria-label", text.full); heading.title = text.full;
    if (text.title !== undefined) {
        const title = document.createElement("strong"), caption = document.createElement("span");
        title.textContent = text.title;
        caption.textContent = text.caption;
        heading.append(title, caption);
    }
    headings.append(heading);
    options.onHeading?.(chart, heading, {date, start, end, full: text.full});
}

/** Calendar overlays require real data with a finite, ordered time window. */
function hasCalendarWindow(chart, x) {
    return x && hasTimestamps(chart) && Number.isFinite(x.min) && Number.isFinite(x.max) && x.max > x.min;
}

/** Paint one clipped day and mark the visible transition from the preceding day. */
function drawDayBand(ctx, chartArea, left, right, alternate, showDivider) {
    ctx.fillStyle = alternate ? "#f3f8fc" : "#f3faf6";
    ctx.fillRect(left, chartArea.top, right - left, chartArea.bottom - chartArea.top);
    if (showDivider) {
        ctx.strokeStyle = "#9bafbc"; ctx.lineWidth = 1; ctx.setLineDash([4, 3]);
        ctx.beginPath(); ctx.moveTo(left, chartArea.top); ctx.lineTo(left, chartArea.bottom); ctx.stroke();
    }
}

/** Decorate real calendar charts only. Relative appliance-cycle axes do not install this plugin. */
export const calendarDays = {
    id: "calendarDays",
    descriptors: {_scriptable: false},
    /** Own the heading container before the canvas and snapshot the original layout padding. */
    beforeInit(chart, _arguments, options) {
        const headings = document.createElement("div");
        headings.className = "chart-day-headings";
        headings.setAttribute("role", "list");
        headings.setAttribute("aria-label", "Chart calendar days");
        headings.hidden = options.showHeadings === false;
        chart.canvas.before(headings);
        const padding = chart.options.layout.padding;
        bands.set(chart, {headings, padding: typeof padding === "number" ? {top: padding, right: padding, bottom: padding, left: padding} : {...padding}});
    },
    /** Replace padding from the snapshot on each layout pass, reserving headings only for real timestamps. */
    beforeLayout(chart) {
        const {headings, padding} = bands.get(chart);
        const headerHeight = !headings.hidden && hasTimestamps(chart) ? HEADER_HEIGHT : 0;
        chart.options.layout.padding = {...padding, top: (padding.top || 0) + headerHeight};
    },
    /** Rebuild headings and paint day bands and boundaries using UTC dates when options.utc is true, otherwise installation dates. */
    beforeDraw(chart, _arguments, options) {
        const state = bands.get(chart), {headings} = state, {ctx, chartArea, scales: {x}} = chart;
        if (!hasCalendarWindow(chart, x)) {
            headings.replaceChildren(); state.layout = null; return;
        }
        const dateAt = options.utc ? value => new Date(value).toISOString().slice(0, 10) : localDate;
        const today = dateAt(Date.now()), tomorrow = nextDate(today);
        // Canvas hover redraws must preserve the heading owning keyboard focus or a tooltip.
        const layout = JSON.stringify([x.min, x.max, chartArea.left, chartArea.right, chartArea.top, today, dateAt(x.min), dayEnd(Infinity, dateAt(x.min), options.utc), options.utc]);
        const rebuild = headingsNeedUpdate(state, layout);
        if (rebuild) { headings.replaceChildren(); state.layout = layout; }
        headings.style.top = `${chartArea.top - HEADER_HEIGHT}px`;
        ctx.save();
        for (let start = x.min; start < x.max;) {
            const date = dateAt(start), end = dayEnd(x.max, date, options.utc);
            const left = Math.max(chartArea.left, x.getPixelForValue(start)), right = Math.min(chartArea.right, x.getPixelForValue(end));
            const alternate = Math.floor(Date.parse(date + "T00:00:00Z") / MILLISECONDS_PER_DAY) % 2;
            drawDayBand(ctx, chartArea, left, right, alternate, start > x.min);
            if (rebuild) appendDayHeading(chart, headings, options, {date, start, end, left, right, alternate, today, tomorrow});
            start = end;
        }
        ctx.restore();
    },
    /** Remove the owned heading container and release the chart's stored layout state. */
    afterDestroy(chart) { bands.get(chart)?.headings.remove(); bands.delete(chart); }
};

/** Keep background bands independent of their optional labelled overlay. */
function headingsNeedUpdate(state, layout) {
    return !state.headings.hidden && state.layout !== layout;
}
