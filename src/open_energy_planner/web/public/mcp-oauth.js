/** Discover and approve read-only OAuth access through the paired Home Assistant origin. */
import {message} from "./app-language.js";
import {confirmAction} from "./confirmation.js";
import {when} from "./display.js";
import {bindCopy} from "./mcp-copy.js";
import {bindNetwork} from "./mcp-network.js";

const CONSENT_STORAGE = "open-energy-planner:mcp-consent";
const CONSENT_PATH = "/v1/mcp-oauth/consent";
const SOLVER_SHARING_PATH = "/v1/mcp-oauth/solver-sharing";
const RESOURCE = "/api/open_energy_planner/mcp";
const RESOURCE_METADATA = "/.well-known/oauth-protected-resource" + RESOURCE;
const ISSUER = "/api/open_energy_planner/oauth";
const DISCOVERY_TIMEOUT = 5000;

/** Share a pending request only within the first-party Home Assistant browser tab. */
export function pendingConsent() {
    try {
        const handle = sessionStorage.getItem(CONSENT_STORAGE);
        return /^[A-Za-z0-9_-]{43}$/.test(handle ?? "") ? handle : null;
    } catch {
        return null;
    }
}

function clearConsent(handle) {
    if (pendingConsent() === handle) sessionStorage.removeItem(CONSENT_STORAGE);
}

/** Match a discovery reply to the app serving this Access page and claim no unverified address. */
async function discover(proof) {
    const options = {cache: "no-store", credentials: "omit", redirect: "error", signal: AbortSignal.timeout(DISCOVERY_TIMEOUT)};
    const resource = new URL(RESOURCE, location.origin);
    const metadata = new URL(RESOURCE_METADATA, location.origin);
    const [description, challenge, authorization] = await Promise.all([
        fetch(metadata, options),
        fetch(resource, options),
        fetch("/.well-known/oauth-authorization-server" + ISSUER, options),
    ]);
    if (!description.ok || !authorization.ok || challenge.status !== 401) return null;
    if (!challenge.headers.get("WWW-Authenticate")?.includes('resource_metadata="' + metadata.href + '"')) return null;
    const [details, server] = await Promise.all([description.json(), authorization.json()]);
    const matchingInstallation = details.installation_proof === proof && details.resource === resource.href;
    if (!matchingInstallation || !matchesIssuer(details, server)) return null;
    return resource.href;
}

/** Verify the advertised authorization server and its required PKCE method. */
function matchesIssuer(details, server) {
    const issuer = location.origin + ISSUER;
    return details.authorization_servers?.includes(issuer) && server.issuer === issuer
        && server.code_challenge_methods_supported?.includes("S256");
}

function bindConsent(api, field) {
    const panel = field("consent");
    const client = field("consent-client");
    const status = field("consent-status");
    const actions = field("consent-actions");
    const back = field("consent-return");
    const approve = field("consent-approve");
    const deny = field("consent-deny");

    /** Record a single explicit user decision before displaying the validated callback. */
    async function decide(handle, allow) {
        approve.disabled = deny.disabled = true;
        try {
            const result = await api(CONSENT_PATH, "POST", {request: handle, allow});
            clearConsent(handle);
            back.href = result.redirect;
            back.hidden = false;
            actions.hidden = true;
            status.textContent = message(allow ? "Read-only access approved." : "Access denied.");
        } catch {
            status.textContent = message("Could not complete the request. Try again or restart the connection in your client.");
        } finally {
            approve.disabled = deny.disabled = false;
        }
    }

    return async () => {
        const handle = pendingConsent();
        if (!handle) return;
        panel.hidden = false;
        actions.hidden = true;
        status.textContent = message("Loading the connection request.");
        try {
            const request = await api(CONSENT_PATH + "?request=" + encodeURIComponent(handle));
            client.textContent = message("{0} requests read-only access. Return address: {1}", request.client_name, request.redirect_uri);
            status.textContent = "";
            approve.onclick = () => decide(handle, true);
            deny.onclick = () => decide(handle, false);
            actions.hidden = false;
        } catch {
            clearConsent(handle);
            status.textContent = message("This request is unavailable. Restart the connection in your client.");
        }
    };
}

/** Return HTTPS initialization and a draft check for its network editor. */
export function bindOAuth(api, field) {
    const checkConsent = bindConsent(api, field);
    const loadClients = bindAuthorizedClients(api, field);
    const loadSharing = bindSolverSharing(api, field);
    const url = field("https-url");
    const prompt = field("https-setup-prompt");
    const copyStatus = field("https-copy-status");
    const refresh = bindDiscovery(field);
    let installationProof;
    const {load: loadNetwork, hasDraft: hasNetworkDraft} = bindNetwork(api, field, policy => {
        showNetworkSummary(field, policy);
        return refresh(installationProof, policy);
    });

    bindCopy(field("https-copy"), () => url.value, url, copyStatus, "HTTPS URL");
    bindCopy(field("https-prompt"), () => url.value && message(
        "Help me add Open Energy Planner as a read-only MCP server in this client. Server URL: {0}. Use Streamable HTTP and the client's OAuth sign-in. Ask me to review access in Home Assistant.", url.value
    ), prompt, copyStatus, "HTTPS setup prompt");
    /** Load each HTTPS panel independently once an installation proof is available. */
    const discover = async (proof, timezone) => {
        if (!proof) return;
        installationProof = proof;
        field("manage-https").hidden = false;
        field("manage-unavailable").hidden = true;
        await Promise.allSettled([
            checkConsent(), loadClients(timezone), loadSharing(),
            loadNetwork().then(policy => {
                showNetworkSummary(field, policy);
                return refresh(proof, policy);
            }),
        ]);
    };
    return {discover, hasNetworkDraft};
}

function showNetworkSummary(field, policy) {
    field("summary-network").textContent = message(policy?.local_only
        ? "Local networks only" : policy ? "Local and remote" : "Unavailable");
}

/** Present the live administrator policy and replace uncertain control state from the server. */
function bindSolverSharing(api, field) {
    const panel = field("solver-sharing");
    const toggle = field("solver-sharing-enabled");
    const status = field("solver-sharing-status");

    function show(enabled) {
        panel.hidden = false;
        toggle.checked = enabled;
        toggle.disabled = false;
        field("summary-sharing").textContent = message(enabled ? "On" : "Off");
    }

    async function load() {
        try {
            const {enabled} = await api(SOLVER_SHARING_PATH);
            show(enabled);
        } catch {
            toggle.disabled = true;
            field("summary-sharing").textContent = message("Unavailable");
        }
    }

    toggle.onchange = async () => {
        toggle.disabled = true;
        try {
            const settings = await api(SOLVER_SHARING_PATH, "PUT", {enabled: toggle.checked});
            show(settings.enabled);
            status.toggleAttribute("data-durability-uncertain", Boolean(settings.durability_uncertain));
            status.textContent = message(settings.durability_uncertain
                ? "The change is active. Storage could not confirm it will survive a restart."
                : settings.enabled ? "Solver input sharing is on." : "Solver input sharing is off.");
        } catch {
            status.textContent = message("Could not confirm the change. Check the current setting or reload.");
            await load();
        }
    };

    return load;
}

/** Display a client registration without treating its name as an identifier. */
function clientRow(client, timezone, disconnect) {
    const row = document.createElement("li");
    const details = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = client.name;
    details.append(name);
    if (timezone && client.authorized_at && Number.isFinite(Date.parse(client.authorized_at))) {
        const date = document.createElement("time");
        date.dateTime = client.authorized_at;
        date.textContent = when(client.authorized_at, {}, timezone);
        details.append(date);
    }
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary mcp-disconnect";
    button.textContent = message("Disconnect");
    button.setAttribute("aria-label", message("Disconnect {0}", client.name));
    button.onclick = () => disconnect(client, button);
    row.append(details, button);
    return row;
}

/** Update the list and the summary from the same authorized inventory. */
function bindAuthorizedClients(api, field) {
    const list = field("clients");
    const status = field("clients-status");
    const heading = field("clients-heading");
    let timezone;
    let busy = false;

    function render(clients, notice) {
        list.replaceChildren(...clients.map(client => clientRow(client, timezone, disconnect)));
        list.hidden = !clients.length;
        field("summary-clients").textContent = String(clients.length);
        status.textContent = notice || (clients.length ? "" : message("No authorized clients."));
    }

    function restoreClientFocus(index) {
        if (document.activeElement !== document.body || heading.closest("[hidden]")) return;
        const buttons = list.querySelectorAll("button");
        (buttons[Math.min(index, buttons.length - 1)] ?? heading).focus();
    }

    async function revoke(client, button) {
        busy = true;
        const buttons = [...list.querySelectorAll("button")];
        buttons.forEach(control => { control.disabled = true; });
        try {
            const result = await api(CONSENT_PATH, "DELETE", {client_id: client.client_id});
            status.toggleAttribute("data-durability-uncertain", Boolean(result.durability_uncertain));
            const notice = result.durability_uncertain
                ? message("The change is active. Storage could not confirm it will survive a restart.")
                : message("{0} disconnected.", client.name);
            render(result.clients, notice);
            restoreClientFocus(buttons.indexOf(button));
        } catch {
            status.textContent = message("Could not disconnect the assistant. Try again.");
            button.disabled = false;
            restoreClientFocus(buttons.indexOf(button));
        } finally {
            busy = false;
            buttons.forEach(control => { control.disabled = false; });
        }
    }

    async function disconnect(client, button) {
        if (busy) return;
        const confirmed = await confirmAction({
            title: message("Disconnect {0}?", client.name),
            message: message("This assistant will need to request read-only access again."),
            confirmLabel: message("Disconnect"),
        });
        if (confirmed && button.isConnected) await revoke(client, button);
    }

    return async zone => {
        timezone = zone;
        try {
            const {clients} = await api(CONSENT_PATH);
            render(clients);
        } catch {
            field("summary-clients").textContent = message("Unavailable");
            status.textContent = message("Authorized clients could not be loaded. Reload to try again.");
        }
    };
}

/** Keep discovery scoped to the latest saved policy and current browser origin. */
function bindDiscovery(field) {
    const status = field("https-status");
    const address = field("https-address");
    const available = field("https-available");
    let request = 0;
    return async (proof, policy) => {
        const current = ++request;
        address.hidden = available.hidden = true;
        field("https-url").value = "";
        field("https-copy-status").textContent = "";
        field("https-setup-prompt").hidden = true;
        if (location.protocol !== "https:") {
            status.textContent = message("Open Home Assistant through HTTPS to connect a client.");
            return;
        }
        status.textContent = message("Checking whether MCP is reachable at your Home Assistant address.");
        const endpoint = await discover(proof).catch(() => null);
        if (current !== request) return;
        if (endpoint) {
            field("https-url").value = endpoint;
            status.textContent = "";
            address.hidden = available.hidden = false;
        } else {
            status.textContent = message(policy?.local_only
                ? "MCP is unavailable from this connection. Use an allowed local network and check that Home Assistant can verify the client address."
                : "MCP is not reachable over HTTPS at this address. Check how your HTTPS proxy routes to Home Assistant or connect manually.");
        }
    };
}
