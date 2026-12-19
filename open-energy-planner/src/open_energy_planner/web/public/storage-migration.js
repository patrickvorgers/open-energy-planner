/** Keep database maintenance visible independently of the runtime that is being restarted. */
import {message} from "./app-language.js";
import {percentage} from "./display.js";
import {confirmAction} from "./confirmation.js";
const PHASES = {
    idle: message("Ready to change database"),
    preparing: message("Preparing: Waiting for application tasks to stop"),
    copying: message("Copying application data"),
    verifying: message("Verifying copied data"),
    checking: message("Checking the new database and application"),
    restarting: message("Restarting the app"),
    completed: message("Migration complete: The app is using the new database"),
    restored: message("Previous database restored"),
    interrupted: message("Migration interrupted: Review recovery options"),
    failed: message("Migration needs attention")
};
const POLL_MILLISECONDS = 2000, STATUS_TIMEOUT_MILLISECONDS = 5000, ACTION_TIMEOUT_MILLISECONDS = 35000;

/** Build the authenticated request without following redirects during a restart. */
function migrationRequestOptions(token, body) {
    const options = {
        method: "GET",
        headers: {Authorization: `Bearer ${token}`},
        redirect: "error",
        cache: "no-store",
    };
    if (body) {
        options.method = "POST";
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(body);
    }
    options.signal = AbortSignal.timeout(body ? ACTION_TIMEOUT_MILLISECONDS : STATUS_TIMEOUT_MILLISECONDS);
    return options;
}

/** Bind one explicit editor and an independently reconnecting, authenticated maintenance status. */
export function bindStorageMigration(getToken, onReady) {
    const find = id => document.getElementById(id);
    const base = document.querySelector('meta[name="oep-api-base"]').content;
    let checkId = null, checkGeneration = 0, latest = null, timer = null, requestPending = false, enabled = false, polling = false, recoveryError = "";
    const recovery = message("Open Energy Planner: Database migration recovery\n\nKeep the original database and the complete application data directory.\nBefore release: Use Restore previous database in Data storage.\nAfter release: Never select the old source directly: New data may exist. Use a new migration.\nIf the app cannot start: Stop the app and add --recover-storage to the normal Python module startup command, keeping the normal --live/--demo and --data arguments. This only restores an unreleased migration.\nFor Home Assistant app recovery without a reachable maintenance screen: Enable recover_storage in the app configuration and start the app. Disable it after the original database is restored. This only applies before release. A released migration requires repair of the selected database or a backup consistent with the released target. Never restore pre-migration bootstrap settings after release.\nThe private database-migration.json journal retains the original connection. database-selection.json overrides Supervisor/container connection settings. Do not delete these files or publish their credentials.\nA network timeout does not prove failure. Reconnect and check durable status before taking action.\n");
    const download = find("download-recovery");
    download.href = URL.createObjectURL(new Blob([recovery], {type: "text/plain"}));
    window.addEventListener("pagehide", () => {clearTimeout(timer); URL.revokeObjectURL(download.href);}, {once: true});

    /** Never surface database-driver errors or follow redirects carrying the administration token. */
    async function request(action = "", body = null) {
        const url = base + "v1/storage/migration" + (action ? "/" + action : "");
        const response = await fetch(url, migrationRequestOptions(getToken(), body));
        if ([401, 404].includes(response.status)) enabled = false;
        if (response.status === 401) find("connect").hidden = false;
        if (response.ok) return response.json();
        if (response.status === 404) throw new Error(message("Maintenance controls are unavailable in this runtime."));
        if ([400, 503].includes(response.status)) throw new Error(await response.text());
        throw new Error(message("The operation could not be completed. Check the connection, settings and confirmation."));
    }

    /** Invalidate preflight whenever destination input changes. Stale consent cannot start a copy. */
    function invalidate() {
        checkGeneration += 1;
        checkId = null;
        find("migration-confirmation").hidden = true;
        find("overwrite-destination").checked = false;
        find("start-migration").disabled = true;
        find("destination-result").textContent = "";
    }

    /** Keep progress and errors tied to the same durable phase and counted rows. */
    function renderProgress(status) {
        const visible = status.phase !== "idle";
        find("migration-progress").hidden = !visible;
        find("migration-phase").textContent = PHASES[status.phase] || message("Checking migration status");
        find("migration-summary").textContent = status.source && status.destination ? `${status.source} → ${status.destination}` : "";
        const active = ["preparing", "copying", "verifying", "checking", "restarting"].includes(status.phase);
        if (status.running || active) recoveryError = "";
        const error = recoveryError || status.error || "";
        find("migration-error").hidden = !error;
        find("migration-error").textContent = message(error);
        renderRowProgress(status, active);
    }

    /** Keep an active meter indeterminate until actual row counts arrive. */
    function renderRowProgress(status, active) {
        const meter = find("migration-meter");
        meter.hidden = !active;
        if (!Number.isFinite(status.percent)) {
            meter.removeAttribute("value");
            find("migration-count").textContent = "";
            return;
        }
        meter.value = status.percent;
        find("migration-count").textContent = message("{0} of {1} rows: {2}", status.done.toLocaleString(), status.total.toLocaleString(), percentage(status.percent));
    }

    /** Show only progress from real counts. Retain recovery controls after a failed reconnect. */
    function render(status) {
        const wasRunning = latest?.running;
        latest = status;
        find("connect").hidden = true;
        find("database-connection").dataset.running = String(status.running);
        if (!status.running) find("status").textContent = message("The app is paused for database maintenance. Storage measurements return after restart.");
        find("database-connection").hidden = false;
        find("connection-summary").textContent = status.connection || status.backend;
        find("change-database").disabled = !status.running || requestPending;
        renderProgress(status);
        find("retry-migration").hidden = !status.can_retry;
        find("retry-migration").textContent = message(status.released ? "Retry app startup" : "Retry migration");
        find("restore-database").hidden = !status.can_restore;
        find("retry-connection").hidden = true;
        if (!status.running) {find("migration-editor").hidden = true; find("destination-url").value = "";}
        if (status.running && wasRunning === false) queueMicrotask(onReady);
    }

    /** Keep polling during runtime shutdown. Loss of HTTP is never reported as migration failure. */
    async function refresh() {
        if (!enabled || polling) return;
        polling = true;
        clearTimeout(timer);
        try { render(await request()); }
        catch (error) {
            if (latest && !latest.running) {
                find("migration-phase").textContent = message("Reconnecting: Migration status temporarily unavailable");
                find("retry-connection").hidden = false;
            } else if (latest) {
                find("migration-error").hidden = false;
                find("migration-error").textContent = message(error.message);
            }
        } finally {polling = false; if (enabled) timer = setTimeout(refresh, POLL_MILLISECONDS);}
    }

    /** Serialize actions, keep instructions visible, and recover status after ambiguous HTTP outcomes. */
    async function action(name, body) {
        if (requestPending) return;
        requestPending = true;
        recoveryError = "";
        for (const id of ["start-migration", "retry-migration", "restore-database", "check-destination"]) find(id).disabled = true;
        try { render(await request(name, body)); }
        catch (error) {
            if (latest?.running) find("destination-result").textContent = message(error.message);
            else {recoveryError = message(error.message); find("migration-error").hidden = false; find("migration-error").textContent = recoveryError; find("migration-progress").hidden = false;}
        }
        finally {
            requestPending = false;
            for (const id of ["retry-migration", "restore-database", "check-destination"]) find(id).disabled = false;
            await refresh();
            find("start-migration").disabled = !latest?.running || !checkId || !find("overwrite-destination").checked;
        }
    }
    find("change-database").onclick = () => {invalidate(); find("migration-editor").hidden = false; find("destination-kind").focus();};
    find("cancel-migration-edit").onclick = () => {invalidate(); find("migration-editor").hidden = true; find("destination-url").value = ""; find("change-database").focus();};
    find("destination-kind").onchange = () => {
        invalidate();
        const kind = find("destination-kind").value, local = kind === "sqlite";
        find("destination-url-label").hidden = local; find("destination-url").required = !local; find("destination-url").value = "";
        find("destination-format").textContent = message({postgresql: "Format: postgresql+psycopg://USER:PASSWORD@HOST:5432/DATABASE", mariadb: "Format: mariadb+pymysql://USER:PASSWORD@HOST:3306/DATABASE", mysql: "Format: mysql+pymysql://USER:PASSWORD@HOST:3306/DATABASE", sqlite: "Uses the local database in the existing application data directory."}[kind]);
    };
    find("destination-url").oninput = invalidate;
    find("destination-url").required = true;
    find("overwrite-destination").onchange = () => {find("start-migration").disabled = !checkId || !find("overwrite-destination").checked;};
    function setDestinationCheckPending(pending) {
        requestPending = pending;
        for (const id of ["check-destination", "destination-kind", "destination-url"]) {
            find(id).disabled = pending;
        }
    }

    /** Bind consent to the checked destination and show what its existing data means. */
    function showVerifiedDestination(result) {
        checkId = result.check_id;
        find("destination-result").textContent = message(result.contains_oep_data
            ? "Connection verified: Existing data belonging to this app will be replaced."
            : "Connection verified: No existing tables belonging to this app found.");
        find("migration-route").textContent = `${latest.connection || latest.backend} → ${result.destination || result.backend}`;
        find("migration-confirmation").hidden = false;
    }

    find("migration-editor").onsubmit = async event => {
        event.preventDefault();
        if (requestPending) return;
        invalidate();
        setDestinationCheckPending(true);
        const generation = checkGeneration;
        const kind = find("destination-kind").value;
        const url = kind === "sqlite" ? null : find("destination-url").value.trim();
        try {
            const result = await request("check", {url});
            if (generation === checkGeneration) showVerifiedDestination(result);
        } catch (error) {
            if (generation === checkGeneration) find("destination-result").textContent = message(error.message);
        } finally {
            setDestinationCheckPending(false);
        }
    };

    function canConfirmMigration() {
        return !requestPending && checkId && find("overwrite-destination").checked;
    }

    find("start-migration").onclick = async () => {
        if (!canConfirmMigration()) return;
        const openingCheck = checkId, generation = checkGeneration;
        if (!await confirmAction({title: message("Change database?"), message: message("{0}\n\nExisting tables belonging to this app in the destination will be replaced. Other applications' tables are kept. Planning pauses while data is copied and verified. The original database is retained.", find("migration-route").textContent), confirmLabel: message("Change database")})) return;
        if (!canConfirmMigration()) return;
        if (checkId !== openingCheck || checkGeneration !== generation || !latest.running) return;
        find("migration-recovery").open = true;
        return action("start", {check_id: checkId, overwrite: true});
    };
    find("retry-migration").onclick = async () => {
        if (requestPending || !latest?.can_retry) return;
        const openingState = recoveryState();
        if (!latest.released && !await confirmAction({title: message("Retry database migration?"), message: message("{0} → {1}\n\nExisting tables belonging to this app in the destination will be replaced again. Other applications' tables are kept. The original database is retained.", latest.source, latest.destination), confirmLabel: message("Retry migration")})) return;
        if (requestPending || recoveryState() !== openingState) return;
        return action("retry", {overwrite: !latest.released});
    };
    find("restore-database").onclick = async () => {
        if (requestPending || !latest?.can_restore) return;
        const openingState = recoveryState();
        if (!await confirmAction({title: message("Restore previous database?"), message: message("The app will restart using the retained source: {0}.\n\nThe unfinished destination copy will not be used. Restoration is only available before a migration releases the destination.", latest.source || latest.backend), confirmLabel: message("Restore database")})) return;
        if (requestPending || recoveryState() !== openingState) return;
        return action("restore", {});
    };
    /** Ignore changing progress counters while keeping consent tied to the same recovery operation. */
    function recoveryState() {
        return JSON.stringify([latest?.phase, latest?.released, latest?.can_retry, latest?.can_restore, latest?.source, latest?.destination]);
    }
    find("retry-connection").onclick = () => {enabled = true; refresh();};
    return () => {enabled = true; refresh();};
}
