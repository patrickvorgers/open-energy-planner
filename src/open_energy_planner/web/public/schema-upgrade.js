const POLL_INTERVAL_MS = 1000;
const phases = {
    preparing: "Preparing the database",
    converting: "Converting stored data",
    indexing: "Building indexes",
    verifying: "Checking converted data",
    releasing: "Releasing storage",
    starting: "Starting Open Energy Planner",
};
const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.origin);
const endpoint = new URL("schema-upgrade/status", base);
const phase = document.querySelector("#upgrade-phase");
const meter = document.querySelector("#upgrade-meter");
const count = document.querySelector("#upgrade-count");
const error = document.querySelector("#upgrade-error");
const number = new Intl.NumberFormat(navigator.language);

const dutch = {
    "Database update": "Database-update",
    "Updating the database": "Database wordt bijgewerkt",
    "OEP is updating your stored data. Planning resumes automatically after the update.":
        "OEP werkt je opgeslagen gegevens bij. De planning wordt na de update automatisch hervat.",
    "Preparing the database": "Database voorbereiden",
    "Converting stored data": "Opgeslagen gegevens converteren",
    "Building indexes": "Indexen opbouwen",
    "Checking converted data": "Geconverteerde gegevens controleren",
    "Releasing storage": "Opslag vrijgeven",
    "Starting Open Energy Planner": "Open Energy Planner starten",
    "{done} of {total} records processed": "{done} van {total} records verwerkt",
    "Waiting to reconnect": "Wachten op verbinding",
    "Database update stopped": "Database-update gestopt",
    "Planning will resume after a successful update.": "De planning wordt hervat na een geslaagde update.",
    "Recovery required": "Herstel nodig",
    "Check the OEP app log for the update failure and follow the database recovery instructions before restarting.":
        "Bekijk de fout in het OEP-app-logboek en volg de herstelstappen voor de database voordat je opnieuw start.",
};

function message(english) {
    return document.documentElement.lang === "nl" ? dutch[english] ?? english : english;
}

async function applyLanguage() {
    // The dispatcher may be shipped separately. The recovery screen works in either merge order.
    if (!document.querySelector('meta[name="oep-language-module"]').content) return;
    try {
        const {localizePage} = await import("./app-language.js");
        localizePage();
    } catch {
        return;
    }
    for (const element of document.querySelectorAll("[data-i18n]")) {
        element.textContent = message(element.textContent.trim());
    }
    document.title = "Open Energy Planner: " + message("Database update");
    phase.textContent = message(phases.preparing);
}

function renderFailure() {
    document.querySelector("#upgrade-title").textContent = message("Database update stopped");
    document.querySelector("#upgrade-description").textContent = message("Planning will resume after a successful update.");
    phase.textContent = message("Recovery required");
    meter.hidden = count.hidden = true;
    error.textContent = message("Check the OEP app log for the update failure and follow the database recovery instructions before restarting.");
    error.hidden = false;
}

function render(status) {
    const label = message(phases[status.phase] ?? phases.preparing);
    if (phase.textContent !== label) phase.textContent = label;
    const {done, total} = status;
    const valid = [done, total].every(Number.isSafeInteger) && total > 0 && done >= 0 && done <= total;
    count.hidden = !valid;
    if (!valid) {
        meter.removeAttribute("value");
        return;
    }
    meter.max = total;
    meter.value = done;
    count.textContent = message("{done} of {total} records processed")
        .replace("{done}", number.format(done)).replace("{total}", number.format(total));
}

async function poll() {
    try {
        const response = await fetch(endpoint, {cache: "no-store"});
        if (!response.ok) throw new Error("Status unavailable");
        const status = await response.json();
        if (status.state === "ready") {
            location.replace(base);
            return;
        }
        if (status.state === "failed") {
            renderFailure();
            return;
        }
        render(status);
    } catch {
        phase.textContent = message("Waiting to reconnect");
        meter.removeAttribute("value");
        count.hidden = true;
    }
    setTimeout(poll, POLL_INTERVAL_MS);
}

await applyLanguage();
poll();
