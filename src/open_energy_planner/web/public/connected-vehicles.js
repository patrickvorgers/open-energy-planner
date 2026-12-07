import {percentage} from "./display.js";

const socLabels = {
    measured: "Measured charge",
    last_known: "Last known charge",
    estimated_from_meter: "Estimated charge"
};

function vehicleRow(point, vehicle) {
    const row = document.createElement("li");
    const name = document.createElement("strong");
    name.textContent = vehicle?.name ?? point.name;
    row.append(name);

    const details = [];
    if (!vehicle) details.push("Vehicle not identified");
    const {soc, basis} = vehicle?.actual ?? {};
    if (Number.isFinite(soc)) details.push(`${socLabels[basis] ?? "Charge"} ${percentage(soc)}`);
    if (vehicle && point.session_request_status === "completed") details.push("Charge target reached");
    for (const detail of details) {
        const label = document.createElement("span");
        label.className = "muted";
        label.textContent = detail;
        row.append(label);
    }
    return row;
}

/** Refresh live connections independently of the selected plan and its chart reads. */
export function createConnectedVehicles(section, api) {
    const list = section.querySelector("ul");
    let generation = 0;
    return {
        async refresh(signal) {
            const request = ++generation;
            let rows = [];
            try {
                const {points, vehicles} = await api("v1/ev", signal);
                const byId = new Map(vehicles.map(vehicle => [vehicle.id, vehicle]));
                rows = points.filter(point => point.actual?.connected === true)
                    .map(point => vehicleRow(point, byId.get(point.vehicle_id)));
            } catch {
                // A failed read cannot confirm that a vehicle is still connected.
            }
            if (request !== generation) return;
            list.replaceChildren(...rows);
            section.hidden = rows.length === 0;
        }
    };
}
