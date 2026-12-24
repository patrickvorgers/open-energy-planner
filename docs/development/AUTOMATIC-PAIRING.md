# Automatic HA OS connection

HA OS is the default installation route. After installing and starting the planner app, installing the Marketplace integration and restarting Home Assistant on Home Assistant 2026.11 or newer, **no pairing code, approval, address, token or extra app login is required**. Follow [Install OEP](../users/install.md) for that order. Installation settings still belong to the app wizard. Physical control remains in user-owned HA automations.

## Trusted connection

1. Supervisor gives the app its own Unix socket in `SUPERVISOR_SOCKET`. The app calls the Supervisor API over that socket without an app token when its runtime user can open it. Supervisor creates the socket with owner-only permissions, so the non-root app user (UID 10001) uses the legacy app-token TCP API instead. An older Supervisor without the socket also uses that token API. When neither transport is usable, the app reports no Supervisor access and keeps its local UI available. The app announces its service to load the integration and opens Supervisor's HA WebSocket proxy through the same selected transport.
2. A single 15-second deadline covers the Supervisor WebSocket challenge and authentication reply. The socket already identifies the app, so the authentication message carries no app token there. If the deadline expires, the app closes that connection and retries after the normal 10-second delay. Once authenticated, the app sends only `open_energy_planner/supervisor_link`, including its UUID, persistent certificate fingerprint, local endpoint and a fresh private bootstrap proof. This bootstrap client never reads HA configuration, measurements or Recorder data.
3. The integration requires an authenticated HA administrator. It calls the app's pinned-TLS `/pair/supervisor` endpoint with that private proof and the HA instance identity. Public mDNS metadata alone cannot invoke automatic authorization.
4. The app durably creates a separate peer credential, or retains the credential of the same HA owner. It refuses a different owner. The integration reconciles the one config entry. Same-installation reconnects retain entity identities and reject an unexpected certificate change.
5. The app retries startup failures every ten seconds. Successful idempotent handshakes run every thirty seconds. App/HA restart and lost peer credentials recover without user action. Existing plan validity rules remain unchanged.
6. Subsequent HA data reads and virtual-device management run through the integration. The TLS peer listener forwards only the explicit synchronization routes to the app. It cannot edit app settings or authorize peers. The app and integration must use the same release and build.

```mermaid
flowchart LR
  subgraph HA["Home Assistant OS"]
    S["Supervisor: authenticated bootstrap and ingress"]
    subgraph CORE["Home Assistant Core"]
      I["OEP custom integration"]
      D["Energy, states, Recorder"] --> I
      I --> V["Virtual devices"]
    end
    subgraph APP["OEP app"]
      B["Bootstrap adapter"]
      U["App wizard"]
      T["Persistent TLS identity / peer credential"]
      P["Planning and app storage"]
      U --> P
      T --> P
    end
    B -->|"Supervisor-authenticated private command"| S
    S --> I
    I <-->|"Pinned TLS: bind, then synchronize"| T
    S -->|"Existing HA login. Ingress prefix"| U
  end
  style HA fill:#e8f5e9,stroke:#2e7d32
  style CORE fill:#dcedc8,stroke:#558b2f
  style I fill:#fff3e0,stroke:#ef6c00
  style APP fill:#e3f2fd,stroke:#1565c0
```

## Installation replacement

Home Assistant admits one OEP config entry. The authenticated connection keeps
the entry matching the current app when upgrading from older releases that
could create duplicates. It unloads and removes the obsolete entries through
Home Assistant. Replacing the app with a new identity reuses the one remaining
entry, clears its old OEP registry projection, local control intent and planning
groups, and stores a new projection namespace before setting up the entry.
The namespace prevents Home Assistant from restoring deleted registry metadata
when a new app configures a device with the same role or sensor.

An unauthenticated announcement or failed plan status response cannot trigger cleanup. A
previously connected Supervisor app can be replaced automatically in the same
app slot. A new standalone app requires fresh consent. Once its connection has
been saved, a later announcement can resume an interrupted replacement with a
plan status response authenticated using the saved TLS pin and credential. Repeated trusted
Supervisor handshakes also resume interrupted setup. Same-identity reconnects
keep the current namespace and local settings. Keep the Home Assistant and app
backups together if the previous projection must be restored.

## Readiness diagnostics and manual fallback

The integration files must be installed and loaded by HA, and the OEP app must
be running, before automatic connection can complete. Restart Home Assistant
Core after first placing or replacing custom integration files. A stopped app
cannot register itself automatically. Adding the integration manually opens an
explicitly labelled advanced standalone fallback. Its description directs HA OS
users to cancel that form and start the app, without entering a URL or token.
The fallback and its existing validation remain available for standalone setups.

Supervisor suppresses identical app/service/config announcements. Its startup
discovery list also excludes stopped apps. If HA restarts while OEP is stopped,
an unchanged announcement on the next app start would never load the integration.
Each app lifetime therefore announces a fresh public `announcement_id`. This is
delivery metadata, not a credential or authorization proof. The same Supervisor
discovery record, OEP installation ID, TLS certificate and stored HA peer remain
unchanged. The existing authenticated bootstrap still establishes ownership.

An HA `unknown_command` response means the OEP handler is not loaded. It cannot
establish whether integration files are absent or simply not loaded yet. The
warning reports this uncertainty and explains installation/restart steps. A
`link_failed` response proves the handler is loaded but pairing did not complete.
Other rejected responses retain unknown loaded status. Transport/authentication
failures have a separate Supervisor warning. An accepted request is logged
without claiming that credentials were persisted or the installation wizard is
complete. Retries never install files, start the app or restart HA automatically.
Only confirmed peer ownership and a loaded config entry establish pairing.

## App access and packaging

The manifest in `ha_app/config.yaml` enables `homeassistant_api`, default-role `hassio_api`, discovery and ingress on port 8099. It keeps Supervisor's default TCP app token so the non-root app user can use the legacy token API when the per-app socket is inaccessible. Supervisor 2026.11.1 and newer supplies `SUPERVISOR_SOCKET`; the app prefers that socket when its runtime user can open it. An older Supervisor without the socket uses the token API. App identity and network lookups, network-address suggestions, discovery announcements and the HA WebSocket proxy all use the same selected transport. It offers only the optional database URL and migration settings, with no published administrative HTTP port or writable HA configuration mount. `script/release/package_ha_app.py NEW_DIRECTORY` generates a new self-contained HA app repository build context, using the same release sources and locked dependencies. It excludes ignored credentials, fixtures and caches. Product publication remains separately gated. Required automated acceptance uses the actual-Supervisor Docker environment. AMD64 is the currently enabled architecture.

The app generates its internal administration secret once in private storage. Browser users do not see it through ingress. Authorization requires the **actual socket peer** to be the standard Supervisor ingress address `172.30.32.2` and a valid `X-Ingress-Path`. Forwarded-IP headers grant no trust. HTML assets and API requests retain the ingress prefix. The canonical HA UI link comes from Supervisor's own app slug. An advanced standalone `--ui-url` / `OEP_PUBLIC_UI_URL` override avoids publishing an unreachable container hostname.

The startup wrapper prepares only its `/data` directory and drops root before the app begins. Back up the internal administration secret, `pairing.json`, TLS certificate/key and app data consistently with the HA config entry. A replacement requires a trusted pairing and an authenticated plan status response from the new installation.

Upgrade the app and integration from the same tested installation bundle. Keep
the existing HA config entry, app data directory, pairing state and certificate.
Stop the old app before replacing its files and restart Home Assistant to load
the paired integration. A mismatched build cannot fetch or acknowledge a new
plan. The integration withdraws previously accepted commands at their local
validity boundary. After the paired restart, check the existing entry and entity
IDs, a newly accepted plan ID and the matching app acknowledgement. If rollback
is required, restore both program versions from the same previous bundle.

## Standalone containers

Without Supervisor there is no pre-established trusted channel. `_oep._tcp.local.` remains an untrusted address/identity hint. The standalone path therefore retains one explicit app confirmation with matching verification codes. The admin token stays separate from the generated HA peer credential. Pending requests expire after five minutes and are bounded to eight candidates. Manual URL/token configuration remains an advanced fallback. It is not the default lab or HA OS onboarding path.

For a paired standalone app, a different advertised address must answer the
plan status request with the saved TLS pin, peer credential and installation ID
before Home Assistant saves it. An unavailable or unverified address leaves the
saved connection in place. The same address requires no additional check.

Crypto uses `cryptography==51.0.1`. MDNS uses `zeroconf==0.154.1`. Original license notices remain in `THIRD_PARTY_NOTICES.md`. Optional multicast/address-discovery failure does not stop the app's HTTP API or UI.

## Verification boundary

Native tests verify ownership/proof rejection, restart persistence, ingress source/prefix trust, Unicode authorization rejection, Supervisor socket transport with legacy token fallback and optional discovery failure. Actual HA tests run the real config flow and TLS callback, including same-entry migration, credential recovery and non-admin rejection. Desktop/mobile Playwright tests traverse a real prefixing HTTP proxy and reach the wizard without login/approval clicks. Solver scenario expectations are unchanged.

The default [real Supervisor developer environment](DEVELOPER-ENVIRONMENT.md) runs actual app installation, authenticated bootstrap and HA ingress login. Automated acceptance covers clean/warm setup, outer restart, Supervisor update and preserved state. It uses a private inner Docker engine and simulated meter/history inputs. It does not establish physical equipment or host-specific HAOS kernel behavior. No personal VM is a required test or deployment target.

Official references: [Supervisor communication](https://developers.home-assistant.io/docs/apps/communication/), [ingress](https://developers.home-assistant.io/docs/apps/presentation/), [HA WebSocket extension](https://developers.home-assistant.io/docs/frontend/extending/websocket-api).

The HA status entity exposes non-secret `connection_type` (`supervisor` or `standalone`). Automatic lab provisioning requires exactly one integration and a Supervisor projection without a connection issue, including for retained legacy entries. An active manual connection cannot satisfy this check. Host commands require a validated local Docker endpoint before staging or Compose operations. Malformed JSON secrets are rejected without server errors.
