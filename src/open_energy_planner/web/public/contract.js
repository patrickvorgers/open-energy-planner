import {BROWSER_SIGN_IN_EVENT, onBrowserSignOut} from "./browser-session-events.js";
import {message} from "./app-language.js";
import {money, when, dateLabel, localDate, localInstant, optionLabel, useHomeAssistantTimezone} from "./display.js";
import {bindSettingsActions, sessionResponse} from "./settings-actions.js";
import {SaveBar} from "./save-bar.js";
import {confirmAction} from "./confirmation.js";
import {refreshNotifications} from "./notifications.js";
import {createLocationSelector, locationLabel} from "./location-selector.js";
/** Edit app-owned dated rules. Arithmetic and money validation stay on the server. */
const base = document.querySelector('meta[name="oep-api-base"]').content;
const find = (id) => document.getElementById(id);
let token = "", version = null, timezone = "UTC", revision = 0, previewed = -1, busy = false;
onBrowserSignOut(() => { token = ""; });
window.addEventListener(BROWSER_SIGN_IN_EVENT, () => {
    if (saveState.dirty) preview();
});
const AUTO_PREVIEW_DELAY_MS = 600;
const PREVIEW_TIMEOUT_MS = 10000;
const TARIFF_SCRIPT_TEST_TIMEOUT_MS = 85000;
const TARIFF_SCRIPT_TEST_POLL_MS = 750;
const BONUS_HISTORY_REFRESH_MS = 3000;
let previewTimer = null, previewGeneration = 0, loading = false;
let contractId = null, selectedPeriod = 0, editing = false;
bindSettingsActions();
const periods = [];
let savedTariffScript = null, testedTariffScript = null, tariffScripts = [], scriptTest = null;
let scriptProofTimer = null;
let haCurrency = null, marketCurrency = "EUR", savedCurrency = null;
const marketMode = () => find("tariff-source").value === "market";
const draftCurrency = () => marketMode() ? marketCurrency : haCurrency;
const selectedTariffScript = () => find("tariff-source").value === "script" ? find("tariff-script").value : null;
const scriptSelectionReady = () => selectedTariffScript() === null
    || Boolean(haCurrency && selectedTariffScript() && (
        selectedTariffScript() === savedTariffScript && savedCurrency === haCurrency
        || (selectedTariffScript() === testedTariffScript?.entity && Date.now() < testedTariffScript.expires)
    ));
const bonusEditors = new WeakMap();
const conditionEditors = new WeakMap();
const monthlyEditors = new WeakMap();
const locationEditors = new WeakMap();
let installationPlace = {};
const activeStarts = {};
const saveState = new SaveBar({form: "contract-editor", bar: "contract-save-bar", save: "save-contract", discard: "reload-contract", status: "contract-save-state", canSave: () => editing && periods.length > 0 && previewed === revision && scriptSelectionReady(), canDiscard: () => editing, read: () => [...document.querySelectorAll("#contract-identity input, #contract-identity select, #contract-periods input, #contract-periods select:not(#tariff-source, #tariff-script)"), find("tariff-source"), find("tariff-script")].filter(input => !input.hasAttribute("data-location-query")).map(input => [input.type, input.type === "checkbox" ? input.checked : input.value])});
const say = (text) => { const localized = message(text); find("contract-status").textContent = localized; saveState.update(localized); };

async function api(path, method = "GET", body, signal) {
    const response = await fetch(base + path, {
        method, headers: {...(token ? {Authorization: `Bearer ${token}`} : {}), "Content-Type": "application/json"},
        body: body === undefined ? undefined : JSON.stringify(body), redirect: "error", cache: "no-store", signal,
    });
    if (response.status === 401) throw new Error(message("The installation token was rejected."), {cause: response.status});
    if (!response.ok) {
        const description = contractErrorMessage(await response.text());
        throw new Error(response.status === 400 ? description : `${response.status}: ${description}`, {cause: response.status});
    }
    return response.json();
}

/** Translate indexed validation messages while retaining the position from the API. */
function contractErrorMessage(text) {
    const rule = /^(Price rule|Bonus rule) (\d+): (.+)$/.exec(text);
    return rule ? message(`${rule[1]} {0}: ${rule[3]}`, rule[2]) : message(text);
}

function changed(event) {
    if (event?.target && (!event.target.closest("#contract-editor") || event.target.closest("#contract-budget"))) return;
    // Sorting moves rule rows in the DOM, which closes an open native date picker. Keep it on commit/change instead of every input event.
    revision += 1; previewed = -1; find("save-contract").disabled = true;
    find("preview-contract").hidden = true;
    find("contract-preview").replaceChildren();
    document.querySelectorAll(".rule-preview").forEach((element) => element.remove());
    clearTimeout(previewTimer);
    if (!loading) previewTimer = setTimeout(preview, AUTO_PREVIEW_DELAY_MS);
    say("Unsaved changes. Rates are checked automatically after typing. Use Save contract to apply them.");
}

function field(parent, title, value, help, choices) {
    const titleText = message(title), helpText = message(help);
    const label = document.createElement("label");
    label.append(document.createTextNode(titleText));
    const input = document.createElement(choices ? "select" : "input");
    input.setAttribute("aria-label", titleText);
    if (choices) for (const choice of choices) {
        const option = document.createElement("option"); option.value = choice; option.textContent = message(optionLabel(choice)); input.append(option);
    }
    input.value = value ?? "";
    const hint = document.createElement("small"); hint.textContent = helpText;
    label.append(input, hint); parent.append(label); input.addEventListener("input", changed);
    return input;
}

/** Group related editors without changing stored values or input event ownership. */
function fieldGroup(parent, title) {
    const heading = document.createElement("h3"), group = document.createElement("div");
    heading.textContent = message(title); group.className = "settings-fields";
    parent.append(heading, group); return group;
}

/** Native disclosure rows keep saved activation separate from unsaved form edits. */
function row(parent, collection, title) {
    const details = document.createElement("details"), summary = document.createElement("summary");
    details.className = "contract-rule"; details.open = true;
    details.append(summary);
    const box = document.createElement("fieldset");
    const legend = document.createElement("legend"); legend.textContent = message(title); box.append(legend);
    const inputs = {};
    const remove = document.createElement("button"); remove.type = "button"; remove.className = "secondary"; remove.textContent = message("Remove {0}", message(title).toLowerCase());
    remove.onclick = () => removeRule(collection, inputs, title);
    box.append(remove); details.append(box); parent.append(details); collection.push(inputs);
    details.addEventListener("input", () => { details.dataset.dirty = "true"; refreshRows(collection, title); });
    return [box, inputs];
}

/** Describe only a saved term's status. A new draft has no saved activation yet. */
function savedRuleStatus(start, title) {
    if (!start) return "New rule";
    if (start === activeStarts[title]) return "Active";
    return Date.parse(start) > Date.now() ? "Scheduled" : "Superseded";
}

/** Update saved-state summaries. Typing never closes a row the user opened. */
function refreshRows(collection, title, collapse = false) {
    for (const inputs of collection) {
        const details = inputs.effective_from.closest("details"), start = details.dataset.savedStart;
        const status = savedRuleStatus(start, title);
        details.querySelector("summary").textContent = message("{0}: {1}: {2}{3}", inputs.name.value.trim() || message(title), inputs.effective_from.value ? dateLabel(inputs.effective_from.value) : message("Start date required"), message(status), details.dataset.dirty ? message(": Unsaved changes") : "");
        if (collapse) details.open = status === "Active" || !start;
    }
}

/** Preserve original instants for saved date fields until their calendar value is edited. */
function rememberRuleDate(input, instant) {
    input.dataset.original = instant;
    input.dataset.originalDate = instant ? localDate(instant) : "";
}

/** Remember the saved date and bonus identity associated with one editor. */
function recordSavedRule(inputs, value, bonuses) {
    const details = inputs.effective_from.closest("details");
    const savedStart = value?.effective_from || "";
    details.dataset.savedStart = savedStart;
    delete details.dataset.dirty;
    rememberRuleDate(inputs.effective_from, savedStart);
    if (value?.contract_start) rememberRuleDate(inputs.contract_start, value.contract_start);
    const bonus = bonuses.find(rule => rule.effective_from === savedStart);
    if (!bonus) return;
    const identity = bonusEditors.get(inputs).inputs.rule_id;
    identity.value = bonus.rule_id;
    identity.dataset.contractStart = inputs.contract_start.value;
}

/** Refresh the saved-state snapshot only after load or an unchanged successful save. */
function showSavedRules(result) {
    loadTariffSource(result);
    const values = result.periods || [], title = "Price rule";
    activeStarts[title] = values.filter((value) => Date.parse(value.effective_from) <= Date.now()).sort((left, right) => Date.parse(left.effective_from) - Date.parse(right.effective_from)).at(-1)?.effective_from;
    periods.forEach((inputs, index) => recordSavedRule(inputs, values[index], result.bonuses || []));
    refreshRows(periods, title);
    for (const inputs of periods) inputs.effective_from.closest("details").open = true;
}

function dateField(parent, title, value, help) {
    let hint = help ? message(help) : "";
    if (value?.includes("T") && localInstant(localDate(value)) !== new Date(value).toISOString()) hint += " " + message("Existing time {0} is retained until you change this date.", when(value));
    const input = field(parent, title, value ? (value.length === 10 ? value : localDate(value)) : "", hint);
    input.type = "date";
    input.dataset.original = value || "";
    input.dataset.originalDate = input.value;
    return input;
}
function dateValue(input) { return input.value === input.dataset.originalDate && input.dataset.original ? input.dataset.original : input.value; }
/** Native dialogs handle Escape, focus containment and return focus to the information button. */
function information(parent, dialogId, label) {
    const button = document.createElement("button"); button.type = "button"; button.className = "info-button";
    button.textContent = "i"; button.setAttribute("aria-label", message(label)); button.setAttribute("aria-haspopup", "dialog"); button.setAttribute("aria-controls", dialogId);
    button.onclick = () => find(dialogId).showModal(); parent.append(button);
}
for (const setting of document.querySelectorAll("[data-battery-help]")) {
    information(setting.querySelector("dt"), setting.dataset.batteryHelp, "How battery export protection works");
}
/** Use the ARIA tabs pattern with one tab stop, arrow keys and explicit panel ownership. */
for (const list of document.querySelectorAll('.contract-help [role="tablist"]')) {
    const tabs = [...list.querySelectorAll('[role="tab"]')];
    const select = (selected, focus = false) => {
        for (const tab of tabs) {
            const active = tab === selected; tab.setAttribute("aria-selected", String(active)); tab.tabIndex = active ? 0 : -1;
            find(tab.getAttribute("aria-controls")).hidden = !active;
        }
        if (focus) selected.focus();
    };
    for (const tab of tabs) {
        tab.onclick = () => select(tab);
        tab.onkeydown = (event) => {
            const current = tabs.indexOf(tab);
            const index = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : event.key === "ArrowRight" ? (current + 1) % tabs.length : event.key === "ArrowLeft" ? (current + tabs.length - 1) % tabs.length : null;
            if (index !== null) { event.preventDefault(); select(tabs[index], true); }
        };
    }
}
/** Keep the supplier's original start separate from the new price rule's start. */
function addPriceRuleDates(box, inputs, value, previous) {
    const dates = fieldGroup(box, "Effective dates");
    dates.classList.add("tariff-rule-dates");
    dates.previousElementSibling.classList.add("tariff-rule-dates");
    const contractStart = value.contract_start ?? (previous && dateValue(previous.contract_start));
    inputs.contract_start = dateField(dates, "Contract starts", contractStart ?? (value.effective_from ? localDate(value.effective_from) : localDate()), "Original start with this supplier. Keep it for changed terms within the same contract. Change it when switching supplier. Confirm the prefilled date for older rules.");
    inputs.contract_start.required = true;
    inputs.effective_from = dateField(dates, "Price rule starts", value.effective_from ?? (previous ? "" : localDate()), message("The whole rule starts at 00:00 in {0}, independently of the contract start. Leave existing timestamps unchanged to retain their original instant.", timezone));
    inputs.effective_from.required = true;
    const updateMinimum = () => { inputs.effective_from.min = inputs.contract_start.value; };
    inputs.contract_start.addEventListener("input", updateMinimum);
    inputs.effective_from.addEventListener("change", () => { if (inputs.effective_from.value) { sortPeriods(); changed(); } });
    updateMinimum();
}

/** Carry a previous rule's bonus only when a newly added price rule has no explicit terms. */
function attachBonusEditor(box, inputs, value, inherited) {
    const inheritedValue = inherited ? readBonus(inherited.inputs, false) : null;
    const bonus = value === undefined ? inheritedValue : value;
    const enabled = value === undefined ? Boolean(inherited?.enabled.checked) : Boolean(bonus && bonus.rate_formula !== "0");
    bonusEditors.set(inputs, addBonusEditor(box, inputs, bonus || {}, enabled));
}

/**
 * Append a dated draft editor from a server rule or the previous rule's formulas.
 * Undefined bonusValue inherits the previous bonus. Null explicitly disables it.
 * Original instants remain attached to date inputs until the user changes a date.
 * This mutates the editor and preview revision only. Saving validates on the server.
 */
function addPeriod(value = {}, bonusValue, previous = periods.at(-1)) {
    const inherited = previous && bonusEditors.get(previous);
    const source = value.effective_from ? value : previous ? {import_formula: previous.import_formula.value, export_formula: previous.export_formula.value} : value;
    const [box, inputs] = row(find("contract-periods"), periods, "Price rule");
    inputs.name = field(box, "Rule name (optional)", value.name, "Use up to 80 characters to recognize this rule in the list.");
    addPriceRuleDates(box, inputs, value, previous);
    const rates = fieldGroup(box, "Import and export");
    rates.classList.add("market-tariff-fields");
    rates.previousElementSibling.classList.add("market-tariff-fields"); information(rates.previousElementSibling, "price-rule-help", "Price rule example");
    inputs.import_formula = field(rates, "Import formula", source.import_formula ?? "market", "Total import cost per kWh, including applicable taxes and additions.");
    inputs.export_formula = field(rates, "Export formula", source.export_formula ?? "market", "Export income per kWh before this rule's optional bonus.");
    attachBonusEditor(box, inputs, bonusValue, inherited);
    refreshRows(periods, "Price rule"); changed();
}

const comparisonChoices = [
    ["greater_than", "Greater than"], ["greater_than_or_equal", "Greater than or equal to"],
    ["less_than", "Less than"], ["less_than_or_equal", "Less than or equal to"],
    ["equal", "Equal to"], ["not_equal", "Not equal to"],
];
/** Collect a comparison draft. The server alone validates and evaluates its arithmetic. */
function comparisonEditor(parent, value) {
    const enabled = document.createElement("input"), label = document.createElement("label");
    enabled.type = "checkbox"; enabled.checked = Boolean(value);
    label.append(enabled, document.createTextNode(message("Enable price condition"))); parent.append(label);
    const group = document.createElement("fieldset"); group.className = "settings-fields";
    const legend = document.createElement("legend"); legend.textContent = message("Price condition"); group.append(legend); parent.append(group);
    const expression = field(group, "Price expression", value?.expression ?? "market", "Arithmetic expression in EUR/kWh, using the same market formula syntax as prices.");
    const comparison = field(group, "Comparison", value?.operator ?? "greater_than", "Choose how the expression must compare with the threshold.", comparisonChoices.map(([key]) => key));
    for (const option of comparison.options) option.textContent = message(comparisonChoices.find(([key]) => key === option.value)[1]);
    const threshold = field(group, "Threshold (€/kWh)", value?.threshold ?? "0", "Exact decimal EUR/kWh boundary. Configuration precision is preserved. No tolerance is added.");
    threshold.type = "number"; threshold.step = "any";
    const preview = document.createElement("p"); preview.setAttribute("role", "status"); group.append(preview);
    const update = () => {
        group.hidden = !enabled.checked;
        for (const input of [expression, comparison, threshold]) input.disabled = !enabled.checked;
        preview.textContent = message("Bonus applies when {0} is {1} {2} €/kWh. The draft is validated automatically after typing.", expression.value || message("the expression"), comparison.selectedOptions[0].textContent.toLowerCase(), threshold.value || "0");
    };
    enabled.addEventListener("change", () => { update(); changed(); });
    for (const input of [expression, comparison, threshold]) input.addEventListener("input", update);
    update();
    return () => enabled.checked ? {expression: expression.value.trim(), operator: comparison.value, threshold: threshold.value.trim()} : null;
}

/** Twelve compact local ranges. Disabled months remain explicit null entries. */
function monthlyEditor(parent, schedule) {
    const details = document.createElement("details"); details.className = "monthly-window";
    const summary = document.createElement("summary"); summary.textContent = message("Monthly hours"); details.append(summary);
    const help = document.createElement("p"); help.textContent = message("Start is included, end is excluded. Unchecked months pay no bonus. Night windows continue into the following day, including the next month. The opening date selects the month. Both repeated autumn hours count. Missing spring hours do not exist."); details.append(help);
    const grid = document.createElement("div"); grid.className = "monthly-window-grid"; details.append(grid);
    const headings = document.createElement("div"); headings.className = "monthly-window-row";
    for (const title of ["Month", "Start", "End"]) { const heading = document.createElement("strong"); heading.textContent = message(title); headings.append(heading); } grid.append(headings);
    const months = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
    const rows = months.map((month, index) => {
        const row = document.createElement("div"); row.className = "monthly-window-row"; grid.append(row);
        const entry = schedule ? schedule[index] : {start_time: "06:00", end_time: "22:00"};
        const label = document.createElement("label"), enabled = document.createElement("input");
        const monthName = message(month);
        enabled.type = "checkbox"; enabled.checked = entry !== null; enabled.setAttribute("aria-label", message("{0} enabled", monthName));
        label.append(enabled, document.createTextNode(monthName)); row.append(label);
        const start = field(row, message("{0} start", monthName), entry?.start_time ?? "06:00", "");
        const end = field(row, message("{0} end", monthName), entry?.end_time ?? "22:00", "");
        for (const input of [start, end]) { input.parentElement.firstChild.remove(); input.placeholder = "HH:MM"; input.required = true; input.pattern = "[0-9]{2}:[0-9]{2}"; }
        const update = () => { start.disabled = end.disabled = !enabled.checked; };
        enabled.addEventListener("change", () => { update(); changed(); }); update();
        return {enabled, start, end};
    });
    parent.append(details);
    return {
        // Hidden ranges must not participate in native form validation.
        setActive: active => {
            details.hidden = !active;
            for (const {enabled, start, end} of rows) {
                enabled.disabled = !active;
                start.disabled = end.disabled = !active || !enabled.checked;
            }
        },
        read: () => rows.map(({enabled, start, end}) => enabled.checked ? {start_time: start.value, end_time: end.value} : null),
    };
}

/**
 * Append optional bonus controls for a period and return their inputs and toggle.
 * The bonus shares its period's dates. Rates use EUR/kWh and caps use exported kWh.
 * Preserve saved identity and opening evidence. Browser changes remain drafts until
 * the server validates and saves the contract. No allowance is reset here.
 */
function addBonusEditor(parent, period, value, isEnabled) {
    const section = document.createElement("section"); section.className = "bonus-settings";
    section.setAttribute("aria-label", message("Export bonus settings")); parent.append(section);
    const label = document.createElement("label"), enabled = document.createElement("input");
    enabled.type = "checkbox"; enabled.checked = isEnabled;
    label.append(enabled, document.createTextNode(message("Include export bonus"))); section.append(label);
    const box = document.createElement("fieldset"); box.className = "bonus-editor";
    const legend = document.createElement("legend"); legend.textContent = message("Export bonus"); box.append(legend); section.append(box);
    information(legend, "export-bonus-help", "Export bonus example");
    const explanation = document.createElement("p"); explanation.textContent = message("These settings apply only to the extra export bonus. The base export formula stays in Import and export above."); box.append(explanation);
    const inputs = {effective_from: period.effective_from, contract_start: period.contract_start};
    const identity = document.createElement("input"); identity.type = "hidden"; identity.value = value.rule_id || ""; identity.dataset.contractStart = period.contract_start.value; box.append(identity); inputs.rule_id = identity;
    const rates = document.createElement("div"); rates.className = "settings-fields"; box.append(rates);
    inputs.rate_formula = field(rates, "Extra export rate", value.rate_formula ?? "0", "Extra income per kWh. Set eligibility separately with Price condition.");
    inputs.cap_kwh = field(rates, "Annual export cap (kWh)", value.cap_kwh, "All exported kWh count towards this cap, including unpaid export. A new price rule does not reset used volume.");
    const protectionLabel = document.createElement("label"), protection = document.createElement("input");
    protection.type = "checkbox"; protection.checked = value.prevent_battery_export === true;
    protectionLabel.append(protection, document.createTextNode(message("Prevent battery export during paid window"))); box.append(protectionLabel);
    const protectionHelp = document.createElement("p"); protectionHelp.textContent = message("Allows planned battery self-consumption, but prevents battery discharge together with grid export during this window while bonus allowance remains. Once the allowance is used, battery export is allowed from the next planning interval. A renewed allowance activates protection again. Physical enforcement requires your own inverter or Home Assistant control."); box.append(protectionHelp);
    inputs.prevent_battery_export = protection;
    protection.addEventListener("change", changed);
    conditionEditors.set(inputs, comparisonEditor(box, value.price_condition));

    const zone = document.createElement("p"); zone.textContent = message("Timezone: {0}: Change it in Home Assistant installation settings.", timezone); box.append(zone);
    const contractDay = period.contract_start.value.slice(5);
    const savedDay = value.reset_month ? `${String(value.reset_month).padStart(2, "0")}-${String(value.reset_day).padStart(2, "0")}` : "01-01";
    const timing = document.createElement("div"); timing.className = "settings-fields"; box.append(timing);
    inputs.reset_basis = field(timing, "Annual reset", savedDay === "01-01" ? "calendar_year" : "contract_anniversary", "Calendar year starts on 1 January. Contract anniversary uses Contract starts, never this price rule's effective date.", ["calendar_year", "contract_anniversary"]);
    inputs.reset_basis.options[0].textContent = message("Calendar year (1 January)"); inputs.reset_basis.options[1].textContent = message("Contract anniversary");
    if (savedDay !== "01-01" && savedDay !== contractDay) {
        const existing = document.createElement("option"); existing.value = "existing"; existing.textContent = message("Existing reset ({0})", savedDay); inputs.reset_basis.append(existing); inputs.reset_basis.value = "existing";
    }
    inputs.reset_basis.dataset.savedDay = savedDay;
    inputs.window = field(timing, "Paid window", value.window ?? "always", "Always, fixed local hours, sunrise to sunset, or different clock hours per month.", ["always", "clock", "daylight", "monthly_schedule"]);
    inputs.start_time = field(timing, "Window start", value.start_time, "HH:MM, included. Required only for clock windows.");
    inputs.end_time = field(timing, "Window end", value.end_time, "HH:MM, excluded. Clock windows may cross midnight.");
    inputs.start_time.type = inputs.end_time.type = "time";
    const monthly = monthlyEditor(box, value.monthly_schedule); monthlyEditors.set(inputs, monthly);
    const location = attachDaylightLocation(box, inputs, value);
    const update = () => {
        monthly.setActive(inputs.window.value === "monthly_schedule");
        location.setActive(enabled.checked && inputs.window.value === "daylight");
        box.hidden = !enabled.checked; box.disabled = !enabled.checked;
        for (const key of ["start_time", "end_time"]) { inputs[key].disabled = inputs.window.value !== "clock"; inputs[key].parentElement.hidden = inputs[key].disabled; }
    };
    enabled.addEventListener("change", () => { update(); changed(); });
    inputs.window.addEventListener("change", update); update();
    return {inputs, enabled, box};
}

/** Attach the reusable place picker to the draft of this bonus rule. */
function attachDaylightLocation(parent, inputs, value) {
    const selector = createLocationSelector(parent, {
        initial: value.daylight_location, installation: installationPlace,
        search: async name => (await api('v1/locations/search?q=' + encodeURIComponent(name))).places,
        onChange: changed,
    });
    locationEditors.set(inputs, selector);
    return selector;
}

/** Keep the saved reset day until the user supplies a replacement policy. */
function readAnnualReset(inputs, value, validate) {
    const basis = value.reset_basis;
    let reset = "01-01";
    if (basis === "existing") reset = inputs.reset_basis.dataset.savedDay;
    else if (basis !== "calendar_year") reset = inputs.contract_start.value.slice(5);
    if (validate && !/^\d{2}-\d{2}$/.test(reset || "")) {
        throw new Error(message("Enter the original contract start before choosing its anniversary."));
    }
    return (reset || "01-01").split("-").map(Number);
}

/** Send only the window fields that belong to the selected strategy. */
function readBonusWindow(value, inputs) {
    if (value.window !== "clock") value.start_time = value.end_time = null;
    if (value.window === "monthly_schedule") value.monthly_schedule = monthlyEditors.get(inputs).read();
    if (value.window === "daylight") {
        const place = locationEditors.get(inputs).read();
        if (place) value.daylight_location = place;
    }
}

/** Capture the optional terms separately from the supplier's base tariff. */
function readBonus(inputs, validate = true) {
    const value = Object.fromEntries(Object.entries(inputs).map(([key, input]) => [key, input.value.trim()]));
    value.prevent_battery_export = inputs.prevent_battery_export.checked;
    value.price_condition = conditionEditors.get(inputs)();
    value.effective_from = dateValue(inputs.effective_from);
    value.timezone = timezone;
    if (!value.rule_id || inputs.rule_id.dataset.contractStart !== inputs.contract_start.value) delete value.rule_id;
    delete value.contract_start;
    [value.reset_month, value.reset_day] = readAnnualReset(inputs, value, validate);
    delete value.reset_basis;
    if (validate && !value.cap_kwh) throw new Error(message("Enter the bonus export cap."));
    value.cap_kwh = value.cap_kwh === "" && !validate ? undefined : Number(value.cap_kwh);
    readBonusWindow(value, inputs);
    return value;
}

/** Validate supplier and price dates before calculating any bonus payload. */
function validatePriceRuleDates() {
    for (const inputs of periods) {
        if (!dateValue(inputs.contract_start)) throw new Error(message("Enter Contract starts for every price rule."));
        if (!dateValue(inputs.effective_from)) throw new Error(message("Enter Price rule starts for every price rule."));
        if (inputs.effective_from.value < inputs.contract_start.value) {
            throw new Error(message("Price rule starts must be on or after Contract starts."));
        }
    }
}

/** End payment while retaining the prior bonus identity only within the same supplier contract. */
function zeroBonusAtRule(previous, period, previousContract) {
    const value = {
        ...previous, effective_from: dateValue(period.effective_from), rate_formula: "0",
        prevent_battery_export: false, price_condition: null, window: "always", start_time: null, end_time: null,
    };
    delete value.monthly_schedule;
    delete value.daylight_location;
    if (previousContract !== period.contract_start.value) delete value.rule_id;
    return value;
}

/** Keep an explicit zero-rate boundary after a previously enabled export bonus. */
function bonusDrafts() {
    const rules = [];
    let previous = null, previousContract = null;
    for (const period of periods) {
        const editor = bonusEditors.get(period);
        if (editor.enabled.checked) previous = readBonus(editor.inputs);
        else if (previous) previous = zeroBonusAtRule(previous, period, previousContract);
        if (previous) rules.push(previous);
        previousContract = period.contract_start.value;
    }
    return rules;
}

/** Collect the exact draft used by both preview and save. */
function payload() {
    validatePriceRuleDates();
    const bonuses = bonusDrafts();
    return {
        contract_id: contractId, market_area: find("market-area").value.trim().toUpperCase() || (!marketMode() ? installationPlace.country : ""),
        currency: draftCurrency(), expected_version: version,
        periods: periods.map((inputs, index) => ({name: inputs.name.value.trim(), contract_start: dateValue(inputs.contract_start), effective_from: dateValue(inputs.effective_from), effective_until: periods[index + 1] ? dateValue(periods[index + 1].effective_from) : null, import_formula: inputs.import_formula.value.trim(), export_formula: inputs.export_formula.value.trim()})),
        bonuses,
        tariff_script: selectedTariffScript(),
    };
}

function table(title, headings, rows) {
    const section = document.createElement("div"); section.className = "table-scroll";
    const grid = document.createElement("table"); const caption = document.createElement("caption"); caption.textContent = message(title); grid.append(caption);
    const header = document.createElement("tr");
    for (const heading of headings) { const cell = document.createElement("th"); cell.textContent = message(heading); header.append(cell); }
    const head = document.createElement("thead"); head.append(header); grid.append(head);
    const body = document.createElement("tbody");
    for (const values of rows) { const line = document.createElement("tr"); for (const value of values) { const cell = document.createElement("td"); cell.textContent = value; line.append(cell); } body.append(line); }
    grid.append(body); section.append(grid); return section;
}

/** Match a sample to its exact recorded rule instant, including a retained non-midnight time. */
function bonusPreviewForStart(result, start) {
    const samples = result.bonus_preview || [];
    if (!samples.length) return undefined;
    const instant = Date.parse(start.includes("T") ? start : localInstant(start));
    return samples.find(bonus => Date.parse(bonus.effective_from) === instant);
}

/** Render the server's import, base export and optional extra bonus prices together. */
function renderRulePreview(samples, bonus, index, enabled) {
    const headings = ["Spot", "Import cost", "Base export"];
    if (enabled) headings.push("Extra bonus");
    const rows = samples.map(item => {
        const amounts = [money(item.market), money(item.buy_price), money(item.sell_price)];
        if (enabled) amounts.push(money(bonus?.samples.find(sample => sample.market === item.market)?.extra_rate));
        return amounts;
    });
    const block = table(message("Price rule {0}: EUR/kWh", index + 1), headings, rows);
    block.classList.add("rule-preview", "price-preview");
    block.dataset.periodIndex = String(index);
    block.hidden = index !== selectedPeriod;
    find("contract-preview").append(block);
}

/** Explain whether an annual draft has measured, pending or unavailable volume evidence. */
function draftBudgetDescription(budget, historyPending) {
    if (!budget.issue) {
        return message("Measured export: {0} kWh: Remaining: {1} kWh: Measured through: {2}: Future exports are not included.", budget.used_kwh.toFixed(2), budget.remaining_kwh.toFixed(2), when(budget.measured_at));
    }
    if (historyPending) return message("Reading Home Assistant history for all configured export meters…");
    return message("Measured budget unavailable: {0}. Complete history or a confirmed starting volume is required after saving.", message(optionLabel(budget.issue)));
}

/** Keep draft volume advice with the rule that owns the bonus boundary. */
function renderDraftBudget(budget, bonusStart, historyPending) {
    const index = periods.findIndex(inputs => dateValue(inputs.effective_from) === bonusStart);
    const note = document.createElement("p");
    note.className = "rule-preview bonus-preview draft-budget-preview";
    note.dataset.periodIndex = String(index);
    note.hidden = !editing || index !== selectedPeriod;
    note.textContent = message("Draft annual budget: Current period since {0}: Maximum: {1} kWh: {2}", when(budget.period_start), budget.cap_kwh, draftBudgetDescription(budget, historyPending));
    find("contract-preview").append(note);
}

/** Paint only server-evaluated evidence for the current draft. */
function renderContractPreview(result, proposed) {
    document.querySelectorAll(".rule-preview").forEach(element => element.remove());
    result.preview.forEach((samples, index) => {
        const enabled = bonusEditors.get(periods[index]).enabled.checked;
        const bonus = bonusPreviewForStart(result, proposed.periods[index].effective_from);
        renderRulePreview(samples, bonus, index, enabled);
    });
    (result.bonus_budget_preview || []).forEach((budget, index) => {
        renderDraftBudget(budget, proposed.bonuses[index].effective_from, result.bonus_history_pending);
    });
}

/** Only the latest request for the current draft may publish preview results. */
async function preview() {
    clearTimeout(previewTimer);
    if (busy || loading) return;
    find("preview-contract").hidden = true;
    const requestRevision = revision;
    const requestGeneration = ++previewGeneration;
    const ownsPreview = () => requestRevision === revision && requestGeneration === previewGeneration;
    try {
        const proposed = payload();
        const result = await api("v1/contracts/preview", "POST", proposed, AbortSignal.timeout(PREVIEW_TIMEOUT_MS));
        if (!ownsPreview()) return;
        renderContractPreview(result, proposed);
        previewed = revision;
        find("save-contract").disabled = false;
        say(saveState.dirty ? "Rates validated. Check the examples, then Save contract." : "Saved rates validated.");
        if (result.bonus_history_pending) previewTimer = setTimeout(preview, BONUS_HISTORY_REFRESH_MS);
    } catch (error) {
        if (!ownsPreview()) return;
        showPreviewFailure(error);
    }
}

/** Report a failed check and allow an explicit retry of temporary failures. */
function showPreviewFailure(error) {
    previewed = -1;
    find("save-contract").disabled = true;
    const timedOut = error.name === "TimeoutError";
    const retryable = timedOut || error instanceof TypeError || error.cause >= 500;
    find("preview-contract").hidden = !retryable;
    const reason = timedOut ? message("The rate check timed out") : error.message;
    say(message("{0}. Changes remain unsaved.", reason.replace(/\.$/, "")));
}

/** Append one text-only label/value fact to saved contract or budget evidence. */
function contractFact(parent, label, value) {
    const item = document.createElement("div"), title = document.createElement("dt"), detail = document.createElement("dd");
    title.textContent = message(label); detail.textContent = value; item.append(title, detail); parent.append(item);
}

const budgetDrafts = new Map();
let budgetReadVersion = 0, budgetConfirmationPending = false, budgetTimer = null;

/** A failed confirmation reloads evidence without overwriting a newer budget read's status. */
async function refreshConfirmedBudget(error = null) {
    const nextVersion = budgetReadVersion + 1;
    const refreshed = await budgets();
    if (budgetReadVersion !== nextVersion) return;
    const status = find("budget-status");
    if (error !== null) {
        status.textContent = refreshed ? message(error.message) : message("{0}. {1}", message(error.message), status.textContent);
    } else if (!refreshed) {
        status.textContent = message("Opening volume saved. {0}", status.textContent);
    }
}

/** Bind the opening control to the exact reference returned by this budget read. */
function addBudgetConfirmation(panel, budget, contractVersion, refresh) {
    const anchor = budget.confirmation;
    const used = field(panel, "Export before reference (kWh)", "", message("Enter only export from {0} until {1}. Export after this reference is already measured by Home Assistant statistics.sum.", when(budget.period_start), when(budget.statistics.reference_at)));
    used.type = "number"; used.min = "0"; used.step = "any";
    used.setAttribute("form", "bonus-budget-actions");
    const draftKey = JSON.stringify({rule_id: budget.rule_id, ...anchor});
    used.value = budgetDrafts.get(draftKey) ?? "";
    used.oninput = () => budgetDrafts.set(draftKey, used.value);
    const confirm = document.createElement("button"); confirm.type = "button"; confirm.textContent = message("Confirm opening volume");
    confirm.setAttribute("form", "bonus-budget-actions");
    confirm.onclick = async () => {
        if (budgetConfirmationPending) return;
        if (!used.value.trim() || !used.validity.valid) {
            find("budget-status").textContent = message("Enter a nonnegative confirmed used volume.");
            used.focus();
            return;
        }
        confirm.disabled = true;
        budgetConfirmationPending = true;
        ++budgetReadVersion;
        refresh.disabled = true;
        try {
            await api("v1/contracts/budgets", "POST", {rule_id: budget.rule_id, used_kwh: Number(used.value), contract_version: contractVersion, ...anchor});
            budgetDrafts.delete(draftKey);
            panel.remove();
            budgetConfirmationPending = false;
            void refreshNotifications(undefined, true);
            await refreshConfirmedBudget();
        } catch (error) {
            budgetConfirmationPending = false;
            await refreshConfirmedBudget(error);
            confirm.disabled = false;
        }
    };
    panel.append(confirm);
}

const OPENING_ORIGINS = {
    home_assistant_history: message("Automatically derived from Home Assistant history"),
    manual_confirmation: message("Manually confirmed"),
    unknown: message("Origin unknown"),
};

/** Show the fixed opening facts recorded for this reset period. */
function appendOpeningFacts(facts, budget) {
    const opening = budget.opening;
    if (!opening) return;
    contractFact(facts, "Export before reference", opening.used_kwh == null ? message("Confirmation required") : `${money(opening.used_kwh)} kWh`);
    contractFact(facts, "Opening as of", when(opening.measured_at));
    contractFact(facts, "Opening origin", OPENING_ORIGINS[opening.source] || OPENING_ORIGINS.unknown);
    contractFact(facts, "Export since opening", `${money(budget.export_since_opening_kwh)} kWh`);
}

/** Explain the original measurement and show its optional recorded provenance. */
function appendOpeningMethod(details, budget) {
    const opening = budget.opening;
    if (!opening) return;
    const explanation = document.createElement("p");
    explanation.textContent = message(budget.statistics ? "Annual export uses Home Assistant long-term statistics.sum. The reference endpoint is {0}. Only export before that endpoint needs manual confirmation when the period boundary is missing. Physical meter resets do not reset statistics.sum." : "Historical opening evidence is retained with its original calculation basis.", budget.statistics ? when(budget.statistics.reference_at) : "");
    const calculation = document.createElement("p");
    calculation.hidden = budget.used_kwh == null;
    calculation.textContent = message("Total used = opening {0} + measured export since opening {1} = {2} kWh.", money(opening.used_kwh), money(budget.export_since_opening_kwh), money(budget.used_kwh));
    details.append(explanation, calculation);
    if (opening.recorded_at) {
        const recorded = document.createElement("p");
        recorded.textContent = message("Origin recorded: {0}", when(opening.recorded_at));
        details.append(recorded);
    }
    if (opening.history_digest) {
        const digest = document.createElement("p");
        digest.textContent = message("History digest: {0}", opening.history_digest);
        digest.className = "evidence-reference";
        details.append(digest);
    }
}

/** Present the authoritative statistics series and its latest verified endpoint. */
function appendStatisticsFacts(facts, statistics) {
    if (!statistics) return;
    for (const series of statistics.series) {
        contractFact(facts, series.statistic_id, message("Reference sum: {0} kWh: Latest sum: {1} kWh", money(series.reference_sum), money(series.latest_sum)));
    }
    contractFact(facts, "Statistics measured through", when(statistics.latest_at));
}

/** List physical meter readings alongside any matching opening readings. */
function appendBudgetMeters(details, budget) {
    for (const meter of budget.meters || []) {
        const item = document.createElement("p");
        const before = budget.opening?.meters?.find(value => value.entity_id === meter.entity_id);
        item.textContent = message("{0}: {1} kWh at {2}{3}", meter.entity_id, money(meter.meter_kwh), when(meter.measured_at), before ? message(": Opening meter {0} kWh", money(before.meter_kwh)) : "");
        details.append(item);
    }
}

/** Render original opening evidence separately from the current budget totals. */
function appendBudgetOpening(panel, budget) {
    const details = document.createElement("details"), summary = document.createElement("summary");
    summary.textContent = message("Opening evidence and grid export meters");
    const openingFacts = document.createElement("dl");
    openingFacts.className = "settings-summary";
    appendOpeningFacts(openingFacts, budget);
    details.append(summary, openingFacts);
    appendOpeningMethod(details, budget);
    appendStatisticsFacts(openingFacts, budget.statistics);
    appendBudgetMeters(details, budget);

    const initialization = document.createElement("details"), initializationTitle = document.createElement("summary"), initializationText = document.createElement("p");
    initializationTitle.textContent = message("How is the starting value set?");
    initializationText.textContent = message("For every export meter, the annual boundary sum is subtracted from the latest completed Home Assistant statistics sum. When the boundary is missing, enter only the total exported between the annual period start and the displayed reference endpoint. The measured sum difference after that reference is added automatically. Enter zero only if that missing period had no export. Each annual period gets its own reference.");
    initialization.append(initializationTitle, initializationText);
    panel.append(initialization, details);
}

/** Show confirmation guidance only when this budget is unavailable. */
function appendBudgetIssue(panel, budget, contractVersion, refresh) {
    if (!budget.issue) return;
    const issue = document.createElement("p");
    issue.setAttribute("role", "status");
    const guidance = budget.confirmation ? message("Enter the export before the validated reference below. Export after that reference is already measured.") : message("Opening confirmation needs a validated history reference first. Check the selected grid export meters and Home Assistant statistics for missing hours or corrected readings. Other contract settings remain editable. Refresh reads the latest result and does not repair statistics.");
    issue.textContent = message("Budget unavailable: {0}. {1}", message(optionLabel(budget.issue)), guidance);
    panel.append(issue);
    if (budget.confirmation) addBudgetConfirmation(panel, budget, contractVersion, refresh);
}

/** Display only genuinely measured progress against a positive allowance. */
function appendUsageMeter(panel, budget) {
    if (budget.used_kwh == null || !(budget.cap_kwh > 0)) return;
    const meter = document.createElement("meter");
    meter.min = 0;
    meter.max = budget.cap_kwh;
    meter.value = Math.min(budget.used_kwh, budget.cap_kwh);
    meter.setAttribute("aria-label", message("Export counted towards annual cap"));
    panel.append(meter);
}

/** Render one active budget without owning its refresh lifecycle. */
function renderBudgetPanel(budget, contractVersion, refresh) {
    const panel = document.createElement("div"), facts = document.createElement("dl");
    facts.className = "settings-summary";
    const period = document.createElement("p"); period.className = "budget-period";
    period.textContent = message("Current annual period: {0}", budget.period_start ? dateLabel(budget.period_start) : message("Unavailable"));
    const remaining = document.createElement("p"); remaining.className = "budget-remaining";
    const amount = document.createElement("strong"), unit = document.createElement("small");
    amount.textContent = money(budget.remaining_kwh);
    unit.textContent = message(" kWh remaining this annual period");
    remaining.append(amount, unit);
    panel.append(period, remaining);
    appendUsageMeter(panel, budget);
    contractFact(facts, "Counter since", budget.period_start ? when(budget.period_start) : message("Unavailable"));
    contractFact(facts, "Annual cap", `${money(budget.cap_kwh)} kWh`);
    contractFact(facts, "Used export", budget.used_kwh == null ? message("Unavailable") : `${money(budget.used_kwh)} kWh`);
    contractFact(facts, "Measured through", budget.measured_at ? when(budget.measured_at) : message("Unavailable"));
    panel.append(facts);
    appendBudgetOpening(panel, budget);
    appendBudgetIssue(panel, budget, contractVersion, refresh);
    return panel;
}

/** Give pending history precedence over ordinary or manual refresh advice. */
function budgetReadMessage(active, refreshed) {
    if (!active.length) return message("No active saved bonus. Save a price rule with a bonus to establish its budget automatically.");
    if (!refreshed) return message("Measured export volumes are independent of proposed plans.");
    if (active.some(budget => budget.issue)) {
        return message("Budget refreshed. History or opening evidence still needs attention below. Refresh reads the latest result. Home Assistant history is requested automatically.");
    }
    return message("Budget refreshed. Measured export volumes are independent of proposed plans.");
}

/** Render only active saved budgets. Opening actions run on explicit user clicks. */
function renderActiveBudgets(result, refresh, refreshed) {
    find("contract-budget").hidden = false;
    const panels = find("bonus-budgets");
    panels.replaceChildren();
    const active = result.budgets.filter(budget => budget.active);
    find("budget-status").textContent = budgetReadMessage(active, refreshed);
    if (!active.length) {
        const inactive = document.createElement("p");
        inactive.className = "settings-tag";
        inactive.textContent = message("Inactive");
        panels.append(inactive);
    }
    for (const budget of active) {
        panels.append(renderBudgetPanel(budget, result.contract_version, refresh));
    }
}

/** Follow pending saved-rule history, preserving drafts and reporting read success for confirmation recovery. */
async function budgets(refreshed = false) {
    clearTimeout(budgetTimer);
    if (budgetConfirmationPending) return false;
    const readVersion = ++budgetReadVersion;
    const refresh = find("refresh-budget");
    refresh.disabled = true;
    find("budget-status").textContent = message("Reading the latest bonus budget...");
    try {
        const result = await api("v1/contracts/budgets");
        if (readVersion !== budgetReadVersion) return false;
        renderActiveBudgets(result, refresh, refreshed);
        if (result.history_pending) {
            find("budget-status").textContent = message("Reading Home Assistant history for the saved bonus. The budget updates automatically when it arrives.");
            budgetTimer = setTimeout(() => budgets(), BONUS_HISTORY_REFRESH_MS);
        }
        return true;
    } catch (error) {
        if (readVersion === budgetReadVersion) {
            find("budget-status").textContent = message("Budget refresh failed: {0}. Your unsaved edits are retained. Try Refresh budget again.", message(error.message));
        }
        return false;
    } finally {
        if (readVersion === budgetReadVersion && !budgetConfirmationPending) refresh.disabled = false;
    }
}

/** Bind saved rules to the current installation before rebuilding the editor. */
function prepareContractEditor(result, setup) {
    const options = setup.market_area_options || [], automatic = setup.market_area_hint;
    bindContractLocation(result, setup, options);
    if (!result.contract_id) throw new Error(message("The app contract identity is unavailable. Reload before editing."));
    haCurrency = result.home_assistant_currency || null;
    marketCurrency = result.market_currency || "EUR";
    contractId = result.contract_id;
    version = result.version;
    find("contract-periods").before(find("tariff-source-settings"));
    periods.length = 0;
    for (const id of ["contract-identity", "contract-periods"]) find(id).replaceChildren();
    renderMarketArea(result.market_area, options, automatic);
    summarizeMarketArea(result.market_area, options, automatic);
    find("contract-timezone").textContent = timezone;
}

/** Show the saved or detected market area, or explain when none is available. */
function summarizeMarketArea(saved, options, automatic) {
    find("contract-market-area").textContent = options.length
        ? saved || automatic || message("Choose market area")
        : message("Unavailable");
}

/** Bind the required Home Assistant calendar and check the saved market identity. */
function bindContractLocation(result, setup, options) {
    timezone = setup.catalogue?.data?.timezone;
    installationPlace = {country: setup.catalogue?.data?.country};
    if (!timezone) throw new Error(message("Connect Home Assistant before editing contract dates: its installation timezone is required."));
    useHomeAssistantTimezone(timezone);
    if (!installationPlace.country && !options.length) validateMarketArea(result.market_area, options);
    if (!result.tariff_script && options.length) validateMarketArea(result.market_area, options);
}

/** Reject an absent market area or a saved area from another country. */
function validateMarketArea(saved, options) {
    if (!options.length) {
        const error = new Error(message("No market areas are available because the Home Assistant country is missing. Set it in Home Assistant general settings, then reload this page."));
        error.code = "home_assistant_country_missing";
        throw error;
    }
    if (saved && !options.includes(saved)) {
        throw new Error(message("Saved market area {0} does not belong to the Home Assistant country. Check the installation location and contact your grid operator before changing the contract.", saved));
    }
}

/** Expose a selector only when the installation has more than one eligible area. */
function renderMarketArea(saved, options, automatic) {
    const target = find("contract-identity");
    if (!options.length && installationPlace.country) {
        const area = document.createElement("input");
        area.type = "hidden";
        area.id = "market-area";
        target.append(area);
        return;
    }
    if (automatic) {
        const area = document.createElement("input");
        area.type = "hidden";
        area.id = "market-area";
        area.value = automatic;
        const info = document.createElement("p");
        info.textContent = message("Market area: {0}: Determined automatically from Home Assistant.", automatic);
        target.append(area, info);
        return;
    }
    const area = field(target, "Market area", saved || "", "Choose the market area for this connection. Check your grid operator or energy supplier, contract, invoice or customer portal if unsure. Only market areas belonging to the Home Assistant country are offered. Source coverage is checked separately.", ["", ...options]);
    area.id = "market-area";
    area.options[0].textContent = message("Choose market area");
    area.required = true;
}

/** Include recorded bonus boundaries after the earliest covered price rule. */
function joinSavedBoundaries(savedPeriods, savedBonuses) {
    const first = savedPeriods[0]?.effective_from;
    const bonusStarts = savedBonuses
        .map(rule => rule.effective_from)
        .filter(start => Date.parse(start) >= Date.parse(first));
    const starts = [...new Set([...savedPeriods.map(rule => rule.effective_from), ...bonusStarts])];
    starts.sort((left, right) => Date.parse(left) - Date.parse(right));
    return starts.map(start => {
        const applicable = savedPeriods.filter(rule => Date.parse(rule.effective_from) <= Date.parse(start)).at(-1);
        const contractStart = applicable?.contract_start || (first ? localDate(first) : localDate());
        return {...applicable, contract_start: contractStart, effective_from: start};
    });
}

/** Populate the dated editors while keeping original bonus and tariff instants. */
function renderSavedRules(result) {
    const savedBonuses = result.bonuses || [];
    const joined = joinSavedBoundaries(result.periods || [], savedBonuses);
    for (const period of joined) {
        const bonus = savedBonuses
            .filter(rule => Date.parse(rule.effective_from) <= Date.parse(period.effective_from))
            .sort((left, right) => Date.parse(left.effective_from) - Date.parse(right.effective_from))
            .at(-1);
        addPeriod(period, bonus || null);
    }
    if (!joined.length) addPeriod();
    showSavedRules({...result, periods: joined});
}

/** Load and cancel restore saved rules without writing or authorizing a draft. */
async function load() {
    loading = true;
    clearTimeout(previewTimer);
    try {
        const result = await api("v1/contracts");
        if (result.issue) throw new Error(message("Recover stored contract evidence before editing: {0}", result.issue));
        prepareContractEditor(result, await api("v1/setup"));
        renderSavedRules(result);
        find("contract-editor").hidden = false;
        find("contract-connect").hidden = true;
        find("contract-status").hidden = true;
        changed();
        say(version ? "Saved contract loaded. Preview changes before saving." : "Enter your contract rates and market area. No supplier settings are assumed.");
        saveState.loaded(Boolean(version));
        editing = !version;
        selectedPeriod = Math.max(0, periods.findIndex(inputs => inputs.effective_from.closest("details").dataset.savedStart === activeStarts["Price rule"]));
        selectPeriod(selectedPeriod);
        loading = false;
        previewTimer = setTimeout(preview, AUTO_PREVIEW_DELAY_MS);
        await budgets();
    } catch (error) {
        if (error?.code === "home_assistant_country_missing") {
            const status = find("contract-status");
            status.hidden = false;
            status.replaceChildren();
            status.append(
                document.createTextNode(message("No market areas are available because the Home Assistant country is missing. Set it in Home Assistant general settings, then reload this page.")),
                document.createTextNode(" "),
            );
            const link = document.createElement("a");
            link.href = "https://my.home-assistant.io/redirect/general/";
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = message("Open Home Assistant general settings");
            status.append(link);
            saveState.update(message("No market areas are available because the Home Assistant country is missing. Set it in Home Assistant general settings, then reload this page."));
        } else {
            say(error.message);
        }
    } finally {
        loading = false;
    }
}

find("contract-connect").onsubmit = (event) => { event.preventDefault(); token = find("contract-token").value; find("contract-token").value = ""; load(); };
/** Block changes to saved rule selection while draft work is unsettled. */
function priceRuleEditPending() {
    return busy || saveState.busy || saveState.dirty;
}

find("add-period").onclick = () => {
    if (priceRuleEditPending()) { say("Save or cancel your changes before adding a price rule."); return; }
    const previous = periods[selectedPeriod]; addPeriod({}, undefined, previous); editing = true; selectPeriod(periods.length - 1); syncEditor();
};
find("price-rule-select").onchange = event => {
    if (busy || saveState.dirty) { event.target.value = String(selectedPeriod); say("Save or cancel your changes before selecting another rule."); return; }
    editing = false; selectPeriod(Number(event.target.value));
};
find("edit-period").onclick = () => { editing = true; syncEditor(); };
/** Recheck the same saved rule before changing it after a confirmation. */
function sameSavedRule(source, openingVersion) {
    return !priceRuleEditPending() && version === openingVersion && periods[selectedPeriod] === source;
}

/** Draft a copy of the selected rule after explicit consent. */
async function duplicatePriceRule() {
    const menu = find("contract-more");
    menu.open = false;
    const source = periods[selectedPeriod];
    if (!source || priceRuleEditPending()) return;

    const openingVersion = version;
    const sourceDate = source.effective_from.value;
    const latestStart = periods.at(-1).effective_from.value;
    const start = `${Number(latestStart.slice(0, 4)) + 1}-01-01`;
    const confirmed = await confirmAction({
        title: "Duplicate price rule?",
        message: message("Copy the price rule from {0}, including its formulas and any export bonus settings. The copy starts on {1}. You can change the date and terms before saving the contract.", dateLabel(sourceDate), dateLabel(start)),
        confirmLabel: "Create copy",
        returnFocus: menu.querySelector("summary"),
        destructive: false,
    });
    if (!confirmed || !sameSavedRule(source, openingVersion)) return;

    addPeriod({
        effective_from: start,
        name: source.name.value,
        import_formula: source.import_formula.value,
        export_formula: source.export_formula.value,
    }, undefined, source);
    editing = true;
    selectedPeriod = periods.length - 1;
    sortPeriods();
    periods[selectedPeriod].effective_from.focus();
}

find("duplicate-period").onclick = duplicatePriceRule;
find("delete-period").onclick = async () => {
    find("contract-more").open = false;
    if (priceRuleEditPending()) { say("Save or cancel your changes before deleting a rule."); return; }
    if (periods.length <= 1) { say("Keep at least one price rule. Edit it or add a replacement first."); return; }
    const selected = periods[selectedPeriod];
    const openingVersion = version;
    if (!await confirmAction({title: message("Delete price rule?"), message: message("Price rule starting {0} will be removed.\n\nThe preceding rule extends until the next rule. Deleting the first rule removes coverage before the next rule. Save contract applies this change. Original plans remain unchanged.", selected.effective_from.value), confirmLabel: message("Delete price rule"), returnFocus: find("contract-more").querySelector("summary")})) return;
    if (!sameSavedRule(selected, openingVersion) || periods.length <= 1) return;
    removeRule(periods, selected, "Price rule"); editing = true; syncEditor();
};
find("preview-contract").onclick = preview;
find("reload-contract").onclick = async () => { await saveState.refresh(load, {discard: true}); syncEditor(); };
find("refresh-budget").onclick = () => budgets(true);
find("bonus-budget-actions").onsubmit = event => event.preventDefault();
find("contract-editor").onsubmit = async (event) => {
    event.preventDefault();
    if (busy || previewed !== revision || !scriptSelectionReady()) return;
    busy = true;
    // The save attempt owns feedback once it starts.
    previewGeneration += 1;
    saveState.begin(); syncEditor();
    const savedRevision = revision;
    try {
        const result = await api("v1/contracts", "PUT", payload()); version = result.version;
        clearTimeout(previewTimer);
        void refreshNotifications(undefined, true);
        if (revision === savedRevision) { previewed = -1; showSavedRules(result); editing = false; saveState.loaded(); selectPeriod(selectedPeriod); say("Contract saved. New planning and affected cost evaluations use this revision. Original plans are preserved."); }
        else say("Previous draft saved. Your newer edits remain unsaved. Preview them before saving.");
        await budgets();
    } catch (error) {
        if (error.message === message("Test the selected Home Assistant script before saving")) clearScriptTest();
        say(message("{0}. Your edits are retained.", error.message.replace(/\.$/, "")));
    }
    finally { busy = false; saveState.end(); syncEditor(); if (revision !== savedRevision) previewTimer = setTimeout(preview, AUTO_PREVIEW_DELAY_MS); }
};

try {
    const response = await sessionResponse(base);
    const session = response.ok ? await response.json() : null;
    if (session?.ingress || session?.authenticated) await load();
    else say("Connect with the app administration token.");
} catch (error) { say(error.message); }

/** Keep selection out of the persisted draft and show only the selected rule and its examples. */
function selectPeriod(index) {
    selectedPeriod = index;
    find("price-rule-select").replaceChildren();
    [...periods.keys()].reverse().forEach(periodIndex => {
        const inputs = periods[periodIndex], details = inputs.effective_from.closest("details");
        const option = document.createElement("option"); option.value = String(periodIndex); option.textContent = details.querySelector("summary").textContent; find("price-rule-select").append(option);
        details.hidden = periodIndex !== index; details.open = true;
    });
    find("price-rule-select").value = String(index);
    const nameLabel = periods[index]?.name.parentElement, sourceSettings = find("tariff-source-settings");
    if (nameLabel && nameLabel.nextElementSibling !== sourceSettings) nameLabel.after(sourceSettings);
    for (const block of document.querySelectorAll(".rule-preview")) block.hidden = Number(block.dataset.periodIndex) !== index;
    syncEditor();
}
/** Keep tariff fields and contract identity on the same input lock. */
function syncEditorFields(readOnly) {
    for (const inputs of periods) {
        inputs.effective_from.closest("details").querySelector("fieldset").disabled = readOnly;
    }
    find("contract-identity").querySelectorAll("input,select").forEach(input => { input.disabled = readOnly; });
}

/** Gate explicit editing without changing values or SaveBar's confirmed baseline. */
function syncEditor() {
    const locked = busy || saveState.busy || !saveState.ready;
    syncEditorFields(locked || !editing);
    syncTariffSource(locked);
    find("contract-editor").classList.toggle("settings-readonly", !editing);
    find("contract-periods").hidden = !editing;

    find("contract-summary").hidden = editing;
    find("contract-example-links").hidden = editing || Boolean(savedTariffScript);
    find("contract-terms-state").textContent = message(editing ? "Draft terms" : "Saved terms");
    for (const block of document.querySelectorAll(".draft-budget-preview")) {
        block.hidden = !editing || Number(block.dataset.periodIndex) !== selectedPeriod;
    }
    renderContractSummary();
    syncEditorActions(locked);
}

/** Keep saved rule actions and editing controls mutually exclusive. */
function syncEditorActions(locked) {
    for (const id of ["save-contract", "reload-contract"]) find(id).hidden = !editing;
    for (const id of ["edit-period", "add-period", "contract-more"]) find(id).hidden = editing;
    for (const id of ["edit-period", "add-period"]) find(id).disabled = locked;
    find("price-rule-select").disabled = locked || editing;
    for (const id of ["duplicate-period", "delete-period"]) find(id).disabled = locked;
    saveState.update();
}

find("reload-contract").textContent = message("Cancel");

/** Delete a draft rule directly because read-only fieldsets cannot dispatch button clicks. */
function removeRule(collection, inputs, title) {
    find("contract-periods").before(find("tariff-source-settings"));
    collection.splice(collection.indexOf(inputs), 1); inputs.effective_from.closest("details").remove(); changed(); refreshRows(collection, title); selectPeriod(Math.min(selectedPeriod, collection.length - 1));
}

/** Maintain chronological coverage after date edits and retain the selected rule and input focus. */
function sortPeriods() {
    const selected = periods[selectedPeriod], focused = document.activeElement;
    const instant = inputs => {
        const value = dateValue(inputs.effective_from);
        if (!value) return Infinity;
        try { return Date.parse(value.includes("T") ? value : localInstant(value)); }
        catch { return Infinity; }
    };
    periods.sort((left, right) => instant(left) - instant(right));
    for (const inputs of periods) find("contract-periods").append(inputs.effective_from.closest("details"));
    refreshRows(periods, "Price rule"); selectPeriod(periods.indexOf(selected));
    if (focused?.isConnected) focused.focus({preventScroll:true});
}

/** Present the saved optional export terms in the same order as the editor. */
function appendBonusTerms(summary, bonus) {
    const condition = conditionEditors.get(bonus)();
    const comparison = comparisonChoices.find(([key]) => key === condition?.operator)?.[1];
    const facts = [
        ["Extra rate", bonus.rate_formula.value],
        ["Price condition", condition ? message("{0}: {1} {2}", condition.expression, message(comparison), condition.threshold) : message("None")],
        ["Paid window", bonus.window.value === "clock" ? `${bonus.start_time.value}–${bonus.end_time.value}` : message(optionLabel(bonus.window.value))],
        ["Annual cap", bonus.cap_kwh.value ? `${money(Number(bonus.cap_kwh.value))} kWh` : message("Not configured")],
        ["Annual reset", bonus.reset_basis.selectedOptions[0].textContent],
        ["Battery export during paid window", message(bonus.prevent_battery_export.checked ? "Prevented in planning" : "Allowed")],
    ];
    if (bonus.window.value === "daylight") {
        facts.splice(3, 0, ["Reference location", locationLabel(locationEditors.get(bonus).read())]);
    }
    for (const [label, value] of facts) contractFact(summary, label, value);
}

/** Present saved terms as the approved key/value summary, never as disabled form controls. */
function renderContractSummary() {
    const inputs = periods[selectedPeriod], summary = find("contract-summary");
    summary.replaceChildren();
    if (!inputs) return;
    const editor = bonusEditors.get(inputs);
    if (inputs.name.value.trim()) contractFact(summary, "Rule name", inputs.name.value.trim());
    for (const [label, value] of savedContractFacts(inputs, editor)) contractFact(summary, label, value);
    if (!savedTariffScript && editor.enabled.checked) appendBonusTerms(summary, editor.inputs);
    const selectedEnd = periods[selectedPeriod + 1]?.effective_from.value;
    find("selected-rule-until").textContent = selectedEnd ? message("Until {0}", dateLabel(selectedEnd)) : message("No end date");
}

/** Show the source and only the tariff terms relevant to it. */
function savedContractFacts(inputs, editor) {
    return [
        ["Tariff source", savedTariffScript ? tariffScripts.find(script => script.entity_id === savedTariffScript)?.name || savedTariffScript : message("OEP price sources")],
        ["Contract starts", dateLabel(inputs.contract_start.value)],
        ["Rule starts", inputs.effective_from.value ? dateLabel(inputs.effective_from.value) : message("Not set")],
        ...(!savedTariffScript ? [
            ["Import formula", inputs.import_formula.value],
            ["Export formula", inputs.export_formula.value],
            ["Export bonus", message(editor.enabled.checked ? "Included" : "Off")],
        ] : []),
    ];
}

/** Restore the persisted source before the SaveBar snapshots its baseline. */
function loadTariffSource(result) {
    savedTariffScript = result.tariff_script || null;
    savedCurrency = result.currency || null;
    tariffScripts = result.tariff_scripts || [];
    find("tariff-source").value = savedTariffScript ? "script" : "market";
    const choices = tariffScripts.map(({name, entity_id: entityId}) => new Option(name, entityId));
    if (savedTariffScript && !tariffScripts.some(script => script.entity_id === savedTariffScript)) {
        choices.push(new Option(savedTariffScript, savedTariffScript));
    }
    find("tariff-script").replaceChildren(new Option(message("Select a script"), ""), ...choices);
    find("tariff-script").value = savedTariffScript || "";
    clearScriptTest();
}

/** Display the currency used for this source and explain a market-feed fallback. */
function syncTariffCurrency(scriptMode) {
    const currency = editing ? draftCurrency() : savedCurrency;
    find("tariff-currency").textContent = currency || message("Currency unavailable");
    find("tariff-currency-unavailable").hidden = Boolean(haCurrency);
    find("tariff-currency-preference").hidden = scriptMode || !haCurrency || currency === haCurrency;
    find("tariff-currency-preference").textContent = haCurrency && currency
        ? message("Home Assistant uses {0}. Your market price source uses {1}.", haCurrency, currency) : "";
}

/** Keep source editing and preview aligned with the existing contract edit session. */
function syncTariffSource(locked = busy || saveState.busy) {
    const scriptMode = !marketMode();
    syncTariffCurrency(scriptMode);
    const marketArea = find("market-area");
    const showMarketArea = !scriptMode && marketArea.type !== "hidden";
    find("contract-identity").hidden = !editing || !showMarketArea;
    marketArea.required = showMarketArea;
    find("contract-editor").classList.toggle("uses-script-tariffs", scriptMode);
    find("tariff-source-settings").hidden = !editing;
    find("tariff-source").disabled = locked || !editing;
    find("tariff-script").disabled = locked || !editing || !scriptMode;
    find("tariff-script-settings").hidden = !scriptMode;
    find("test-tariff-script").disabled = !canTestScript(locked);
    find("script-rate-preview").hidden = !scriptMode;
    find("market-rate-preview").hidden = scriptMode;
}

/** Discard old test status when the source or script selection changes. */
function clearScriptTest() {
    scriptTest?.abort();
    scriptTest = null;
    clearTimeout(scriptProofTimer);
    testedTariffScript = null;
    const status = find("script-rate-status");
    status.textContent = message("Test the selected script to preview its import and export rates.");
    status.removeAttribute("data-state");
    find("script-rate-table").replaceChildren();
}

/** Show compact times at the installation timezone, adding the date when it changes. */
function scriptSlotLabel(row, firstDay) {
    const startDay = dateLabel(row.start), endDay = dateLabel(row.end);
    const startFormat = startDay === firstDay ? {timeStyle: "short"} : {};
    const endFormat = endDay === startDay ? {timeStyle: "short"} : {};
    return when(row.start, startFormat) + "\u2013" + when(row.end, endFormat);
}

/** Render the accepted rates and retire the test when its server proof expires. */
function showTestedScript(entityId, result) {
    const status = find("script-rate-status");
    const expires = Date.parse(result.valid_until);
    if (!(Date.now() < expires)) throw new Error(message("Test the selected script to preview its import and export rates."));
    testedTariffScript = {entity: entityId, expires};
    scriptProofTimer = setTimeout(() => {
        clearScriptTest();
        saveState.update();
    }, expires - Date.now());
    status.textContent = result.available_until
        ? message("Rates available until {0}.", when(result.available_until))
        : message("All requested rates received.");
    const firstDay = dateLabel(result.prices[0].start);
    find("script-rate-table").replaceChildren(table(
        message("{0} ({1}/kWh)", firstDay, haCurrency),
        ["Time slot", "Import", "Export"],
        result.prices.map(row => [scriptSlotLabel(row, firstDay), money(row.import), money(row.export)]),
    ));
}

/** A test requires a selected script, known currency and an idle editor. */
function canTestScript(locked) {
    return !locked && editing && Boolean(haCurrency && selectedTariffScript()) && scriptTest === null;
}

/** Poll until rates are accepted, or reject with the correlated script error. */
async function requestScriptTest(entityId, signal) {
    const {request_id: requestId} = await api("v1/contracts/script-test", "POST", {
        entity_id: entityId, currency: haCurrency, expected_version: version,
    }, signal);
    let result;
    do {
        await new Promise(resolve => setTimeout(resolve, TARIFF_SCRIPT_TEST_POLL_MS));
        result = await api("v1/contracts/script-test/" + encodeURIComponent(requestId), "GET", undefined, signal);
    } while (result.pending);
    if (result.error) throw new Error(result.error);
    return result;
}

/** Follow a single peer test. A later selection never receives this test's prices. */
async function testTariffScript() {
    if (!canTestScript(busy || saveState.busy)) return;
    const entityId = selectedTariffScript();
    clearScriptTest();
    const controller = new AbortController();
    scriptTest = controller;
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(TARIFF_SCRIPT_TEST_TIMEOUT_MS)]);
    const status = find("script-rate-status");
    status.textContent = message("Waiting for Home Assistant script rates.");
    syncTariffSource();
    try {
        const result = await requestScriptTest(entityId, signal);
        if (scriptTest !== controller) return;
        showTestedScript(entityId, result);
    } catch (error) {
        if (scriptTest !== controller) return;
        status.dataset.state = "error";
        status.textContent = error.name === "TimeoutError" ? message("The Home Assistant script test timed out.") : error.message;
    } finally {
        if (scriptTest === controller) {
            scriptTest = null;
            syncTariffSource();
            saveState.update();
        }
    }
}

for (const id of ["tariff-source", "tariff-script"]) find(id).addEventListener("change", () => {
    if (id === "tariff-source" && !marketMode()) {
        try { bonusDrafts(); }
        catch (error) {
            find("tariff-source").value = "market";
            say(error.message);
            return;
        }
    }
    clearScriptTest();
    syncTariffSource();
    changed();
});
find("test-tariff-script").onclick = testTariffScript;

find("show-price-examples").onclick = () => find("price-rule-help").showModal();
find("show-bonus-examples").onclick = () => find("export-bonus-help").showModal();

window.addEventListener("pagehide", () => { clearTimeout(budgetTimer); clearTimeout(previewTimer); clearTimeout(scriptProofTimer); });
