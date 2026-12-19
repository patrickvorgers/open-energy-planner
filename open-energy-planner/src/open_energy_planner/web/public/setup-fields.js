/** Present editable settings and Home Assistant source choices without owning draft state. */
import {percentageInput, sourceName} from "./display.js";
import {message} from "./app-language.js";

/** Append labelled choices with stable values and the provided order. */
export function appendOptions(select, choices) {
    for (const [value, text] of choices) {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = text;
        select.append(option);
    }
}

function matchesSensor(entity, kind) {
    if (!(entity.entity_id.length <= 127)) return false;
    if (kind === "curtailment") return /^(binary_sensor|sensor)\./.test(entity.entity_id);
    if (kind === "power") return entity.device_class === "power" && ["W", "kW"].includes(entity.unit);
    if (kind === "energy") {
        return entity.device_class === "energy" && ["Wh", "kWh", "MWh"].includes(entity.unit)
            && ["total", "total_increasing"].includes(entity.state_class);
    }
    return entity.device_class === "battery" && entity.unit === "%";
}

/** Preserve a configured source even if its current metadata does not match. */
export function setupSensorChoices(entities, kind, selected) {
    const matches = entities.filter(entity => matchesSensor(entity, kind));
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
