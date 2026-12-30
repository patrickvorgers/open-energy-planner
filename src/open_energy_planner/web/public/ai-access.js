/** Present MCP connection options through the authenticated Access page. */
import {onBrowserSignOut} from "./browser-session-events.js";
import {bindSettingsActions} from "./settings-actions.js";
import {bindCopy} from "./mcp-copy.js";
import {bindOAuth} from "./mcp-oauth.js";
import {confirmAction} from "./confirmation.js";
import {message} from "./app-language.js";

const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
const connect = document.getElementById("connect");
const accessStatus = document.getElementById("access-status");
const languageWaitNotice = document.getElementById("access-language-wait");
const READ_TIMEOUT_MS = 10000;
let installationToken = "";
onBrowserSignOut(() => { installationToken = ""; });
let installationTimezone = null;
let pendingAccessWrites = 0;

/** Use the installation credential only on Open Energy Planner's same-origin administration routes. */
async function requestAccess(path, method, body) {
    const headers = installationToken ? {Authorization: "Bearer " + installationToken} : {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(new URL(path.replace(/^\//, ""), base), {
        method, headers, body: JSON.stringify(body), cache: "no-store",
        redirect: "error", signal: AbortSignal.timeout(READ_TIMEOUT_MS)
    });
    if (!response.ok) {
        const error = new Error("Access request failed.");
        error.status = response.status;
        throw error;
    }
    return response.json();
}

/** Let Access writes settle before the language control can reload the document. */
async function api(path, method = "GET", body) {
    if (method === "GET") return requestAccess(path, method, body);
    pendingAccessWrites++;
    try { return await requestAccess(path, method, body); }
    finally {
        pendingAccessWrites--;
        if (!pendingAccessWrites) languageWaitNotice.hidden = true;
    }
}

/** Describe unsaved input, one-time access details and unconfirmed policy durability before reloading. */
function accessReloadNotices(field, hasNetworkDraft) {
    const notices = [];
    if (hasNetworkDraft()) notices.push(message("Unsaved network settings will be discarded."));
    if (!field("token-result").hidden) notices.push(message("Copy the new read token before switching languages. It is shown only once."));
    if (!field("consent-return").hidden) notices.push(message("Return to your MCP client before switching languages to finish this connection request."));
    if (["network-status", "solver-sharing-status", "clients-status"].some(name => field(name).hasAttribute("data-durability-uncertain"))) {
        notices.push(message("A security setting is active, but OEP could not confirm that it will survive a restart."));
    }
    return notices;
}

/** Keep pending Access operations visible until the user finishes or chooses to reload. */
function bindAccessLanguageGuard(field, hasNetworkDraft) {
    document.addEventListener("oep-before-navigation", async event => {
        if (event.detail.reason !== "language") return;
        if (pendingAccessWrites) {
            event.preventDefault();
            languageWaitNotice.hidden = false;
            return;
        }
        const notices = accessReloadNotices(field, hasNetworkDraft);
        if (!notices.length) return;
        event.preventDefault();
        if (await confirmAction({title: message("Switch language and reload AI access?"), message: notices.join(" "), confirmLabel: message("Switch language")})) {
            event.detail.navigate();
        }
    });
}

/** Keep all MCP credentials out of instructions intended for an AI assistant. */
function bindAccessTabs(field) {
    const tabs = ["connect", "manage", "manual"].map(name => field(name + "-tab"));
    function select(tab) {
        for (const candidate of tabs) {
            const active = candidate === tab;
            candidate.setAttribute("aria-selected", String(active));
            candidate.tabIndex = active ? 0 : -1;
            document.getElementById(candidate.getAttribute("aria-controls")).hidden = !active;
        }
    }

    tabs.forEach((tab, index) => {
        tab.onclick = () => select(tab);
        tab.onkeydown = event => {
            const targets = {
                ArrowRight: tabs[(index + 1) % tabs.length],
                ArrowLeft: tabs[(index + tabs.length - 1) % tabs.length],
                Home: tabs[0],
                End: tabs.at(-1),
            };
            const target = targets[event.key];
            if (!target) return;
            event.preventDefault();
            select(target);
            target.focus();
        };
    });
}

/** Bind the manual connection and the authenticated HTTPS workspace. */
function bindMcpSettings() {
    const field = (name) => document.getElementById("mcp-" + name);
    bindAccessTabs(field);
    const issue = field("issue"), revoke = field("revoke"), status = field("status");
    let busy = false;
    let mappedPort = null;
    const url = field("url"), copyStatus = field("copy-status");
    const prompt = field("setup-prompt"), localHost = field("local-host");
    const {discover: discoverOAuth, hasNetworkDraft} = bindOAuth(api, field);
    bindAccessLanguageGuard(field, hasNetworkDraft);
    const promptText = () => url.value && message("Help me add Open Energy Planner as a read-only MCP server in this client. Server URL: {0}. Use Streamable HTTP. Show me where to enter the Open Energy Planner read token privately in the client's settings. Do not ask me to paste it into this chat.", url.value);
    bindCopy(field("copy-url"), () => url.value, url, copyStatus, "URL");
    bindCopy(field("copy-prompt"), promptText, prompt, copyStatus, "Setup prompt");

    /** Update the URL and clear any prompt copied from the preceding address. */
    function showEndpoint(endpoint) {
        url.value = endpoint?.href ?? "";
        field("address").hidden = !url.value;
        field("prompt-row").hidden = !url.value;
        prompt.hidden = true;
        copyStatus.textContent = "";
    }

    /** Assemble a URL from a hostname and the port confirmed by Supervisor. */
    function manualEndpoint() {
        const input = localHost.value.trim();
        if (!mappedPort || !/^(?:[a-z0-9.-]+|\[[0-9a-f:.]+\])$/i.test(input)) {
            showEndpoint(null);
            return;
        }
        try {
            showEndpoint(new URL("http://" + input + ":" + mappedPort + "/mcp"));
        } catch {
            showEndpoint(null);
        }
    }

    /** Prefill the browser host without implying it reaches the mapped LAN port. */
    function renderAddress({url: address, host_port: hostPort, https_proof: proof}) {
        mappedPort = hostPort;
        field("port").textContent = hostPort ?? "";
        field("port-row").hidden = !hostPort;
        field("url-help").hidden = Boolean(address) || !hostPort;
        field("port-unavailable").hidden = Boolean(address || hostPort);
        localHost.value = location.hostname;
        if (address) showEndpoint(new URL(address, location.origin));
        else manualEndpoint();
        return discoverOAuth(proof, installationTimezone);
    }

    localHost.oninput = manualEndpoint;

    function render(state) {
        field("summary-manual").textContent = message(state.enabled ? "On" : "Off");
        issue.textContent = message(state.enabled ? "Replace token" : "Enable and create token");
        revoke.hidden = !state.enabled;
        status.textContent = message(state.enabled ? "Manual MCP access is enabled." : "Manual MCP access is disabled.");
        field("new-token").value = state.token ?? "";
        field("token-result").hidden = !state.token;
    }

    async function update(method) {
        if (busy) return;
        busy = true;
        issue.disabled = true;
        revoke.disabled = true;
        try {
            render(await api("/v1/mcp-access", method, method === "POST" ? {} : undefined));
        } catch {
            status.textContent = message("Could not update MCP access. Reload the page and try again.");
        } finally {
            busy = false;
            issue.disabled = false;
            revoke.disabled = false;
        }
    }

    issue.onclick = () => update("POST");
    revoke.onclick = () => update("DELETE");
    return async () => {
        try {
            const state = await api("/v1/mcp-access");
            const discovery = renderAddress(state);
            render(state);
            issue.disabled = false;
            field("access").hidden = false;
            await discovery;
            return true;
        } catch {
            field("access").hidden = true;
            return false;
        }
    };
}

bindSettingsActions();
const loadSettings = bindMcpSettings();

/** Load Access without fetching or changing physical installation settings. */
async function loadAccess() {
    const button = connect.querySelector("button");
    button.disabled = true;
    try {
        const available = await loadSettings();
        connect.hidden = available;
        accessStatus.textContent = available ? "" : message("MCP settings are unavailable. Check your connection and try again.");
        if (available) connect.reset();
    } finally {
        button.disabled = false;
    }
}

connect.onsubmit = event => {
    event.preventDefault();
    installationToken = document.getElementById("token").value;
    void loadAccess();
};
api("setup/session").then(session => {
    installationTimezone = session.timezone;
    if (session.ingress || session.authenticated) return loadAccess();
}).catch(() => {
    accessStatus.textContent = message("Connection status is unavailable. Refresh to try again.");
});
