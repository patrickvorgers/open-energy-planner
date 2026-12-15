/** Read the directional AC endpoint, falling back to the shared rating. */
export function converterLimit(converter, charging) {
    const stages = charging ? converter.chargeStages : converter.dischargeStages;
    return stages?.at(-1)?.power_w ?? converter.ratingWatts;
}

/** Build monotone input/output pairs including the zero-power origin. */
function conversionPoints(converter, charging, inverse) {
    const stages = charging ? converter.chargeStages : converter.dischargeStages;
    if (!stages || !(converter.ratingWatts > 0)) return null;
    const samples = stages.length ? stages : [{power_w:converter.ratingWatts, efficiency:converter.efficiency}];
    if (samples.length > 12 || samples.at(-1).power_w > converter.ratingWatts + 0.0001) return null;
    const points = [[0, 0]];
    for (const {power_w, efficiency} of samples) {
        if (!(efficiency >= 0.5 && efficiency <= 1)) return null;
        const dcWatts = charging ? power_w * efficiency : power_w / efficiency;
        const [input, output] = charging !== inverse ? [power_w, dcWatts] : [dcWatts, power_w];
        const [previousInput, previousOutput] = points.at(-1);
        if (input <= previousInput || output <= previousOutput) return null;
        points.push([input, output]);
    }
    return points;
}

/** Interpolate across adjacent directional stage points at the requested input power. */
export function converterOutput(converter, watts, charging, {inverse = false} = {}) {
    const points = conversionPoints(converter, charging, inverse);
    if (!points) return null;
    const index = points.findIndex(([bound], position) => position && watts <= bound);
    if (index < 0) return null;
    const [lowerInput, lowerOutput] = points[index - 1];
    const [upperInput, upperOutput] = points[index];
    return lowerOutput + (watts - lowerInput) * (upperOutput - lowerOutput) / (upperInput - lowerInput);
}
