/** Present editable settings and Home Assistant source choices without owning draft state. */
import {percentageInput, sourceName} from "./display.js";
import {message} from "./app-language.js";
import {createSensorTrigger} from "./sensor-picker.js";

const measurementUnits = {power: ["W", "kW"], energy: ["Wh", "kWh", "MWh"], soc: ["%"]};

/** Append labelled choices with stable values and the provided order. */
export function appendOptions(select, choices) {
    for (const [value, text] of choices) {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = text;
        select.append(option);
    }
}

/** Match the class for the role, or accept an omitted class on its exact Energy assignment. */
function matchesMeasurementClass(entity, kind, assigned) {
    if (!entity.entity_id.startsWith("sensor.")) return false;
    const expected = kind === "soc" ? "battery" : kind;
    return entity.device_class === expected || (entity.entity_id === assigned && entity.device_class === "");
}

/** Match the metadata for the chosen role, including cumulative statistics for energy. */
export function matchesSensor(entity, kind, assigned) {
    if (!(entity.entity_id.length <= 127)) return false;
    if (kind === "battery_override") return /^(binary_sensor|input_boolean|switch)\./.test(entity.entity_id);
    if (kind === "island") return /^binary_sensor\./.test(entity.entity_id);
    if (kind === "curtailment") return /^(binary_sensor|sensor)\./.test(entity.entity_id);
    if (!measurementUnits[kind].includes(entity.unit)) return false;
    if (!matchesMeasurementClass(entity, kind, assigned)) return false;
    return kind !== "energy" || ["total", "total_increasing"].includes(entity.state_class);
}

/** Preserve a configured source even if its current metadata does not match. */
export function setupSensorChoices(entities, kind, selected, assigned) {
    const matches = entities.filter(entity => matchesSensor(entity, kind, assigned));
    const choices = [
        ["", message(kind === "curtailment" ? "No feedback sensor" : "Select a sensor…")],
        ...matches.map(entity => [entity.entity_id, `${sourceName(entity, message("Sensor"))} (${entity.entity_id})`]),
    ];
    if (selected && !matches.some(entity => entity.entity_id === selected)) {
        choices.push([
            selected,
            message("Configured in Home Assistant. Missing or incompatible sensor: {0}", selected),
        ]);
    }
    return choices;
}

function configureInputType(input, options) {
    if (options.choices) {
        appendOptions(input, options.choices);
        return;
    }
    input.type = options.type || "text";
}

function configureInputValue(input, value) {
    if (input.type === "checkbox") input.checked = Boolean(value);
    else input.value = value ?? "";
}

function configureNumberInput(input, key, value, options) {
    if (input.type !== "number") return;
    input.step = "any";
    input.min = options.min ?? "0";
    input.max = options.max ?? "10000000";
    if (key === "minimum_soc" || key === "maximum_soc") percentageInput(input, value);
}

function fieldInput(title, key, value, options) {
    const input = document.createElement(options.choices ? "select" : "input");
    input.dataset.key = key;
    input.setAttribute("aria-label", title);
    configureInputType(input, options);
    configureInputValue(input, value);
    configureNumberInput(input, key, value, options);
    input.required = Boolean(options.required);
    return input;
}

function showDetectedSource(parent, label, input, title, value, managed) {
    label.hidden = true;
    const detected = document.createElement("p");
    const detectedLabel = document.createElement("span");
    detectedLabel.dataset.sourceEntity = value;
    detectedLabel.dataset.sourceTitle = title;
    detectedLabel.textContent = `${title}: ${input.selectedOptions[0].textContent}: `;
    detected.append(detectedLabel);
    const change = document.createElement("button");
    change.type = "button";
    change.textContent = message("Change {0}", title.toLowerCase());
    change.onclick = () => {
        label.hidden = false;
        detected.hidden = true;
    };
    if (!managed) detected.append(change);
    parent.append(detected);
}

/** Bind the editable sensor picker while keeping its value in the shared installation form. */
export function installationSensorField(parent, {title, key, value, help, helpId, entities, matches, detected, allowNone, noneLabel, kind = "curtailment", load = null, refresh = null}) {
    const hidden = document.createElement("select");
    hidden.hidden = true;
    hidden.dataset.key = key;
    hidden.setAttribute("aria-label", title);
    hidden.append(new Option(message(noneLabel || "Select a sensor…"), ""));
    if (value) {
        const metadata = entities.find(entity => entity.entity_id === value);
        const label = metadata
            ? `${sourceName(metadata, message("Sensor"))} (${value})`
            : message("Configured in Home Assistant. Missing or incompatible sensor: {0}", value);
        hidden.append(new Option(label, value));
    }
    hidden.value = value || "";
    parent.append(hidden);
    const trigger = createSensorTrigger(parent, {
        label: title, help, field: key, value: value || "", entities, matches,
        note: message("Only compatible sensors are listed."), allowNone, load, refresh,
        noneLabel: noneLabel || "", emptyLabel: noneLabel || "Select a sensor…",
        onChange: next => {
            hidden.replaceChildren();
            const empty = new Option(message(noneLabel || "Select a sensor…"), "");
            hidden.append(empty);
            if (next) {
                const metadata = trigger.entities.find(entity => entity.entity_id === next);
                hidden.append(new Option(metadata
                    ? `${sourceName(metadata, message("Sensor"))} (${next})`
                    : message("Configured in Home Assistant. Missing or incompatible sensor: {0}", next), next));
            }
            hidden.value = next;
            hidden.dispatchEvent(new Event("input", {bubbles: true}));
            hidden.dispatchEvent(new Event("change", {bubbles: true}));
        },
    });
    trigger.button.dataset.sensorKind = kind;
    trigger.wrapper.querySelector("small").id = helpId;
    trigger.button.setAttribute("aria-describedby", helpId);
    let detectedNode = null;
    if (detected) {
        trigger.wrapper.hidden = true;
        detectedNode = document.createElement("p");
        const detectedLabel = document.createElement("span");
        detectedLabel.dataset.sourceEntity = value;
        detectedLabel.dataset.sourceTitle = title;
        detectedLabel.textContent = `${title}: ${hidden.selectedOptions[0].textContent}: `;
        const change = document.createElement("button");
        change.type = "button";
        change.textContent = message("Change {0}", title.toLowerCase());
        change.onclick = () => {
            trigger.wrapper.hidden = false;
            detectedNode.hidden = true;
            trigger.button.focus();
        };
        detectedNode.append(detectedLabel, change);
        parent.append(detectedNode);
    }
    return trigger;
}

/** Bind a labelled input and keep the managed/detected presentation local to the field. */
export function installationField(parent, {title, key, value, options, help, detected, helpId}) {
    const label = document.createElement("label");
    const caption = document.createElement("span");
    caption.textContent = title;
    label.append(caption);
    const input = fieldInput(title, key, value, options);
    const explanation = document.createElement("small");
    explanation.id = helpId;
    explanation.textContent = help;
    input.setAttribute("aria-describedby", explanation.id);
    label.append(input, explanation);
    parent.append(label);
    if (detected) showDetectedSource(parent, label, input, title, value, options.managed);
    return input;
}
