/** Edit network policy through the authenticated installation connection. */
const NETWORK_PATH = "/v1/mcp-oauth/network";

export function bindNetwork(api, field, refreshDiscovery) {
    const form = field("network");
    const scope = field("network-scope");
    const networks = field("networks");
    const row = field("networks-row");
    const save = field("network-save");
    const status = field("network-status");
    let savedNetworks = [];

    function showScope() {
        row.hidden = scope.value !== "local";
        networks.required = !row.hidden;
        save.disabled = !scope.value;
    }

    function render(policy) {
        scope.value = policy.local_only ? "local" : "any";
        savedNetworks = policy.networks;
        networks.value = savedNetworks.join("\n");
        showScope();
        save.textContent = "Save network access";
    }

    scope.onchange = showScope;
    form.onsubmit = async event => {
        event.preventDefault();
        if (!scope.value) return;
        const localOnly = scope.value === "local";
        const body = {
            local_only: localOnly,
            networks: localOnly ? networks.value.split(/[\s,]+/).filter(Boolean) : savedNetworks,
        };
        form.elements.namedItem("network-controls").disabled = true;
        status.textContent = "";
        try {
            const saved = await api(NETWORK_PATH, "PUT", body);
            render(saved);
            status.textContent = saved.durability_uncertain
                ? "The new network access is active. Storage could not confirm it will survive a restart."
                : "Network access saved.";
            void refreshDiscovery(saved);
        } catch (error) {
            status.textContent = error.status === 400
                ? "Enter up to 16 private networks with their prefix lengths."
                : "Could not save network access. Try again.";
        } finally {
            form.elements.namedItem("network-controls").disabled = false;
        }
    };

    return async () => {
        form.hidden = false;
        try {
            const policy = await api(NETWORK_PATH);
            render(policy);
            return policy;
        } catch {
            scope.value = "";
            savedNetworks = [];
            networks.value = "";
            showScope();
            save.textContent = "Replace network access";
            status.textContent = "The saved network settings could not be loaded. Choose a scope to replace them.";
            return null;
        } finally {
            scope.disabled = false;
        }
    };
}
