import {message} from "./app-language.js";
import {calendarTime} from "./chart_days.js";
import {localDate, when} from "./display.js";

export const GRID_MODE_STRIP_HEIGHT_PX = 26;
export const ZERO_GRID_LABEL = "Zero on the meter";

/** Join adjacent active commands using the archived mode and exact elapsed timestamps. */
function activeBlocks(steps) {
    const blocks = [];
    for (const step of steps) {
        if (step.grid_control_mode !== "zero_grid") continue;
        const start = Date.parse(step.start), end = Date.parse(step.end);
        if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;
        const last = blocks.at(-1);
        if (last?.end === start) last.end = end;
        else blocks.push({start, end});
    }
    return blocks;
}

/** Check viewport intersection before keeping a block's tooltip anchored during scroll. */
function gridBlockIsVisible(button) {
    const bounds = button.getBoundingClientRect();
    return bounds.bottom > 0 && bounds.top < innerHeight
        && bounds.right > 0 && bounds.left < innerWidth;
}

/** Overlay accessible controls in the space reserved above the existing x-axis labels. */
export function gridModeStrip(steps, positionTooltip) {
    const blocks = activeBlocks(steps);
    const events = new AbortController();
    let track, tooltip, period, owner = null, pinned = false;
    const listen = (target, type, listener, capture = false) =>
        target.addEventListener(type, listener, {signal: events.signal, capture});

    function close() {
        owner?.removeAttribute("aria-describedby");
        owner = null;
        pinned = false;
        tooltip.hidden = true;
    }

    /** Set up the full archived period label and pointer and keyboard ownership for one block. */
    function attachBlock(block) {
        const {start, end} = block;
        const format = localDate(start) === localDate(end) ? calendarTime : when;
        const time = `${format(start)}–${format(end)}`;
        const button = document.createElement("button");
        button.type = "button";
        button.className = "grid-mode-block";
        button.setAttribute("aria-label", message("{0}, {1} to {2}", message(ZERO_GRID_LABEL), when(start), when(end)));
        button.hidden = true;
        block.button = button;
        track.append(button);
        bindBlockInspection(button, time);
    }

    /** Give mouse, keyboard and touch inspection a single owner and archived period label. */
    function bindBlockInspection(button, time) {
        /** Transfer the tooltip and its accessible description to the inspected block. */
        const show = () => {
            if (owner !== button) close();
            owner = button;
            period.textContent = time;
            tooltip.hidden = false;
            button.setAttribute("aria-describedby", tooltip.id);
            positionTooltip(tooltip, button);
        };
        listen(button, "pointerenter", event => { if (event.pointerType === "mouse") show(); });
        listen(button, "pointerleave", () => {
            if (owner === button && !pinned && !button.matches(":focus-visible")) close();
        });
        listen(button, "focus", show);
        listen(button, "blur", () => { if (owner === button) close(); });
        listen(button, "click", () => {
            if (owner === button && pinned) close();
            else { show(); pinned = true; }
        });
    }

    /** Release or reposition the active inspection when focus or the viewport changes. */
    function bindDismissal() {
        listen(document, "pointerdown", event => { if (owner && !owner.contains(event.target)) close(); }, true);
        listen(document, "keydown", event => { if (owner && event.key === "Escape") close(); });
        listen(window, "scroll", followBlockOnScroll, true);
    }

    /** Follow a visible pinned or keyboard-focused block and close other inspections when scrolling. */
    function followBlockOnScroll() {
        if (!owner) return;
        const holdsInspection = pinned || document.activeElement === owner;
        if (!holdsInspection || !gridBlockIsVisible(owner)) {
            close();
            return;
        }
        positionTooltip(tooltip, owner);
    }

    return {
        id: "gridModeStrip",
        beforeInit(chart) {
            track = document.createElement("div");
            track.className = "grid-mode-track";
            track.setAttribute("role", "group");
            track.setAttribute("aria-label", message(ZERO_GRID_LABEL));
            chart.canvas.after(track);
            tooltip = document.createElement("div");
            tooltip.id = `${chart.canvas.id}-grid-mode-tooltip`;
            tooltip.className = "chart-tooltip grid-mode-tooltip";
            tooltip.setAttribute("role", "tooltip");
            tooltip.hidden = true;
            const title = document.createElement("strong");
            title.textContent = message(ZERO_GRID_LABEL);
            period = document.createElement("span");
            tooltip.append(title, period);
            document.body.append(tooltip);
            for (const block of blocks) attachBlock(block);
            bindDismissal();
        },
        afterUpdate(chart) {
            const x = chart.scales.x, area = chart.chartArea;
            if (!x || !area || !(x.max > x.min)) { track.hidden = true; close(); return; }
            track.hidden = false;
            track.style.left = `${area.left}px`;
            track.style.width = `${area.width}px`;
            track.style.top = `${area.bottom}px`;
            for (const {start, end, button} of blocks) {
                const left = x.getPixelForValue(Math.max(start, x.min));
                const right = x.getPixelForValue(Math.min(end, x.max));
                button.hidden = right <= left;
                if (button.hidden) {
                    if (owner === button) close();
                } else {
                    button.style.left = `${left - area.left}px`;
                    button.style.width = `${right - left}px`;
                    if (owner === button) positionTooltip(tooltip, button);
                }
            }
        },
        afterDestroy() {
            events.abort();
            track.remove();
            tooltip.remove();
        }
    };
}
