/** One authenticated, reconnecting subscription per content document. Tokens stay in memory. */
import {onBrowserSignOut} from "./browser-session-events.js";
let current, controller, snapshot, listeners = new Set();
onBrowserSignOut(() => {
    if (current) current.token = "";
    current = snapshot = undefined;
    controller?.abort();
});

/** Share the authoritative snapshot with late listeners in the current document. */
export function observeEvents(listener) {
    listeners.add(listener);
    if (snapshot) listener({reset: true, snapshot});
    return () => listeners.delete(listener);
}

/** Notify independent consumers without allowing one failed renderer to stop the subscription. */
function deliver(message) {
    for (const listener of listeners) {
        try { listener(message); } catch { /* A consumer can recover on the next snapshot. */ }
    }
}

/** Keep unrelated rows in order and append a replacement if the delta supplies one. */
function replaceSnapshotRow(rows, retained, replacement) {
    return [...rows.filter(retained), ...(replacement ? [replacement] : [])];
}

/** Apply a delta to the cached snapshot for listeners that attach after the event. */
function projectEvent({topic, value: row}) {
    switch (topic) {
        case "notifications":
            snapshot.notifications = row;
            break;
        case "history":
            snapshot.history_available = row.available;
            snapshot.lost_updates = row.lost_updates;
            break;
        case "health":
            snapshot.health = replaceSnapshotRow(snapshot.health, item => item.owner !== row.owner, !row.removed && row);
            break;
        case "schedule":
            snapshot.scheduled = replaceSnapshotRow(snapshot.scheduled, item => item.id !== row.id, row.activity);
            break;
        case "activity":
            snapshot.running = replaceSnapshotRow(snapshot.running, item => item.id !== row.id, row.state === "running" && row);
            break;
    }
}

/** Apply deltas to the in-memory state so new consumers do not miss earlier events. */
function update(message) {
    if (message.reset) snapshot = message.snapshot;
    if (snapshot) {
        for (const event of message.events || []) projectEvent(event);
    }
    deliver(message);
}

/** Send the cursor and in-memory credentials with a deadline for this read. */
function requestEvents(session, signal, cursor) {
    const url = new URL("v1/events", new URL(session.base, location.href));
    if (cursor) url.searchParams.set("cursor", cursor);
    return fetch(url, {
        headers: session.token ? {Authorization: `Bearer ${session.token}`} : {},
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.any([signal, AbortSignal.timeout(35000)]),
    });
}

/** Require an event list and a snapshot for resets before advancing the cursor. */
function eventCursor(message) {
    if (typeof message.cursor !== "string" || !Array.isArray(message.events)) throw new Error("Invalid event response");
    if (message.reset && !message.snapshot) throw new Error("Invalid event response");
    return message.cursor;
}

/** Notify listeners of lost authorization and release only the affected session. */
function endUnauthorized(session) {
    deliver({unavailable: true, unauthorized: true});
    if (current === session) current = undefined;
}

/** Wait after a failed read and finish early if the document session is cancelled. */
function waitForRetry(signal) {
    return new Promise(resolve => {
        const done = () => {
            clearTimeout(timer);
            signal.removeEventListener("abort", done);
            resolve();
        };
        const timer = setTimeout(done, 3000);
        signal.addEventListener("abort", done, {once: true});
    });
}

/** Poll one authenticated session in sequence and apply each admitted replay batch. */
async function pollEvents(session, signal) {
    let cursor;
    while (!signal.aborted) {
        try {
            const response = await requestEvents(session, signal, cursor);
            if ([401, 403].includes(response.status)) {
                endUnauthorized(session);
                return;
            }
            if (!response.ok) throw new Error("Event subscription unavailable");
            const message = await response.json();
            if (signal.aborted) return;
            cursor = eventCursor(message);
            update(message);
        } catch {
            if (signal.aborted) return;
            deliver({unavailable: true});
            await waitForRetry(signal);
        }
    }
}

/** Long polling supports bearer headers and resets explicitly when replay is no longer available. */
export function connectEvents(base, token = "") {
    if (current?.base === base && current?.token === token && !controller?.signal.aborted) return;
    controller?.abort();
    current = {base, token};
    snapshot = undefined;
    controller = new AbortController();
    pollEvents(current, controller.signal);
}

window.addEventListener("pagehide", () => controller?.abort());
window.addEventListener("pageshow", event => {
    if (event.persisted && current) connectEvents(current.base, current.token);
});
