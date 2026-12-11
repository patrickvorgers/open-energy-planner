import {percentage, percentageInput, when} from "./display.js";

const defaultChargePercent = 98;
const defaultDischargePercent = 97;

/** Render and apply a battery-terminal efficiency estimate in the current draft. */
export function batteryEfficiencyEditor(parent, {field, old, estimate, refresh}) {
    const section = document.createElement("section");
    section.className = "battery-efficiency";
    const heading = document.createElement("h3");
    heading.textContent = "Battery efficiency";
    const options = {type: "number", min: "0.0001", max: "100", required: true};
    const charge = field(section, "Charge efficiency (%)", "charge_efficiency_percent",
        efficiencyPercent(old.charge_efficiency), options);
    const discharge = field(section, "Discharge efficiency (%)", "discharge_efficiency_percent",
        efficiencyPercent(old.discharge_efficiency, defaultDischargePercent), options);
    const setCharge = percentageInput(charge, efficiencyPercent(old.charge_efficiency));
    const setDischarge = percentageInput(discharge, efficiencyPercent(old.discharge_efficiency, defaultDischargePercent));
    const evidence = document.createElement("p");
    evidence.className = "installation-note";
    const meterNote = document.createElement("p");
    meterNote.className = "installation-note";
    meterNote.textContent = "Apply the estimate only if both energy meters measure at the battery DC terminals.";
    const status = document.createElement("p");
    status.className = "installation-note";
    status.setAttribute("role", "status");
    const actions = document.createElement("div");
    const recalculate = button("Recalculate from history");
    const apply = button("Use DC estimate");
    let suggestion;
    const present = () => {
        suggestion = estimate();
        apply.hidden = !suggestion;
        meterNote.hidden = !suggestion;
        evidence.textContent = suggestion
            ? summary(suggestion)
            : `No reliable history estimate yet. A new battery starts at ${percentage(defaultChargePercent)} for charging and ${percentage(defaultDischargePercent)} for discharging.`;
    };
    apply.addEventListener("click", () => {
        if (!suggestion || JSON.stringify(estimate()) !== JSON.stringify(suggestion)) {
            present();
            return;
        }
        setCharge(suggestion.direction_percent);
        setDischarge(suggestion.direction_percent);
        for (const input of [charge, discharge]) {
            input.dispatchEvent(new Event("change", {bubbles: true}));
        }
        status.textContent = "Estimate applied to your draft. Save installation to use it.";
    });
    recalculate.addEventListener("click", refresh(recalculate, status));
    actions.append(recalculate, apply);
    section.prepend(heading);
    section.append(evidence, meterNote, actions, status);
    parent.append(section);
    present();
    return present;
}

/** Preserve representative decimal display without binary floating point artifacts. */
export function efficiencyPercent(value, fallback = defaultChargePercent) {
    return value == null ? fallback : Number((value * 100).toPrecision(15));
}

function button(text) {
    const node = document.createElement("button");
    node.type = "button";
    node.className = "secondary";
    node.textContent = text;
    return node;
}

function summary({round_trip_percent, cycle_count, charged_kwh, direction_percent, start, end}) {
    const options = {month: "short", day: "numeric", year: "numeric"};
    const startDate = when(start, options, "UTC");
    const endDate = when(end, options, "UTC");
    const span = startDate === endDate ? startDate : `${startDate} to ${endDate}`;
    return `Estimated DC round trip: ${percentage(round_trip_percent)}. Suggested per direction: ${percentage(direction_percent)}. ${cycle_count} matched periods, ${charged_kwh} kWh charged, ${span}.`;
}
