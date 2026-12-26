import {onBrowserSignOut} from "./browser-session-events.js";
import {message} from "./app-language.js";
import {applianceApi, readApplianceEvidence, followedDevices} from "./appliance-data.js";
import {confirmAction} from "./confirmation.js";
import {when, localInstant, optionLabel, useHomeAssistantTimezone} from "./display.js";
import {profileMetrics} from "./appliance-profile.js";
import {bindSettingsActions} from "./settings-actions.js";
import {identity} from "./identity.js";
import {pollApplianceEvidence} from "./appliance-evidence.js";
bindSettingsActions();
/** Task UI uses the existing authenticated app boundary. Physical execution remains in HA. */
const find = (id) => document.getElementById(id);
const CONNECTED = message("Connected: A schedule never proves physical execution.");
const EVIDENCE_UNAVAILABLE = message("Learning evidence refresh unavailable. Retained evidence is shown.");
let token = "", current;
onBrowserSignOut(() => { token = ""; });
let evidenceRefreshing = false;
let pollVersion = 0;
const taskViews = new WeakMap();
const api = (path, body, method) => applianceApi(token, path, body, method);
const readEvidence = () => readApplianceEvidence(token);
function node(tag, text) { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; }
function rememberEvidence(data, sources, session) {
    useHomeAssistantTimezone(session.timezone);
    current = {...data, devices: followedDevices(data, sources)};
}

/** Reconcile the current task projection without replacing a user's scheduling form. */
function refreshRetainedEvidence([data, sources, session], version) {
    rememberEvidence(data, sources, session);
    const devices = new Map(current.devices.map(device => [device.entity_id, device]));
    const options = new Map(sources.options.map(source => [source.entity_id, source]));
    for (const card of document.querySelectorAll("[data-appliance-entity]")) {
        const entityId = card.dataset.applianceEntity;
        const source = options.get(entityId);
        if (source) card.querySelector("h2").textContent = source.name;
        taskViews.get(card)(devices.get(entityId), version);
    }
    if (find("status").textContent === EVIDENCE_UNAVAILABLE) find("status").textContent = message(data.issue || "") || CONNECTED;
}

/** Ignore both outcomes of a poll once a newer evidence snapshot owns the page. */
async function refreshEvidence() {
    if (!current || evidenceRefreshing || document.hidden) return;
    evidenceRefreshing = true;
    const version = ++pollVersion;
    const previous = current;
    try {
        const evidence = await readEvidence().catch(() => null);
        if (current !== previous) return;
        if (evidence === null) {
            find("status").textContent = EVIDENCE_UNAVAILABLE;
            return;
        }
        refreshRetainedEvidence(evidence, version);
    } catch { find("status").textContent = EVIDENCE_UNAVAILABLE; }
    finally { evidenceRefreshing = false; }
}
pollApplianceEvidence(refreshEvidence);
/** Confirm cancellation against the task represented by this card. */
function cancelPlanningButton(option, task) {
    const cancel = node("button", message("Cancel planning")); cancel.type = "button"; cancel.className = "secondary";
    cancel.onclick = () => confirmCancellation(cancel, option, task);
    return cancel;
}

async function confirmCancellation(cancel, option, task) {
    if (cancel.disabled) return;
    const name = option.name || option.entity_id;
    const confirmed = await confirmAction({title: message("Cancel appliance planning?"), message: message("{0} will no longer be scheduled for this request.\n\nThis does not stop the physical appliance or report that its cycle has completed. Home Assistant and the appliance remain responsible for physical control.", name), confirmLabel: message("Cancel planning")});
    if (!confirmed) return;
    if (!cancel.isConnected) {
        find("status").textContent = message("{0}: Information was refreshed while confirmation was open. Review the current task, then choose Cancel planning again if needed.", name);
        return;
    }
    if (!cancel.disabled) await cancelConfirmedTask(cancel, {name, entityId: option.entity_id, taskId: task.id});
}

/** Keep an uncertain response separate from a confirmed state transition. */
async function cancelConfirmedTask(cancel, {name, entityId, taskId}) {
    cancel.disabled = true;
    try {
        await api("v1/appliances/cancel", {entity_id: entityId, task_id: taskId});
        await load();
    } catch {
        find("status").textContent = message("{0}: Cancellation could not be confirmed. Choose Refresh task evidence to check the current task before trying again. Physical control remains with Home Assistant.", name);
    } finally { if (cancel.isConnected) cancel.disabled = false; }
}

/** Keep the same request and readiness time when retrying an unchanged draft. */
function readinessRequest(previous, entityId, deadline, program) {
    if (previous?.deadline === deadline && (previous?.program || "") === program) return previous;
    return {
        entity_id: entityId,
        request_id: identity(),
        ready_at: new Date().toISOString(),
        deadline,
        ...(program ? {program} : {}),
    };
}

/** Keep admission and the status of an acknowledged write with the existing form. */
function readinessSubmission(entityId, deadline, program, submit) {
    let device, attempt, acknowledged, pending = false, observedVersion = 0;
    function update(currentDevice, version = observedVersion) {
        device = currentDevice;
        observedVersion = version;
        if (!pending && attempt && confirmsReadiness(device?.task, attempt, acknowledged, version)) {
            attempt = null;
            acknowledged = null;
        }
        submit.disabled = pending || acknowledged || !device?.shiftable ||
            !device?.profile || hasActiveTask(device.task);
    }
    async function send(event) {
        event.preventDefault();
        if (submit.disabled) return;
        const previousTaskId = device?.task?.id;
        pending = true;
        update(device);
        try {
            attempt = readinessRequest(attempt, entityId, localInstant(deadline.value), program.value);
            await api("v1/appliances/tasks", attempt);
            acknowledged = {previousTaskId, throughPoll: pollVersion};
            await load();
        } catch (error) {
            find("status").textContent = message(error.message);
        } finally {
            pending = false;
            update(device);
        }
    }
    return {update, send};
}

/** A different task only supersedes the write when it was read after acknowledgement. */
function confirmsReadiness(task, attempt, acknowledged, version) {
    if (task?.request_id === attempt.request_id) return true;
    return Boolean(task?.id && acknowledged && version > acknowledged.throughPoll &&
        task.id !== acknowledged.previousTaskId);
}

/** Submit an explicitly ready appliance while preserving its in-page draft. */
function scheduleForm(entityId, device) {
    const form = node("form");
    const deadline = node("input");
    const deadlineLabel = node("label", message("Finish before (Home Assistant time)"));
    deadline.type = "datetime-local";
    deadline.required = true;
    deadlineLabel.append(deadline);
    form.append(deadlineLabel);
    const program = node("select"), programLabel = node("label", message("Cycle profile"));
    if (device?.additional_profile) {
        for (const [value, label, profile] of [
            ["", "Detect after start", null],
            ["default", "Default profile", device.profile],
            ["additional", "Additional profile", device.additional_profile],
        ]) {
            const choice = node("option", profile ? message("{0} ({1} min)", message(label), profileMetrics(profile).minutes) : message(label));
            choice.value = value;
            program.append(choice);
        }
        programLabel.append(program);
        form.append(programLabel);
    }
    const submit = node("button", message("Appliance is ready"));
    form.append(submit);
    const submission = readinessSubmission(entityId, deadline, program, submit);
    form.onsubmit = submission.send;
    return {form, update: submission.update};
}

/** Show the current planning and execution state for this task. */
function appendTaskStatus(card, task) {
    const status = task ? optionLabel(task.status) : "None";
    const translated = message(status);
    const label = task && translated === status ? task.status.replaceAll("_", " ") : translated === status ? status : translated;
    card.append(node("p", message("Task: {0}.", label)));
    if (task) {
        card.append(node("p", message("Finish before: {0}: Planned start: {1}.", when(task.deadline), task.scheduled_start ? when(task.scheduled_start) : message("Not scheduled"))));
        if (task.attempt) card.append(node("p", message("Execution: {0}: Start request expires: {1}.", message(optionLabel(task.attempt.status)), when(task.attempt.expires_at))));
    }
}

/** Keep the task's measured and reported execution events in their received order. */
function appendExecutionEvidence(card, events) {
    if (!events?.length) return;
    const details = node("details");
    const list = node("ol");
    details.append(node("summary", message("Execution evidence")));
    for (const event of events) {
        list.append(node("li", message("{0}: {1}: Attempt: {2}", when(event.at), message(optionLabel(event.event)), event.attempt_id)));
    }
    details.append(list);
    card.append(details);
}

function hasActiveTask(task) {
    return Boolean(task && !["completed", "cancelled"].includes(task.status));
}

/** Refresh task status, cancellation ownership and evidence without destroying the draft. */
function attachTaskView(card, option, scheduling) {
    const status = node("div"), actions = node("div"), evidence = node("div");
    let previousTask, cancelId;
    card.append(status, scheduling.form, actions, evidence);
    taskViews.set(card, (device, version) => {
        const task = device?.task;
        scheduling.update(device, version);
        const snapshot = JSON.stringify(task ?? null);
        if (snapshot === previousTask) return;
        previousTask = snapshot;
        status.replaceChildren();
        appendTaskStatus(status, task);
        const availableCancel = hasActiveTask(task) ? task.id : null;
        if (availableCancel !== cancelId) {
            cancelId = availableCancel;
            actions.replaceChildren();
            if (availableCancel) actions.append(cancelPlanningButton(option, task));
        }
        const expanded = evidence.querySelector("details")?.open;
        evidence.replaceChildren();
        appendExecutionEvidence(evidence, task?.events);
        if (expanded && task?.events?.length) evidence.querySelector("details").open = true;
    });
}

/** Render one selected appliance and its scheduling controls. */
function applianceCard(option, device) {
    const card = node("section"); card.className = "chart-card"; card.dataset.applianceEntity = option.entity_id; card.append(node("h2", option.name));
    const metrics = device?.profile && profileMetrics(device.profile);
    card.append(node("p", metrics ? message("Average cycle: {0} kWh, {1} minutes.", metrics.energyKwh.toFixed(2), metrics.minutes) : message("Waiting for a completed measured cycle.")));
    const insights = node("a", message("View cycle insights"));
    const destination = new URL("appliance-cycles", new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href));
    destination.hash = new URLSearchParams({entity: device.entity_id}).toString();
    if (new URL(location.href).searchParams.get("embedded") === "1") destination.searchParams.set("embedded", "1");
    insights.href = destination.href; card.append(insights);
    attachTaskView(card, option, scheduleForm(option.entity_id, device));
    taskViews.get(card)(device);
    return card;
}

/**
 * Show selected cycle appliances, excluding persisted charging and thermal meters.
 * Read failures leave existing evidence visible and report status.
 */
async function load() {
    try {
        const [data, sources, session] = await readEvidence();
        rememberEvidence(data, sources, session);
        find("connect").hidden = true; find("status").textContent = message(data.issue || "") || CONNECTED; find("appliance-list").replaceChildren();
        const permitted = current.devices.filter(device => device.shiftable);
        find("appliance-empty").hidden = Boolean(permitted.length);
        for (const option of sources.options.filter((item) => permitted.some(device => device.entity_id === item.entity_id))) {
            const device = current.devices.find((item) => item.entity_id === option.entity_id);
            find("appliance-list").append(applianceCard(option, device));
        }
    } catch { find("status").textContent = message("Appliance information could not be loaded. Check the connection and try Refresh."); }
}
find("refresh").onclick = load;
find("connect").onsubmit = (event) => { event.preventDefault(); token = find("token").value; load(); };
find("connect").querySelector("button").disabled = false;
api("setup/session").then(session => { if (session.ingress || session.authenticated) load(); }).catch(() => { find("status").textContent = message("Session information could not be loaded. Refresh this page and try again."); });
