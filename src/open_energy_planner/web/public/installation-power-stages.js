/** Use the same decimal representation for displayed points and draft comparisons. */
function stagePercent(efficiency) {
    return Number((efficiency * 100).toPrecision(15));
}

/** Edit optional stage pairs in local installation state. SaveBar owns all commits. */
export function addPowerStages(parent, records, kind) {
    const details = document.createElement("details");
    const heading = document.createElement("summary");
    const hint = document.createElement("p");
    const inverter = kind === "inverter";
    heading.textContent = inverter ? "AC conversion stages" : "Power limits by state of charge";
    hint.className = "installation-note";
    hint.textContent = inverter
        ? "Enter AC watts and efficiency percent per row, for example 2000: 96. Enter the final stage at the full AC rating. Leave blank to use the fixed inverter efficiency."
        : "Enter state of charge percent and terminal watts per row, for example 98: 1000. List thresholds in ascending order. Charge limits apply above a threshold and discharge limits below it.";
    details.append(heading, hint);
    for (const direction of ["charge", "discharge"]) {
        const label = document.createElement("label");
        const input = document.createElement("textarea");
        const key = direction + (inverter ? "_stages" : "_soc_limits");
        input.dataset.key = key;
        input.rows = 3;
        input.spellcheck = false;
        input.value = (records[key] || []).map(point => inverter
            ? `${point.power_w}: ${stagePercent(point.efficiency)}`
            : `${point.soc_percent}: ${point.power_w}`).join("\n");
        label.append(direction === "charge" ? "Charge" : "Discharge", input);
        details.append(label);
    }
    details.className = "installation-power-stages";
    parent.append(details);
    return details;
}

function readPair(line) {
    const parts = line.split(":").map(item => item.trim());
    if (parts.length !== 2 || parts.some(value => value === "" || !Number.isFinite(Number(value)))) {
        throw new Error("Enter two numbers separated by a colon on each power stage row.");
    }
    return parts.map(Number);
}

/** Read only nonempty rows while keeping each entered decimal as supplied. */
function powerPairs(text) {
    return text.split(/\r?\n/).filter(line => line.trim()).map(readPair);
}

/** Convert the draft for the appropriate contract, retaining optional fields only when configured. */
export function inverterStages(draft, saved) {
    return Object.fromEntries(["charge_stages", "discharge_stages"].flatMap(key => {
        const points = powerPairs(draft[key] || "").map(([power_w, percent], index) => {
            const previous = saved?.[key]?.[index];
            return previous?.power_w === power_w && stagePercent(previous.efficiency) === percent
                ? previous : {power_w, efficiency: percent / 100};
        });
        return points.length ? [[key, points]] : [];
    }));
}

/** Read optional charge and discharge limits as exact threshold and watt pairs. */
export function batterySocLimits(draft) {
    return Object.fromEntries(["charge_soc_limits", "discharge_soc_limits"].map(key => [
        key, powerPairs(draft[key] || "").map(([soc_percent, power_w]) => ({soc_percent, power_w})),
    ]));
}
