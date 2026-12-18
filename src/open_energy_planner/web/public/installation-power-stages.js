import {message} from "./app-language.js";
import {converterOutput} from "./inverter-conversion.js";

/** Edit directional installation power settings in kW and serialize the existing watt contracts. */

const DEFAULT_INVERTER_EFFICIENCY = 0.96;
const MAX_POINTS = 12;
const stagePanels = new WeakMap();
const chargeStageAvailability = new WeakMap();
const solarInverterOwners = new WeakMap();
const storedPercentages = new WeakMap();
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

/** Present whole percentages and retain an untouched saved boundary or coefficient. */
function stagePercentage(value, minimum, maximum, fixed) {
    const input = stageInput(Math.round(value), minimum, maximum, fixed);
    input.inputMode = "numeric";
    input.step = "1";
    if (Number.isFinite(value)) storedPercentages.set(input, value);
    input.addEventListener("input", () => storedPercentages.delete(input));
    return input;
}

/** Read the original stored percent until this editor field is changed. */
function stagePercentageValue(input) {
    return storedPercentages.get(input) ?? input.valueAsNumber;
}

/** Use a decimal keyboard and accept either decimal separator without native number sanitization. */
function stageKilowatts(value, minimum, maximum, fixed) {
    const input = stageInput(value, minimum, maximum, fixed);
    input.type = "text";
    return input;
}

/** Read localized kW input without treating an empty draft as zero. */
function kilowattValue(input) {
    return input.value === "" ? NaN : Number(input.value.replace(",", "."));
}

/** Limit new power drafts to hundredths of a kW while retaining saved values. */
function hasKilowattPrecision(input, previousWatts) {
    return input.value === "" || kilowattValue(input) === previousWatts / 1000
        || /^(?:\d+(?:[.,]\d{0,2})?|[.,]\d{1,2})$/.test(input.value);
}

function hasWholePercentage(input) {
    return storedPercentages.has(input) || /^\d+$/.test(input.value);
}

/** Keep editor buttons outside the form's submit behavior. */
function stageButton(label) {
    const button = element("button", message(label));
    button.type = "button";
    button.className = "secondary";
    return button;
}

/** Format the result in kW with enough precision to read small power points. */
function formatPower(value) {
    if (!Number.isFinite(value)) return "—";
    const precision = value > 0 && value < 0.001 ? {maximumSignificantDigits:3} : {maximumFractionDigits:3};
    return value.toLocaleString(undefined, precision);
}

/** Use the exact saved watt value while its kW projection is still unchanged. */
function originalWatts(input, original) {
    const value = kilowattValue(input);
    return value === original / 1000 ? original : Math.round(value * 1000);
}

/** Put AC and DC conversion columns on the correct side of the shared inverter. */
function conversionColumns(charging) {
    return [message(charging ? "AC input (kW)" : "AC output (kW)"), message("Efficiency (%)"),
        message(charging ? "DC output (kW)" : "DC input (kW)")];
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
        const heading = element("th", message(label));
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
        stageKilowatts(point.power_w / 1000, 0, undefined, rated),
        stagePercentage(stagePercent(point.efficiency), 50, 100),
    ];
}

/** Place an editor control in a table cell. */
function stageCell(control) {
    const cell = element("td");
    if (control) cell.append(control);
    return cell;
}

/** Make a point row with optional calculated power and a removable non-endpoint. */
function pointRow(point, rated, remove) {
    const tr = element("tr");
    const [first, second] = conversionInputs(point, rated);
    const computed = stageCell();
    const button = rated ? null : stageButton("Remove");
    if (button) button.onclick = () => remove(tr);
    tr.append(stageCell(first), stageCell(second));
    tr.append(computed);
    tr.append(stageCell(button));
    return {tr, first, second, computed, button, rated, oldWatts:point.power_w};
}

/** Test a closed interval shared by the conversion and battery power bounds. */
function within(value, minimum, maximum) {
    return value >= minimum && value <= maximum;
}

/** Enforce the rated AC bound and an increasing physical curve on both sides. */
function conversionPointError(ac, percent, previous, {charging, limit}) {
    if (!(ac > 0 && ac <= limit) || !within(percent, 50, 100)) {
        return message("Use the displayed power and efficiency limits.");
    }
    const dc = charging ? ac * percent / 100 : ac * 100 / percent;
    return previous && (ac <= previous.a || dc <= previous.dc)
        ? message("AC and DC power must increase in every row.") : "";
}

/** Report limits and ordering against the same physical constraints as the app. */
function pointError(row, a, b, previous, state) {
    if (row.rated && !Number.isFinite(a)) return message("Set the inverter AC rating.");
    if (!Number.isFinite(a) || !Number.isFinite(b)) return message("Complete both values for the row.");
    if (!row.rated && !hasKilowattPrecision(row.first, row.oldWatts)) return message("Enter kW with up to two decimal places.");
    if (!hasWholePercentage(row.second)) return message("Enter a whole efficiency percentage.");
    return conversionPointError(a, b, previous, state);
}

/** Display actual native input limits and store the two values at the original API boundaries. */
function renderRow(row, labels, index, state, previous) {
    const {first, second, rated, computed, button} = row;
    const {charging, limit, limitWatts} = state;
    if (rated) first.value = Number.isFinite(limit) ? String(limit) : "";
    if (Number.isFinite(limit)) first.max = String(limit);
    else first.removeAttribute("max");
    first.setAttribute("aria-label", message("{0}, row {1}", labels[0], index + 1));
    second.setAttribute("aria-label", message("{0}, row {1}", labels[1], index + 1));
    button?.setAttribute("aria-label", message("Remove row {0}", index + 1));
    const a = kilowattValue(first), b = stagePercentageValue(second);
    const dc = charging ? a * b / 100 : a * 100 / b;
    computed.textContent = formatPower(dc);
    const error = pointError(row, a, b, previous, state);
    second.setCustomValidity(error);
    return {
        a, b, dc, error,
        pair: [rated ? limitWatts : originalWatts(first, row.oldWatts), b],
    };
}

/** Keep the portion of a saved curve that lies within the dedicated converter's directional limit. */
function curveWithinLimit(samples, limit, charging) {
    const ratingWatts = samples.at(-1)?.power_w;
    if (!(limit > 0 && limit < ratingWatts)) return samples;
    const converter = {ratingWatts, chargeStages:samples, dischargeStages:samples};
    const dc = converterOutput(converter, limit, charging, {inverse:!charging});
    if (!(dc > 0)) return samples;
    const ratio = charging ? dc / limit : limit / dc;
    const efficiency = Math.min(1, Math.max(0.5, ratio));
    return [...samples.filter(point => point.power_w < limit), {power_w:limit, efficiency}];
}

/** Exclude unfinished samples without affecting their visible validation. */
function isCompleteCurveSample({power_w, efficiency, validInput}) {
    return validInput && Number.isFinite(power_w) && power_w > 0 && within(efficiency, 0.5, 1);
}

/** Keep the interpolated coefficient exact until the user edits its displayed percentage. */
function setEndpointEfficiency(row, efficiency) {
    const percent = stagePercent(efficiency);
    row.second.value = String(Math.round(percent));
    storedPercentages.set(row.second, percent);
}

/** Capture each row's editable values before moving the rated endpoint. */
function draftCurveSample(row, previousLimit) {
    return {
        power_w: row.rated ? previousLimit : originalWatts(row.first, row.oldWatts),
        efficiency: stagePercentageValue(row.second) / 100,
        validInput: hasWholePercentage(row.second) && (row.rated || hasKilowattPrecision(row.first, row.oldWatts)),
    };
}

/** Remove superseded complete rows while keeping incomplete rows visible for validation. */
function discardSupersededCurveRows(points, samples, limit) {
    return points.filter((row, index) => {
        const sample = samples[index];
        if (row.rated || !isCompleteCurveSample(sample) || sample.power_w < limit) return true;
        row.tr.remove();
        return false;
    });
}

/** Apply a committed power reduction to the in-memory curve, retaining editable rows below it. */
function trimDraftCurve(points, previousLimit, limit, charging) {
    if (!(limit > 0 && limit < previousLimit) || points.length < 2) return points;
    const samples = points.map(row => draftCurveSample(row, previousLimit));
    const complete = samples.filter(sample => isCompleteCurveSample(sample) && sample.power_w <= previousLimit);
    const endpoint = samples.at(-1);
    if (complete.at(-1) === endpoint) {
        const cutoff = curveWithinLimit(complete, limit, charging).at(-1);
        if (cutoff !== endpoint) setEndpointEfficiency(points.at(-1), cutoff.efficiency);
    }
    return discardSupersededCurveRows(points, samples, limit);
}

/** Show physical curve limits and the first actionable issue alongside the inputs. */
function showCurveValidation(points, limit, {error, table, status, add}) {
    const problem = points.find(point => point.error);
    error.textContent = problem?.error ?? "";
    error.hidden = !problem;
    table.hidden = points.length === 0;
    status.textContent = Number.isFinite(limit) ? message("Configured maximum: {0} kW.", formatPower(limit)) : "";
    add.disabled = points.length >= MAX_POINTS;
}

/** Identify a single default coefficient independently of the derived power limit. */
function matchesScalarFallback(points, efficiency) {
    return points.length === 1 && points[0].b === stagePercent(efficiency);
}

/** A changing rated endpoint is derived from the form and does not count as a curve edit. */
function curveEditSignature(fixedCoefficient, points, rendered) {
    return JSON.stringify([fixedCoefficient, rendered.map(({pair}, index) =>
        points[index].rated ? [pair[1]] : pair)]);
}

/** Bind one direction to its configured AC power limit. */
function stageDirection(section, records, options) {
    const {owner, direction, limitControls, readLimit, readRating, signal} = options;
    const charging = direction === "charge";
    const fallback = records.efficiency ?? DEFAULT_INVERTER_EFFICIENCY;
    const key = direction + "_stages";
    const samples = records[key] || [];
    const rating = () => readRating(direction);
    const operatingLimit = () => readLimit(direction);
    let lastValidLimit = operatingLimit() || samples.at(-1)?.power_w || rating();
    const curveLimit = () => {
        const limit = operatingLimit();
        return limit === 0 ? Math.min(lastValidLimit, rating()) : limit;
    };
    const saved = curveWithinLimit(samples, curveLimit(), charging);
    const panel = element("div");
    panel.className = "installation-stage-panel";
    const labels = conversionColumns(charging);
    const {table, rows} = stagesTable(labels);
    const storage = serializedField(key);
    const status = element("p");
    status.className = "installation-note";
    const error = element("p");
    error.className = "installation-stage-error";
    error.setAttribute("aria-live", "polite");
    const add = stageButton("Add power point");
    const reset = stageButton("Restore default");
    const actions = element("div");
    actions.className = "installation-stage-actions";
    actions.append(add, reset);
    let points = [];
    let preferFixed = !saved.length;
    let savedCurve;

    /** Update validation, calculated cells and the canonical draft before the form sees the event. */
    function sync() {
        const limitWatts = curveLimit();
        const state = {charging, limit:limitWatts / 1000, limitWatts};
        const rendered = [];
        points.forEach((row, index) => rendered.push(renderRow(row, labels, index, state, rendered.at(-1))));
        showCurveValidation(rendered, state.limit, {error, table, status, add});
        const fixedCoefficient = preferFixed && matchesScalarFallback(rendered, fallback);
        const useLegacy = fixedCoefficient && Object.is(limitWatts, rating());
        storage.value = useLegacy ? "" : rendered.map(({pair}) => pair.join(":")).join("\n");
        const curve = curveEditSignature(fixedCoefficient, points, rendered);
        savedCurve ??= curve;
        storage.toggleAttribute("data-curve-edited", curve !== savedCurve);
    }

    /** Send native form notifications when a row is added, removed or reset by a button. */
    function notify() {
        sync();
        storage.dispatchEvent(new Event("input", {bubbles:true}));
    }

    /** Insert one editor row, keeping the inverter's rated-power endpoint last. */
    function append(point, rated = false) {
        const row = pointRow(point, rated, tr => {
            points = points.filter(item => item.tr !== tr);
            tr.remove();
            notify();
            add.focus();
        });
        row.tr.addEventListener("input", sync);
        row.second.addEventListener("input", () => { row.interpolate = false; });
        const endpoint = rated ? null : points.find(item => item.rated);
        rows.insertBefore(row.tr, endpoint?.tr || null);
        points.splice(endpoint ? points.length - 1 : points.length, 0, row);
        row.first.addEventListener("change", () => {
            applyInsertedSuggestion(points, row, charging, curveLimit());
            points.sort((left, right) => conversionSortPower(left) - conversionSortPower(right));
            points.forEach((item, index) => {
                if (rows.children[index] !== item.tr) rows.insertBefore(item.tr, rows.children[index]);
            });
            notify();
        });
        return row;
    }

    /** Restore one rated inverter sample. */
    function restore(efficiency) {
        points = [];
        rows.replaceChildren();
        append({efficiency}, true);
    }

    if (saved.length) saved.forEach((point, index) => append(point, index === saved.length - 1));
    else restore(fallback);
    for (const control of limitControls) {
        control.addEventListener("input", sync, {signal});
        control.addEventListener("change", () => {
            const limit = curveLimit();
            points = trimDraftCurve(points, lastValidLimit, limit, charging);
            if (limit > 0) lastValidLimit = limit;
            notify();
        }, {signal});
    }
    add.onclick = () => {
        const row = append({efficiency:fallback});
        row.interpolate = true;
        notify();
        row.first.focus();
    };
    const resetTo = efficiency => {
        preferFixed = true;
        restore(efficiency);
        notify();
    };
    reset.onclick = () => resetTo(DEFAULT_INVERTER_EFFICIENCY);
    addSavedEfficiencyReset(actions, fallback, resetTo);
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
    const button = stageButton(message("Restore saved efficiency"));
    button.onclick = () => resetTo(fallback);
    actions.append(button);
}

/** Sort completed kW samples while keeping blank samples before the fixed rated endpoint. */
function conversionSortPower(row) {
    if (row.rated) return Infinity;
    return kilowattValue(row.first) || Number.MAX_VALUE;
}

/** Set the suggestion only after a new point has a valid AC power. */
function applyInsertedSuggestion(points, row, charging, rating) {
    if (!row.interpolate || !hasKilowattPrecision(row.first, row.oldWatts)) return;
    if (!within(kilowattValue(row.first), 0.001, rating / 1000)) return;
    const percent = insertedEfficiency(points, row, charging, rating);
    if (percent === null) return;
    storedPercentages.delete(row.second);
    row.second.value = String(percent);
    row.interpolate = false;
}

/** Sample DC watts at an AC-coordinate on the existing directional curve. */
function insertedEfficiency(points, inserted, charging, ratingWatts) {
    const samples = points.filter(row => row !== inserted && kilowattValue(row.first) > 0
        && hasKilowattPrecision(row.first, row.oldWatts))
        .map(row => ({
            power_w: row.rated ? ratingWatts : originalWatts(row.first, row.oldWatts),
            efficiency: stagePercentageValue(row.second) / 100,
        })).sort((left, right) => left.power_w - right.power_w);
    const acWatts = originalWatts(inserted.first, inserted.oldWatts);
    const converter = {ratingWatts, chargeStages:samples, dischargeStages:samples};
    const dcWatts = converterOutput(converter, acWatts, charging, {inverse:!charging});
    if (!(dcWatts > 0) || !(acWatts > 0)) return null;
    const efficiency = charging ? dcWatts / acWatts : acWatts / dcWatts;
    return orderedWholeEfficiency(samples, acWatts, charging, 100 * Math.min(1, Math.max(0.5, efficiency)));
}

/** Prefer the nearest whole percentage that keeps both sides of the converter increasing. */
function orderedWholeEfficiency(samples, acWatts, charging, percent) {
    const dc = (watts, efficiency) => charging ? watts * efficiency : watts / efficiency;
    const previous = samples.findLast(sample => sample.power_w < acWatts);
    const next = samples.find(sample => sample.power_w > acWatts);
    const lower = previous ? dc(previous.power_w, previous.efficiency) : 0;
    const upper = next ? dc(next.power_w, next.efficiency) : Infinity;
    const nearest = Math.round(percent);
    return [nearest, Math.floor(percent), Math.ceil(percent)].find(candidate => {
        const output = dc(acWatts, candidate / 100);
        return lower < output && output < upper;
    }) ?? nearest;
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
}

/** Show an invalid field's direction before native installation form validation focuses it. */
export function revealStageInput(input) {
    const panel = input.closest(".installation-stage-panel");
    if (!panel) return;
    stagePanels.get(panel)?.();
    const dialog = panel.closest("dialog");
    if (!dialog.open) dialog.showModal();
}

/** Read both directional schedules onto one ordered list of SoC boundaries. */
export function batterySocBands(records) {
    const charge = records.charge_soc_limits || [];
    const discharge = records.discharge_soc_limits || [];
    const boundaries = [...new Set([100, ...charge.map(point => point.soc_percent),
        ...discharge.map(point => point.soc_percent)].filter(value => value > 0))].sort((a, b) => a - b);
    let lower = 0;
    return boundaries.map(upper => {
        const row = {lower, upper, powers:[charge.findLast(point => point.soc_percent <= lower)?.power_w,
            discharge.find(point => point.soc_percent >= upper)?.power_w]};
        lower = upper;
        return row;
    });
}

/** Convert visible bands to existing directional thresholds, omitting redundant limits. */
function socThresholds(rows, direction, maximum) {
    const charge = direction === 0;
    const ordered = charge ? rows : [...rows].reverse();
    let previous = maximum;
    const thresholds = [];
    for (const row of ordered) {
        const watts = row.powers[direction] ?? maximum;
        if (watts > previous || !within(watts, 0, maximum)) return null;
        if (watts !== previous) thresholds.push([charge ? row.lower : row.upper, watts]);
        previous = watts;
    }
    return charge ? thresholds : thresholds.reverse();
}

/** Create one band below an editable split, or up to the fixed 100% endpoint. */
function socRow(upper, powers, remove) {
    const tr = element("tr");
    const start = element("span");
    const boundary = stagePercentage(upper, 0, upper === 100 ? 100 : undefined, upper === 100);
    const range = stageCell(start);
    range.append(boundary);
    const limits = [0, 1].map(direction => {
        const input = stageKilowatts(powers[direction] / 1000, 0);
        input.required = false;
        input.placeholder = message("Maximum");
        input.title = message("Configured battery maximum when empty");
        return input;
    });
    const button = upper === 100 ? null : stageButton("Remove");
    if (button) button.onclick = remove;
    tr.append(range, ...limits.map(stageCell), stageCell(button));
    return {tr, start, boundary, limits, button, powers};
}

/** Update the range labels and read the independently configured power caps. */
function readSocBands(bands, readLimit) {
    let lower = 0;
    return bands.map((band, index) => {
        const upper = stagePercentageValue(band.boundary);
        band.start.textContent = `${Math.round(lower)}% – `;
        band.boundary.setAttribute("aria-label", message("Upper SoC (%), row {0}", index + 1));
        const suffix = Number.isInteger(upper) ? "" : message(", row {0}", index + 1);
        band.button?.setAttribute("aria-label", message("Remove SoC boundary {0}%{1}", Math.round(upper), suffix));
        band.boundary.setCustomValidity(socBoundaryError(band.boundary, lower, upper));
        const powers = band.limits.map((input, direction) => {
            input.setCustomValidity("");
            input.setAttribute("aria-label", message(direction ? "Max. discharge (kW), row {0}" : "Max. charge (kW), row {0}", index + 1));
            const maximum = readLimit(direction ? "discharge" : "charge");
            return readSocPower(input, maximum, band.powers[direction]);
        });
        const result = {lower, upper, powers};
        lower = upper;
        return result;
    });
}

/** Validate a band without changing an untouched legacy split. */
function socBoundaryError(input, lower, upper) {
    if (!hasWholePercentage(input)) return message("Enter a whole SoC percentage.");
    return upper > lower && (input.readOnly || upper < 100) ? "" : message("Use a unique boundary between 0% and 100%.");
}

/** Set the field's limit and preserve exact watts for its rated or saved value. */
function readSocPower(input, maximum, saved) {
    if (Number.isFinite(maximum)) input.max = String(maximum / 1000);
    else input.removeAttribute("max");
    const kilowatts = kilowattValue(input);
    input.setCustomValidity(socPowerError(input, kilowatts, maximum, saved));
    if (input.value === "") return undefined;
    if (!input.validity.valid) return NaN;
    if (kilowatts === saved / 1000) return saved;
    return kilowatts === maximum / 1000 ? maximum : Math.round(kilowatts * 1000);
}

/** Keep limits valid before copying a band or merging it into the next one. */
function socPowerError(input, kilowatts, maximum, saved) {
    if (!hasKilowattPrecision(input, saved)) return message("Enter kW with up to two decimal places.");
    if (input.value !== "" && !within(kilowatts, 0, maximum / 1000)) return message("Keep each direction within its configured maximum.");
    return "";
}

function socBandPowers(band, readLimit) {
    return band.limits.map((input, direction) =>
        readSocPower(input, readLimit(direction ? "discharge" : "charge"), band.powers[direction]));
}

/** Report the first invalid cap before altering any band. */
function reportInvalidSocPower(bands) {
    const invalid = bands.flatMap(band => band.limits).find(input => !input.validity.valid);
    if (!invalid) return false;
    invalid.reportValidity();
    return true;
}

/** Insert an ordered split and retain the enclosing band's configured limits. */
function bindSocBoundaryEntry(boundary, add, readBands, append, order, readLimit) {
    add.onclick = () => {
        const bands = readBands();
        const upper = boundary.valueAsNumber;
        const including = bands.find(band => stagePercentageValue(band.boundary) >= upper);
        const unique = including && stagePercentageValue(including.boundary) !== upper;
        if (socBoundaryError(boundary, 0, upper) || !unique) {
            boundary.setCustomValidity(message("Enter a new whole SoC percentage between 0% and 100%."));
            boundary.reportValidity();
            return;
        }
        const powers = socBandPowers(including, readLimit);
        if (reportInvalidSocPower([including])) return;
        const band = append(upper, powers);
        boundary.value = "";
        order();
        band.limits[0].focus();
    };
    boundary.addEventListener("input", () => boundary.setCustomValidity(""));
    boundary.addEventListener("blur", () => boundary.setCustomValidity(""));
    boundary.addEventListener("keydown", event => {
        if (event.key === "Enter") { event.preventDefault(); add.click(); }
    });
}

/** Keep the fixed range endpoint after every editable row, including invalid drafts. */
function socSortBoundary(band) {
    return band.boundary.readOnly ? Infinity : stagePercentageValue(band.boundary) || 0;
}

/** Edit a common SoC partition while retaining independent directional terminal limits. */
function appendSocEditor(dialog, owner, records, {limitControls, readLimit, signal}) {
    const panel = element("div");
    panel.className = "installation-stage-panel";
    const {table, rows} = stagesTable(["SoC range (%)", "Charge limit (kW)", "Discharge limit (kW)"]);
    const storage = ["charge_soc_limits", "discharge_soc_limits"].map(key => serializedField(key));
    owner.append(...storage);
    const add = stageButton("Add SoC boundary");
    const reset = stageButton("Restore default");
    const boundary = stagePercentage(undefined, 0, 100);
    boundary.required = false;
    boundary.setAttribute("aria-label", message("New SoC boundary (%)"));
    boundary.placeholder = message("SoC (%)");
    const actions = element("div");
    actions.className = "installation-stage-actions";
    actions.append(boundary, add, reset);
    const maxima = element("p");
    maxima.className = "installation-note";
    const error = element("p");
    error.className = "installation-stage-error";
    error.setAttribute("aria-live", "polite");
    panel.classList.add("installation-soc-panel");
    let bands = [];
    let savedSchedules;
    let restoringDefaults = false;

    /** Keep each configured schedule byte-for-byte when no effective powers changed. */
    function sync() {
        const values = readSocBands(bands, readLimit);
        const maximum = [readLimit("charge"), readLimit("discharge")];
        maxima.textContent = message("Battery maximum: {0} kW charge · {1} kW discharge.", formatPower(maximum[0] / 1000), formatPower(maximum[1] / 1000));
        const schedules = maximum.map((watts, index) => socThresholds(values, index, watts));
        const invalid = schedules.some(schedule => !schedule || schedule.length > MAX_POINTS);
        error.textContent = invalid ? message("Keep each direction within its configured maximum. Charge limits can only decrease and discharge limits can only increase as SoC rises. Use up to 12 changes per direction.") : "";
        error.hidden = !invalid;
        const firstLimit = bands[0].limits[0];
        if (invalid && firstLimit.validity.valid) firstLimit.setCustomValidity(error.textContent);
        const serialized = schedules.map(schedule => schedule?.map(pair => pair.join(":")).join("\n"));
        savedSchedules ??= serialized;
        storage.forEach((field, index) => {
            const saved = records[field.dataset.key] || [];
            field.value = !restoringDefaults && serialized[index] === savedSchedules[index]
                ? saved.map(point => [point.soc_percent, point.power_w].join(":")).join("\n")
                : serialized[index] ?? "";
        });
    }

    function notify() {
        sync();
        storage[0].dispatchEvent(new Event("input", {bubbles:true}));
    }

    function order() {
        bands.sort((left, right) => socSortBoundary(left) - socSortBoundary(right));
        bands.forEach((band, index) => {
            if (rows.children[index] !== band.tr) rows.insertBefore(band.tr, rows.children[index]);
        });
        notify();
    }

    function append(upper, powers) {
        const band = socRow(upper, powers, () => {
            const index = bands.indexOf(band);
            const next = bands[index + 1];
            const powers = socBandPowers(band, readLimit);
            const nextPowers = socBandPowers(next, readLimit);
            if (reportInvalidSocPower([band, next])) return;
            // Retain the stricter cap of each direction when joining adjacent bands.
            powers.forEach((power, direction) => {
                if (power !== undefined && power < (nextPowers[direction] ?? Infinity)) {
                    next.limits[direction].value = band.limits[direction].value;
                    next.powers[direction] = power;
                }
            });
            bands.splice(index, 1);
            band.tr.remove();
            notify();
            boundary.focus();
        });
        band.tr.addEventListener("input", sync);
        band.boundary.addEventListener("change", order);
        bands.push(band);
        rows.append(band.tr);
        return band;
    }

    bindSocBoundaryEntry(boundary, add, () => bands, append, order, readLimit);
    reset.onclick = () => {
        restoringDefaults = true;
        bands = [];
        rows.replaceChildren();
        boundary.value = "";
        boundary.setCustomValidity("");
        append(100, []);
        notify();
    };
    batterySocBands(records).forEach(({upper, powers}) => append(upper, powers));
    for (const control of limitControls) control.addEventListener("input", sync, {signal});
    panel.append(maxima, table, error, actions);
    const fields = element("fieldset");
    fields.className = "installation-stage-fields";
    fields.append(panel);
    dialog.append(fields);
    sync();
}

/** Hold staged inputs inside the form while presenting them in an accessible modal. */
export function addPowerStages(parent, records, kind, {limitControls, readLimit, readRating = readLimit, signal}) {
    const section = element("section");
    const inverter = kind === "inverter";
    const title = message(inverter ? "AC/DC conversion stages" : "Power limits by state of charge");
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
    if (inverter) {
        const entries = [["charge", message("AC → DC")], ["discharge", message("DC → AC")]]
            .map(([direction, label]) => ({
                label, panel:stageDirection(dialog, records, {owner:section, direction, limitControls, readLimit, readRating, signal}),
            }));
        chargeStageAvailability.set(section, stageTabs(dialog, entries, identity));
    } else {
        appendSocEditor(dialog, section, records, {limitControls, readLimit, signal});
    }
    const done = stageButton("Done");
    done.onclick = () => dialog.close();
    const footer = element("div");
    footer.className = "installation-stage-footer";
    footer.append(done);
    dialog.append(footer);

    const launch = stageButton(message(inverter ? "Edit conversion stages" : "Edit SoC limits"));
    launch.classList.add("installation-stage-launch");
    launch.setAttribute("aria-haspopup", "dialog");
    launch.onclick = () => dialog.showModal();
    const summary = element("span", title);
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
        throw new Error(message("Enter two numbers separated by a colon on each power stage row."));
    }
    return parts.map(Number);
}

/** Read only nonempty rows while keeping each entered decimal as supplied. */
function powerPairs(text) {
    return text.split(/\r?\n/).filter(line => line.trim()).map(readPair);
}

/** Keep exact coefficients for unchanged points instead of round-tripping editor percentages. */
function inverterStageRecords(text, saved) {
    return powerPairs(text || "").map(([power_w, percent]) => {
        const previous = saved?.find(point => point.power_w === power_w);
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
