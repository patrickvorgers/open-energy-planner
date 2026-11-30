let notifications;
const SESSION_READ_TIMEOUT_MILLISECONDS = 5000;

/** Join concurrent public metadata reads within one same-origin workspace, never retaining settled data.
 * Every caller is bounded by the original shared-read expiry. Late joiners receive only its remaining time.
 */
export async function sessionResponse(base, signal) {
    signal?.throwIfAborted();
    const url = new URL("setup/session", new URL(base, location.href)).href;
    let owner = document;
    try {
        if (parent !== window && parent.document.getElementById("workspace-content")?.contentWindow === window
            && new URL(parent.document.querySelector('meta[name="oep-api-base"]').content, parent.location.href).href === new URL(base, location.href).href) owner = parent.document;
    } catch { /* Standalone and cross-origin frames own their separate requests. */ }
    let pending = owner.oepSessionRequest;
    if (!pending || pending.url !== url || pending.expiresAt <= Date.now()) {
        pending = {url, expiresAt: Date.now() + SESSION_READ_TIMEOUT_MILLISECONDS};
        const current = pending;
        const deadline = AbortSignal.timeout(SESSION_READ_TIMEOUT_MILLISECONDS);
        pending.promise = fetch(url, {cache: "no-store", redirect: "error", signal: deadline})
            .catch(error => { throw deadline.aborted ? new DOMException("Session read timed out", "TimeoutError") : error; })
            .finally(() => { if (owner.oepSessionRequest === current) delete owner.oepSessionRequest; });
        owner.oepSessionRequest = pending;
    }
    let timer, abort;
    try {
        const response = await new Promise((resolve, reject) => {
            abort = () => reject(signal.reason);
            // A discarded child can leave its shared promise unsettled, so every live waiter owns its deadline.
            timer = setTimeout(() => {
                if (owner.oepSessionRequest === pending) delete owner.oepSessionRequest;
                reject(new DOMException("Session read timed out", "TimeoutError"));
            }, Math.max(0, pending.expiresAt - Date.now()));
            signal?.addEventListener("abort", abort, {once: true});
            pending.promise.then(resolve, reject);
        });
        return response.clone();
    } finally {
        clearTimeout(timer);
        signal?.removeEventListener("abort", abort);
    }
}

/** Dismiss the shared mobile menu, including interactions originating in the content document. */
export function closeSettingsNavigation(focus = false) {
    const sidebar = document.querySelector(".sidebar");
    if (!sidebar?.classList.contains("settings-menu-open")) return;
    const toggle = document.querySelector('[aria-controls="settings-navigation"]');
    sidebar.classList.remove("settings-menu-open");
    toggle?.setAttribute("aria-expanded", "false");
    if (focus) toggle?.focus();
}

/** Create the existing mobile menu controls for the installed sidebar. */
function createMobileMenu() {
    const sidebar = document.querySelector(".sidebar");
    const mobileBar = document.createElement("div"), name = document.createElement("strong"), toggle = document.createElement("button");
    mobileBar.className = "settings-mobilebar"; name.textContent = "Open Energy Planner";
    toggle.type = "button"; toggle.className = "secondary"; toggle.textContent = "Menu";
    sidebar.id = "settings-navigation"; toggle.setAttribute("aria-controls", sidebar.id); toggle.setAttribute("aria-expanded", "false");
    mobileBar.append(name, toggle); document.body.prepend(mobileBar);
    return {sidebar, mobileBar, toggle};
}

/** Keep sidebar visibility and focus aligned with menu and document events. */
function bindMobileMenu(sidebar, mobileBar, toggle) {
    const closeNavigation = () => closeSettingsNavigation();
    toggle.onclick = () => { const open = sidebar.classList.toggle("settings-menu-open"); toggle.setAttribute("aria-expanded", String(open)); };
    const mobileViewport = window.matchMedia("(max-width: 640px)");
    mobileViewport.addEventListener("change", event => { if (!event.matches) closeNavigation(); });
    document.addEventListener("click", event => {
        if (sidebar.contains(event.target) && event.target.closest("a")) {
            closeNavigation();
            if (mobileViewport.matches) toggle.focus();
        } else if (!sidebar.contains(event.target) && !mobileBar.contains(event.target)) closeNavigation();
        for (const menu of document.querySelectorAll(".settings-more[open]")) if (!menu.contains(event.target)) menu.open = false;
    });
    document.addEventListener("keydown", event => {
        if (event.key === "Escape") for (const menu of document.querySelectorAll(".settings-more[open]")) { menu.open = false; menu.querySelector("summary").focus(); }
        if (event.key === "Escape" && sidebar.classList.contains("settings-menu-open")) { closeNavigation(); toggle.focus(); }
    });
}

/** Bind shared settings navigation once after the sidebar markup exists.
 * Insert a mobile Menu bar and register document click and keydown listeners.
 * Keep aria-controls and aria-expanded synchronized with sidebar visibility.
 * Outside clicks dismiss navigation and open overflow disclosures. Escape closes
 * disclosures first, then closes an open sidebar and restores focus to Menu.
 * Leaving the mobile viewport clears its open state without moving focus.
 * Leave page-specific editing and persistence to their existing owners.
 */
export function bindSettingsActions() {
    let lastSession;
    let pendingToken = "";
    // A quick standalone connection can precede the optional module's submit listener.
    const captureConnection = event => {
        if (["connect", "overview-connect", "contract-connect"].includes(event.target.id)) pendingToken = event.target.querySelector('input[type="password"]')?.value || "";
    };
    document.addEventListener("submit", captureConnection, true);
    const versionStatus = document.getElementById("integration-version-status");
    const integrationDetail = document.getElementById("integration-version-detail");
    const versionRefreshMilliseconds = 15000;
    /** Show only a current version/build mismatch, clearing stale warnings after a failed read. */
    async function refreshVersion() {
        if (!versionStatus) return;
        try {
            const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
            const response = await sessionResponse(base);
            if (!response.ok) throw new Error("Version status unavailable");
            const session = await response.json(), info = session.build_info;
            lastSession = session;
            await notifications?.refreshNotifications(session);
            versionStatus.hidden = info?.status !== "mismatch";
            const integration = info?.integration;
            if (integrationDetail) {
                integrationDetail.hidden = info?.status !== "mismatch" || !integration;
                integrationDetail.textContent = integration ? `Integration version: ${integration.version || "Unknown"}: Build: ${integration.build || "Development"}` : "";
            }
            versionStatus.title = integration ? `Last observed integration: ${integration.version || "Unknown"}: Build: ${integration.build || "Development"}` : "No recent integration contact";
        } catch {
            await notifications?.refreshNotifications();
            versionStatus.hidden = true;
            versionStatus.removeAttribute("title");
            if (integrationDetail) integrationDetail.hidden = true;
        } finally { setTimeout(refreshVersion, versionRefreshMilliseconds); }
    }
    refreshVersion();
    const {sidebar, mobileBar, toggle} = createMobileMenu();
    import("./notifications.js").then(module => {
        notifications = module;
        module.bindNotifications(pendingToken);
        pendingToken = "";
        document.removeEventListener("submit", captureConnection, true);
        module.refreshNotifications(lastSession);
    }).catch(() => {
        pendingToken = "";
        document.removeEventListener("submit", captureConnection, true);
        const status = document.createElement("p");
        status.setAttribute("role", "status");
        status.textContent = "Notifications could not be loaded. Reload this page to retry.";
        sidebar.append(status);
        document.oepNotificationState = {payload: {notifications: []}, warning: status.textContent};
        try {
            const frame = parent !== window && parent.document.getElementById("workspace-content");
            if (frame?.contentWindow === window) frame.dispatchEvent(new CustomEvent("oep-notifications", {detail: {source: document, ...document.oepNotificationState}}));
        } catch { /* A standalone document keeps its recovery advice in its own navigation. */ }
    });
    bindMobileMenu(sidebar, mobileBar, toggle);
}
