/** Edit network policy through the authenticated installation connection. */
import {message} from "./app-language.js";
const NETWORK_PATH = "/v1/mcp-oauth/network";

/** Bind the policy editor, returning its loader and an unsaved-draft check for navigation. */
export function bindNetwork(api, field, refreshDiscovery) {
    const form = field("network");
    const scope = field("network-scope");
    const networks = field("networks");
    const suggestion = field("network-suggestion");
    const row = field("networks-row");
    const save = field("network-save");
    const status = field("network-status");
    let savedNetworks = [];
    let savedScope = "";
    let savedInput = "";
    /** Compare visible fields with the rendered baseline, including any suggested subnets. */
    const hasDraft = () => scope.value !== savedScope || (scope.value === "local" && networks.value !== savedInput);

    function showScope() {
        row.hidden = scope.value !== "local";
        networks.required = !row.hidden;
        save.disabled = !scope.value;
    }

    function clearNetworkError() {
        if (networks.hasAttribute("aria-invalid")) {
            networks.removeAttribute("aria-invalid");
            networks.setCustomValidity("");
            status.textContent = "";
        }
    }

    /** Replace the editor and its draft baseline with the confirmed policy. */
    function render(policy) {
        clearNetworkError();
        scope.value = policy.local_only ? "local" : "any";
        savedNetworks = policy.networks;
        const suggestedNetworks = savedNetworks.length ? [] : policy.suggested_networks ?? [];
        networks.value = (savedNetworks.length ? savedNetworks : suggestedNetworks).join(", ");
        savedScope = scope.value;
        savedInput = networks.value;
        suggestion.hidden = !suggestedNetworks.length;
        showScope();
        save.textContent = message("Save network access");
    }

    scope.onchange = () => {
        clearNetworkError();
        showScope();
    };
    networks.oninput = () => {
        suggestion.hidden = true;
        clearNetworkError();
    };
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
        let invalid = false;
        try {
            const saved = await api(NETWORK_PATH, "PUT", body);
            render(saved);
            status.toggleAttribute("data-durability-uncertain", Boolean(saved.durability_uncertain));
            status.textContent = message(saved.durability_uncertain
                ? "The new network access is active. Storage could not confirm it will survive a restart."
                : "Network access saved.");
            void refreshDiscovery(saved);
        } catch (error) {
            invalid = localOnly && error.status === 400;
            status.textContent = message(invalid
                ? "Network access was not saved. Enter 1 to 16 private subnets with prefix lengths."
                : "Could not save network access. Try again.");
        } finally {
            form.elements.namedItem("network-controls").disabled = false;
            if (invalid) {
                networks.setAttribute("aria-invalid", "true");
                networks.setCustomValidity(status.textContent);
                networks.focus();
                networks.reportValidity();
            }
        }
    };

    /** Return the loaded policy or null and expose the replacement editor after a failed read. */
    const load = async () => {
        form.hidden = false;
        try {
            const policy = await api(NETWORK_PATH);
            render(policy);
            return policy;
        } catch {
            scope.value = "";
            savedNetworks = [];
            networks.value = savedScope = savedInput = "";
            suggestion.hidden = true;
            showScope();
            save.textContent = message("Replace network access");
            status.textContent = message("The saved network settings could not be loaded. Choose a scope to replace them.");
            return null;
        } finally {
            scope.disabled = false;
        }
    };
    return {load, hasDraft};
}
