/** Discover and approve read-only OAuth access through the paired Home Assistant origin. */
import {bindCopy} from "./mcp-copy.js";

const CONSENT_STORAGE = "open-energy-planner:mcp-consent";
const CONSENT_PATH = "/v1/mcp-oauth/consent";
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
    const issuer = location.origin + ISSUER;
    const matchingInstallation = details.installation_proof === proof && details.resource === resource.href;
    const advertisedIssuer = details.authorization_servers?.includes(issuer) && server.issuer === issuer;
    if (!matchingInstallation || !advertisedIssuer || !server.code_challenge_methods_supported?.includes("S256")) return null;
    return resource.href;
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
            status.textContent = allow ? "Read-only access approved." : "Access denied.";
        } catch {
            status.textContent = "Could not complete the request. Try again or restart the connection in your client.";
        } finally {
            approve.disabled = deny.disabled = false;
        }
    }

    return async () => {
        const handle = pendingConsent();
        if (!handle) return;
        panel.hidden = false;
        actions.hidden = true;
        status.textContent = "Loading the connection request.";
        try {
            const request = await api(CONSENT_PATH + "?request=" + encodeURIComponent(handle));
            client.textContent = request.client_name + " requests read-only access. Return address: " + request.redirect_uri;
            status.textContent = "";
            approve.onclick = () => decide(handle, true);
            deny.onclick = () => decide(handle, false);
            actions.hidden = false;
        } catch {
            clearConsent(handle);
            status.textContent = "This request is unavailable. Restart the connection in your client.";
        }
    };
}

export function bindOAuth(api, field) {
    const checkConsent = bindConsent(api, field);
    const revoke = field("https-revoke");
    const status = field("https-status");
    const url = field("https-url");
    const prompt = field("setup-prompt");

    bindCopy(field("https-copy"), () => url.value, url, field("copy-status"), "HTTPS URL");
    bindCopy(field("https-prompt"), () => url.value && (
        "Help me add Open Energy Planner as a read-only MCP server in this client. Server URL: " + url.value +
        ". Use Streamable HTTP and the client's OAuth sign-in. Ask me to review access in Home Assistant."
    ), prompt, field("copy-status"), "HTTPS setup prompt");
    revoke.onclick = async () => {
        revoke.disabled = true;
        try {
            await api(CONSENT_PATH, "DELETE", {});
            revoke.hidden = true;
            status.textContent = "All OAuth clients disconnected.";
        } catch {
            status.textContent = "Could not disconnect OAuth clients. Try again.";
        } finally {
            revoke.disabled = false;
        }
    };

    return async proof => {
        if (!proof) return;
        const httpsPanel = field("https");
        if (location.protocol !== "https:") {
            const grants = await api(CONSENT_PATH).catch(() => null);
            if (grants?.has_grants) {
                httpsPanel.hidden = revoke.hidden = false;
                status.textContent = "Open Home Assistant through HTTPS to connect another client.";
            }
            return;
        }
        httpsPanel.hidden = false;
        void checkConsent();
        void api(CONSENT_PATH).then(grants => {
            revoke.hidden = !grants.has_grants;
        }).catch(() => {});
        const endpoint = await discover(proof).catch(() => null);
        if (!endpoint) {
            status.textContent = "MCP is not reachable over HTTPS at this address. Check how your HTTPS proxy routes to Home Assistant or connect manually.";
            return;
        }
        url.value = endpoint;
        status.textContent = "";
        field("https-address").hidden = false;
    };
}
