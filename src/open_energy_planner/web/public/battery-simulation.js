import {message} from "./app-language.js";
import {moneyWithCurrency, when} from "./display.js";
import {QUARTER_MILLISECONDS} from "./balance.js";

const SIMULATION_TIMEOUT_MS = 35_000;
const MINUTE_MS = 60_000;
const ENERGY_CHANGE_TOLERANCE_KWH = 0.0001;
const ORIGINAL = "original";
const SIMULATED = "simulated";
const FORCED = new Set(["charge", "discharge"]);

/** Add one readable option while preserving the original absolute interval as its value. */
function option(select, value, text) {
    select.add(new Option(text, value));
}

/** Project selectable real quarters, excluding an incomplete beginning or ending. */
function quarterBounds(plan) {
    const intervals = plan.input_snapshot?.problem?.intervals || [];
    if (!intervals.length) return [];
    const first = Date.parse(intervals[0].start);
    const last = intervals.at(-1);
    const finish = Date.parse(last.start) + last.duration_h * 60 * MINUTE_MS;
    const boundaries = [];
    for (let time = Math.ceil(first / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS; time <= finish; time += QUARTER_MILLISECONDS) boundaries.push(time);
    return boundaries;
}

/** Keep all simulated scope and results local to the currently opened dialog. */
export function bindBatterySimulation({request, renderCharts, restoreCharts}) {
    const find = id => document.getElementById(id);
    const dialog = find("battery-simulation");
    const trigger = find("simulate-battery-period");
    const form = find("battery-simulation-form");
    const start = find("battery-simulation-start");
    const end = find("battery-simulation-end");
    const device = find("battery-simulation-device");
    const action = find("battery-simulation-action");
    const power = find("battery-simulation-power");
    const submit = find("battery-simulation-submit");
    const progress = find("battery-simulation-progress");
    const status = find("battery-simulation-status");
    const result = find("battery-simulation-result");
    const costs = find("battery-simulation-costs").querySelector("tbody tr");
    const chartHost = find("battery-simulation-charts");
    const selectors = [start, end, device, action, power];
    const chartSlot = find("optimizer-plot-host");
    const mainChartHome = chartSlot.parentElement;
    const homeMarker = document.createComment("optimizer plot position");
    chartSlot.before(homeMarker);
    let plan = null, selected = null, active = null, simulation = null, hasMoved = false;

    /** Keep range selectors valid even after changing the start or toggling an exact power. */
    function updateControls() {
        constrainEnd(start, end);
        const exact = FORCED.has(action.value);
        power.closest("label").hidden = !exact;
        power.required = exact;
        power.disabled = Boolean(active) || !exact;
        const invalidPowerScope = exact && !isSingleBatteryQuarter(device, start, end);
        submit.disabled = Boolean(active) || invalidPowerScope;
        if (!active) status.textContent = invalidPowerScope ? message("Choose one battery and one quarter for an exact power.") : "";
    }

    /** Fill selectors from the original publication and keep the selected quarter if covered. */
    function open() {
        const boundaries = quarterBounds(plan);
        const first = startingQuarter(boundaries, selected);
        fillSimulationOptions({start, end, device}, plan, boundaries);
        start.value = String(first);
        end.value = String(first + QUARTER_MILLISECONDS);
        action.value = "idle";
        result.hidden = true;
        status.textContent = "";
        dialog.showModal();
        updateControls();
        start.focus();
    }

    /** Render comparable economics over the same original full horizon. */
    function renderCosts(original, economics) {
        const originalCost = economics.original;
        const simulatedCost = economics.alternative;
        const currency = original.currency || "";
        const amounts = [originalCost, simulatedCost, simulatedCost - originalCost];
        costs.replaceChildren(...amounts.map(amount => {
            const cell = document.createElement("td");
            cell.textContent = moneyWithCurrency(amount, currency);
            return cell;
        }));
    }

    /** Switch the existing Optimizer and Price inputs between the two immutable plans. */
    function showCharts(which) {
        if (!simulation) return;
        for (const button of result.querySelectorAll("[data-simulation-plan]")) {
            button.setAttribute("aria-pressed", String(button.dataset.simulationPlan === which));
        }
        renderCharts(which === ORIGINAL ? simulation.original : simulation.alternative, simulation);
    }

    /** Keep a cancelled, superseded or mismatched response out of the dialog. */
    async function run(event) {
        event.preventDefault();
        if (submit.disabled || !form.reportValidity()) return;
        const original = plan;
        const controller = new AbortController();
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(SIMULATION_TIMEOUT_MS)]);
        const selection = {start: Number(start.value), end: Number(end.value)};
        active = controller;
        setBusy(true);
        result.hidden = true;
        status.textContent = message("Recalculating the remaining plan.");
        try {
            const response = await request(original.plan_id, simulationCommand(selection, action, device, power), signal);
            if (isActive(controller)) receive(original, response, selection);
        } catch {
            if (isActive(controller)) status.textContent = simulationFailure();
        } finally {
            if (active === controller) {
                active = null;
                setBusy(false);
            }
        }
    }

    /** Keep request controls frozen until the result or cancellation is observed. */
    function setBusy(busy) {
        for (const selector of selectors) selector.disabled = busy;
        power.disabled = busy || !FORCED.has(action.value);
        submit.disabled = busy;
        progress.hidden = !busy;
    }

    /** Associate a response with the request that still owns the live dialog. */
    function isActive(controller) {
        return active === controller && dialog.open;
    }

    /** Apply only validated results for the same original publication. */
    function receive(original, response, selection) {
        if (response.plan_id !== original.plan_id || !response.plan) {
            status.textContent = simulationFailure(response.status);
            return;
        }
        simulation = {original, alternative: response.plan, ...selection};
        chartHost.append(chartSlot);
        hasMoved = true;
        result.hidden = false;
        renderCosts(original, response.economics);
        showCharts(SIMULATED);
        status.textContent = response.status === "optimal" ? "" : message("The solver returned a feasible alternative without proving it optimal.");
    }

    /** Restore the existing chart owner immediately on close without retaining the alternative. */
    function close() {
        active?.abort();
        active = null;
        setBusy(false);
        if (hasMoved) {
            mainChartHome.insertBefore(chartSlot, homeMarker.nextSibling);
            hasMoved = false;
            restoreCharts(simulation.original);
        }
        simulation = null;
    }

    trigger.addEventListener("click", open);
    form.addEventListener("submit", run);
    for (const input of [start, end, device, action]) input.addEventListener("change", updateControls);
    find("battery-simulation-close").addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", close);
    for (const button of result.querySelectorAll("[data-simulation-plan]")) {
        button.addEventListener("click", () => showCharts(button.dataset.simulationPlan));
    }

    return {
        /** Retain the identity the user inspected before opening the dialog. */
        setPlan(next) {
            if (dialog.open && plan?.plan_id !== next?.plan_id) {
                dialog.close();
                close();
            }
            plan = next;
            trigger.hidden = !next?.input_snapshot?.problem?.batteries?.length || quarterBounds(next).length < 2;
        },
        /** Track selection by absolute time including quarters without a battery action. */
        select(time) { selected = time; },
        /** Keep normal chart refresh from replacing the frozen dialog view. */
        viewingResult() { return hasMoved; }
    };
}

/** Keep a strictly increasing range and preserve the existing valid endpoint. */
function constrainEnd(start, end) {
    const minimum = Number(start.value);
    for (const entry of end.options) entry.disabled = Number(entry.value) <= minimum;
    if (Number(end.value) <= minimum) end.value = String(minimum + QUARTER_MILLISECONDS);
}

/** Identify the one battery and one control quarter needed for a watt target. */
function isSingleBatteryQuarter(device, start, end) {
    return device.value !== "" && Number(end.value) - Number(start.value) === QUARTER_MILLISECONDS;
}

/** Start the form at the inspected time when it covers a complete quarter. */
function startingQuarter(boundaries, time = boundaries[0]) {
    const chosen = Math.floor((time ?? boundaries[0]) / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS;
    return boundaries.slice(0, -1).includes(chosen) ? chosen : boundaries[0];
}

/** Rebuild datetime and battery selections from the frozen source, never the active configuration. */
function fillSimulationOptions({start, end, device}, plan, boundaries) {
    start.replaceChildren(); end.replaceChildren(); device.replaceChildren();
    for (const value of boundaries.slice(0, -1)) option(start, value, when(value));
    for (const value of boundaries.slice(1)) option(end, value, when(value));
    const batteries = plan.input_snapshot.problem.batteries;
    if (batteries.length > 1) option(device, "", message("All batteries"));
    for (const unit of batteries) option(device, unit.device_id, plan.comparison_names?.[unit.device_id] || unit.device_id);
}

/** Serialize the frozen action using the native request contract. */
function simulationCommand(selection, action, device, power) {
    return {
        start: new Date(selection.start).toISOString(),
        end: new Date(selection.end).toISOString(),
        action: action.value,
        device_id: device.value || null,
        ...(FORCED.has(action.value) ? {power_w: Number(power.value)} : {})
    };
}

/** Keep unexpected native status details out of the installation UI. */
function simulationFailure(status) {
    return status === "infeasible"
        ? message("This action is infeasible within the original installation limits.")
        : message("This simulation could not be completed for the original plan.");
}

/** Paint the requested period and later moves with distinct hatch directions on both linked charts. */
export function simulationBands(frame) {
    const before = frame.original.expected_flows || [];
    const after = frame.alternative.expected_flows || [];
    const steps = frame.original.input_snapshot.problem.intervals;
    const changed = new Set();
    for (const [index, step] of steps.entries()) {
        const time = Math.floor(Date.parse(step.start) / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS;
        if (time < frame.end || !before[index] || !after[index]) continue;
        if (differentEnergy(before[index], after[index])) changed.add(time);
    }
    return {
        id: "batteryScenarioBands",
        /** Draw chronological intervals behind the existing data and price series. */
        beforeDatasetsDraw(chart) {
            hatch(chart, frame.start, frame.end, false);
            for (const time of changed) hatch(chart, time, time + QUARTER_MILLISECONDS, true);
        }
    };
}

/** Treat physical roundoff and stored energy carried forward as distinct from changed flows. */
function differentEnergy(before, after) {
    const fields = ["charge_kwh", "discharge_kwh", "ac_kwh", "used_kwh"];
    if (["grid_import", "grid_export"].some(key => differs(before[key], after[key]))) return true;
    return ["batteries", "solar", "ev", "thermal"].some(group => (before[group] || []).some(
        (device, index) => fields.some(key => differs(device[key], after[group]?.[index]?.[key]))
    ));
}

/** Keep tolerances below any meaningful displayed energy change. */
function differs(before, after) {
    return Math.abs((before || 0) - (after || 0)) > ENERGY_CHANGE_TOLERANCE_KWH;
}

/** Draw matching patterns at identical absolute positions in the two canvases. */
function hatch({ctx, chartArea, scales}, start, end, later) {
    const left = Math.max(chartArea.left, scales.x.getPixelForValue(start));
    const right = Math.min(chartArea.right, scales.x.getPixelForValue(end));
    if (left >= right) return;
    ctx.save();
    ctx.beginPath();
    ctx.rect(left, chartArea.top, right - left, chartArea.height);
    ctx.clip();
    ctx.fillStyle = later ? "#fdf5e5" : "#eaf5fe";
    ctx.fillRect(left, chartArea.top, right - left, chartArea.height);
    ctx.strokeStyle = later ? "#d9af66" : "#b3d5ed";
    ctx.beginPath();
    for (let x = left - chartArea.height; x < right + chartArea.height; x += 8) {
        ctx.moveTo(x, chartArea.top);
        ctx.lineTo(x + (later ? 1 : -1) * chartArea.height, chartArea.bottom);
    }
    ctx.stroke();
    ctx.restore();
}
