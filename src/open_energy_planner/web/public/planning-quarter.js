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

/** Collect commands by identity and only show a stored state at an actual covered endpoint. */
function quarterCommands(parts, coveredEnd) {
    const devices = new Map();
    for (const {step, fraction, end} of parts) {
        for (const row of step.commands) {
            const key = JSON.stringify([row.kind, row.id]);
            if (!devices.has(key)) devices.set(key, {...row, energy: 0, states: new Set(), recorded: 0, stored: null});
            const device = devices.get(key);
            if (row.kind === "appliance") {
                device.energy += row.energy * fraction;
            } else {
                device.states.add(row.text);
                device.recorded++;
                if (step.end === coveredEnd && end === coveredEnd) device.stored = row.stored;
            }
        }
    }
    return [...devices.values()].map(({states, recorded, ...device}) => ({
        ...device,
        text: recorded !== parts.length ? "Control coverage incomplete"
            : states.size > 1 ? "Control varies within the quarter" : states.values().next().value,
    }));
}

/** Read the import price saved for the original plan fragment. */
const importRate = step => step.buyRate;
/** Read the contract export price before any bonus. */
const baseExportRate = step => step.sellRate;
/** Value expected export at the bonus-inclusive price when the plan has one. */
const exportRate = step => step.exportWithBonus ?? step.sellRate;

/** Summarize only contiguous plan evidence, keeping an empty quarter readable. */
function quarterReadout(start, parts) {
    const {start: coveredStart, step: firstStep} = parts[0];
    const coveredEnd = parts.at(-1).end;
    const quarter = {start, end: start + QUARTER_MILLISECONDS, coveredStart,
        coveredEnd, currency: firstStep.currency, firstStep};
    if (parts.some((part, index) => index && part.start !== parts[index - 1].end)) {
        return {...quarter, priceStatus: "Market rate provenance unavailable", imports: {}, exports: {}, commands: []};
    }
    const duration = coveredEnd - coveredStart;
    const includesBonus = parts.some(({step}) => Number.isFinite(step.exportWithBonus) && step.exportWithBonus !== step.sellRate);
    const priceStatus = parts.every(({step}) => step.priceStatus === firstStep.priceStatus)
        ? firstStep.priceStatus : "Market rate provenance varies within the covered quarter";
    return {...quarter, priceStatus, includesBonus,
        spotRate: meanRate(parts, step => step.spotRate, duration),
        buyRate: meanRate(parts, importRate, duration),
        sellRate: meanRate(parts, baseExportRate, duration),
        bonusRate: includesBonus ? meanRate(parts, exportRate, duration) : null,
        imports: quarterSettlement(parts, "gridImport", importRate),
        exports: quarterSettlement(parts, "gridExport", exportRate),
        commands: quarterCommands(parts, coveredEnd),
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
