/** Shared installation and EV phase selections and effective charging rules. */
import {message} from "./app-language.js";

export const LEGACY_THREE_PHASE_ABOVE_W = 9200;
export const DEFAULT_PHASE_VOLTAGE_V = 230;
export const SINGLE_PHASE_COUNT = 1;
export const THREE_PHASE_COUNT = 3;
export const SUPPORTED_PHASE_COUNTS = [SINGLE_PHASE_COUNT, THREE_PHASE_COUNT];
const THREE_PHASE_ASSIGNMENT = "3";
const PHASE_L1 = "L1";
const PHASES = [PHASE_L1, "L2", "L3"];

export function inferredPhases(importLimitW) {
    return importLimitW > LEGACY_THREE_PHASE_ABOVE_W ? THREE_PHASE_COUNT : SINGLE_PHASE_COUNT;
}

export function phaseCountLabel(count) {
    return message(count === SINGLE_PHASE_COUNT ? "Single-phase" : "Three-phase");
}

export function phaseLabel(value) {
    if (!value) return message("Not set (total limit only)");
    if (value === THREE_PHASE_ASSIGNMENT) return message("Three-phase");
    return message("Single-phase on {0}", value);
}

export function phaseOptions(singleInverter = false) {
    return (singleInverter ? ["", PHASE_L1] : ["", THREE_PHASE_ASSIGNMENT, ...PHASES]).map(value => [value, phaseLabel(value)]);
}

export function effectiveChargingPhases(capability, assignment, connection) {
    if (!SUPPORTED_PHASE_COUNTS.includes(capability) || ![THREE_PHASE_ASSIGNMENT, ...PHASES].includes(assignment)) return null;
    return connection === THREE_PHASE_COUNT
        && assignment === THREE_PHASE_ASSIGNMENT
        && capability === THREE_PHASE_COUNT ? THREE_PHASE_COUNT : SINGLE_PHASE_COUNT;
}
