/** Shared installation and EV phase selections and effective charging rules. */
import {message} from "./app-language.js";

export const LEGACY_THREE_PHASE_ABOVE_W = 9200;
export const DEFAULT_PHASE_VOLTAGE_V = 230;
const PHASES = ["L1", "L2", "L3"];

export function inferredPhases(importLimitW) {
    return importLimitW > LEGACY_THREE_PHASE_ABOVE_W ? 3 : 1;
}

export function phaseCountLabel(count) {
    return message(count === 1 ? "Single-phase" : "Three-phase");
}

export function phaseLabel(value) {
    if (!value) return message("Not set (total limit only)");
    if (value === "3") return message("Three-phase (L1, L2 and L3)");
    return message("Single-phase on {0}", value);
}

export function phaseOptions(singleInverter = false) {
    return (singleInverter ? ["", "L1"] : ["", "3", ...PHASES]).map(value => [value, phaseLabel(value)]);
}

export function effectiveChargingPhases(capability, assignment, connection) {
    if (![1, 3].includes(capability) || !["3", ...PHASES].includes(assignment)) return null;
    return connection === 3 && assignment === "3" && capability === 3 ? 3 : 1;
}
