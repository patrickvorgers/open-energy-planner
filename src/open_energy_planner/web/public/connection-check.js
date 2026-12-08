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
const TIME_OPTIONS = {hour: "numeric", minute: "2-digit"};
const clock = value => when(value, TIME_OPTIONS);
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

function intervalAt(intervals, time) {
    return intervals.find(interval => {
        const start = Date.parse(interval.start);
        return start <= time && time < start + interval.duration_h * 3600000;
    });
}

function nextDischarge(plan, id, now) {
    return plan.steps?.find(step => Date.parse(step.start) > now && step.devices[id]?.power_w > 0);
}

/** Explain visible plan intent without attributing solver choices to a single input. */
function batteryIntent(command, discharge, lowerImportRate) {
    if (command.mode === "follow_grid_target") return ["Following the grid target", "The battery can adjust its power as household demand and solar production change."];
    if (command.power_w < 0) return ["Charging the battery", lowerImportRate
        ? "The plan adds stored energy now. The import rate is lower than at the next planned discharge."
        : "The plan adds stored energy during this interval for later use."];
    if (command.power_w > 0) return ["Discharging the battery", "The plan uses stored energy during this interval."];
    if (discharge) return ["Holding the battery", `The plan keeps stored energy available for the next planned discharge at ${when(discharge.start)}.`];
    return ["Holding the battery", "The plan schedules zero battery power for this interval."];
}

function metric(label, value) {
    const node = textElement("div", "");
    node.append(textElement("dt", label), textElement("dd", value));
    return node;
}

/** Use archived prices for the current interval and the next scheduled discharge. */
function decisionPrices(plan, battery, checkedAt) {
    const intervals = plan.input_snapshot?.problem?.intervals || [];
    const now = Date.parse(checkedAt);
    const discharge = nextDischarge(plan, battery.id, now);
    const current = intervalAt(intervals, now)?.buy_price;
    const later = discharge && intervalAt(intervals, Date.parse(discharge.start))?.buy_price;
    const metrics = textElement("dl", "", "battery-decision-metrics");
    const rateUnit = plan.currency ? plan.currency + "/kWh" : "per kWh";
    if (current != null) metrics.append(metric("Import price now", `${money(current)} ${rateUnit}`));
    if (later != null) metrics.append(metric("Import price at next discharge", `${money(later)} ${rateUnit}`));
    if (discharge) metrics.append(metric("Next planned discharge", when(discharge.start)));
    return {metrics, discharge, lowerImportRate: current != null && later != null && current < later};
}

/** Assemble the current intent, its supporting prices, and independent observation evidence. */
function planCard(plan, battery, connection, name) {
    const {metrics, discharge, lowerImportRate} = decisionPrices(plan, battery, connection.checked_at);
    const [title, reason] = batteryIntent(battery.command, discharge, lowerImportRate);
    const card = textElement("article", "", "chart-card battery-decision-card");
    card.append(textElement("h2", title), textElement("p", `${name}: ${clock(connection.interval.start)}–${clock(connection.interval.end)}`, "muted"), textElement("p", reason), metrics);
    const details = textElement("details", "");
    details.append(textElement("summary", "View plan details"), textElement("p", commandText(battery.command)));
    if (battery.readings.power) details.append(textElement("p", `${readingText(battery.readings.power, "discharge", "charge")}. ${readingTime(battery.readings.power)}`));
    card.append(details);
    const foot = textElement("div", "", "connection-evidence battery-decision-footer");
    const link = textElement("a", "Check Home Assistant connection");
    link.href = document.body.classList.contains("embedded-workspace")
        ? "./setup?embedded=1#connection-check" : "./setup#connection-check";
    foot.append(receipt(connection), responseBadge(battery.response), link);
    card.append(foot);
    return card;
}

/** Only show current command evidence beside the corresponding original plan. */
export function renderBatteryDecision(plan, connection, names) {
    const node = get("battery-decision");
    const open = [...node.querySelectorAll("details")].map(detail => detail.open);
    const cards = plan && connection?.interval && plan.plan_id === connection.plan_id
        ? connection.batteries.filter(battery => battery.command).map((battery, index) => planCard(plan, battery, connection, names.get(battery.id) || `Battery ${index + 1}`))
        : [];
    const unchanged = cards.length === node.children.length && cards.every((card, index) => {
        const previous = node.children[index];
        card.querySelector("details").open = open[index];
        return card.isEqualNode(previous);
    });
    if (!unchanged) node.replaceChildren(...cards);
    node.hidden = cards.length === 0;
}
