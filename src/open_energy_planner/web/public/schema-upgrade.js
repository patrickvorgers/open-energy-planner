const POLL_INTERVAL_MS = 1000;
const STATUS_TIMEOUT_MS = 5000;
const phases = {
    preparing: "Preparing the database",
    converting: "Converting stored data",
    indexing: "Building indexes",
    indexing_plans: "Indexing archived plan references",
    replacing_index: "Replacing the reference index",
    verifying: "Checking converted data",
    saving: "Saving the database update",
    releasing: "Releasing storage",
    starting: "Starting Open Energy Planner",
};
const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.origin);
const endpoint = new URL("schema-upgrade/status", base);
const phase = document.querySelector("#upgrade-phase");
const meter = document.querySelector("#upgrade-meter");
const count = document.querySelector("#upgrade-count");
const step = document.querySelector("#upgrade-step");
const error = document.querySelector("#upgrade-error");
const contact = document.querySelector("#upgrade-contact");
const number = new Intl.NumberFormat(navigator.language);

const dutch = {
    "Database update": "Database-update",
    "Updating the database": "Database wordt bijgewerkt",
    "OEP is updating your stored data. Planning resumes automatically after the update.":
        "OEP werkt je opgeslagen gegevens bij. De planning wordt na de update automatisch hervat.",
    "Preparing the database": "Database voorbereiden",
    "Converting stored data": "Opgeslagen gegevens converteren",
    "Building indexes": "Indexen opbouwen",
    "Indexing archived plan references": "Verwijzingen uit opgeslagen plannen indexeren",
    "Replacing the reference index": "Verwijzingsindex vervangen",
    "Connected": "Verbonden",
    "Step {step} of {steps}": "Stap {step} van {steps}",
    "Compact the archive": "Archief compacter opslaan",
    "Check installation compatibility": "Installatiecompatibiliteit controleren",
    "Update archive references": "Archiefverwijzingen bijwerken",
    "Split appliance snapshots": "Apparaatsnapshots splitsen",
    "Share forecast block sets": "Prognoseblokken groeperen",
    "Checking converted data": "Geconverteerde gegevens controleren",
    "Saving the database update": "Databasewijzigingen opslaan",
    "Releasing storage": "Schijfruimte vrijgeven",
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
    meter.hidden = count.hidden = contact.hidden = step.hidden = true;
    error.textContent = message("Check the OEP app log for the update failure and follow the database recovery instructions before restarting.");
    error.hidden = false;
}

function renderStep(status) {
    const {step: current, steps, conversion} = status;
    const valid = [current, steps].every(Number.isSafeInteger) && current > 0
        && current <= steps && typeof conversion === "string" && conversion.length > 0;
    step.hidden = !valid;
    if (!valid) return;
    const title = message("Step {step} of {steps}")
        .replace("{step}", number.format(current)).replace("{steps}", number.format(steps));
    const label = title + ": " + message(conversion);
    if (step.textContent !== label) step.textContent = label;
}

function render(status) {
    renderStep(status);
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
        const response = await fetch(endpoint, {
            cache: "no-store",
            signal: AbortSignal.timeout(STATUS_TIMEOUT_MS),
        });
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
        contact.textContent = message("Connected");
        contact.hidden = false;
    } catch {
        phase.textContent = message("Waiting to reconnect");
        meter.removeAttribute("value");
        count.hidden = contact.hidden = step.hidden = true;
    }
    setTimeout(poll, POLL_INTERVAL_MS);
}

await applyLanguage();
poll();
