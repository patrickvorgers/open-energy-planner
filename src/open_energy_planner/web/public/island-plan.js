import {message} from "./app-language.js";
import {localDate, nextDate, when} from "./display.js";

/** Read the planned end from the admitted commands independently of their expiry. */
export function islandPlanEnd(plan) {
    return plan?.island_mode ? Date.parse(plan.steps?.at(-1)?.end) : null;
}

function localEnd(end) {
    const day = localDate(end), today = localDate();
    const clock = when(end, {hour: "numeric", minute: "2-digit"});
    if (day === today) return message("today at {0}", clock);
    if (day === nextDate(today)) return message("tomorrow at {0}", clock);
    return when(end);
}

/** Explain the planned horizon in the Optimizer caption. */
export function renderIslandPlanWindow(node, plan) {
    const end = islandPlanEnd(plan);
    node.hidden = !Number.isFinite(end);
    node.textContent = "";
    if (node.hidden) return;
    const label = localEnd(end);
    const heading = document.createElement("strong");
    heading.textContent = message("Island plan until {0}", label);
    node.append(heading);
    if (plan.island_horizon_shortened) node.append(document.createElement("br"), message("No plan after {0}", label));
}

/** Mark the real endpoint and shade the unplanned portion when the range extends past it. */
export function islandPlanMarker(end) {
    return {
        id: "islandPlanMarker",
        afterDatasetsDraw({ctx, chartArea: {top, left, right, bottom}, scales: {x}}) {
            if (end > x.max || !Number.isFinite(left)) return;
            const pixel = Math.max(left, x.getPixelForValue(end));
            ctx.save();
            ctx.fillStyle = "#b7783724";
            ctx.fillRect(pixel, top, right - pixel, bottom - top);
            if (end >= x.min) {
                ctx.strokeStyle = "#b77837";
                ctx.setLineDash([5, 3]);
                ctx.beginPath();
                ctx.moveTo(pixel - 0.5, top);
                ctx.lineTo(pixel - 0.5, bottom);
                ctx.stroke();
            }
            ctx.restore();
        }
    };
}
