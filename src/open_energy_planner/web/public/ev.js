/** Complete charging requests share one app-owned lifecycle with native HA controls. */
import {onBrowserSignOut} from "./browser-session-events.js";
import {message} from "./app-language.js";
import {observeEvents} from "./events.js";
import {when, percentage, percentageInput, inputNumber, localInstant, localDateTime, useHomeAssistantTimezone} from "./display.js";
import {bindSettingsActions} from "./settings-actions.js";
import {confirmAction} from "./confirmation.js";
import {identity} from "./identity.js";
import {appendSocEvidence, renderChargingSessions, socLabel} from "./ev-session-evidence.js";
bindSettingsActions();
const base = document.querySelector('meta[name="oep-api-base"]').content;
const find = id => document.getElementById(id);
const drafts = new Map();
const historyPages = new Set();
const activeReads = new Set();
const EV_READ_TIMEOUT_MILLISECONDS = 30000;
const READ_FAILURE = "Charging evidence could not be read. Check the connection and try Refresh.";
const WRITE_UNCERTAIN = "Charging request outcome could not be confirmed. Your edits are retained. Refresh charging evidence before retrying.";
const validationMessages = new Map([
    "Charging request belongs to a different vehicle", "Invalid charging request fields",
    "Charging request ID was already used", "Charging departure must be in the next thirty days",
    "Charging departure must be after this request's readiness",
    "Choose distinct repeat weekdays between zero and six", "Only a planned charging request can be edited",
    "Charging request changed. Refresh before saving", "Charging request no longer exists",
    "This vehicle already has a planned charging request", "Charging request changed. Refresh before cancelling",
    "Invalid EV physical quantity", "Unknown vehicle",
].map(text => [text, text]));
const preparationMessages = new Map([
    ["Choose at least one repeat weekday.", "Choose at least one repeat weekday."],
    ["invalid-date-time", "Choose a valid date and time."],
    ["nonexistent-local-time", "This time does not exist in the Home Assistant installation timezone."],
]);
/** Only explicit app-owned messages may enter visible request diagnostics. */
class EVRequestError extends Error {
    constructor(publicMessage) { super(); this.publicMessage = publicMessage; }
}
/** Keep arbitrary transport and preparation exception values outside the page. */
function requestMessage(error) { return message(error instanceof EVRequestError ? error.publicMessage : READ_FAILURE); }
/** Cancel superseded read bodies without cancelling a potentially durable write. */
function abortReads() { for (const controller of activeReads) controller.abort(); }
const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
let generation = 0, token = "", current = null, busy = false, loading = null;
let statusPending = false, statusReading = false;
onBrowserSignOut(() => {
    token = ""; current = null; statusPending = false; generation += 1; abortReads();
});
const planningStatusMessages = {
    waiting: "Saved. Waiting for planning.",
    calculating: "Calculating a new plan.",
    applied: "Included in the new plan.",
    unavailable: "Planning status could not be refreshed.",
};
/** Admit only the established HTTP diagnostics and consume the response body. */
async function requestPayload(path, options) {
    const response = await fetch(base + path, {
        headers: {Authorization: `Bearer ${token}`, "Content-Type": "application/json"},
        redirect: "error", cache: "no-store", ...options,
    });
    if (response.status === 401) throw new EVRequestError("The installation token was rejected.");
    if (response.ok) return response.json();
    const writing = options.method === "POST";
    if (writing && [400, 409].includes(response.status)) {
        const canonical = validationMessages.get(await response.text());
        if (canonical) throw new EVRequestError(canonical);
    } else await response.body?.cancel();
    throw new EVRequestError(writing ? WRITE_UNCERTAIN : READ_FAILURE);
}
/** Keep the deadline and cancellation ownership until the evidence body has settled. */
async function readEvidence(path) {
    const controller = new AbortController();
    activeReads.add(controller);
    const deadline = setTimeout(() => controller.abort(), EV_READ_TIMEOUT_MILLISECONDS);
    try {
        const data = await requestPayload(path, {method: "GET", signal: controller.signal});
        controller.signal.throwIfAborted();
        return data;
    } finally {
        clearTimeout(deadline);
        activeReads.delete(controller);
    }
}
/** A potentially durable write has no evidence-read signal or automatic retry. */
async function api(path, body) {
    try {
        return await (body
            ? requestPayload(path, {method: "POST", body: JSON.stringify(body)})
            : readEvidence(path));
    } catch (error) {
        if (error instanceof EVRequestError) throw error;
        throw new EVRequestError(body ? WRITE_UNCERTAIN : READ_FAILURE);
    }
}
/** Provider names and diagnostics remain text. */
function node(tag, text) { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; }
/** Keep operational actions keyboard accessible. */
function button(label, action, secondary = false) {
    const control = node("button", label); control.type = "button"; if (secondary) control.className = "secondary"; control.onclick = action; return control;
}
/** Repetition is explicit and independent of vehicle defaults. */
function repeatText(days) { return days.length ? message("Repeats: {0}", days.map(day => message(weekdays[day])).join(", ")) : message("Does not repeat"); }
/** Render the state accepted for the current browser generation. */
function renderSessions() {
    renderChargingSessions(find("sessions"), current);
}
/** Open one complete draft with a stable retry identity. */
function edit(vehicle) {
    const request = vehicle.charging_request, departure = request?.departure || vehicle.default_departure;
    drafts.set(vehicle.id, {id: request?.id || identity(), version: request?.version, target: request?.target_soc ?? vehicle.target_soc, departure, local: localDateTime(departure), repeat: Boolean(request?.repeat_weekdays.length), days: [...(request?.repeat_weekdays || weekdays.map((_day, index) => index))]});
    renderControls();
}
/** Keep durable acceptance separate from optional follow-up reads. */
async function mutate(path, body, status, afterSave) {
    if (busy) return; busy = true; generation += 1; abortReads(); find("refresh-evidence").disabled = true;
    setRequestControlsDisabled(true);
    let accepted = false;
    const confirmation = message(path.endsWith("/cancel") ? "Charging request cancelled." : "Charging request saved. A plan does not confirm physical charging.");
    try {
        const result = await api(path, body); accepted = true; afterSave();
        find("request-history").replaceChildren(node("p", message("Refreshing charging request history."))); find("more-history").hidden = true;
        current = result; useHomeAssistantTimezone(current.timezone); renderSessions(); renderControls();
        await load(true);
        if (path.endsWith("/cancel")) find("status").textContent = confirmation;
    } catch (error) {
        if (accepted) {
            find("status").textContent = message("{0} Refresh charging evidence to reload the latest status and history.", confirmation);
            find("request-history").replaceChildren(node("p", message("Charging request history is unavailable. Refresh charging evidence to reload it."))); find("more-history").hidden = true;
        }
        else status.textContent = requestMessage(error);
    } finally {
        find("ev-language-wait").hidden = true;
        busy = false; find("refresh-evidence").disabled = Boolean(loading); setRequestControlsDisabled(false);
        refreshRequestStatuses();
    }
}
/** Submit all overrides together without changing configuration defaults. */
function requestForm(card, vehicle, draft) {
    const form = node("form"); form.className = "ev-request-form";
    const targetLabel = node("label", message("Target state of charge (%)")), target = node("input");
    target.type = "number"; target.min = 0; target.max = 100; target.step = "any"; target.required = true;
    if (typeof draft.target === "string") target.value = draft.target; else percentageInput(target, draft.target);
    target.oninput = () => { draft.target = target.value; }; targetLabel.append(target);
    const dateLabel = node("label", message("Ready by")), date = node("input"); date.type = "datetime-local"; date.required = true; date.value = draft.local; date.oninput = () => { draft.local = date.value; }; dateLabel.append(date);
    const repeatLabel = node("label"), repeat = node("input"); repeat.type = "checkbox"; repeat.checked = draft.repeat; repeatLabel.append(repeat, node("span", message("Repeat on selected weekdays")));
    const choices = node("fieldset"); choices.className = "ev-request-weekdays"; choices.hidden = !draft.repeat; choices.append(node("legend", message("Repeat weekdays")));
    weekdays.forEach((day, index) => {
        const label = node("label"), check = node("input"); check.type = "checkbox"; check.checked = draft.days.includes(index);
        check.onchange = () => { draft.days = check.checked ? [...draft.days, index].sort() : draft.days.filter(selected => selected !== index); }; label.append(check, node("span", message(day))); choices.append(label);
    });
    repeat.onchange = () => { draft.repeat = repeat.checked; choices.hidden = !repeat.checked; };
    const status = node("p"); status.setAttribute("role", "status");
    const actions = node("div"); actions.className = "ev-request-actions";
    const save = node("button", message(draft.version ? "Save changes" : "Plan charging request")); save.type = "submit";
    actions.append(save, button(message("Cancel changes"), () => { drafts.delete(vehicle.id); renderControls(); }, true));
    form.append(targetLabel, dateLabel, repeatLabel, choices, node("p", message("These values apply to this charging request. Vehicle defaults remain unchanged.")), actions, status);
    form.onsubmit = event => {
        event.preventDefault();
        try {
            if (draft.repeat && !draft.days.length) throw new Error("Choose at least one repeat weekday.");
            const body = {request_id: draft.id, vehicle_id: vehicle.id, target_soc: inputNumber(target), departure: date.value === localDateTime(draft.departure) ? draft.departure : localInstant(date.value), repeat_weekdays: draft.repeat ? draft.days : []};
            if (draft.version) body.expected_version = draft.version;
            mutate("v1/ev/requests", body, status, () => drafts.delete(vehicle.id));
        } catch (error) { status.textContent = message(preparationMessages.get(error?.code || error?.message) || "Charging request could not be prepared. Check target, departure and repeat weekdays."); }
    };
    card.append(form);
}
/** Cancel the exact saved identity only after explicit consent. */
async function cancel(vehicle, status) {
    if (busy) return;
    const request = vehicle.charging_request;
    if (await confirmAction({title: message("Cancel charging request?"), message: message("{0}: Cancel charging to {1} by {2}{3}? The request remains in history.", vehicle.name, percentage(request.target_soc), when(request.departure), request.repeat_weekdays.length ? message(" and stop its repeating schedule") : ""), confirmLabel: message("Cancel charging request")}))
        await mutate("v1/ev/cancel", {vehicle_id: vehicle.id, request_id: request.id, expected_version: request.version}, status, () => {});
}
/** Show a coherent request card instead of per-field Apply and Reset actions. */
function renderControls() {
    const host = find("vehicle-controls");
    host.replaceChildren();
    for (const vehicle of current.vehicles) host.append(requestCard(vehicle));
    if (!current.vehicles.length) host.append(node("p", message("Add vehicles in Appliances settings before planning a charging request.")));
    if (busy) setRequestControlsDisabled(true);
}

/** Render one stable vehicle identity and its saved or draft request. */
function requestCard(vehicle) {
    const card = node("article"); card.className = "chart-card"; card.dataset.vehicle = vehicle.id;
    card.append(node("h3", vehicle.name), node("p", socLabel(vehicle)));
    appendSocEvidence(card, vehicle);
    const draft = drafts.get(vehicle.id);
    if (draft) requestForm(card, vehicle, draft);
    else if (vehicle.charging_request) appendSavedRequest(card, vehicle);
    else card.append(node("p", message("No planned charging request.")), button(message("Plan charging request"), () => edit(vehicle)));
    return card;
}

/** Keep network actions deferred until an explicit button interaction. */
function appendSavedRequest(card, vehicle) {
    const request = vehicle.charging_request;
    const status = node("p"); status.setAttribute("role", "status");
    const actions = node("div"); actions.className = "ev-request-actions";
    actions.append(button(message("Edit charging request"), () => edit(vehicle), true), button(message("Cancel charging request"), () => cancel(vehicle, status), true));
    const planning = node("p", planningStatusLabel(request));
    planning.className = "ev-request-planning-status";
    planning.setAttribute("role", "status");
    card.append(node("p", message("Planned charging request: Target: {0}: Ready by: {1}", percentage(request.target_soc), when(request.departure))), planning, node("p", repeatText(request.repeat_weekdays)), actions, status);
}

/** Translate the lifecycle of the saved version independently of charging telemetry. */
function planningStatusLabel(request) {
    return message(planningStatusMessages[request.planning_status] || planningStatusMessages.waiting);
}

/** Update matching versions or mark status unavailable after a failed read. */
function showRequestStatuses(vehicles) {
    const byId = new Map((vehicles || []).map(vehicle => [vehicle.id, vehicle.charging_request]));
    const cards = find("vehicle-controls").children;
    for (const card of cards) {
        const saved = current.vehicles.find(vehicle => vehicle.id === card.dataset.vehicle)?.charging_request;
        const refreshed = byId.get(card.dataset.vehicle);
        if (!saved || (vehicles && saved.version !== refreshed?.version)) continue;
        saved.planning_status = refreshed?.planning_status ?? "unavailable";
        const status = card.querySelector(".ev-request-planning-status");
        const label = planningStatusLabel(saved);
        if (status && status.textContent !== label) status.textContent = label;
    }
}

/** Coalesce planning events and discard results overtaken by a manual read or write. */
async function refreshRequestStatuses() {
    if (!statusPending || statusReading || busy || loading) return;
    statusPending = false;
    if (!current?.vehicles.some(vehicle => vehicle.charging_request)) return;
    const requested = generation;
    statusReading = true;
    try {
        const data = await api("v1/ev");
        if (requested === generation) showRequestStatuses(data.vehicles);
    } catch {
        if (requested === generation) showRequestStatuses(null);
    } finally { statusReading = false; refreshRequestStatuses(); }
}

observeEvents(batch => {
    if (batch.reset || batch.events?.some(({topic, value}) =>
        (topic === "activity" && value.kind === "planning") ||
        (topic === "health" && value.owner === "planning")
    )) {
        statusPending = true;
        refreshRequestStatuses();
    }
});

/** Freeze request controls while a potentially durable write is unsettled. */
function setRequestControlsDisabled(disabled) {
    find("vehicle-controls").querySelectorAll("input, button").forEach(control => { control.disabled = disabled; });
}
/** Bind history to its state generation and request each cursor only once. */
async function loadHistory(cursor = null, requested = generation) {
    const key = cursor || "";
    if (requested !== generation || historyPages.has(key)) return;
    historyPages.add(key); find("more-history").disabled = true;
    try {
        await readHistoryPage(cursor, requested);
    } catch (error) {
        if (requested !== generation) return;
        historyPages.delete(key); throw error;
    } finally { if (requested === generation) find("more-history").disabled = false; }
}
/** Publish the fetched page only while its evidence generation still owns the view. */
async function readHistoryPage(cursor, requested) {
    const query = cursor ? "?cursor=" + encodeURIComponent(cursor) : "";
    const result = await api("v1/ev/requests" + query);
    if (requested === generation) showHistoryPage(result, cursor, requested);
}
/** Append only the selected evidence cohort and keep the next cursor bound to it. */
function showHistoryPage(result, cursor, requested) {
    const host = find("request-history"), more = find("more-history");
    if (!cursor) host.replaceChildren();
    for (const request of result.requests) {
        const status = message(request.status.replace(/^./, letter => letter.toUpperCase()));
        host.append(node("p", message("{0}: {1}: Target: {2}: Ready by: {3}: {4}", request.vehicle_name, status, percentage(request.target_soc), when(request.departure), repeatText(request.repeat_weekdays))));
    }
    if (!cursor && !result.requests.length) host.append(node("p", message("No charging requests yet.")));
    more.hidden = !result.next_cursor;
    more.onclick = () => loadHistory(result.next_cursor, requested).catch(error => {
        if (requested === generation) find("status").textContent = requestMessage(error);
    });
}

/** Read one owned state and history cohort after its predecessor has settled. */
async function readCohort(previous, requested) {
    if (previous) await previous.promise.catch(() => {});
    if (requested !== generation) return;
    const data = await api("v1/ev");
    if (requested !== generation) return;
    current = data; useHomeAssistantTimezone(current.timezone); find("connect").hidden = true;
    find("status").textContent = message(current.issue || "Connected. Recognized arrivals use the saved charging target and departure automatically.");
    renderSessions();
    renderControls();
    await loadHistory(null, requested);
}

/** Share manual refreshes and settle cancelled predecessors before reading a new evidence cohort. */
function load(replace = false) {
    if (loading && !replace) return loading.promise;
    const previous = loading, requested = ++generation, owner = {};
    abortReads(); historyPages.clear(); loading = owner; find("refresh-evidence").disabled = true;
    owner.promise = readCohort(previous, requested).catch(error => { if (requested === generation) throw error; }).finally(() => {
        if (loading === owner) { loading = null; find("refresh-evidence").disabled = busy; }
        refreshRequestStatuses();
    });
    return owner.promise;
}
find("refresh-evidence").onclick = () => { if (!busy) load().catch(error => { find("status").textContent = requestMessage(error); }); };
find("connect").onsubmit = event => { event.preventDefault(); token = find("token").value; load(true).catch(error => { find("status").textContent = requestMessage(error); }); };
let allowDraftUnload = false;
window.addEventListener("beforeunload", event => {
    if (busy || (drafts.size && !allowDraftUnload)) { event.preventDefault(); event.returnValue = ""; }
});
document.addEventListener("oep-before-navigation", async event => {
    if (busy) {
        event.preventDefault();
        find("ev-language-wait").hidden = false;
        return;
    }
    if (!drafts.size) return;
    event.preventDefault();
    const accepted = await confirmAction({
        title: message("Discard charging request changes?"),
        message: message("The charging request changes have not been saved. Leave this page and discard them?"),
        confirmLabel: message("Discard changes"),
    });
    if (!accepted) return;
    allowDraftUnload = true;
    try {
        if (event.detail.navigate() !== false) drafts.clear();
    } finally { allowDraftUnload = false; }
});
api("setup/session").then(session => { useHomeAssistantTimezone(session.timezone); if (session.ingress || session.authenticated) return load(); }).catch(error => { if (!current) find("status").textContent = requestMessage(error); });
