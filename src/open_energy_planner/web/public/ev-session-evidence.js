/** Present projected EV session evidence independently of mutable request controls. */
import {message} from "./app-language.js";
import {percentage, when, optionLabel} from "./display.js";

function node(tag, text) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    return element;
}

/** Give measured and predicted values separate labels within the session's original identity. */
function appendVehicle(card, vehicle) {
    if (!vehicle) {
        card.append(node("p", message("Waiting for distinguishing vehicle evidence. Recognition is checked automatically as sensor data changes.")));
        return;
    }
    const request = vehicle.charging_request;
    const target = request
        ? message(": Target: {0}: Ready by: {1}", percentage(request.target_soc), when(request.departure))
        : message(": No planned charging request");
    card.append(node("p", `${vehicle.name}: ${socLabel(vehicle)}${target}`));
    appendSocEvidence(card, vehicle);
}

/** Show forecast and execution outcomes separately from the recognized vehicle. */
function appendSessionOutcomes(card, point) {
    if (point.energy_issue) card.append(node("p", message("Charging energy continuity could not be confirmed. The last known SoC estimate is retained without inventing missing energy.")));
    if (point.schedule) {
        card.append(node("p", message("Predicted departure SoC: {0}: Energy shortfall: {1} kWh: This is a plan, not confirmed physical charging.", percentage(point.schedule.predicted_soc), point.schedule.shortfall_kwh.toFixed(2))));
    }
    if (point.execution_issue) card.append(node("p", message(point.execution_issue)));
}

/** Render the actual session cards and retain a distinct empty state. */
export function renderChargingSessions(host, current) {
    host.replaceChildren();
    for (const point of current.points) {
        const card = node("article"); card.className = "chart-card";
        card.append(node("h3", point.name), node("p", message(optionLabel(point.status))));
        appendVehicle(card, current.vehicles.find(vehicle => vehicle.id === point.vehicle_id));
        appendSessionOutcomes(card, point);
        host.append(card);
    }
    if (!current.points.length) host.append(node("p", message("No configured charge points.")));
}

/** Label estimated charge separately from an actual source reading. */
export function socLabel(vehicle) {
    const label = vehicle.actual?.basis && vehicle.actual.basis !== "measured" ? message("Estimated SoC") : message("Measured SoC");
    return message("{0}: {1}", label, percentage(vehicle.actual?.soc));
}
/** Show the original anchor time when the displayed SoC is an estimate. */
export function appendSocEvidence(card, vehicle) {
    const evidence = vehicle.actual;
    if (!evidence || !evidence.basis || evidence.basis === "measured") return;
    card.append(node("p", message("Last measured SoC: {0}: Measured at: {1}.", percentage(evidence.measured_soc), when(evidence.observed_at))));
}
