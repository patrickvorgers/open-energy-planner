const POLL_INTERVAL_MS = 1000;
const phases = {
    preparing: "Preparing the database",
    converting: "Converting stored data",
    indexing: "Building indexes",
    verifying: "Checking converted data",
    starting: "Starting Open Energy Planner",
};
const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.origin);
const endpoint = new URL("schema-upgrade/status", base);
const phase = document.querySelector("#upgrade-phase");
const meter = document.querySelector("#upgrade-meter");
const count = document.querySelector("#upgrade-count");
const error = document.querySelector("#upgrade-error");
const number = new Intl.NumberFormat(navigator.language);

function render(status) {
    if (status.state === "failed") {
        document.querySelector("#upgrade-title").textContent = "Database update stopped";
        document.querySelector("#upgrade-description").textContent = "Planning will resume after a successful update.";
        phase.textContent = "Recovery required";
        meter.hidden = count.hidden = true;
        error.textContent = "Check the OEP app log for the update failure and follow the database recovery instructions before restarting.";
        error.hidden = false;
        return;
    }
    const label = phases[status.phase] ?? phases.preparing;
    if (phase.textContent !== label) phase.textContent = label;
    const valid = Number.isSafeInteger(status.total) && status.total > 0
        && Number.isSafeInteger(status.done) && status.done >= 0 && status.done <= status.total;
    count.hidden = !valid;
    if (valid) {
        meter.max = status.total;
        meter.value = status.done;
        count.textContent = number.format(status.done) + " of " + number.format(status.total) + " records processed";
    } else {
        meter.removeAttribute("value");
    }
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
        render(status);
        if (status.state === "failed") return;
    } catch {
        phase.textContent = "Waiting to reconnect";
        meter.removeAttribute("value");
        count.hidden = true;
    }
    setTimeout(poll, POLL_INTERVAL_MS);
}

poll();
