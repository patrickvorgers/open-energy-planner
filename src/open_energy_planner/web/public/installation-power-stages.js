/** Edit directional installation power settings in kW and serialize the existing watt contracts. */

const DEFAULT_INVERTER_EFFICIENCY = 0.96;
const MAX_POINTS = 12;
const stagePanels = new WeakMap();
const chargeStageAvailability = new WeakMap();
const solarInverterOwners = new WeakMap();
let nextEditorId = 0;

/** Use the same decimal representation for displayed points and draft comparisons. */
function stagePercent(efficiency) {
    return Number((efficiency * 100).toPrecision(15));
}

/** Make a local editor element with an optional text label. */
function element(tag, text = "") {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    return node;
}

/** Keep controls in the installation form so native field validation and saving own them. */
function stageInput(value, minimum, maximum, fixed = false) {
    const input = element("input");
    input.dataset.stageViewInput = "";
    input.type = "number";
    input.step = "any";
    input.inputMode = "decimal";
    input.required = true;
    input.min = String(minimum);
    if (Number.isFinite(maximum)) input.max = String(maximum);
    input.value = Number.isFinite(value) ? String(value) : "";
    input.readOnly = fixed;
    return input;
}

/** Keep editor buttons outside the form's submit behavior. */
function stageButton(label) {
    const button = element("button", label);
    button.type = "button";
    button.className = "secondary";
    return button;
}

/** Format the result in kW with enough precision to read small power points. */
function formatPower(value) {
    return Number.isFinite(value) ? value.toLocaleString(undefined, {maximumFractionDigits:3}) : "—";
}

/** Use the exact saved watt value while its kW projection is still unchanged. */
function originalWatts(input, original) {
    const value = input.valueAsNumber;
    return value === original / 1000 ? original : value * 1000;
}

/** Put AC and DC conversion columns on the correct side of the shared inverter. */
function conversionColumns(charging) {
    return [charging ? "AC input (kW)" : "AC output (kW)", "Efficiency (%)",
        charging ? "DC output (kW)" : "DC input (kW)"];
}

/** Return the hidden field that bridges the editor to the existing draft and diagram readers. */
function serializedField(key, value = "") {
    const input = element("input");
    input.type = "hidden";
    input.dataset.key = key;
    input.value = value;
    return input;
}

/** Preserve the fixed legacy coefficient even when either direction has an explicit curve. */
function fixedEfficiencyField(value) {
    const input = stageInput(value, 0.5, 1);
    input.hidden = true;
    input.dataset.key = "efficiency";
    return input;
}

/** Construct a table with visible unit labels and a separate row-action column. */
function stagesTable(labels) {
    const table = element("table");
    const headings = element("tr");
    for (const label of [...labels, ""]) {
        const heading = element("th", label);
        heading.scope = "col";
        headings.append(heading);
    }
    const header = element("thead");
    header.append(headings);
    const rows = element("tbody");
    table.append(header, rows);
    return {table, rows};
}

/** Create the AC-power and efficiency inputs for a conversion point. */
function conversionInputs(point, rated) {
    return [
        stageInput(point.power_w / 1000, 0.001, undefined, rated),
        stageInput(stagePercent(point.efficiency), 50, 100),
    ];
}

/** Create the threshold and battery-terminal power inputs for a SoC band. */
function socInputs(point) {
    return [stageInput(point.soc_percent, 0, 100), stageInput(point.power_w / 1000, 0)];
}

/** Place an editor control in a table cell. */
function stageCell(control) {
    const cell = element("td");
    if (control) cell.append(control);
    return cell;
}

/** Make a point row with optional calculated power and a removable non-endpoint. */
function pointRow(point, inverter, rated, remove) {
    const tr = element("tr");
    const [first, second] = inverter ? conversionInputs(point, rated) : socInputs(point);
    const computed = inverter ? stageCell() : null;
    const button = rated ? null : stageButton("Remove");
    if (button) button.onclick = () => remove(tr);
    tr.append(stageCell(first), stageCell(second));
    if (computed) tr.append(computed);
    tr.append(stageCell(button));
    return {tr, first, second, computed, button, rated, oldWatts:point.power_w};
}

/** Test a closed interval shared by the conversion and battery power bounds. */
function within(value, minimum, maximum) {
    return value >= minimum && value <= maximum;
}

/** Enforce the rated AC bound and an increasing physical curve on both sides. */
function conversionPointError(ac, percent, previous, {charging, limit}) {
    if (!within(ac, 0.001, limit) || !within(percent, 50, 100)) {
        return "Use the displayed power and efficiency limits.";
    }
    const dc = charging ? ac * percent / 100 : ac * 100 / percent;
    return previous && (ac <= previous.a || dc <= previous.dc)
        ? "AC and DC power must increase in every row." : "";
}

/** Check if an ascending SoC threshold relaxes the wrong side of a power limit. */
function weakensSocLimit(power, previousPower, charging) {
    return charging ? power > previousPower : power < previousPower;
}

/** Enforce the terminal rating and tightening limits near the relevant SoC extreme. */
function socPointError(soc, power, previous, {charging, limit}) {
    if (soc <= 0 || soc >= 100) return "Use an SoC greater than 0% and below 100%.";
    if (!within(power, 0, limit)) return "Use a power within the configured maximum.";
    if (previous && soc <= previous.a) return "SoC thresholds must increase in every row.";
    if (previous && weakensSocLimit(power, previous.b, charging)) {
        return "Tighten the power limit as the battery approaches its limit.";
    }
    return "";
}

/** Report limits and ordering against the same physical constraints as the app. */
function pointError({first, second, rated}, previous, state) {
    const a = first.valueAsNumber, b = second.valueAsNumber;
    if (rated && !Number.isFinite(a)) return "Set the inverter AC rating.";
    if (!Number.isFinite(a) || !Number.isFinite(b)) return "Complete both values for the row.";
    return state.inverter ? conversionPointError(a, b, previous, state)
        : socPointError(a, b, previous, state);
}

/** Display actual native input limits and store the two values at the original API boundaries. */
function renderRow(row, labels, index, state, previous) {
    const {first, second, rated, computed, button} = row;
    const {inverter, charging, limit} = state;
    if (rated) first.value = Number.isFinite(limit) ? String(limit) : "";
    const bounded = inverter ? first : second;
    if (Number.isFinite(limit)) bounded.max = String(limit);
    else bounded.removeAttribute("max");
    first.setAttribute("aria-label", labels[0] + ", row " + (index + 1));
    second.setAttribute("aria-label", labels[1] + ", row " + (index + 1));
    button?.setAttribute("aria-label", "Remove row " + (index + 1));
    const a = first.valueAsNumber, b = second.valueAsNumber;
    const dc = charging ? a * b / 100 : a * 100 / b;
    if (computed) computed.textContent = formatPower(dc);
    const error = pointError(row, previous, state);
    second.setCustomValidity(error);
    return {
        a, b, dc, error,
        pair: stagePair(row, a, b, state),
    };
}

/** Reuse the exact rating or terminal limit when the editor value equals that boundary. */
function stagePair(row, a, b, {inverter, limit, limitWatts}) {
    const {first, second, rated, oldWatts} = row;
    if (inverter) return [rated ? limitWatts : originalWatts(first, oldWatts), b];
    return [a, b === limit ? limitWatts : originalWatts(second, oldWatts)];
}

/** Bind one direction to a rating or terminal limit without changing stored legacy values on load. */
function stageDirection(section, records, options) {
    const {owner, inverter, direction, limitControls, readLimit, signal} = options;
    const charging = direction === "charge";
    const fallback = records.efficiency ?? DEFAULT_INVERTER_EFFICIENCY;
    const key = direction + (inverter ? "_stages" : "_soc_limits");
    const saved = records[key] || [];
    const panel = element("div");
    panel.className = "installation-stage-panel";
    const labels = inverter ? conversionColumns(charging) : ["State of charge (%)", "Maximum power (kW)"];
    const {table, rows} = stagesTable(labels);
    const storage = serializedField(key);
    const status = element("p");
    status.className = "installation-note";
    const error = element("p");
    error.className = "installation-stage-error";
    error.setAttribute("aria-live", "polite");
    const add = stageButton("Add row");
    const reset = stageButton("Restore default");
    const actions = element("div");
    actions.className = "installation-stage-actions";
    actions.append(add, reset);
    let points = [];
    let preferFixed = !saved.length;
    let savedCurve;

    /** Update validation, calculated cells and the canonical draft before the form sees the event. */
    function sync() {
        const limitWatts = readLimit(direction);
        const state = {inverter, charging, limit:limitWatts / 1000, limitWatts};
        const rendered = [];
        points.forEach((row, index) => rendered.push(renderRow(row, labels, index, state, rendered.at(-1))));
        const problem = rendered.find(point => point.error);
        error.textContent = problem?.error || "";
        error.hidden = !problem;
        table.hidden = points.length === 0;
        status.textContent = stageStatus(state, points.length);
        const useLegacy = inverter && preferFixed && points.length === 1
            && rendered[0].b === stagePercent(fallback);
        storage.value = useLegacy ? "" : rendered.map(({pair}) => pair.join(":")).join("\n");
        add.disabled = points.length >= MAX_POINTS;
        if (inverter) {
            // The rated endpoint follows the rating field and is compared by efficiency alone.
            const curve = JSON.stringify([useLegacy, rendered.map(({pair}, index) =>
                points[index].rated ? [pair[1]] : pair)]);
            savedCurve ??= curve;
            storage.toggleAttribute("data-curve-edited", curve !== savedCurve);
        }
    }

    /** Send native form notifications when a row is added, removed or reset by a button. */
    function notify() {
        sync();
        storage.dispatchEvent(new Event("input", {bubbles:true}));
    }

    /** Insert one editor row, keeping the inverter's rated-power endpoint last. */
    function append(point, rated = false) {
        const row = pointRow(point, inverter, rated, tr => {
            points = points.filter(item => item.tr !== tr);
            tr.remove();
            notify();
            add.focus();
        });
        row.tr.addEventListener("input", sync);
        const endpoint = inverter && !rated ? points.find(item => item.rated) : null;
        rows.insertBefore(row.tr, endpoint?.tr || null);
        points.splice(endpoint ? points.length - 1 : points.length, 0, row);
        return row;
    }

    /** Restore one rated inverter sample or the battery's ordinary unrestricted power bands. */
    function restore(efficiency) {
        points = [];
        rows.replaceChildren();
        if (inverter) append({efficiency}, true);
    }

    if (saved.length) saved.forEach((point, index) => append(point, inverter && index === saved.length - 1));
    else restore(fallback);
    for (const control of limitControls) control.addEventListener("input", sync, {signal});
    add.onclick = () => {
        const row = append(inverter ? {efficiency:fallback} : {});
        notify();
        row.first.focus();
    };
    const resetTo = efficiency => {
        preferFixed = true;
        restore(efficiency);
        notify();
    };
    reset.onclick = () => resetTo(DEFAULT_INVERTER_EFFICIENCY);
    if (inverter) addSavedEfficiencyReset(actions, fallback, resetTo);
    owner.append(storage);
    const fields = element("fieldset");
    fields.className = "installation-stage-fields";
    fields.append(status, table, error, actions);
    panel.append(fields);
    section.append(panel);
    sync();
    return panel;
}

/** Offer the old fixed factor when restoring the standard default would change it. */
function addSavedEfficiencyReset(actions, fallback, resetTo) {
    if (fallback === DEFAULT_INVERTER_EFFICIENCY) return;
    const button = stageButton("Restore saved efficiency");
    button.onclick = () => resetTo(fallback);
    actions.append(button);
}

/** Distinguish the maximum from the point values and explain on which side SoC limits apply. */
function stageStatus({inverter, charging, limit}, count) {
    const maximum = Number.isFinite(limit) ? "Configured maximum: " + formatPower(limit) + " kW." : "";
    if (inverter) return maximum;
    const condition = charging ? "Charge limits apply above each threshold." : "Discharge limits apply below each threshold.";
    return [count ? condition : "No state-of-charge limits set.", maximum].filter(Boolean).join(" ");
}

/** Connect tab focus and selection without emitting an installation change. */
function stageTabs(section, entries, identity) {
    const tabs = element("div");
    tabs.className = "installation-stage-tabs";
    tabs.setAttribute("role", "tablist");
    tabs.setAttribute("aria-label", section.querySelector("h3").textContent);
    const buttons = entries.map(({label}) => stageButton(label));
    const select = index => {
        entries.forEach(({panel}, i) => {
            panel.hidden = i !== index;
            buttons[i].setAttribute("aria-selected", String(i === index));
            buttons[i].tabIndex = i === index ? 0 : -1;
        });
    };
    entries.forEach(({panel}, index) => {
        const button = buttons[index];
        button.id = "stage-tab-" + identity + "-" + index;
        panel.id = button.id + "-panel";
        panel.setAttribute("role", "tabpanel");
        panel.setAttribute("aria-labelledby", button.id);
        button.setAttribute("role", "tab");
        button.setAttribute("aria-controls", panel.id);
        button.onclick = () => select(index);
        button.onkeydown = event => {
            if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
            event.preventDefault();
            const first = buttons[0].hidden ? 1 : 0;
            const next = event.key === "Home" ? first : event.key === "End" ? 1 : Math.max(first, 1 - index);
            select(next);
            buttons[next].focus();
        };
        stagePanels.set(panel, () => select(index));
        tabs.append(button);
    });
    section.querySelector("h3").after(tabs);
    select(0);
    return enabled => {
        buttons[0].hidden = !enabled;
        entries[0].panel.querySelector("fieldset").disabled = !enabled;
        if (!enabled) select(1);
    };
}

/** Only solar inverters that share a DC bus with a battery can import AC power. */
export function setInverterChargeAvailable(section, enabled) {
    chargeStageAvailability.get(section)(enabled);
    section.querySelector('[data-key="charge_stages"]').toggleAttribute("data-stage-inactive", !enabled);
}

/** Show an invalid field's direction before native installation form validation focuses it. */
export function revealStageInput(input) {
    const panel = input.closest(".installation-stage-panel");
    if (!panel) return;
    stagePanels.get(panel)?.();
    const dialog = panel.closest("dialog");
    if (!dialog.open) dialog.showModal();
}

/** Hold staged inputs inside the form while presenting them in an accessible modal. */
export function addPowerStages(parent, records, kind, {limitControls, readLimit, signal}) {
    const section = element("section");
    const inverter = kind === "inverter";
    const title = inverter ? "AC/DC conversion stages" : "Power limits by state of charge";
    const identity = ++nextEditorId;
    section.className = "installation-power-stages";
    if (inverter) {
        section.dataset.inverterStages = "";
        section.append(fixedEfficiencyField(records.efficiency ?? DEFAULT_INVERTER_EFFICIENCY));
    }

    const dialog = element("dialog");
    dialog.className = "installation-stage-dialog";
    const heading = element("h3", title);
    heading.id = "stage-editor-" + identity;
    dialog.setAttribute("aria-labelledby", heading.id);
    dialog.append(heading);
    const entries = [
        ["charge", inverter ? "AC → DC" : "Charge"],
        ["discharge", inverter ? "DC → AC" : "Discharge"],
    ].map(([direction, label]) => ({
        label, panel:stageDirection(dialog, records, {owner:section, inverter, direction, limitControls, readLimit, signal}),
    }));
    const setChargeAvailable = stageTabs(dialog, entries, identity);
    if (inverter) chargeStageAvailability.set(section, setChargeAvailable);
    const done = stageButton("Done");
    done.onclick = () => dialog.close();
    const footer = element("div");
    footer.className = "installation-stage-footer";
    footer.append(done);
    dialog.append(footer);

    const launch = stageButton(inverter ? "Edit conversion stages" : "Edit SoC limits");
    launch.classList.add("installation-stage-launch");
    launch.setAttribute("aria-haspopup", "dialog");
    launch.onclick = () => dialog.showModal();
    const summary = element("strong", title);
    summary.className = "installation-stage-summary";
    section.append(summary, launch, dialog);
    parent.append(section);
    return section;
}

/** Open a shared inverter editor from a battery while retaining the source's draft fields. */
export function openLinkedPowerStages(section, launcher) {
    const dialog = section.querySelector("dialog");
    if (dialog.open) return;
    launcher.closest("form").append(dialog);
    dialog.addEventListener("close", () => {
        section.append(dialog);
        launcher.focus();
    }, {once:true});
    dialog.showModal();
}

/** Resolve one draft curve for PV rows that reference the same physical inverter. */
export function sharedSolarStagesRow(row, rows) {
    const id = row.querySelector('[data-key="inverter_id"]').value.trim();
    if (!id) return row;
    const hybrid = row.querySelector('[data-key="hybrid"]').checked;
    const candidates = Array.from(rows).filter(source =>
        source.querySelector('[data-key="hybrid"]').checked === hybrid
        && source.querySelector('[data-key="inverter_id"]').value.trim() === id);
    const group = row.parentElement;
    if (!solarInverterOwners.has(group)) solarInverterOwners.set(group, new Map());
    const owners = solarInverterOwners.get(group);
    const key = String(hybrid) + ":" + id;
    const owner = chooseSolarInverterOwner(candidates, owners.get(key), id) || row;
    owners.set(key, owner);
    return owner;
}

/** Prefer the inverter's established owner, then an original member of that saved group. */
function chooseSolarInverterOwner(candidates, existing, id) {
    return candidates.includes(existing) ? existing
        : candidates.find(source => source.dataset.originalInverterId === id) || candidates[0];
}

/** Decode one canonical draft row and reject any incomplete numeric pair. */
function readPair(line) {
    const parts = line.split(":").map(item => item.trim());
    if (parts.length !== 2 || parts.some(value => value === "" || !Number.isFinite(Number(value)))) {
        throw new Error("Enter two numbers separated by a colon on each power stage row.");
    }
    return parts.map(Number);
}

/** Read only nonempty rows while keeping each entered decimal as supplied. */
function powerPairs(text) {
    return text.split(/\r?\n/).filter(line => line.trim()).map(readPair);
}

/** Keep exact coefficients for unchanged points instead of round-tripping editor percentages. */
function inverterStageRecords(text, saved) {
    return powerPairs(text || "").map(([power_w, percent], index) => {
        const previous = saved?.[index];
        return previous?.power_w === power_w && stagePercent(previous.efficiency) === percent
            ? previous : {power_w, efficiency: percent / 100};
    });
}

/** Serialize the active curves and keep an older unused charge curve at its original rating. */
export function inverterStages(draft, saved, {charge = true, rating} = {}) {
    const fromAc = charge ? inverterStageRecords(draft.charge_stages, saved?.charge_stages)
        : saved?.ac_limit_w === rating ? saved?.charge_stages : undefined;
    const toAc = inverterStageRecords(draft.discharge_stages, saved?.discharge_stages);
    return {
        ...(fromAc?.length ? {charge_stages:fromAc} : {}),
        ...(toAc.length ? {discharge_stages:toAc} : {}),
    };
}

/** Read optional charge and discharge limits as exact threshold and watt pairs. */
export function batterySocLimits(draft) {
    return Object.fromEntries(["charge_soc_limits", "discharge_soc_limits"].map(key => [
        key, powerPairs(draft[key] || "").map(([soc_percent, power_w]) => ({soc_percent, power_w})),
    ]));
}
