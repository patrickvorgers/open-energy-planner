/** Share active notices with navigation and show their full explanation on the recovery page. */
import {onBrowserSignOut} from "./browser-session-events.js";
import {message as translate} from "./app-language.js";
import {when} from "./display.js";
import {connectEvents, observeEvents} from "./events.js";

const NOTIFICATION_READ_TIMEOUT_MILLISECONDS = 5000;
const GRID_PHASE_NOTICE = "grid_phase_settings";
const MONTHLY_PEAK_NOTICE = "monthly_peak_exceeded";
const MEASUREMENT_OUTAGE_NOTICE = "measurement_outage";
const PHASE_ACKNOWLEDGEMENT_EVENT = "oep-phase-settings-seen";
let banner, metadata = {}, controller, generation = 0, focusedReadGeneration = 0, lastDocument, lastSignature, token = "";
let center, popup, notificationButton, notificationCount, centerItems, centerWarning, centerSignature, hostFrame;
let detailFocusRequested = location.hash === "#planning-notifications";
onBrowserSignOut(() => {
    token = "";
    metadata = {};
    generation += 1;
    focusedReadGeneration = 0;
    controller?.abort();
    if (banner) clearUnauthenticatedNotices();
});

/** Bind the shell's center or the authenticated content document without sharing credentials. */
export function bindNotifications(connectionToken = "") {
    const main = document.querySelector(".workspace-main");
    if (!main || banner || center) return;
    token = connectionToken;
    if (document.body.classList.contains("workspace-shell")) {
        bindWorkspaceCenter();
        return;
    }
    hostFrame = owningWorkspaceFrame();
    if (!hostFrame) bindCenter();
    bindContentNotifications(main);
}

/** Accept display data only from the iframe's current document. */
function bindWorkspaceCenter() {
    bindCenter();
    const frame = document.getElementById("workspace-content");
    let source;
    frame.addEventListener("oep-notifications-loading", event => {
        if (event.detail.source === frame.contentDocument) source = event.detail.source;
    });
    frame.addEventListener("oep-notifications", event => {
        if (event.detail.source !== frame.contentDocument) return;
        source = event.detail.source;
        renderCenter(event.detail.payload, event.detail.warning, event.detail.timezone);
    });

    /** Recover a display update delivered before this optional shell module was ready. */
    function synchronizeContent() {
        const content = frame.contentDocument, state = content?.oepNotificationState;
        if (state) {
            source = content;
            renderCenter(state.payload, state.warning, state.timezone);
            return;
        }
        if (source === content || content?.querySelector(".workspace-main")) return;
        renderCenter({notifications: []}, translate("Notification status is unavailable. Check the app connection."));
    }

    frame.addEventListener("load", synchronizeContent);
    const content = frame.contentDocument;
    if (content?.readyState === "complete" && content.URL !== "about:blank") synchronizeContent();
}

function owningWorkspaceFrame() {
    if (parent === window) return null;
    try {
        const frame = parent.document.getElementById("workspace-content");
        if (frame?.contentWindow !== window) return null;
        return parent.document.body.classList.contains("workspace-shell") ? frame : null;
    } catch {
        // An inaccessible parent is not an owning workspace. Keep notices in this document.
        return null;
    }
}

function bindContentNotifications(main) {
    banner = document.createElement("section");
    banner.id = "planning-notifications";
    banner.className = "planning-notifications";
    banner.setAttribute("aria-label", translate("Notifications"));
    banner.setAttribute("aria-live", "polite");
    banner.hidden = true;
    main.prepend(banner);
    document.addEventListener(PHASE_ACKNOWLEDGEMENT_EVENT, event => {
        if (typeof event.detail?.complete === "function") event.detail.complete(acknowledgeNotice(event.detail.code, event.detail.key));
    });
    observeEvents(message => {
        if (message.reset || message.events?.some(event => event.topic === "notifications")) refreshNotifications();
    });
    if (hostFrame) hostFrame.dispatchEvent(new CustomEvent("oep-notifications-loading", {detail: {source: document}}));
    else presentCenter({notifications: []});
    window.addEventListener("hashchange", () => {
        detailFocusRequested = location.hash === "#planning-notifications";
        focusDetail();
    });
    document.addEventListener("submit", event => {
        if (["connect", "overview-connect", "contract-connect"].includes(event.target.id)) {
            token = event.target.querySelector('input[type="password"]')?.value || "";
            focusedReadGeneration = 0;
            refreshNotifications();
        }
    }, true);
}

/** Keep the bell in desktop navigation and the mobile header, with a native light-dismiss popup. */
function bindCenter() {
    center = document.createElement("div");
    center.className = "notification-center";
    center.setAttribute("aria-live", "polite");
    center.hidden = true;
    notificationButton = createNotificationToggle();
    center.append(notificationButton);
    popup = createNotificationPopup();
    document.body.append(popup);
    bindCenterPlacement();
}

function createNotificationToggle() {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary notification-toggle";
    button.setAttribute("popovertarget", "notification-center-panel");
    button.setAttribute("aria-expanded", "false");
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg"), label = document.createElement("span");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.classList.add("notification-bell");
    for (const shape of ["M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9", "M10 21h4"]) {
        const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        path.setAttribute("d", shape);
        icon.append(path);
    }
    label.textContent = translate("Notifications");
    label.className = "notification-label";
    notificationCount = document.createElement("span");
    notificationCount.className = "notification-count";
    notificationCount.setAttribute("aria-hidden", "true");
    button.append(icon, label, notificationCount);
    return button;
}

function createNotificationPopup() {
    const panel = document.createElement("section");
    panel.id = "notification-center-panel";
    panel.className = "notification-popup";
    panel.setAttribute("popover", "auto");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", translate("Notifications"));
    const header = document.createElement("header"), heading = document.createElement("h2"), close = document.createElement("button");
    heading.textContent = translate("Notifications");
    close.type = "button";
    close.autofocus = true;
    close.className = "secondary";
    close.textContent = translate("Close");
    close.setAttribute("aria-label", translate("Close notifications"));
    close.addEventListener("click", () => panel.hidePopover());
    header.append(heading, close);
    centerWarning = document.createElement("p");
    centerWarning.className = "notification-stale";
    centerWarning.hidden = true;
    centerItems = document.createElement("ul");
    panel.append(header, centerWarning, centerItems);
    return panel;
}

function bindCenterPlacement() {
    const mobileViewport = window.matchMedia("(max-width: 640px)");
    const placeCenter = () => {
        popup.hidePopover();
        if (mobileViewport.matches) document.querySelector(".settings-mobilebar").insertBefore(center, document.querySelector('[aria-controls="settings-navigation"]'));
        else document.querySelector(".sidebar").insertBefore(center, document.querySelector(".sidebar nav"));
    };
    mobileViewport.addEventListener("change", placeCenter);
    placeCenter();
    popup.addEventListener("beforetoggle", event => {
        if (event.newState !== "open") return;
        const position = notificationButton.getBoundingClientRect();
        const top = position.bottom + 8;
        popup.style.left = `${mobileViewport.matches ? 16 : position.left}px`;
        popup.style.top = `${top}px`;
        popup.style.maxHeight = `${Math.max(0, innerHeight - top - 16)}px`;
    });
    popup.addEventListener("toggle", event => notificationButton.setAttribute("aria-expanded", String(event.newState === "open")));
    popup.addEventListener("click", event => {
        if (event.target.closest("a")) popup.hidePopover();
    });
}

/** Restrict links to this installation and retain embedded routing and shared draft guards. */
function recoveryTarget(notice) {
    if (!notice.action_path) return null;
    const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
    let target;
    try { target = new URL(notice.action_path.replace(/^\//, ""), base); } catch { return null; }
    if (target.origin !== base.origin || !target.pathname.startsWith(base.pathname)) return null;
    if (new URL(location.href).searchParams.get("embedded") === "1" || document.body.classList.contains("workspace-shell")) target.searchParams.set("embedded", "1");
    if (!target.hash) target.hash = "planning-notifications";
    return target;
}

/** Project only display data to the owning shell. The authenticated token stays in the content page. */
function presentCenter(payload, warning = "") {
    const state = {payload, warning, timezone: metadata.timezone};
    document.oepNotificationState = state;
    if (hostFrame) hostFrame.dispatchEvent(new CustomEvent("oep-notifications", {detail: {source: document, ...state}}));
    else renderCenter(payload, warning, state.timezone);
}

/** Retain popup state across unchanged reads and hide both the bell and list after confirmed recovery. */
function renderCenter(payload, warning = "", timezone) {
    const signature = JSON.stringify([payload, warning, timezone]);
    if (signature === centerSignature) return;
    centerSignature = signature;
    renderCenterStatus(payload.notifications, warning);
    const focusedItem = centerItems.contains(document.activeElement);
    centerItems.replaceChildren();
    for (const notice of payload.notifications) centerItems.append(renderCenterItem(notice, timezone));
    if (center.hidden) popup.hidePopover();
    else if (focusedItem) popup.querySelector("button").focus();
}

/** Keep the count and unavailable marker consistent with the center's visibility. */
function renderCenterStatus(notices, warning) {
    const count = notices.length;
    const label = notices.some(notice => notice.recovered_at)
        ? "Notifications: {0}" : "Notifications: {0} active";
    center.hidden = !count && !warning;
    notificationButton.setAttribute("aria-label", count ? translate(label, count) : translate("Notifications: Status unavailable"));
    notificationCount.textContent = count || "!";
    centerWarning.hidden = !warning;
    centerWarning.textContent = warning;
}

/** Show the notification and its evidence before the acknowledgement. */
function renderCenterItem(notice, timezone) {
    const item = document.createElement("li"), target = recoveryTarget(notice);
    const title = document.createElement(target ? "a" : "strong");
    if (target) {
        title.href = target.href;
        if (document.body.classList.contains("workspace-shell")) title.target = "oep-workspace-content";
    }
    appendNoticeHeading(item, notice, title);
    appendExplanation(item, notice.message);
    if (notice.code === MEASUREMENT_OUTAGE_NOTICE && notice.since) {
        appendNoticeTime(item, notice.recovered_at ? "Started at" : "Active since", notice.since, timezone);
    }
    appendOutageRecovery(item, notice, timezone);
    if (notice.expired_at) appendNoticeTime(item, "Expired at", notice.expired_at, timezone);
    appendAcknowledgement(item, notice);
    return item;
}

function appendNoticeHeading(container, notice, title) {
    const heading = document.createElement("div");
    heading.className = "notification-heading";
    title.textContent = translate(notice.title);
    heading.append(title);
    appendTemporaryIndicator(heading, notice);
    container.append(heading);
}

/** Explain a source-owned temporary lifetime without hiding unresolved or unreadable notices. */
function appendTemporaryIndicator(container, notice) {
    if ((!notice.auto_clear_minutes && notice.code !== GRID_PHASE_NOTICE) || notice.stale) return;
    const badge = document.createElement("span"), tooltip = document.createElement("span");
    badge.className = "notification-expiry";
    badge.tabIndex = 0;
    badge.setAttribute("role", "img");
    const explanation = notice.code === GRID_PHASE_NOTICE
        ? translate("Information. Dismiss with Seen.")
        : translate("Temporary notification. Disappears automatically after {0} minutes.", notice.auto_clear_minutes);
    badge.setAttribute("aria-label", explanation);
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("viewBox", "0 0 24 24");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", "M12 8v4l3 2 M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0");
    icon.append(path);
    tooltip.className = "notification-expiry-tooltip";
    tooltip.setAttribute("aria-hidden", "true");
    tooltip.hidden = true;
    tooltip.textContent = explanation;
    let hovered = false, focused = false, dismissed = false;
    const syncTooltip = () => { tooltip.hidden = dismissed || !(hovered || focused); };
    badge.addEventListener("pointerenter", event => {
        if (event.pointerType === "touch") return;
        hovered = true;
        dismissed = false;
        syncTooltip();
    });
    badge.addEventListener("pointerleave", event => {
        if (event.pointerType === "touch") return;
        hovered = false;
        syncTooltip();
    });
    badge.addEventListener("focus", () => { focused = true; dismissed = false; syncTooltip(); });
    badge.addEventListener("blur", () => { focused = false; syncTooltip(); });
    badge.addEventListener("pointerdown", event => {
        if (event.pointerType !== "touch") return;
        event.preventDefault();
        const reveal = tooltip.hidden;
        badge.focus({preventScroll: true});
        dismissed = !reveal;
        syncTooltip();
    });
    badge.addEventListener("keydown", event => {
        if (event.key !== "Escape" || tooltip.hidden) return;
        dismissed = true;
        syncTooltip();
        event.preventDefault();
        event.stopPropagation();
    });
    badge.append(icon);
    if (notice.auto_clear_minutes) badge.append(document.createTextNode(`${notice.auto_clear_minutes} min`));
    badge.append(tooltip);
    container.append(badge);
}

/** Keep actionable resource identities visible as inert paragraphs, without raw diagnostic dumps. */
function appendExplanation(container, source) {
    const complete = translate(source);
    const paragraphs = complete === source ? source.split("\n\n").map(paragraph => translate(paragraph)) : complete.split("\n\n");
    for (const text of paragraphs) {
        const element = document.createElement("p");
        element.textContent = text;
        element.style.overflowWrap = "anywhere";
        container.append(element);
    }
}

/** Focus the requested explanation once it is available without interrupting later polling or edits. */
function focusDetail() {
    if (!detailFocusRequested || !banner || banner.hidden) return;
    banner.setAttribute("tabindex", "-1");
    banner.focus();
    detailFocusRequested = false;
}

/** Keep user/provider text inert and restrict recovery links to the current ingress installation. */
function render(payload, warning = "") {
    const signature = JSON.stringify([payload, warning, metadata.timezone]);
    if (signature === lastSignature) return;
    lastSignature = signature;
    presentCenter(payload, warning);
    banner.replaceChildren();
    const currentPath = location.pathname.replace(/\/$/, "");
    const notices = payload.notifications.filter(notice => recoveryTarget(notice)?.pathname.replace(/\/$/, "") === currentPath);
    banner.hidden = !notices.length;
    if (warning && notices.length) {
        const stale = window.document.createElement("p");
        stale.className = "notification-stale";
        stale.textContent = warning;
        banner.append(stale);
    }
    for (const notice of notices) banner.append(renderPageNotice(notice));
    focusDetail();
}

/** Render a notification at its recovery destination. */
function renderPageNotice(notice) {
    const article = document.createElement("article");
    article.className = `planning-notice${notice.level === "info" ? " informational" : notice.level === "error" ? " notification-error" : ""}`;
    appendNoticeHeading(article, notice, document.createElement("h2"));
    appendExplanation(article, notice.message);
    if (notice.expired_at) appendNoticeTime(article, "Expired at", notice.expired_at);
    if (notice.since) {
        const label = notice.recovered_at ? "Started at" :
            notice.blocks?.length === 0 ? "Active since" : "Blocked since";
        appendNoticeTime(article, label, notice.since);
    }
    appendOutageRecovery(article, notice);
    appendAcknowledgement(article, notice);
    return article;
}

/** Acknowledge the phase migration through the content page's own authenticated session. */
function acknowledgeFromWorkspace(notice) {
    const frame = document.getElementById("workspace-content");
    let result;
    frame?.contentDocument?.dispatchEvent(new CustomEvent(PHASE_ACKNOWLEDGEMENT_EVENT, {
        detail: {code: notice.code, key: notice.key, complete: request => { result = request; }},
    }));
    return result ?? Promise.reject(new Error("Notification session unavailable"));
}

/** Show the source-owned acknowledgement on the existing notification item. */
function appendAcknowledgement(parent, notice) {
    if (![GRID_PHASE_NOTICE, MONTHLY_PEAK_NOTICE, MEASUREMENT_OUTAGE_NOTICE].includes(notice.code) ||
        notice.stale || notice.acknowledged) return;
    const button = document.createElement("button"), status = document.createElement("p");
    button.type = "button";
    button.className = "secondary";
    button.textContent = translate("Seen");
    status.setAttribute("role", "status");
    button.addEventListener("click", async () => {
        button.disabled = true;
        status.textContent = "";
        try {
            await (document.body.classList.contains("workspace-shell")
                ? acknowledgeFromWorkspace(notice) : acknowledgeNotice(notice.code, notice.key));
        } catch {
            status.textContent = translate("Acknowledgement could not be saved. Try again.");
            button.disabled = false;
        }
    });
    parent.append(status, button);
}

/** Persist the acknowledgement before refreshing the shared bell and recovery panel. */
async function acknowledgeNotice(code, key) {
    const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
    const endpoints = {
        [MONTHLY_PEAK_NOTICE]: "v1/notifications/monthly-peak-seen",
        [MEASUREMENT_OUTAGE_NOTICE]: "v1/notifications/measurement-outage-seen",
    };
    const endpoint = endpoints[code]
        ? endpoints[code] + "?" + new URLSearchParams({key})
        : "v1/setup/phase-settings-seen";
    const response = await fetch(new URL(endpoint, base), {
        method: "POST",
        headers: token ? {Authorization: `Bearer ${token}`} : {},
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(NOTIFICATION_READ_TIMEOUT_MILLISECONDS),
    });
    if (!response.ok) throw new Error("Notification acknowledgement failed");
    await refreshNotifications();
}

/** Show the observed recovery time and outage duration. */
function appendOutageRecovery(container, notice, timezone = metadata.timezone) {
    if (!notice.recovered_at) return;
    appendNoticeTime(container, "Recovered at", notice.recovered_at, timezone);
    const minutes = Math.floor((Date.parse(notice.recovered_at) - Date.parse(notice.since)) / 60000);
    const duration = document.createElement("p");
    const hours = Math.floor(minutes / 60);
    const time = hours >= 24
        ? translate("{0} d {1} h {2} min", Math.floor(hours / 24), hours % 24, minutes % 60)
        : hours > 0
            ? translate("{0} h {1} min", hours, minutes % 60)
            : translate("{0} min", minutes);
    duration.textContent = translate("Outage duration: {0}", time);
    container.append(duration);
}

function appendNoticeTime(container, label, timestamp, timezone = metadata.timezone) {
    const time = document.createElement("p");
    time.className = "notification-since";
    const formatted = timezone
        ? when(timestamp, {}, timezone)
        : when(timestamp, {}, "UTC") + " UTC";
    time.textContent = translate(label) + ": " + formatted;
    container.append(time);
}

function invalidNotificationText(item) {
    return [item.code, item.title, item.message].some(value => typeof value !== "string") ||
        [item.action_path, item.action_label, item.detail].some(value => value != null && typeof value !== "string") ||
        [item.key, item.owner].some(value => value != null && (typeof value !== "string" || !value.trim()));
}

/** Check optional episode state, positive whole-minute lifetime and parseable start time. */
function invalidNotificationLifecycle({state, since, expired_at: expiredAt, recovered_at: recoveredAt, auto_clear_minutes: lifetime}) {
    return (state != null && !["active", "recovering", "recovered"].includes(state)) ||
        (lifetime != null && (!Number.isSafeInteger(lifetime) || lifetime <= 0)) ||
        [since, expiredAt, recoveredAt].some(invalidNoticeTime) || invalidRecoveryTime(since, recoveredAt);
}

/** Reject non-date values when a timestamp is supplied. */
function invalidNoticeTime(value) {
    return value != null && (typeof value !== "string" || !Number.isFinite(Date.parse(value)));
}

/** Require a recovery to follow its incident start. */
function invalidRecoveryTime(since, recoveredAt) {
    return recoveredAt != null && (since == null || Date.parse(recoveredAt) < Date.parse(since));
}

/** Reject malformed operation and lifecycle fields before using them in the notification panel. */
function invalidNotificationState(item) {
    return (item.level != null && !["info", "warning", "error"].includes(item.level)) ||
        invalidBlockedOperations(item.blocks) ||
        [item.stale, item.fallback, item.acknowledged].some(value => value != null && typeof value !== "boolean") ||
        invalidNotificationLifecycle(item);
}

function invalidBlockedOperations(blocks) {
    if (blocks == null) return false;
    return !Array.isArray(blocks) || blocks.some(value => typeof value !== "string" || !value.trim());
}

/** Validate all notices before replacing last-known evidence. */
function invalidNoticeRows(rows) {
    return !Array.isArray(rows) || rows.some(item =>
        !item || invalidNotificationText(item) || invalidNotificationState(item));
}

function validateNotificationDocument(result) {
    const notices = result.notifications;
    if (invalidNoticeRows(notices)) throw new Error("Invalid planning status");
    const unavailable = result.unavailable_sources ?? [];
    if (!Array.isArray(unavailable) || unavailable.some(value => typeof value !== "string" || !value.trim())) throw new Error("Invalid notification sources");
    validateUniqueCauses(notices);
    return unavailable;
}

function validateUniqueCauses(notices) {
    const keys = notices.flatMap(notice => notice.key ? [notice.key] : []);
    if (new Set(keys).size !== keys.length) throw new Error("Duplicate notification causes");
}

function mergeNotifications(result, unavailable, previousDocument) {
    const unavailableOwners = new Set(unavailable);
    const retained = new Map(result.notifications.map(notice => [notice.key || notice.code, notice]));
    for (const previous of previousDocument?.notifications || []) {
        if (!unavailableOwners.has(previous.owner)) continue;
        const key = previous.key || previous.code;
        if (retainsUnavailableCause(previous, retained.get(key))) {
            retained.set(key, {...previous, stale: true});
        }
    }
    return {...result, notifications: [...retained.values()]};
}

function retainsUnavailableCause(previous, current) {
    return !current || (current.fallback === true && previous.fallback !== true);
}

/** Start a new read generation while preserving the authority of an explicit focused request. */
function beginNotificationRead(session, focus) {
    if (!banner) return;
    if (session) metadata = session;
    const authenticated = metadata.ingress || metadata.authenticated || token;
    if (!canBeginNotificationRead(focus, authenticated)) return;
    const requestGeneration = ++generation;
    controller?.abort();
    if (!authenticated) {
        clearUnauthenticatedNotices();
        return;
    }
    controller = new AbortController();
    if (focus) focusedReadGeneration = requestGeneration;
    return requestGeneration;
}

/** Wait for session discovery and give an explicit focused read priority over polling. */
function canBeginNotificationRead(focus, authenticated) {
    // Pending session discovery is not confirmed authentication loss during workspace navigation.
    if (metadata.ingress === undefined && metadata.authenticated === undefined && !token) return false;
    return focus || !focusedReadGeneration || !authenticated;
}

function clearUnauthenticatedNotices() {
    lastDocument = lastSignature = undefined;
    banner.replaceChildren();
    banner.hidden = true;
    presentCenter({notifications: []});
}

/** Read the current notification document with the active session and bounded cancellation signal. */
function requestNotifications() {
    const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
    return fetch(new URL("v1/notifications", base), {
        headers: token ? {Authorization: `Bearer ${token}`} : {}, cache: "no-store", redirect: "error",
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(NOTIFICATION_READ_TIMEOUT_MILLISECONDS)]),
    });
}

/** Validate new notices, retain unavailable sources and focus details only for an explicit read. */
function showFreshNotifications(result, focus) {
    const unavailable = validateNotificationDocument(result);
    lastDocument = mergeNotifications(result, unavailable, lastDocument);
    const stale = lastDocument.notifications.some(notice => notice.stale);
    const warning = stale
        ? translate("Some notification sources are unavailable. Their last known notifications are retained.")
        : unavailable.length ? translate("Some notification sources are unavailable.") : "";
    render(lastDocument, warning);
    if (focus && !banner.hidden) {
        detailFocusRequested = true;
        focusDetail();
    }
}

/** Mark the last known notices stale when the current document cannot be read. */
function showRetainedNotifications() {
    const notices = lastDocument?.notifications ?? [];
    const retained = {...lastDocument, notifications: notices.map(notice => ({...notice, stale: true}))};
    const warning = notices.length
        ? translate("Notification status could not be refreshed. These are the last known notifications.")
        : translate("Notification status is unavailable. Check the app connection before relying on an earlier plan.");
    render(retained, warning);
}

/** Preserve stale evidence on failed reads. Focus fresh notices only after an explicit user action. */
export async function refreshNotifications(session, focus = false) {
    const requestGeneration = beginNotificationRead(session, focus);
    if (requestGeneration === undefined) return;
    try {
        const response = await requestNotifications();
        if (!acceptNotificationResponse(response, requestGeneration)) return;
        const result = await response.json();
        if (requestGeneration !== generation) return;
        connectEvents(document.querySelector('meta[name="oep-api-base"]').content, token);
        showFreshNotifications(result, focus);
    } catch {
        if (requestGeneration !== generation) return;
        showRetainedNotifications();
    } finally {
        if (focusedReadGeneration === requestGeneration) focusedReadGeneration = 0;
    }
}

/** Reject obsolete or unauthorized responses before decoding and publishing private data. */
function acceptNotificationResponse(response, requestGeneration) {
    if (requestGeneration !== generation) return false;
    if ([401, 403].includes(response.status)) {
        lastDocument = undefined;
        render({notifications: []}, translate("Sign in again to read notifications."));
        return false;
    }
    if (!response.ok) throw new Error("Notification status unavailable");
    return true;
}
