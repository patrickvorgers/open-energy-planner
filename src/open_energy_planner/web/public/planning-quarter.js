/** Project frozen plan fragments onto the UTC quarters shown in Planning. */
import {QUARTER_MILLISECONDS} from "./balance.js";

/** Weight each value by the fraction covered and return null if any fragment value is unavailable. */
function coveredSum(parts, valueOf) {
    let total = 0;
    for (const {step, fraction} of parts) {
        const value = valueOf(step);
        if (!Number.isFinite(value)) return null;
        total += value * fraction;
    }
    return total;
}

/** Use frozen rates for each fragment before combining cash and energy. */
function quarterSettlement(parts, energyKey, rateOf) {
    const energy = coveredSum(parts, step => step[energyKey]);
    const rates = new Set(parts.map(({step}) => rateOf(step)));
    const cost = coveredSum(parts, step => {
        const energy = step[energyKey], rate = rateOf(step);
        return Number.isFinite(energy) && Number.isFinite(rate) ? energy * rate : null;
    });
    const rate = rates.size === 1 ? rateOf(parts[0].step) : energy > 0 && cost != null ? cost / energy : null;
    return {energy, rate, cost, varies: rates.size > 1};
}

/** Average a displayed price across the covered time without changing settlement. */
function meanRate(parts, rateOf, duration) {
    const weighted = coveredSum(parts, step => {
        const rate = rateOf(step);
        return Number.isFinite(rate) ? rate * (step.end - step.start) : null;
    });
    return weighted == null ? null : weighted / duration;
}

/** Read the import price saved for the original plan fragment. */
const importRate = step => step.buyRate;
/** Read the contract export price before any bonus. */
const baseExportRate = step => step.sellRate;
/** Value expected export at the bonus-inclusive price when the plan has one. */
const exportRate = step => step.exportWithBonus ?? step.sellRate;

/** Weight the conditional price by participating EV energy in the covered fragments. */
function quarterErePrice(parts) {
    let energy = 0, imports = 0, credits = 0;
    for (const {step, fraction} of parts) {
        if (!step.erePrice) continue;
        const {importRate, creditRate, chargingKwh} = step.erePrice;
        const coveredEnergy = chargingKwh * fraction;
        energy += coveredEnergy;
        imports += importRate * coveredEnergy;
        credits += creditRate * coveredEnergy;
    }
    return energy > 0 ? {importRate: imports / energy, creditRate: credits / energy} : null;
}

/** Report a grid mode only when every covered fragment has recorded control evidence. */
function quarterGridModeStatus(parts) {
    const labels = new Map([["zero_grid", "Active"], ["inactive", "Inactive"], ["solar_surplus", "Inactive"]]);
    const statuses = new Set(parts.map(({step}) => labels.get(step.gridControlMode)));
    if (statuses.has(undefined)) return "Not recorded";
    return statuses.size === 1 ? statuses.values().next().value : "Active for part of the interval";
}

/** Read only explicitly archived permissions from batteries following the selected meter target. */
export function recordedGridDirection(command) {
    if (command?.grid_control_mode !== "zero_grid") return null;
    const followers = Object.values(command.devices ?? {}).filter(target => target.mode === "follow_grid_target");
    if (!followers.length || followers.some(({dispatch}) =>
        !validDirectionLimit(dispatch?.charge_limit_w) || !validDirectionLimit(dispatch?.discharge_limit_w)
    )) return "Direction not recorded";
    const charge = followers.some(({dispatch}) => dispatch.charge_limit_w > 0);
    const discharge = followers.some(({dispatch}) => dispatch.discharge_limit_w > 0);
    return gridDirectionLabel(charge, discharge);
}

/** Keep an absent, invalid or unsigned historical value distinct from a recorded zero. */
function validDirectionLimit(watts) {
    return Number.isInteger(watts) && watts >= 0;
}

/** Describe the combined permissions of the selected plan's grid-following batteries. */
function gridDirectionLabel(charge, discharge) {
    if (charge && discharge) return null;
    if (charge) return "Charge only";
    if (discharge) return "Discharge only";
    return "Neither direction";
}

/** Retain one direction only when it applies throughout the active part of the quarter. */
function quarterGridDirection(parts) {
    const directions = new Set(parts.filter(({step}) => step.gridControlMode === "zero_grid")
        .map(({step}) => step.gridDirection));
    if (!directions.size) return null;
    if (directions.has("Direction not recorded")) return "Direction not recorded";
    return directions.size === 1 ? directions.values().next().value : "Varies within the interval";
}

/** Summarize only contiguous plan evidence, keeping an empty quarter readable. */
function quarterReadout(start, parts) {
    const {start: coveredStart, step: firstStep} = parts[0];
    const coveredEnd = parts.at(-1).end;
    const quarter = {start, end: start + QUARTER_MILLISECONDS, coveredStart,
        coveredEnd, currency: firstStep.currency, firstStep};
    if (parts.some((part, index) => index && part.start !== parts[index - 1].end)) {
        return {...quarter, imports: {}, exports: {}};
    }
    const duration = coveredEnd - coveredStart;
    const includesBonus = parts.some(({step}) => Number.isFinite(step.exportWithBonus) && step.exportWithBonus !== step.sellRate);
    const ereNotes = [...new Set(parts.flatMap(({step}) => step.ereNotes || []))];
    return {...quarter, gridModeStatus: quarterGridModeStatus(parts), gridDirection: quarterGridDirection(parts),
        includesBonus, ereNotes, erePrice: quarterErePrice(parts),
        spotRate: meanRate(parts, step => step.spotRate, duration),
        buyRate: meanRate(parts, importRate, duration),
        sellRate: meanRate(parts, baseExportRate, duration),
        bonusRate: includesBonus ? meanRate(parts, exportRate, duration) : null,
        imports: quarterSettlement(parts, "gridImport", importRate),
        exports: quarterSettlement(parts, "gridExport", exportRate),
    };
}

/** Prepare one display readout per UTC quarter while retaining actual coverage at plan edges. */
export function planningQuarterReadouts(steps) {
    const partsByStart = new Map();
    for (const step of steps) {
        if (!(step.end > step.start)) continue;
        const first = Math.floor(step.start / QUARTER_MILLISECONDS) * QUARTER_MILLISECONDS;
        for (let start = first; start < step.end; start += QUARTER_MILLISECONDS) {
            const left = Math.max(start, step.start), end = Math.min(start + QUARTER_MILLISECONDS, step.end);
            if (!partsByStart.has(start)) partsByStart.set(start, []);
            partsByStart.get(start).push({step, start: left, end, fraction: (end - left) / (step.end - step.start)});
        }
    }
    return new Map([...partsByStart].map(([start, parts]) => [start, quarterReadout(start, parts)]));
}
