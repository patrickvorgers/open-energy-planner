/** Own the selected plan's cost cards, exact period reads and same-plan tooltip benefit. */
import {message as translate} from "./app-language.js";
import {money, when} from "./display.js";

const SCENARIO_COST_HOSTS = [
    ["optimizer", "ems-costs"],
    ["self_consumption", "self-consumption-costs"],
    ["without_battery", "reference-costs"],
];


/** Read original full-horizon scenario amounts without revaluing any flow. */
function originalScenarioCosts(plan) {
    const baseline = plan.scenarios?.without_battery?.comparison, self = plan.scenarios?.self_consumption?.comparison;
    return {
        optimizer: {costs: baseline?.ems_costs || self?.ems_costs, benefit_vs_without_battery: baseline?.expected_savings},
        self_consumption: {costs: self?.reference_costs, benefit_vs_without_battery: plan.scenarios?.self_consumption?.expected_savings_vs_without_battery},
        without_battery: {costs: baseline?.reference_costs}
    };
}
/** Preserve the original value or select the applicable corrected-plan comparison. */
function scenarioPeriodCosts(name, entry, basis) {
    const original = {costs: entry?.costs, benefit: entry?.benefit_vs_without_battery};
    if (!basis.valuation) return original;
    if (name === "without_battery") {
        return {...original, basis: translate("Original contract: A corrected no-battery valuation is unavailable.")};
    }
    const {full, valuation, period} = basis;
    const corrected = name === "optimizer" ? valuation.ems_costs : valuation.reference_costs;
    return {
        ...(full ? {costs: corrected, benefit: null} : original),
        valuation: {costs: corrected, evaluated_at: valuation.evaluated_at, period, separate: !full},
        originalCosts: basis.original[name]?.costs
    };
}

/** Name the valuation basis shared by the three scenario period captions. */
function periodValuationBasis(valuation, fullPeriod) {
    if (!valuation) return "";
    return fullPeriod
        ? translate("Optimizer and self-consumption use the latest successful contract valuation. Without battery retains original contract rates.")
        : translate("Original contract rates for this selected period. The full original plan valuation is shown separately.");
}

/** Match only the complete original period to its corrected full-plan valuation. */
function isFullPeriod(plan, period) {
    if (!period || !plan) return false;
    return Date.parse(period.start) === plan.start && Date.parse(period.end) === plan.end;
}

/** Add a history link when the selected period displays its original financial input. */
function appendFullPlanLinks(plan, openOriginal) {
    for (const caption of document.querySelectorAll(".scenario-period")) {
        caption.append(" ");
        const link = document.createElement("a"), target = new URL(location.href);
        target.searchParams.set("plan", plan.id); link.href = target.href;
        link.textContent = translate("Open full original plan");
        /** Keep ordinary clicks within Planning while modified clicks use the original archive URL. */
        link.addEventListener("click", event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault(); openOriginal(plan.id);
        });
        caption.append(link);
    }
}

/** Show any server-owned issue next to the scenario it affects. */
function appendPeriodScenarioIssues(scenarios) {
    for (const [name, host] of SCENARIO_COST_HOSTS) {
        const issue = scenarios?.[name]?.issue;
        if (issue) document.getElementById(host).closest("figcaption").querySelector(".scenario-period").append(` ${translate(issue)}`);
    }
}

/** Use the same monetary fields for headline numbers and both contract cost breakdowns. */
function appendScenarioMetric(parent, label, value, currency) {
    const field = document.createElement("div"), name = document.createElement("dt"), amount = document.createElement("dd");
    name.textContent = translate(label); amount.textContent = `${money(value)} ${currency}`;
    field.append(name, amount); parent.append(field);
}

/** Apply the displayed precision consistently when indicating zero or unknown benefit. */
function scenarioBenefit(benefit) {
    if (!Number.isFinite(benefit)) return {value: benefit, state: "unavailable"};
    if (money(Math.abs(benefit)) === money(0)) return {value: 0, state: "zero"};
    return {value: benefit, state: benefit > 0 ? "positive" : "negative"};
}

/** Use the financial API's own component values for either valuation basis. */
function appendCostComponents(target, values, currency) {
    appendScenarioMetric(target, "Import cost", values?.purchase, currency);
    appendScenarioMetric(target, "Export income", values?.sale, currency);
    appendScenarioMetric(target, "Bonus income", values?.bonus, currency);
    appendScenarioMetric(target, "Net electricity cost", values?.electricity_cost ?? values?.grid_cash, currency);
    appendScenarioMetric(target, "Wear", values?.wear, currency);
    appendScenarioMetric(target, "Battery value change (not cash)", values?.inventory_change, currency);
}

/** Render the economic cost and applicable comparison benefit for the selected basis. */
function scenarioCostTotals(costs, currency, benefit, showBenefit, separate) {
    const totals = document.createElement("dl");
    if (separate) totals.className = "selected-period-costs";
    const costLabel = separate ? "Selected period economic cost: Original contract"
        : costs?.economic_cost == null ? "Expected costs unavailable" : "Expected economic cost";
    appendScenarioMetric(totals, costLabel, costs?.economic_cost, currency);
    if (showBenefit) {
        const {value, state} = scenarioBenefit(benefit);
        const label = separate ? "Selected period benefit versus without battery: Original contract" : "Expected benefit versus without battery";
        appendScenarioMetric(totals, label, value, currency);
        totals.lastElementChild.dataset.benefitState = state;
    }
    return totals;
}

/** Preserve both original and corrected amounts in the expandable cost breakdown. */
function scenarioCostDetails(costs, currency, {expanded, valuation, originalCosts}) {
    const details = document.createElement("details"), summary = document.createElement("summary"), breakdown = document.createElement("dl");
    summary.textContent = translate("Cost breakdown"); details.open = expanded;
    appendCostComponents(breakdown, costs, currency);
    const cashExplanation = document.createElement("p"), explanation = document.createElement("p");
    cashExplanation.textContent = translate("Net electricity cost = import cost - export income - bonus income. Amounts are rounded for display. Totals use full precision.");
    explanation.textContent = translate("Economic cost = net electricity cost + wear - battery value change. A positive value change reduces economic cost. Battery value change is not cash.");
    details.append(summary);
    if (valuation?.separate) {
        const title = document.createElement("h4"); title.textContent = translate("Selected period: Original contract"); details.append(title);
    }
    details.append(breakdown, cashExplanation, explanation);
    if (valuation?.separate) {
        const updated = document.createElement("section"), title = document.createElement("h4"), amounts = document.createElement("dl");
        updated.className = "valuation-costs"; title.textContent = translate("Latest valuation: Full original plan");
        appendCostComponents(amounts, valuation.costs, currency); updated.append(title, amounts); details.append(updated);
    }
    if (valuation) {
        const original = document.createElement("section"), title = document.createElement("h4"), amounts = document.createElement("dl");
        original.className = "original-costs"; title.textContent = translate("Original expected costs");
        appendScenarioMetric(amounts, "Original expected economic cost", originalCosts?.economic_cost, currency);
        appendCostComponents(amounts, originalCosts, currency);
        original.append(title, amounts); details.append(original);
    }
    return details;
}

/** Explain when the latest full-plan valuation was calculated and what it represents. */
function scenarioValuationNote(basis, valuation, number) {
    const note = document.createElement("p"); note.textContent = basis;
    if (!valuation) return note;
    note.className = "valuation-period";
    const calculated = document.createElement("time"); calculated.dateTime = valuation.evaluated_at;
    calculated.className = "valuation-calculated";
    calculated.textContent = when(valuation.evaluated_at);
    const period = valuation.period
        ? translate("From {0} to {1}: {2} hours.", when(valuation.period.start), when(valuation.period.end), number(valuation.period.duration_h))
        : translate("Period unavailable.");
    note.replaceChildren(translate("Contract updated: Calculated "), calculated, translate(": Full original plan: {0} Repricing does not re-optimize the plan. Full-plan benefit versus without battery is unavailable because a corrected no-battery valuation is unavailable.", period));
    return note;
}

/** Display server-valued costs without mixing contract bases, retaining original amounts in the disclosure. */
function renderScenarioCosts(host, {costs, currency, benefit, showBenefit, valuation, originalCosts, basis}, number) {
    const expanded = host.querySelector("details")?.open || false;
    const totals = scenarioCostTotals(costs, currency, benefit, showBenefit, valuation?.separate);
    const details = scenarioCostDetails(costs, currency, {expanded, valuation, originalCosts});
    host.replaceChildren(totals, details);
    if (valuation?.separate) {
        const updated = document.createElement("dl"); updated.className = "contract-valuation";
        appendScenarioMetric(updated, "Latest expected economic cost: Full original plan", valuation.costs?.economic_cost, currency);
        host.prepend(updated);
    }
    if (basis || valuation) host.insertBefore(scenarioValuationNote(basis, valuation, number), valuation?.separate ? totals : details);
    if (!showBenefit) {
        const note = document.createElement("p"); note.textContent = translate("Baseline without storage"); host.append(note);
    }
}

/** Display original planned volumes, effective rates and cash in one table. */
function priceDayBreakdown(costs, currency, number) {
    const table = document.createElement("table");
    table.className = "chart-linked-cost price-day-costs";
    const columns = table.createTHead().insertRow();
    for (const label of ["", "kWh", translate("Avg. {0}/kWh", currency), currency]) {
        const heading = document.createElement("th");
        heading.scope = "col"; heading.textContent = label; columns.append(heading);
    }
    const income = [
        ["Grid export", costs.export_kwh, costs.average_export_rate, costs.sale],
        ["Export bonus", null, null, costs.bonus]
    ];
    const ere = "ere_income" in costs;
    if (ere) income.push(["Estimated ERE", null, null, costs.ere_income]);
    for (const [label, rows] of [
        ["Expenses", [["Grid import", costs.import_kwh, costs.average_import_rate, costs.purchase]]],
        ["Income", income],
    ]) {
        const group = table.createTBody(), heading = document.createElement("th");
        heading.scope = "rowgroup"; heading.colSpan = 4;
        heading.textContent = translate(label); group.insertRow().append(heading);
        for (const item of rows) appendPriceDayRow(group, item, number);
    }
    const totals = table.createTFoot();
    if (ere) appendPriceDayRow(totals, ["Net electricity cost", null, null, costs.electricity_cost], number);
    const total = ere ? ["Net cost incl. ERE", null, null, costs.net_cost_including_ere]
        : ["Net electricity cost", null, null, costs.electricity_cost];
    appendPriceDayRow(totals, total, number).className = "chart-tooltip-total";
    return table;
}

/** Leave inapplicable quantities and averages blank while marking missing money. */
function appendPriceDayRow(group, [label, energy, rate, amount], number) {
    const row = group.insertRow(), heading = document.createElement("th");
    heading.scope = "row"; heading.textContent = translate(label); row.append(heading);
    for (const [value, format, missing] of [[energy, number, ""], [rate, money, ""], [amount, money, "—"]]) {
        const cell = row.insertCell();
        cell.className = "chart-tooltip-value";
        cell.textContent = Number.isFinite(value) ? format(value) : missing;
    }
    return row;
}

/** Share successful financial slices only within this exact selection. */
export function createPlanningCosts({api, number, openOriginal, positionDayTooltip}) {
    let plan = null, currentKey = "", revision = 0;

    /** Replace the selected immutable plan and invalidate any pending period reads for the previous selection. */
    function replacePlan(next) {
        plan = next; currentKey = ""; revision++;
    }

    /** Share period requests within one selected plan and evict failed reads so that the range can be retried. */
    function windowCosts(selected, start, end) {
        const key = `${start}:${end}`;
        if (!selected.windows.has(key)) {
            const query = new URLSearchParams({start: new Date(start).toISOString(), end: new Date(end).toISOString()});
            const request = api(`v1/plans/${encodeURIComponent(selected.id)}/comparison?${query}`).catch(error => {
                selected.windows.delete(key);
                throw error;
            });
            selected.windows.set(key, request);
        }
        return selected.windows.get(key);
    }

    /** Render selected-period scenario costs alongside any full-plan correction while preserving the original basis. */
    function render(period, scenarios, currency, message, selected = null) {
        const basis = {valuation: selected?.projection.valuation, period: selected?.period,
            original: selected && originalScenarioCosts(selected), full: isFullPeriod(selected, period)};
        for (const [name, id] of SCENARIO_COST_HOSTS) {
            const options = scenarioPeriodCosts(name, scenarios?.[name], basis);
            renderScenarioCosts(document.getElementById(id), {...options, currency, showBenefit: name !== "without_battery"}, number);
        }
        const valuation = periodValuationBasis(basis.valuation, basis.full);
        const caption = period && `${translate("From {0} to {1}.", when(period.start), when(period.end))}${valuation ? ` ${valuation}` : ""}`;
        const text = message || caption || translate("No planned intervals in this period. Select an earlier plan or wait for a new plan.");
        for (const node of document.querySelectorAll(".scenario-period")) node.textContent = text;
    }

    /** Apply the server period and its scenario issues only if the request still owns the active plan. */
    async function readPeriod(selected, start, end, request) {
        try {
            const data = await windowCosts(selected, start, end);
            if (request !== revision || plan !== selected) return;
            render(data.period, data.scenarios, selected.currency, undefined, selected);
            if (selected.projection.valuation) appendFullPlanLinks(selected, openOriginal);
            appendPeriodScenarioIssues(data.scenarios);
        } catch (error) {
            if (request !== revision || plan !== selected) return;
            currentKey = "";
            render(null, null, selected.currency, translate("Expected costs for the selected period are unavailable. {0} Use Refresh overview to retry.", translate(error.message)), selected);
        }
    }

    /** Reuse original full-horizon costs or request the exact shorter window for the current plan. */
    async function showPeriod(start, end) {
        const selected = plan;
        if (!selected) return;
        const key = `${selected.id}:${start}:${end}`;
        if (currentKey === key) return;
        currentKey = key;
        const request = ++revision;
        if (start <= selected.start && end >= selected.end) {
            render(selected.period, originalScenarioCosts(selected), selected.currency, undefined, selected);
            return;
        }
        render(null, null, selected.currency, translate("Loading expected costs for the selected period…"), selected);
        await readPeriod(selected, start, end, request);
    }

    /** Read one original-plan scenario benefit for the requested day and leave unavailable evidence undefined. */
    async function dayBenefit(selected, scenario, start, end) {
        try {
            const scenarios = start === selected.start && end === selected.end
                ? originalScenarioCosts(selected) : (await windowCosts(selected, start, end)).scenarios;
            return scenarios?.[scenario]?.benefit_vs_without_battery;
        } catch {
            return undefined;
        }
    }

    /** Display the selected day's benefit only while the same plan still owns the open tooltip. */
    async function showDay(tooltip, button, scenario, start, end) {
        const selected = plan;
        const line = document.createElement("p");
        line.className = "chart-tooltip-day-benefit";
        line.setAttribute("aria-live", "polite");
        const label = translate(selected?.projection.valuation
            ? "Expected benefit versus without battery (original contract)" : "Expected benefit versus without battery");
        line.textContent = `${label}: ${translate(selected ? "Loading…" : "Unavailable")}`;
        tooltip.querySelector(".balance-tooltip-groups").before(line);
        if (!selected) return;
        const benefit = await dayBenefit(selected, scenario, start, end);
        if (plan !== selected || !line.isConnected || tooltip.hidden) return;
        const {value, state} = scenarioBenefit(benefit);
        const amount = state === "unavailable" ? translate("Unavailable") : `${money(value)} ${selected.currency}`.trim();
        line.textContent = `${label}: ${amount}`;
        positionDayTooltip(tooltip, button);
    }

    /** Fetch and render the original prices without changing the open tooltip. */
    async function readPriceDay(owner, start, end) {
        try {
            const selected = plan?.id === owner.id ? plan : owner;
            const {scenarios, uses_forecast_prices: forecast} = await windowCosts(selected, start, end);
            const costs = scenarios?.optimizer?.costs;
            if (costs) {
                const table = priceDayBreakdown(costs, owner.currency, number);
                return forecast ? [translate("Estimate: Includes forecast prices."), table] : [table];
            }
        } catch {
            // The archive or its price evidence could not be read.
        }
        return [translate("Expected electricity costs are unavailable.")];
    }

    /** Inspect this date without letting a closed or replaced tooltip accept a late response. */
    async function showPriceDay(tooltip, button, owner, start, end) {
        const content = document.createElement("div");
        content.setAttribute("aria-live", "polite");
        content.textContent = translate("Loading expected electricity costs…");
        tooltip.querySelector(".chart-tooltip-explanation").before(content);
        const parts = await readPriceDay(owner, start, end);
        if (!content.isConnected || tooltip.hidden) return;
        content.replaceChildren(...parts);
        positionDayTooltip(tooltip, button);
    }

    /** Reset all scenario amounts when the active Planning selection is cleared. */
    function clearTotals() {
        for (const [name, id] of [...SCENARIO_COST_HOSTS].reverse()) {
            renderScenarioCosts(document.getElementById(id), {currency: "", showBenefit: name !== "without_battery"}, number);
        }
    }

    return {/** Read the currently selected archive for companion views. */ get plan() { return plan; }, replacePlan, render, showPeriod, showDay, showPriceDay, clearTotals};
}
