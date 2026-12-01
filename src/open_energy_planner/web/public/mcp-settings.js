/** Bind the independent MCP credential controls to the authenticated Installation session. */
export function mcpSettings(api) {
    const field = (name) => document.getElementById("mcp-" + name);
    const issue = field("issue"), revoke = field("revoke"), status = field("status");
    let busy = false;

    function render(state) {
        field("url").value = state.url ? new URL(state.url, location.origin).href : "";
        field("url-help").hidden = Boolean(state.url);
        field("installation-id").value = state.installation_id;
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
            render(await api("/v1/mcp-access"));
            issue.disabled = false;
            field("access").hidden = false;
        } catch {
            field("access").hidden = true;
        }
    };
}
