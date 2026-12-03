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
const CONNECTED = "Connected: A schedule never proves physical execution.";
const EVIDENCE_UNAVAILABLE = "Learning evidence refresh unavailable. Retained evidence is shown.";
let token = "", current;
let evidenceRefreshing = false;
const api = (path, body, method) => applianceApi(token, path, body, method);
const readEvidence = () => readApplianceEvidence(token);
function node(tag, text) { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; }
function rememberEvidence(data, sources, session) {
    useHomeAssistantTimezone(session.timezone);
    current = {...data, devices: followedDevices(data, sources)};
}

/** Update task labels and clear a read failure without replacing any scheduling form. */
function refreshRetainedEvidence([data, sources, session]) {
    rememberEvidence(data, sources, session);
    for (const card of document.querySelectorAll("[data-appliance-entity]")) {
        const source = sources.options.find(row => row.entity_id === card.dataset.applianceEntity);
        if (source) card.querySelector("h2").textContent = source.name;
    }
    if (find("status").textContent === EVIDENCE_UNAVAILABLE) find("status").textContent = data.issue || CONNECTED;
}

/** Ignore both outcomes of a poll once a newer evidence snapshot owns the page. */
async function refreshEvidence() {
    if (!current || evidenceRefreshing || document.hidden) return;
    evidenceRefreshing = true;
    const previous = current;
    try {
        const evidence = await readEvidence().catch(() => null);
        if (current !== previous) return;
        if (evidence === null) {
            find("status").textContent = EVIDENCE_UNAVAILABLE;
            return;
        }
        refreshRetainedEvidence(evidence);
    } catch { find("status").textContent = EVIDENCE_UNAVAILABLE; }
    finally { evidenceRefreshing = false; }
}
pollApplianceEvidence(refreshEvidence);
/** Confirm cancellation against the task represented by this card. */
function cancelPlanningButton(option, task) {
    const cancel = node("button", "Cancel planning"); cancel.type = "button"; cancel.className = "secondary";
    cancel.onclick = () => confirmCancellation(cancel, option, task);
    return cancel;
}

async function confirmCancellation(cancel, option, task) {
    if (cancel.disabled) return;
    const name = option.name || option.entity_id;
    const confirmed = await confirmAction({title: "Cancel appliance planning?", message: `${name} will no longer be scheduled for this request.\n\nThis does not stop the physical appliance or report that its cycle has completed. Home Assistant and the appliance remain responsible for physical control.`, confirmLabel: "Cancel planning"});
    if (!confirmed) return;
    if (!cancel.isConnected) {
        find("status").textContent = `${name}: Information was refreshed while confirmation was open. Review the current task, then choose Cancel planning again if needed.`;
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
        find("status").textContent = `${name}: Cancellation could not be confirmed. Choose Refresh task evidence to check the current task before trying again. Physical control remains with Home Assistant.`;
    } finally { if (cancel.isConnected) cancel.disabled = false; }
}

/** Submit a new task for the appliance represented by this form. */
function scheduleForm(entityId, device, activeTask) {
    const form = node("form");
    const deadline = node("input");
    const deadlineLabel = node("label", "Finish before (Home Assistant time)");
    deadline.type = "datetime-local";
    deadline.required = true;
    deadlineLabel.append(deadline);
    form.append(deadlineLabel);
    const program = node("select"), programLabel = node("label", "Cycle profile");
    if (device?.additional_profile) {
        for (const [value, label, profile] of [
            ["", "Detect after start", null],
            ["default", "Default profile", device.profile],
            ["additional", "Additional profile", device.additional_profile],
        ]) {
            const choice = node("option", profile ? `${label} (${profileMetrics(profile).minutes} min)` : label);
            choice.value = value;
            program.append(choice);
        }
        programLabel.append(program);
        form.append(programLabel);
    }
    const submit = node("button", "Appliance is ready");
    submit.disabled = !device?.shiftable || !device?.profile || Boolean(activeTask);
    form.append(submit);
    form.onsubmit = async (event) => {
        event.preventDefault();
        submit.disabled = true;
        try {
            await api("v1/appliances/tasks", {
                entity_id: entityId,
                request_id: identity(),
                ready_at: new Date().toISOString(),
                deadline: localInstant(deadline.value),
                ...(program.value ? {program: program.value} : {}),
            });
            await load();
        } catch (error) {
            find("status").textContent = error.message;
            submit.disabled = false;
        }
    };
    return form;
}

/** Show the current planning and execution state for this task. */
function appendTaskStatus(card, task) {
    card.append(node("p", `Task: ${task ? task.status.replaceAll("_", " ") : "None"}.`));
    if (task) {
        card.append(node("p", `Finish before: ${when(task.deadline)}: Planned start: ${task.scheduled_start ? when(task.scheduled_start) : "Not scheduled"}.`));
        if (task.attempt) card.append(node("p", `Execution: ${optionLabel(task.attempt.status)}: Start request expires: ${when(task.attempt.expires_at)}.`));
    }
}

/** Keep the task's measured and reported execution events in their received order. */
function appendExecutionEvidence(card, events) {
    if (!events?.length) return;
    const details = node("details");
    const list = node("ol");
    details.append(node("summary", "Execution evidence"));
    for (const event of events) {
        list.append(node("li", `${when(event.at)}: ${optionLabel(event.event)}: Attempt: ${event.attempt_id}`));
    }
    details.append(list);
    card.append(details);
}

/** Render one selected appliance and its scheduling controls. */
function applianceCard(option, device) {
    const task = device?.task;
    const activeTask = task && !["completed", "cancelled"].includes(task.status);
    const card = node("section"); card.className = "chart-card"; card.dataset.applianceEntity = option.entity_id; card.append(node("h2", option.name));
    const metrics = device?.profile && profileMetrics(device.profile);
    card.append(node("p", metrics ? `Average cycle: ${metrics.energyKwh.toFixed(2)} kWh, ${metrics.minutes} minutes.` : "Waiting for a completed measured cycle."));
    const insights = node("a", "View cycle insights");
    const destination = new URL("appliance-cycles", new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href));
    destination.hash = new URLSearchParams({entity: device.entity_id}).toString();
    if (new URL(location.href).searchParams.get("embedded") === "1") destination.searchParams.set("embedded", "1");
    insights.href = destination.href; card.append(insights);
    appendTaskStatus(card, task);
    card.append(scheduleForm(option.entity_id, device, activeTask));
    if (activeTask) card.append(cancelPlanningButton(option, task));
    appendExecutionEvidence(card, task?.events);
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
        find("connect").hidden = true; find("status").textContent = data.issue || CONNECTED; find("appliance-list").replaceChildren();
        const permitted = current.devices.filter(device => device.shiftable);
        find("appliance-empty").hidden = Boolean(permitted.length);
        for (const option of sources.options.filter((item) => permitted.some(device => device.entity_id === item.entity_id))) {
            const device = current.devices.find((item) => item.entity_id === option.entity_id);
            find("appliance-list").append(applianceCard(option, device));
        }
    } catch { find("status").textContent = "Appliance information could not be loaded. Check the connection and try Refresh."; }
}
find("refresh").onclick = load;
find("connect").onsubmit = (event) => { event.preventDefault(); token = find("token").value; load(); };
find("connect").querySelector("button").disabled = false;
api("setup/session").then(session => { if (session.ingress) load(); }).catch(() => { find("status").textContent = "Session information could not be loaded. Refresh this page and try again."; });
