/** Present read-only storage evidence using the shared authenticated app shell. */
import {onBrowserSignOut} from "./browser-session-events.js";
import {message} from "./app-language.js";
import {bindSettingsActions} from "./settings-actions.js";
import {bindStorageMigration} from "./storage-migration.js";
import {bindStorageHistory} from "./storage-history.js";
bindSettingsActions();
const base = document.querySelector('meta[name="oep-api-base"]').content;
const find = id => document.getElementById(id);
const READ_TIMEOUT_MILLISECONDS = 35000;
let token = "", busy = false;
onBrowserSignOut(() => { token = ""; });
const refreshMigration = bindStorageMigration(() => token, load);
const refreshHistory = bindStorageHistory(() => token, bytes, showDatabase);

/** Format byte measurements without converting unknown space into zero. */
function bytes(value) {
    if (!Number.isFinite(value)) return message("Unknown");
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
    return `${value.toLocaleString(undefined, {maximumFractionDigits: 2})} ${units[unit]}`;
}

/** Keep size, backend and scope attached to the same displayed observation. */
function showDatabase(usage) {
    find("backend").textContent = {sqlite: "SQLite", postgresql: "PostgreSQL", mariadb: "MariaDB", mysql: "MySQL"}[usage.backend] || message("Unknown");
    find("database-size").textContent = bytes(usage.database_bytes) + (usage.database_estimated ? message(" (estimated)") : "");
    find("size-scope").textContent = message(usage.backend === "sqlite" ? "For file-backed SQLite, includes WAL and shared-memory sidecars. Sizes can change during writes." : usage.database_estimated ? "Estimated size of visible tables and indexes in the connected database, including tables belonging to other applications. Server storage overhead is excluded." : "Whole connected database, including tables belonging to other applications. Server storage overhead is excluded.");
}

/** Present the live volume measurement and its quality independently of chart history. */
function showCapacity(usage) {
    find("free-space").textContent = bytes(usage.disk_free_bytes);
    find("volume-size").textContent = bytes(usage.disk_total_bytes);
    find("capacity-status").textContent = message({ok: "Sufficient space", low: "Low space", unknown: "Unknown", unavailable: "Measurement unavailable"}[usage.status] || "Unknown");
    find("capacity-note").textContent = message(usage.disk_free_bytes === null ? "Free space cannot be determined for this database. Check the database host or provider for capacity and quotas." : "Free space on the volume containing the active database. Low space means less than 1 GiB or 5.0% free. Other applications may share this space.");
    const warning = find("storage-warning");
    warning.hidden = usage.status !== "low";
    warning.textContent = message("Low storage space. Free space on the database volume or expand its capacity to protect future writes. Back up retained evidence before removing any files.");
    find("status").textContent = message(usage.measurement_failed ? "Some storage measurements are unavailable. Refresh to try again." : "Storage evidence refreshed.");
}

/** Show the saved daily database size until an explicit Refresh requests the live view. */
async function load(current = false) {
    if (busy) return;
    refreshMigration();
    busy = true;
    find("refresh").disabled = true;
    find("connect").querySelector("button").disabled = true;
    find("storage").hidden = true;
    find("storage-warning").hidden = true;
    find("status").textContent = message("Loading storage evidence…");
    try {
        const response = await fetch(base + "v1/storage", {headers: {Authorization: `Bearer ${token}`}, redirect: "error", cache: "no-store", signal: AbortSignal.timeout(READ_TIMEOUT_MILLISECONDS)});
        if (!response.ok) { if (response.status === 401) find("connect").hidden = false; throw new Error("Storage evidence unavailable. Check the connection and try again."); }
        const usage = await response.json();
        showCapacity(usage);
        find("connect").hidden = true;
        find("storage").hidden = false;
        await refreshHistory(usage, current);
    } catch {
        find("status").textContent = message(find("database-connection").dataset.running === "false" ? "The app is paused for database maintenance. Storage measurements return after restart." : "Storage evidence unavailable. Check the connection and try again.");
    } finally {
        busy = false;
        find("refresh").disabled = false;
        find("connect").querySelector("button").disabled = false;
    }
}

find("refresh").onclick = () => load(true);
find("connect").onsubmit = event => { event.preventDefault(); token = find("token").value; load(); };
fetch(base + "setup/session", {redirect: "error", cache: "no-store", signal: AbortSignal.timeout(READ_TIMEOUT_MILLISECONDS)})
    .then(response => response.json()).then(session => { if (session.ingress || session.authenticated) return load(); })
    .catch(() => { find("status").textContent = message("Connection status unavailable. Connect or refresh to try again."); });
