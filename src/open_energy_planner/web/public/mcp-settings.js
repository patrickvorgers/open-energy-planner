/** Present MCP connection options through the authenticated Access page. */
import {bindSettingsActions} from "./settings-actions.js";

const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
const connect = document.getElementById("connect");
const accessStatus = document.getElementById("access-status");
const READ_TIMEOUT_MS = 10000;
let installationToken = "";

/** Use the installation credential only on Open Energy Planner's same-origin administration routes. */
async function api(path, method = "GET", body) {
    const headers = installationToken ? {Authorization: "Bearer " + installationToken} : {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(new URL(path.replace(/^\//, ""), base), {
        method, headers, body: JSON.stringify(body), cache: "no-store",
        redirect: "error", signal: AbortSignal.timeout(READ_TIMEOUT_MS)
    });
    if (!response.ok) throw new Error("Access request failed.");
    return response.json();
}

/** Keep all MCP credentials out of instructions intended for an AI assistant. */
function bindMcpSettings() {
    const field = (name) => document.getElementById("mcp-" + name);
    const issue = field("issue"), revoke = field("revoke"), status = field("status");
    let busy = false;
    let endpointUrl = "";

    /** Select a token-free prompt even when the browser restricts clipboard access over HTTP. */
    field("copy-prompt").onclick = async () => {
        if (!endpointUrl) return;
        const copiedEndpoint = endpointUrl;
        const prompt = field("setup-prompt");
        const message = field("copy-status");
        prompt.value = "Help me add Open Energy Planner as a read-only MCP server in this client. Server URL: " +
            copiedEndpoint + ". Use Streamable HTTP. Show me where to enter the Open Energy Planner read token privately in the client's settings. Do not ask me to paste it into this chat.";
        try {
            await navigator.clipboard.writeText(prompt.value);
            if (copiedEndpoint !== endpointUrl) return;
            message.textContent = "Setup prompt copied.";
        } catch {
            if (copiedEndpoint !== endpointUrl) return;
            prompt.hidden = false;
            prompt.select();
            message.textContent = "Copy the selected setup prompt.";
        }
        message.hidden = false;
    };

    /** Update the URL and clear any prompt copied from the preceding address. */
    function showEndpoint(endpoint) {
        endpointUrl = endpoint?.href ?? "";
        field("url").textContent = endpointUrl;
        field("address").hidden = !endpointUrl;
        field("prompt-row").hidden = !endpointUrl;
        field("setup-prompt").hidden = true;
        field("copy-status").hidden = true;
    }

    /** Assemble a URL from a manually provided hostname and port, without credentials or paths. */
    function manualEndpoint() {
        const input = field("local-host").value.trim();
        const port = field("local-port").valueAsNumber;
        if (!/^(?:[a-z0-9.-]+|\[[0-9a-f:.]+\])$/i.test(input) || !field("local-port").validity.valid || !port) {
            showEndpoint(null);
            return;
        }
        try {
            showEndpoint(new URL("http://" + input + ":" + port + "/mcp"));
        } catch {
            showEndpoint(null);
        }
    }

    /** Use the standalone address or the Supervisor port only when the local host is known. */
    function renderAddress({url, host_port: hostPort}) {
        const endpoint = url ? new URL(url, location.origin) : null;
        if (!endpoint && hostPort && location.protocol === "http:") {
            const localEndpoint = new URL("/mcp", location.origin);
            localEndpoint.port = hostPort;
            showEndpoint(localEndpoint);
        } else {
            showEndpoint(endpoint);
        }
        field("local-port").value = hostPort ?? "";
        field("port").textContent = hostPort ?? "";
        field("port-row").hidden = Boolean(endpointUrl) || !hostPort;
        field("url-help").hidden = Boolean(endpointUrl);
    }

    field("local-host").oninput = manualEndpoint;
    field("local-port").oninput = manualEndpoint;

    function render(state) {
        field("installation-id").textContent = state.installation_id;
        issue.textContent = state.enabled ? "Replace token" : "Enable and create token";
        revoke.hidden = !state.enabled;
        status.textContent = state.enabled ? "Read-only access is enabled." : "MCP access is disabled.";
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
            status.textContent = "Could not update MCP access. Reload the page and try again.";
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
            renderAddress(state);
            render(state);
            issue.disabled = false;
            field("access").hidden = false;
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
        accessStatus.textContent = available ? "" : "MCP settings are unavailable. Check your connection and try again.";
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
    if (session.ingress) return loadAccess();
}).catch(() => {
    accessStatus.textContent = "Connection status is unavailable. Refresh to try again.";
});
