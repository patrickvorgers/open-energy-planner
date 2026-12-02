/** Present projected EV session evidence independently of mutable request controls. */
import {percentage, when} from "./display.js";

function node(tag, text) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    return element;
}

const recognitionLabels = {
    manual: "Explicit assignment for this connection",
    retained_session: "Retained for this connection",
    only_allowed_vehicle: "Only allowed vehicle",
    vehicle_status: "Vehicle sensor evidence",
    remaining_candidate: "Other vehicles excluded by current evidence",
    planned_expectation: "Expected vehicle from the planned request. Identity is inferred",
};

/** Give measured and predicted values separate labels within the session's original identity. */
function appendVehicle(card, vehicle) {
    if (!vehicle) {
        card.append(node("p", "Waiting for distinguishing vehicle evidence. Recognition is checked automatically as sensor data changes."));
        return;
    }
    const request = vehicle.charging_request;
    const target = request
        ? `: Target: ${percentage(request.target_soc)}: Ready by: ${when(request.departure)}`
        : ": No planned charging request";
    card.append(node("p", `${vehicle.name}: ${socLabel(vehicle)}${target}`));
    appendSocEvidence(card, vehicle);
}

/** Show forecast and execution outcomes separately from the recognized vehicle. */
function appendSessionOutcomes(card, point) {
    if (point.status === "request_finished") {
        card.append(node("p", `This connection's charging request is ${point.session_request_status}. It will not restart automatically on this connection.`));
    }
    const recognition = recognitionLabels[point.recognition?.origin];
    if (recognition) card.append(node("p", `Vehicle recognition: ${recognition}.`));
    if (point.energy_issue) card.append(node("p", "Charging energy continuity could not be confirmed. The last known SoC estimate is retained without inventing missing energy."));
    if (point.schedule) {
        card.append(node("p", `Predicted departure SoC: ${percentage(point.schedule.predicted_soc)}: Energy shortfall: ${point.schedule.shortfall_kwh.toFixed(2)} kWh: This is a plan, not confirmed physical charging.`));
    }
    if (point.execution_issue) card.append(node("p", point.execution_issue));
}

/** Render the actual session cards and retain a distinct empty state. */
export function renderChargingSessions(host, current) {
    host.replaceChildren();
    for (const point of current.points) {
        const card = node("article"); card.className = "chart-card";
        card.append(node("h3", point.name), node("p", point.status.replaceAll("_", " ").replace(/^./, letter => letter.toUpperCase())));
        appendVehicle(card, current.vehicles.find(vehicle => vehicle.id === point.vehicle_id));
        appendSessionOutcomes(card, point);
        host.append(card);
    }
    if (!current.points.length) host.append(node("p", "No configured charge points."));
}

/** Label estimated charge separately from an actual source reading. */
export function socLabel(vehicle) {
    const label = vehicle.actual?.basis && vehicle.actual.basis !== "measured" ? "Estimated SoC" : "Measured SoC";
    return `${label}: ${percentage(vehicle.actual?.soc)}`;
}
/** Show the original anchor and the unavoidable uncertainty about unobserved driving. */
export function appendSocEvidence(card, vehicle) {
    const evidence = vehicle.actual;
    if (!evidence || !evidence.basis || evidence.basis === "measured") return;
    card.append(node("p", `Last measured SoC: ${percentage(evidence.measured_soc)}: Measured at: ${when(evidence.observed_at)}.`));
    card.append(node("p", evidence.basis === "estimated_from_meter"
        ? "Includes measured charging energy with estimated charging losses. Driving since the last SoC measurement is not known. A new measurement corrects the estimate."
        : "Uses the last known SoC. Driving since that measurement is not known. A new measurement corrects the estimate."));
}
