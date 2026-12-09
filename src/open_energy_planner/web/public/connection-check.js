import {money, percentage, when} from "./display.js";

const get = id => document.getElementById(id);
const RESPONSE = {
    matches: "Battery follows target",
    differs: "Battery differs from target",
    unverified: "Execution unverified",
    grid_matches: "Measured net grid power matches target",
    grid_differs: "Measured net grid power differs from target",
    grid_unverified: "Grid target unverified",
    no_target: "No active battery target",
};
const WATTS_PER_KILOWATT = 1000;
const kilowatts = value => `${money(Math.abs(value) / WATTS_PER_KILOWATT)} kW`;

/** Append untrusted entity labels as text only. */
function textElement(tag, text, className = "") {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
}

/** Color is secondary to explicit diagnostic state. */
function badge(text, tone = "neutral") {
    const span = textElement("span", text, "connection-badge");
    span.dataset.tone = tone;
    return span;
}

function receipt(connection) {
    if (!connection.plan_id) return badge("No active plan");
    return connection.acknowledged
        ? badge("Plan received by Home Assistant", "good")
        : badge("Waiting for Home Assistant to receive the plan", "warning");
}

function responseBadge(response) {
    const tone = response.endsWith("matches") ? "good" : response === "no_target" ? "neutral" : "warning";
    return badge(RESPONSE[response] || RESPONSE.unverified, tone);
}

function powerText(value, positive, negative) {
    if (value === 0) return "0 W";
    return `${kilowatts(value)} ${value > 0 ? positive : negative}`;
}

function readingText(reading, positive, negative) {
    if (reading?.status === "stale") return "Last capture expired";
    if (reading?.status !== "available") return "Measurement unavailable";
    if (reading.unit === "%") return percentage(reading.value);
    return powerText(reading.value, positive, negative);
}

function readingTime(reading) {
    return reading?.at ? `Source time: ${when(reading.at)}` : "";
}

function commandText(command) {
    if (!command) return "No active battery target";
    if (command.mode === "follow_grid_target") return "Follow grid target: 0 W net";
    return `Fixed DC target: ${powerText(command.power_w, "discharge", "charge")}`;
}

function connectionRow(title, identity, value, note, state, detail = "") {
    const row = textElement("div", "", "connection-row");
    const device = textElement("div", "");
    device.append(textElement("strong", title), textElement("small", identity));
    const reading = textElement("div", "");
    reading.append(textElement("strong", value), textElement("small", note));
    const evidence = textElement("div", "", "connection-evidence");
    evidence.append(...state);
    if (detail) evidence.append(textElement("small", detail));
    row.append(device, reading, evidence);
    return row;
}

function gridRow(reading) {
    return connectionRow("Grid meter", reading.entity, readingText(reading, "import", "export"), readingTime(reading), [
        reading.status === "available" ? badge("Reading available", "good") : badge("Check measurement", "warning"),
    ], "Measurement only");
}

function solarRow({entity, reading}) {
    return connectionRow("Solar source", entity, reading ? `${money(reading.value)} kWh` : "Hourly reading unavailable",
        reading ? `Hour ending: ${when(reading.at)}` : "", [badge("Recorded energy")], "Measurement only");
}

function batteryRow(battery, connection, name) {
    const {soc, power} = battery.readings;
    const identities = [soc?.entity, power?.entity].filter(Boolean).join(" / ");
    const reading = `${readingText(soc)} / ${readingText(power, "discharge", "charge")}`;
    return connectionRow(name, identities, reading, readingTime(power),
        [receipt(connection), responseBadge(battery.response)], commandText(battery.command));
}

/** Render the established installation diagnostics without requiring an active plan. */
export function renderConnectionCheck(connection, names) {
    const rows = get("connection-check-rows");
    rows.replaceChildren();
    get("connection-check-status").textContent = connection
        ? `Checked at ${when(connection.checked_at)}`
        : "Home Assistant measurement evidence is unavailable.";
    if (!connection) return;
    rows.append(
        ...connection.grid.map(gridRow),
        ...connection.solar.map(solarRow),
        ...connection.batteries.map((battery, index) => batteryRow(battery, connection, names.get(battery.id) || `Battery ${index + 1}`)),
    );
}
