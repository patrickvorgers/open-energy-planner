import {bindLanguageControl, localizePage, message} from "./app-language.js";
import {BROWSER_SIGN_IN_EVENT, BROWSER_SIGN_OUT_EVENT} from "./browser-session-events.js";
import {
    allowUnloadAfterConsent,
    guardNavigation,
    lockSignOutNavigation,
    releaseSignOutLock,
} from "./save-bar.js";

let notifications;
const SESSION_READ_TIMEOUT_MILLISECONDS = 5000;
const SIGN_OUT_TIMEOUT_MILLISECONDS = 5000;
const SESSION_REFRESH_DELAY_MILLISECONDS = 400;
const SESSION_REFRESH_RETRY_MILLISECONDS = 1600;
const VERSION_REFRESH_INTERVAL_MILLISECONDS = 15000;
const TRUST_BROWSER_HEADER = "X-OEP-Trust-Browser";
const SIGN_OUT_EVENT_KEY = "oep-session-signed-out";
const TOKEN_FORM_IDS = new Set(["connect", "overview-connect", "contract-connect"]);
let lastSessionState = "";
let browserSessionExchange, browserLoginController, nativeFetch, signOutChannel;
let pendingToken = "";
let signedOut = false;
let browserSessionGeneration = 0;
let browserSessionRequestsBound = false;
let signOutBroadcastBound = false;

/** Explain the transport risk while the browser is opted in over HTTP. */
function updateTrustWarning(checkbox) {
    const warning = checkbox.closest("[data-trust-browser]")?.querySelector("[data-trust-browser-warning]");
    if (warning) warning.hidden = !checkbox.checked || location.protocol !== "http:";
}

/** Release retained credentials in this view even when a dirty draft cancels its reload. */
function clearRetainedCredentials() {
    signedOut = true;
    ++browserSessionGeneration;
    pendingToken = "";
    browserSessionExchange = undefined;
    browserLoginController?.abort();
    for (const id of TOKEN_FORM_IDS) {
        const form = document.getElementById(id);
        const token = form?.querySelector('input[type="password"]');
        if (!token) continue;
        token.value = "";
        const trust = form.querySelector('input[name="trust_browser"]');
        if (trust) {
            trust.checked = false;
            updateTrustWarning(trust);
        }
        form.hidden = false;
    }
    window.dispatchEvent(new Event(BROWSER_SIGN_OUT_EVENT));
}

/** Combine request headers so the wrapper can inspect Request objects and init overrides alike. */
function browserRequestHeaders(input, init) {
    const headers = new Headers(input instanceof Request ? input.headers : undefined);
    if (init?.headers) new Headers(init.headers).forEach((value, name) => headers.set(name, value));
    return headers;
}

/** Start one cookie exchange for this token submission, independently of page reads. */
function openBrowserSession(authorization, trusted) {
    const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
    const headers = {Authorization: authorization};
    if (trusted) headers[TRUST_BROWSER_HEADER] = location.protocol === "http:" ? "http-confirmed" : "1";
    browserLoginController?.abort();
    const controller = new AbortController();
    browserLoginController = controller;
    ++browserSessionGeneration;
    browserSessionExchange = nativeFetch(new URL("setup/sign-in", base), {
        method: "POST", headers, cache: "no-store", mode: "same-origin", redirect: "error",
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(SESSION_READ_TIMEOUT_MILLISECONDS)]),
    }).finally(() => {
        if (browserLoginController === controller) {
            browserLoginController = undefined;
            browserSessionExchange = undefined;
        }
    });
    return browserSessionExchange;
}

/** Make a same-origin app read with its cookie and recover if the server revoked it. */
async function fetchWithBrowserCookie(input, init, {protectedRoute, foreground, bearer}) {
    const exchange = browserSessionExchange;
    const generation = browserSessionGeneration;
    if (exchange) {
        const accepted = protectedRoute ? await exchange : await exchange.catch(() => null);
        if (protectedRoute && !accepted.ok) return accepted.clone();
    }
    const response = await nativeFetch(input, init);
    if (response.status === 401 && foreground && bearer
        && generation === browserSessionGeneration && !browserLoginController) {
        clearRetainedCredentials();
    }
    return response;
}

/** Use the installation token only for the sign-in exchange, never for app data. */
function bindBrowserSessionRequests() {
    if (browserSessionRequestsBound) return;
    browserSessionRequestsBound = true;
    for (const checkbox of document.querySelectorAll('input[name="trust_browser"]')) {
        updateTrustWarning(checkbox);
        checkbox.addEventListener("change", () => updateTrustWarning(checkbox));
    }
    nativeFetch = window.fetch.bind(window);
    const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
    const apiPrefix = new URL("v1/", base).pathname, setupPrefix = new URL("setup/", base).pathname;
    window.fetch = (input, init) => {
        const target = new URL(input instanceof Request ? input.url : input, location.href);
        const protectedRoute = target.pathname.startsWith(apiPrefix);
        if (target.origin !== location.origin || (!protectedRoute && !target.pathname.startsWith(setupPrefix))) {
            return nativeFetch(input, init);
        }
        const headers = browserRequestHeaders(input, init);
        const bearer = headers.get("Authorization")?.startsWith("Bearer ") === true;
        headers.delete("Authorization");
        const cookieRequest = {...init, headers};
        if (target.pathname === setupPrefix + "sign-out") return nativeFetch(input, cookieRequest);
        if (signedOut && bearer && !browserLoginController) {
            return Promise.reject(new DOMException(message("The installation token was rejected."), "AbortError"));
        }
        const foreground = protectedRoute && !target.pathname.endsWith("/v1/notifications")
            && !target.pathname.endsWith("/v1/events");
        return fetchWithBrowserCookie(input, cookieRequest, {protectedRoute, foreground, bearer});
    };
}

/** Keep an embedded view from launching a second reload while its workspace shell does so. */
function embeddedWorkspaceContent() {
    try {
        const frame = parent.document.getElementById("workspace-content");
        return parent !== window && frame?.contentWindow === window;
    } catch {
        return false;
    }
}

/** Reload same-origin views that still hold an in-memory token after another view signs out. */
function bindSignOutBroadcast() {
    if (signOutBroadcastBound) return;
    signOutBroadcastBound = true;
    const received = () => {
        if (signedOut && !browserLoginController) return;
        clearRetainedCredentials();
        if (!embeddedWorkspaceContent()) location.reload();
    };
    window.addEventListener("storage", event => {
        if (event.key === SIGN_OUT_EVENT_KEY) received();
    });
    try {
        signOutChannel = new BroadcastChannel(SIGN_OUT_EVENT_KEY);
        signOutChannel.onmessage = received;
    } catch { /* Older or isolated browsers may only support storage events. */ }
}

/** Fall back to the same-origin channel when storage writes are unavailable. */
function broadcastSignOut() {
    try { localStorage.setItem(SIGN_OUT_EVENT_KEY, String(Date.now())); }
    catch {
        try { signOutChannel?.postMessage(null); }
        catch { /* The local sign-out and reload still apply. */ }
    }
}

/** Reauthenticate an open editor without running the page's ordinary reload handler. */
async function reconnectBrowser(form, trusted, onConnected) {
    const input = form.querySelector('input[type="password"]');
    const button = form.querySelector("button");
    const status = form.querySelector('[role="status"]') ?? form.appendChild(document.createElement("small"));
    status.setAttribute("role", "status");
    status.textContent = "";
    const authorization = `Bearer ${input.value}`;
    input.value = "";
    button.disabled = true;
    try {
        const response = await openBrowserSession(authorization, trusted);
        if (response.status === 401) {
            status.textContent = message("The installation token was rejected.");
            return;
        }
        if (!response.ok) throw new Error();
        signedOut = false;
        form.hidden = true;
        onConnected();
        window.dispatchEvent(new Event(BROWSER_SIGN_IN_EVENT));
    } catch {
        status.textContent = message("Sign-in could not be completed. Try again.");
    } finally {
        button.disabled = false;
    }
}

/** Choose the document whose SaveBar draft guard must approve the sign-out navigation. */
function navigationContentDocument() {
    const frame = document.getElementById("workspace-content");
    return document.body.classList.contains("workspace-shell") && frame?.contentDocument
        ? frame.contentDocument
        : document;
}

/** Reflect browser session availability in trust controls and the standalone sign-out action. */
function updateSessionChrome(session) {
    const ingress = Boolean(session?.ingress);
    for (const option of document.querySelectorAll("[data-trust-browser]")) {
        const checkbox = option.querySelector('input[name="trust_browser"]');
        option.hidden = ingress;
        checkbox.disabled = ingress;
        if (ingress) checkbox.checked = false;
        updateTrustWarning(checkbox);
    }
    if (!session) return;
    const state = {ingress: Boolean(session.ingress), authenticated: Boolean(session.authenticated)};
    const signOut = document.getElementById("session-sign-out");
    if (signOut) signOut.hidden = state.ingress || !state.authenticated;
    const serialized = JSON.stringify(state);
    if (serialized === lastSessionState) return;
    lastSessionState = serialized;
    if (parent !== window) {
        try { parent.document.dispatchEvent(new CustomEvent("oep-session-state", {detail: state})); }
        catch { /* A cross-origin host keeps its own session presentation. */ }
    }
}

/** Join concurrent public metadata reads within one same-origin workspace. */
export async function sessionResponse(base, signal) {
    signal?.throwIfAborted();
    const baseUrl = new URL(base, location.href);
    const url = new URL("setup/session", baseUrl).href;
    const owner = sessionOwner(baseUrl.href);
    const pending = activeSessionRead(owner, url);
    return awaitSessionResponse(owner, pending, signal);
}

/** Share only with the parent that owns this exact workspace document and API base. */
function sessionOwner(baseUrl) {
    try {
        if (parent !== window) {
            const owner = parent.document;
            const frame = owner.getElementById("workspace-content");
            if (frame?.contentWindow === window) {
                const parentBase = owner.querySelector('meta[name="oep-api-base"]').content;
                if (new URL(parentBase, parent.location.href).href === baseUrl) return owner;
            }
        }
    } catch { /* Standalone and cross-origin frames own their separate requests. */ }
    return document;
}

/** Start a fresh read when the existing request cannot serve this URL or deadline. */
function activeSessionRead(owner, url) {
    const pending = owner.oepSessionRequest;
    if (pending && pending.url === url && pending.expiresAt > Date.now()) return pending;

    const current = {url, expiresAt: Date.now() + SESSION_READ_TIMEOUT_MILLISECONDS};
    const deadline = AbortSignal.timeout(SESSION_READ_TIMEOUT_MILLISECONDS);
    current.promise = fetch(url, {cache: "no-store", redirect: "error", signal: deadline})
        .catch(error => { throw deadline.aborted ? sessionTimeout() : error; })
        .finally(() => clearSessionRead(owner, current));
    owner.oepSessionRequest = current;
    return current;
}

/** Forget only the exact settled or expired request, including after child replacement. */
function clearSessionRead(owner, pending) {
    if (owner.oepSessionRequest === pending) delete owner.oepSessionRequest;
}

/** Describe a shared read that can no longer produce current metadata. */
function sessionTimeout() {
    return new DOMException("Session read timed out", "TimeoutError");
}

/** Give each live caller its own cancellation and the remaining shared deadline. */
async function awaitSessionResponse(owner, pending, signal) {
    let timer, abort;
    try {
        const response = await new Promise((resolve, reject) => {
            abort = () => reject(signal.reason);
            // A discarded child can leave its shared fetch promise unsettled.
            timer = setTimeout(() => {
                clearSessionRead(owner, pending);
                reject(sessionTimeout());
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
    toggle.type = "button"; toggle.className = "secondary"; toggle.textContent = message("Menu");
    sidebar.id = "settings-navigation"; toggle.setAttribute("aria-controls", sidebar.id); toggle.setAttribute("aria-expanded", "false");
    mobileBar.append(name, toggle); document.body.prepend(mobileBar);
    return {sidebar, mobileBar, toggle};
}

/** Dismiss navigation after a link or an interaction outside the mobile controls. */
function handleMobileLink({sidebar, mobileBar, toggle, viewport}, target) {
    if (sidebar.contains(target) && target.closest("a")) {
        closeSettingsNavigation();
        if (viewport.matches) toggle.focus();
    } else if (!sidebar.contains(target) && !mobileBar.contains(target)) {
        closeSettingsNavigation();
    }
}

/** Close outside overflow disclosures without moving focus. */
function closeOutsideDisclosures(target) {
    for (const menu of document.querySelectorAll(".settings-more[open]")) {
        if (!menu.contains(target)) menu.open = false;
    }
}

/** Close active disclosures before returning focus to a dismissed sidebar's Menu. */
function closeMenusWithEscape(sidebar, toggle) {
    for (const menu of document.querySelectorAll(".settings-more[open]")) {
        menu.open = false;
        menu.querySelector("summary").focus();
    }
    if (sidebar.classList.contains("settings-menu-open")) {
        closeSettingsNavigation();
        toggle.focus();
    }
}

/** Keep sidebar visibility and focus aligned with menu and document events. */
function bindMobileMenu({sidebar, mobileBar, toggle}) {
    const viewport = window.matchMedia("(max-width: 640px)");
    const controls = {sidebar, mobileBar, toggle, viewport};
    toggle.onclick = () => {
        const open = sidebar.classList.toggle("settings-menu-open");
        toggle.setAttribute("aria-expanded", String(open));
    };
    viewport.addEventListener("change", event => { if (!event.matches) closeSettingsNavigation(); });
    document.addEventListener("click", event => {
        handleMobileLink(controls, event.target);
        closeOutsideDisclosures(event.target);
    });
    document.addEventListener("keydown", event => {
        if (event.key === "Escape") closeMenusWithEscape(sidebar, toggle);
    });
}

/** Reflect the latest available build identity in the existing navigation warning. */
function renderIntegrationVersion(status, detail, info) {
    const mismatch = info?.status === "mismatch";
    const integration = info?.integration;
    const version = integration
        ? (integration.version || message("Unknown")) + ": " + message("Build") + ": " + (integration.build || message("Development"))
        : null;
    status.hidden = !mismatch;
    if (detail) {
        detail.hidden = !mismatch || !integration;
        detail.textContent = version ? message("Integration version: ") + version : "";
    }
    status.title = version ? message("Last observed integration: ") + version : message("No recent integration contact");
}

/** Clear only the warning when a current version read cannot be completed. */
function hideIntegrationVersion(status, detail) {
    status.hidden = true;
    status.removeAttribute("title");
    if (detail) detail.hidden = true;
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
    localizePage();
    updateSessionChrome();
    bindBrowserSessionRequests();
    bindSignOutBroadcast();
    let lastSession;
    // A quick standalone connection can precede the optional module's submit listener.
    const captureConnection = event => {
        if (!signedOut && TOKEN_FORM_IDS.has(event.target.id)) {
            pendingToken = event.target.querySelector('input[type="password"]')?.value || "";
        }
    };
    document.addEventListener("submit", captureConnection, true);
    const versionStatus = document.getElementById("integration-version-status");
    const integrationDetail = document.getElementById("integration-version-detail");
    let versionRefreshTimer;
    let versionRefreshRunning = false;
    /** Refresh session state promptly after a token form starts a standalone connection. */
    function scheduleSessionRefresh() {
        clearTimeout(versionRefreshTimer);
        versionRefreshTimer = setTimeout(refreshVersion, SESSION_REFRESH_DELAY_MILLISECONDS);
        setTimeout(() => {
            if (document.getElementById("session-sign-out")?.hidden) refreshVersion();
        }, SESSION_REFRESH_RETRY_MILLISECONDS);
    }
    /** Show only a current version/build mismatch, clearing stale warnings after a failed read. */
    async function refreshVersion() {
        if (!versionStatus || versionRefreshRunning) return;
        versionRefreshRunning = true;
        clearTimeout(versionRefreshTimer);
        try {
            const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
            const response = await sessionResponse(base);
            if (!response.ok) throw new Error("Version status unavailable");
            const session = await response.json();
            lastSession = session;
            updateSessionChrome(session);
            await notifications?.refreshNotifications(session);
            renderIntegrationVersion(versionStatus, integrationDetail, session.build_info);
        } catch {
            await notifications?.refreshNotifications();
            hideIntegrationVersion(versionStatus, integrationDetail);
        } finally {
            versionRefreshRunning = false;
            versionRefreshTimer = setTimeout(refreshVersion, VERSION_REFRESH_INTERVAL_MILLISECONDS);
        }
    }
    refreshVersion();
    document.addEventListener("oep-session-state", event => updateSessionChrome(event.detail));
    document.addEventListener("submit", event => {
        if (!TOKEN_FORM_IDS.has(event.target.id)) return;
        const trustOption = event.target.querySelector('input[name="trust_browser"]');
        const trusted = Boolean(trustOption?.checked && !trustOption.disabled);
        if (signedOut) {
            event.preventDefault();
            event.stopImmediatePropagation();
            void reconnectBrowser(event.target, trusted, scheduleSessionRefresh);
            return;
        }
        const token = event.target.querySelector('input[type="password"]').value;
        void openBrowserSession(`Bearer ${token}`, trusted).catch(() => {});
        scheduleSessionRefresh();
    }, true);
    const signOut = document.getElementById("session-sign-out");
    signOut?.addEventListener("submit", async event => {
        event.preventDefault();
        closeSettingsNavigation();
        const submitSignOut = async () => {
            const button = signOut.querySelector("button");
            const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
            button.disabled = true;
            const contentDocument = navigationContentDocument();
            const lockedEditor = lockSignOutNavigation(contentDocument);
            try {
                const response = await fetch(new URL("setup/sign-out", base), {
                    method: "POST",
                    mode: "same-origin",
                    credentials: "same-origin",
                    cache: "no-store",
                    redirect: "manual",
                    signal: AbortSignal.timeout(SIGN_OUT_TIMEOUT_MILLISECONDS),
                });
                if (!response.ok && response.type !== "opaqueredirect" && response.status !== 303) {
                    if (lockedEditor) releaseSignOutLock(contentDocument);
                    button.disabled = false;
                    return;
                }
                clearRetainedCredentials();
                broadcastSignOut();
                allowUnloadAfterConsent(contentDocument);
                location.reload();
            } catch {
                if (lockedEditor) releaseSignOutLock(contentDocument);
                button.disabled = false;
            }
        };
        if (!guardNavigation(submitSignOut, navigationContentDocument(), "sign-out")) submitSignOut();
    });
    const controls = createMobileMenu();
    bindLanguageControl(guardNavigation, closeSettingsNavigation);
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
        status.textContent = message("Notifications could not be loaded. Reload this page to retry.");
        controls.sidebar.append(status);
        document.oepNotificationState = {payload: {notifications: []}, warning: status.textContent};
        try {
            const frame = parent !== window && parent.document.getElementById("workspace-content");
            if (frame?.contentWindow === window) frame.dispatchEvent(new CustomEvent("oep-notifications", {detail: {source: document, ...document.oepNotificationState}}));
        } catch { /* A standalone document keeps its recovery advice in its own navigation. */ }
    });
    bindMobileMenu(controls);
}
