/** Bind the independent MCP credential controls to the authenticated Installation session. */
export function mcpSettings(api) {
    const field = (name) => document.getElementById("mcp-" + name);
    const issue = field("issue"), revoke = field("revoke"), status = field("status");
    let busy = false;

    function renderAddress({url, host_port: hostPort}) {
        const endpoint = url ? new URL(url, location.origin) : null;
        if (endpoint) {
            field("url").textContent = endpoint.href;
        } else if (hostPort && location.protocol === "http:") {
            const localEndpoint = new URL("/mcp", location.origin);
            localEndpoint.port = hostPort;
            field("url").textContent = localEndpoint.href;
        } else {
            field("url").textContent = "";
        }
        const hasAddress = Boolean(field("url").textContent);
        field("address").hidden = !hasAddress;
        field("port").textContent = hostPort ?? "";
        field("port-row").hidden = hasAddress || !hostPort;
        field("url-help").hidden = hasAddress;
    }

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
        } catch {
            field("access").hidden = true;
        }
    };
}
