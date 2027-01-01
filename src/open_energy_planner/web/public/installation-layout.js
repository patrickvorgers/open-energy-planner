import {batteryPowerScheduleText, batterySection} from "./battery-power-schedule.js";
import {phaseCountLabel, phaseLabel} from "./grid-phases.js";
import {batterySocBands} from "./installation-power-stages.js";
import {InstallationDiagram} from "./installation-diagram.js";
import {configuredRate, moneyWithCurrency, percentage, inputNumber, optionLabel, sourceName} from "./display.js";
import {message} from "./app-language.js";
import {bindSettingsActions} from "./settings-actions.js";
import {azimuthLabel} from "./solar-geometry.js";

const find = id => document.getElementById(id);
const areas = [[-1, "Home Assistant"], [0, "Overview"], [1, "Solar production"], [2, "Batteries"], [3, "Review"], [4, "Planning strategy"], [5, "Price sources"]];
const wizardAreas = [-1, 0, 1, 2, 3];

/** Append one text-only fact. Provider names and sensor identifiers remain unmodified. */
function summaryFact(list, title, value) {
    const row = document.createElement("div"), term = document.createElement("dt"), detail = document.createElement("dd");
    term.textContent = message(title);
    if (Array.isArray(value) && value.length) {
        const sources = document.createElement("ul");
        for (const name of value) { const item = document.createElement("li"); item.textContent = name; sources.append(item); }
        detail.append(sources);
    } else detail.textContent = Array.isArray(value) ? message("None configured") : value;
    row.append(term, detail); list.append(row);
}

const summaryFormatters = {
    minimum_soc: percentage,
    maximum_soc: percentage,
    wear_cost_per_kwh: configuredRate,
};

/** Distinguish a nonzero tolerance below display precision from a disabled tolerance. */
function toleranceLabel(value, displayStep, format) {
    if (value === "") return message("Unavailable");
    const amount = Number(value);
    return amount > 0 && amount < displayStep
        ? message("Less than {0}", format(displayStep))
        : format(amount);
}
const excludedSummaryIds = new Set(["grid-invert", "island-mode-invert", "grid", "export-energy", "connection-phases", "connection-fuse"]);
const excludedSummaryKeys = new Set(["panel_name", "inverter_id"]);
const physicalAreas = [0, 1, 2];
const saveLabels = {4: "Save planning strategy", 5: "Save price sources"};
const deviceSelectors = [[1, "installation-solar", "solar-rows"], [2, "installation-battery", "battery-rows"]];

/** Translate compass direction names returned by the shared geometry helper. */
function localizedAzimuthLabel(value) {
    const label = azimuthLabel(value);
    const separator = label.indexOf(": ");
    return separator === -1 ? message(label) : label.slice(0, separator) + ": " + message(label.slice(separator + 2));
}

/** Format a configured field for the read-only installation summary. */
function summaryInputValue(input, feedInDisabled) {
    const {key} = input.dataset;
    if (key === "panel_azimuth") return localizedAzimuthLabel(input.value === "" ? null : Number(input.value));
    if (key === "curtailment_entity_id") return input.selectedOptions?.[0]?.textContent || message("Not configured");
    if (input.type === "checkbox") return checkboxSummary(input, feedInDisabled);
    if (!input.value) return message("Not configured");
    if (Object.hasOwn(summaryFormatters, key)) return summaryFormatters[key](Number(input.value));
    return message(input.selectedOptions?.[0]?.textContent || input.value);
}

/** Show effective grid feed-in permission and the configured state of other switches. */
function checkboxSummary(input, feedInDisabled) {
    if (input.id === "allow-feed-in" && feedInDisabled) return message("Off");
    return message(input.checked ? "Enabled" : "Off");
}

/** Admit visible settings that contribute a fact to the saved summary. */
function isSummaryInput(input) {
    if (input.closest(".battery-power-schedule,.installation-power-stages,.calibration-fields[hidden]")) return false;
    if (input.dataset.key === "rating" && input.closest("label")?.hidden) return false;
    if (excludedSummaryIds.has(input.id) || excludedSummaryKeys.has(input.dataset.key)) return false;
    return input.type !== "hidden" && !input.hasAttribute("data-view-control");
}

/** Prefer the accessible name and fall back to the field's label text. */
function summaryInputTitle(input) {
    const ariaLabel = input.getAttribute("aria-label");
    if (ariaLabel) return ariaLabel;
    const labelParts = input.labels?.[0]?.childNodes || [];
    return [...labelParts].filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join("").trim();
}

/** Append visible field values to their owning panel or the main summary. */
function belongsToInverter(input) {
    return Boolean(input.closest(".solar-inverter-settings,.battery-inverter-settings"))
        || ["can_curtail", "curtailment_entity_id"].includes(input.dataset.key);
}

/** Append the selected group of summary fields without exposing hidden editor rows. */
function appendInputSummary(root, list, panelLists, feedInDisabled, inverter = false) {
    for (const input of root?.querySelectorAll("input,select") || []) {
        if (!isSummaryInput(input) || belongsToInverter(input) !== inverter) continue;
        const facts = panelLists.get(input.closest(".solar-panel,.installation-battery-section")) || list;
        summaryFact(facts, summaryInputTitle(input), summaryInputValue(input, feedInDisabled));
    }
}

/** Keep the schedule visible alongside the selected override and its current effect. */
function appendBatteryTimeLimitFacts(list, battery, config) {
    const schedule = battery?.power_schedule;
    summaryFact(list, "Power limits by time", batteryPowerScheduleText(schedule));
    const entity = schedule?.override_entity;
    if (!entity) return;
    const metadata = config.catalogue?.data?.entities?.find(item => item.entity_id === entity);
    const label = metadata ? `${sourceName(metadata, message("Sensor"))} (${entity})` : entity;
    const report = config.battery_power_override_status?.[`battery.${battery.device_id}.skip`];
    const state = report?.entity_id === entity ? report.active : null;
    const effect = state === true ? "Time window skipped" : state === false
        ? "Time window applies" : "Time window applies: Home Assistant entity unavailable";
    summaryFact(list, "Time limit override", label);
    summaryFact(list, "Time window status", message(effect));
}

/** Render a read-only table with the same presentation as saved conversion stages. */
function savedPowerTable(title, columns, rows) {
    const table = document.createElement("table");
    const caption = table.createCaption();
    caption.textContent = message(title);
    const header = table.createTHead().insertRow();
    for (const label of columns) {
        const cell = document.createElement("th");
        cell.scope = "col";
        cell.textContent = message(label);
        header.append(cell);
    }
    const body = table.createTBody();
    for (const cells of rows) {
        const row = body.insertRow();
        for (const value of cells) row.insertCell().textContent = value;
    }
    return table;
}

/** Show each saved directional curve or its single rated fallback point. */
function savedInverterCurves(inverter, bidirectional) {
    const fallback = [{power_w:inverter.ac_limit_w, efficiency:inverter.efficiency}];
    const fromAc = inverter.charge_stages?.length ? inverter.charge_stages : fallback;
    const toAc = inverter.discharge_stages?.length ? inverter.discharge_stages : fallback;
    const tables = document.createElement("div");
    tables.className = "inverter-summary-curves";
    const curve = (direction, points) => savedPowerTable(direction, ["AC power (kW)", "Efficiency (%)"],
        points.map(point => [configuredRate(point.power_w / 1000), wholePercent.format(point.efficiency * 100)]));
    if (bidirectional) tables.append(curve("AC → DC", fromAc));
    tables.append(curve("DC → AC", toAc));
    return tables;
}

/** Format an Installation editor percentage in whole percent units. */
const wholePercent = new Intl.NumberFormat(undefined, {maximumFractionDigits:0});

/** Keep a sub-display-precision band visible without presenting a zero-width range. */
function savedSocRange(lower, upper) {
    const start = wholePercent.format(lower);
    const end = wholePercent.format(upper);
    return start === end ? message("Near {0}%", end) : start + "–" + end + "%";
}

/** Show both terminal power caps for each saved state-of-charge range. */
function appendSavedSocLimits(panel, battery) {
    if (!battery?.charge_soc_limits?.length && !battery?.discharge_soc_limits?.length) return;
    const tables = document.createElement("div");
    tables.className = "inverter-summary-curves battery-summary-limits";
    const rows = batterySocBands(battery).map(({lower, upper, powers}) => [
        savedSocRange(lower, upper),
        configuredRate((powers[0] ?? battery.charge_limit_w) / 1000),
        configuredRate((powers[1] ?? battery.discharge_limit_w) / 1000),
    ]);
    tables.append(savedPowerTable("Power limits by state of charge",
        ["SoC range", "Charge limit (kW)", "Discharge limit (kW)"], rows));
    panel.append(tables);
}

/** Make a device and inverter switch that keeps the selection during summary refreshes. */
function inverterSummaryTabs(device, inverter, deviceName, current, onSelect) {
    const tabs = document.createElement("div");
    tabs.className = "installation-stage-tabs inverter-summary-tabs";
    tabs.setAttribute("role", "tablist");
    tabs.setAttribute("aria-label", message("Saved settings"));
    const entries = [[deviceName, device], [message("Inverter"), inverter]];
    const buttons = entries.map(([name, panel], index) => {
        const button = document.createElement("button");
        button.className = "secondary";
        button.type = "button";
        button.id = "saved-inverter-tab-" + index;
        button.textContent = message(name);
        button.setAttribute("role", "tab");
        panel.id = button.id + "-panel";
        panel.setAttribute("role", "tabpanel");
        panel.setAttribute("aria-labelledby", button.id);
        button.setAttribute("aria-controls", panel.id);
        tabs.append(button);
        return button;
    });
    const select = index => {
        buttons.forEach((button, i) => {
            button.setAttribute("aria-selected", String(i === index));
            button.tabIndex = i === index ? 0 : -1;
            entries[i][1].hidden = i !== index;
        });
        onSelect(index);
    };
    buttons.forEach((button, index) => {
        button.onclick = () => select(index);
        button.onkeydown = event => {
            const next = {ArrowLeft:1-index, ArrowRight:1-index, Home:0, End:1}[event.key];
            if (next === undefined) return;
            event.preventDefault();
            select(next);
            buttons[next].focus();
        };
    });
    select(current);
    return tabs;
}

/** Keep a battery name clean unless the discharge meter is needed to distinguish it. */
function labelDeviceOptions(choices, kind) {
    const counts = new Map();
    for (const {dataset:{name}} of choices) counts.set(name, (counts.get(name) || 0) + 1);
    for (const option of choices) {
        const {name, entity} = option.dataset;
        const showMeter = (kind === "solar" || counts.get(name) > 1) && entity && name !== entity;
        option.textContent = showMeter ? `${name} (${entity})` : name;
    }
}

/** Prepare per-panel fact lists while retaining the editor's source and panel order. */
function panelSummaries(groups) {
    const panelLists = new Map(), panelSections = [];
    for (const group of groups) {
        const section = document.createElement("section"), title = document.createElement("h3"), facts = document.createElement("dl");
        section.className = "solar-panel-summary";
        title.textContent = group.getAttribute("aria-label");
        facts.className = "settings-summary";
        section.append(title, facts);
        panelLists.set(group, facts);
        panelSections.push(section);
    }
    return {panelLists, panelSections};
}

/** Resolve the selected Energy sources and retain their exact entity IDs in the display. */
function energySourceFacts(catalogue) {
    const hints = catalogue?.suggestions;
    const name = entity => {
        const label = sourceName(catalogue?.entities?.find(item => item.entity_id === entity), null);
        return label && label !== entity ? `${label} (${entity})` : entity;
    };
    const solarSources = hints?.solar_sources || [];
    const batteries = hints?.batteries || [];
    const generationAndStorage = new Set([
        ...solarSources,
        ...batteries.flatMap(battery => [battery.energy_entity, battery.charge_energy_entity]),
    ]);
    const gridMeters = sign => (hints?.terms || [])
        .filter(term => term.sign === sign && !generationAndStorage.has(term.entity_id))
        .map(term => term.entity_id);
    const gridPower = hints?.grid_power_entities || (hints?.grid_power ? [hints.grid_power] : []);
    return {
        grid: [
            ["Grid power sensors", gridPower.map(name)],
            ["Grid import energy meters", (hints?.settlement?.imports || gridMeters(1)).map(name)],
            ["Grid export energy meters", (hints?.settlement?.exports || gridMeters(-1)).map(name)],
        ],
        solar: solarSources.map(name),
        batteries: batteries.map(battery => name(battery.energy_entity)),
    };
}

/** Show how the accepted annual consumption estimate was derived. */
function appendAnnualConsumptionFact(facts, estimate) {
    if (!estimate) return;
    const evidence = estimate.extrapolated === false
        ? message("Measured over {0} complete days.", estimate.days)
        : message("Extrapolated from {0} complete days within the last year. Seasonal differences may affect it.", estimate.days);
    summaryFact(facts, "Annual household consumption", message("{0} kWh/year. {1}", estimate.annual_kwh, evidence));
}

const capacityNumber = value => value == null ? message("Not configured") : Number(value).toLocaleString();
const capacityQuantity = (value, unit) => value == null ? message("Not configured") : `${capacityNumber(value)} ${unit}`;

/** Combine connection type and optional fuse rating into a single readable value. */
function gridConnectionLabel() {
    const phases = find("connection-phases").value;
    if (!phases) return null;
    const fuse = Number(find("connection-fuse").value);
    return fuse > 0 ? `${phases}×${capacityNumber(fuse)} A` : phaseCountLabel(Number(phases));
}

/** Only valid, finite draft values can contribute to a complete total. */
function draftNumber(input) {
    if (!input || input.value === "" || !input.validity.valid) return null;
    const value = inputNumber(input);
    return Number.isFinite(value) ? value : null;
}

function totalCapacity(values) {
    if (!values.length || values.some(value => value === null)) return null;
    return values.reduce((sum, value) => sum + value, 0);
}

/** Calculate capacity and configured limits from the same unsaved editor rows. */
function summarizeCapacities() {
    const solarRows = [...find("solar-rows").children];
    const solarCapacities = solarRows.map(source => totalCapacity(
        [...source.querySelectorAll('[data-key="capacity"],[data-key="panel_capacity"]')].map(draftNumber)
    ));
    const batteryRows = [...find("battery-rows").children];
    const batteryValues = key => batteryRows.map(row => draftNumber(row.querySelector(`[data-key="${key}"]`)));
    const capacities = batteryValues("capacity_kwh");
    const reserves = batteryValues("minimum_soc");
    const reserved = totalCapacity(reserves.map((reserve, index) => {
        const capacity = capacities[index];
        return reserve === null || capacity === null ? null : capacity * reserve / 100;
    }));
    return {
        gridImport: draftNumber(find("import")),
        gridExport: draftNumber(find("export")),
        solarCount: solarRows.length,
        batteryCount: batteryRows.length,
        solarCapacity: totalCapacity(solarCapacities),
        batteryCapacity: totalCapacity(capacities),
        reserve: reserveLabel(reserves),
        reserved,
        charge: totalCapacity(batteryValues("charge")),
        discharge: totalCapacity(batteryValues("discharge")),
    };
}

function reserveLabel(reserves) {
    if (!reserves.length || reserves.some(value => value === null)) return message("Not configured");
    return new Set(reserves).size === 1 ? percentage(reserves[0]) : message("Per battery");
}

/** Keep review text and readiness-aware cards on the same numeric draft snapshot. */
function renderCapacityReview(summary) {
    const {gridImport, gridExport, solarCount, batteryCount, solarCapacity, batteryCapacity} = summary;
    find("review-connection").textContent = message("{0} kW import: {1} kW export", capacityNumber(gridImport), capacityNumber(gridExport));
    find("review-solar").textContent = message("{0} sources: {1}", solarCount, capacityQuantity(solarCapacity, "kWp"));
    const batteryDetail = batteryCapacity === null ? message("Not configured") : message("{0} kWh usable capacity from Home Assistant", capacityNumber(batteryCapacity));
    find("review-batteries").textContent = message("{0} batteries: {1}", batteryCount, batteryDetail);
}

function appendCapacityCard(container, icon, label, value, detail = "") {
    const card = document.createElement("div"), image = document.createElement("img"), caption = document.createElement("small");
    image.src = new URL(`icons/${icon}.svg`, import.meta.url).href; image.alt = "";
    card.setAttribute("role", "group"); card.setAttribute("aria-label", message("{0} summary", message(label)));
    caption.textContent = message(label);
    card.append(image);
    if (typeof value === "string") {
        const figure = document.createElement("strong");
        figure.textContent = value; card.append(figure, caption);
    } else card.append(caption, value);
    if (detail) { const note = document.createElement("small"); note.className = "capacity-detail"; note.textContent = detail; card.append(note); }
    container.append(card);
    return card;
}

function appendBatteryCapacityCards(container, summary, ready) {
    const {reserve, reserved, charge, discharge} = summary;
    const reserveDetail = reserved === null ? message("Reserved energy not configured") : message("{0} kWh reserved", capacityNumber(reserved));
    appendCapacityCard(container, "settings", "Planning reserve", ready ? reserve : message("Unavailable"), ready ? reserveDetail : "");
    const power = document.createElement("dl"); power.className = "capacity-power";
    for (const [label, configured] of [["Charge", charge], ["Discharge", discharge]]) {
        const term = document.createElement("dt"), value = document.createElement("dd");
        term.textContent = message(label); value.textContent = ready ? capacityQuantity(configured, "kW") : message("Unavailable");
        power.append(term, value);
    }
    appendCapacityCard(container, "battery", "Battery power", power);
}

/** Present the existing setup draft without owning validation, writes or HA discovery. */
export class InstallationLayout {
    /** Reuse SaveBar locks and the setup module's navigation and refresh boundaries. */
    constructor(saveState, select, draftInverterNames, navigateWizard) {
        this.navigateWizard = navigateWizard;
        this.draftInverterNames = draftInverterNames;
        this.inverterSummarySelection = new Map();
        this.saveState = saveState;
        this.select = select;
        this.ready = false;
        this.wizard = true;
        this.editing = false;
        this.area = -1;
        // Capture static fields before read-only rendering can disable them. The island
        // inversion checkbox becomes editable when its sensor field is configured.
        this.controls = new Map([
            [find("export"), find("export").disabled],
            [find("island-mode-invert"), false],
        ]);
        this.config = null;
        this.diagram = new InstallationDiagram(find("installation-diagram"), device => this.#visitDiagramDevice(device));
        this.connectionTab = null;
        this.#bindConnectionTabs();
        bindSettingsActions();
        find("installation-area").onchange = event => this.select(Number(event.target.value));
        for (const button of document.querySelectorAll("[data-review-area]")) button.onclick = () => this.select(Number(button.dataset.reviewArea));
        find("installation-return").onclick = () => this.select(-1);
        find("installation-strategy-shortcut").onclick = () => this.select(4);
        find("installation-sources-shortcut").onclick = () => this.select(5);
        find("edit-installation").onclick = () => {
            this.editing = true;
            if (this.area === 0) this.connectionTab = "settings";
            this.sync();
            const control = document.querySelector(`[data-step="${this.area}"] input:not(:disabled), [data-step="${this.area}"] select:not(:disabled)`);
            control?.focus({preventScroll: this.area === 5});
            if (this.area === 5) control?.scrollIntoView({block:"center"});
        };
        for (const [selector, container] of [["installation-solar", "solar-rows"], ["installation-battery", "battery-rows"]]) {
            find(selector).onchange = () => this.selectDevice(selector, container);
        }
        document.addEventListener("input", event => {
            if (event.target.form === find("wizard")) { this.summary(); this.capacities(); }
        });
        document.addEventListener("change", event => {
            if (event.target.form === find("wizard")) this.sync();
        });
    }

    /** Capture control ownership before read-only presentation, including controls built during a locked reload. */
    loaded(config, ready = true, discard = false) {
        const keepStrategy = !discard && this.config !== null && this.area >= 4;
        const previousEditing = this.editing;
        this.config = config;
        this.ready = ready;
        this.wizard = !config.installation?.version;
        this.editing = keepStrategy ? previousEditing : ready && this.wizard;
        this.refreshNames(config);
    }

    /** Retain control ownership while registering fields created by metadata recovery. */
    captureControls() {
        const previous = this.controls;
        this.controls = new Map();
        for (const control of find("wizard").elements) {
            if (["INPUT", "SELECT", "TEXTAREA"].includes(control.tagName) && !control.hasAttribute("data-view-control")) {
                this.controls.set(control, previous.get(control) ?? this.saveState.locked.get(control) ?? control.disabled);
            }
        }
    }

    /** Refresh labels and facts only, retaining selected devices, editor values and saved revisions. */
    refreshNames(config) {
        if (!this.config) return;
        this.captureControls();
        this.config = {...this.config, catalogue: config.catalogue, devices: config.devices, annual_estimate: config.annual_estimate,
            battery_power_override_status: config.battery_power_override_status};
        for (const [selector, container, kind] of [["installation-solar", "solar-rows", "solar"], ["installation-battery", "battery-rows", "battery"]]) {
            this.#refreshDeviceNames(config, selector, container, kind);
        }
        this.#refreshEnergyFacts(config);
        find("installation-shell").hidden = false;
        find("wizard").hidden = false;
        this.sync();
    }

    /** Refresh device names and keep the selected entity when it still exists. */
    #refreshDeviceNames(config, selector, container, kind) {
        const selectedEntity = find(selector).selectedOptions[0]?.dataset.entity;
        const choices = [...find(container).children].map((row, index) => {
            const entity = row.querySelector(`[data-key="${kind === "solar" ? "entity_id" : "energy_entity"}"]`)?.value;
            const option = document.createElement("option");
            option.value = String(index);
            option.dataset.entity = entity || "";
            const name = sourceName(config.catalogue?.data?.entities?.find(item => item.entity_id === entity), `${optionLabel(kind)} ${index + 1}`);
            option.dataset.name = name;
            return option;
        });
        labelDeviceOptions(choices, kind);
        find(selector).replaceChildren(...choices);
        const selected = choices.find(option => option.dataset.entity === selectedEntity);
        if (selected) find(selector).value = selected.value;
        find(selector).closest("label").hidden = choices.length === 0;
        this.selectDevice(selector, container);
    }

    /** Render confirmed Home Assistant Energy and connection facts. */
    #refreshEnergyFacts(config) {
        find("ha-installation-state").textContent = message(this.ready ? "Connected" : "Waiting for configuration");
        const catalogue = config.catalogue?.data;
        const facts = find("ha-installation-facts"); facts.replaceChildren();
        const sources = energySourceFacts(catalogue);
        this.gridSources = sources.grid;
        for (const [title, value] of [
            ["Energy configuration", message(this.ready ? "Ready" : "Waiting for complete configuration")],
            ...this.gridSources,
            ["Solar sources", sources.solar],
            ["Batteries", sources.batteries],
            ["Timezone", message(catalogue?.timezone || "Unavailable")],
        ]) summaryFact(facts, title, value);
        appendAnnualConsumptionFact(facts, this.config.annual_estimate);
        const connectionSources = find("installation-grid-sources"); connectionSources.replaceChildren();
        for (const [title, value] of this.gridSources) summaryFact(connectionSources, title, value);
        find("ha-installation-summary").textContent = message(catalogue
            ? "Manage source membership, meters and battery capacity in Home Assistant Settings > Dashboards > Energy. All configured grid connections contribute to the balance. Separately modeled appliance consumption is excluded from household background demand to prevent double counting."
            : "Waiting for the Home Assistant integration to upload its Energy configuration.");
    }

    /** Show one detected source while retaining every draft and stable source identity. */
    selectDevice(selector, container) {
        [...find(container).children].forEach((row, index) => { row.hidden = index !== Number(find(selector).value); });
        this.summary();
    }

    /** Navigation is local presentation. Draft values never become persisted by selection. */
    show(area) {
        if (this.wizard && area >= 4 && area !== this.area) this.editing = false;
        this.area = area;
        find("installation-area").value = String(area);
        this.sync();
    }

    /** Adopt the persisted configuration before redrawing and leaving edit mode. */
    saved(config) {
        this.config = config;
        this.wizard = !config.installation?.version;
        this.editing = false;
        this.sync();
    }

    /** Apply mode and locks without overriding Home Assistant ownership or SaveBar's in-flight lock. */
    sync() {
        const locked = this.saveState.busy;
        if (this.wizard && this.area < 4) this.editing = this.ready;
        if (!locked) this.#syncOwnedControls();
        this.#syncStrategy();
        const priceControls = document.querySelectorAll("[data-price-preference]");
        const priceLocked = !this.editing || locked;
        for (const control of priceControls) control.disabled = priceLocked;
        const wizardArea = this.wizard && this.area < 4;
        this.#syncNavigation(wizardArea, locked);
        this.#syncActions(wizardArea, locked, priceControls.length > 0);
        this.#syncPanels(locked);
        this.summary();
        this.capacities();
    }

    #syncOwnedControls() {
        for (const [control, managed] of this.controls) {
            if (control.isConnected) control.disabled = managed || !this.editing;
        }
        const invert = find("island-mode-invert");
        if (invert?.isConnected) {
            const sensor = find("island-mode-sensor")?.querySelector("select")?.value;
            invert.disabled = !this.editing || !sensor;
        }
        const exportLimit = find("export");
        exportLimit.disabled = this.controls.get(exportLimit) !== false || !this.editing || !find("allow-feed-in").checked;
    }

    #syncNavigation(wizardArea, locked) {
        find("installation-heading").textContent = message(this.wizard ? "Set up Open Energy Planner" : "Installation settings");
        document.body.classList.toggle("installation-readonly", !this.editing);
        find("installation-toolbar").hidden = wizardArea;
        find("installation-area").closest("label").hidden = this.wizard;
        find("installation-return").hidden = !this.wizard || this.area < 4;
        find("installation-return").disabled = locked;
        find("installation-steps").hidden = !wizardArea;
        find("installation-after-setup").hidden = !this.wizard;
        find("installation-strategy-shortcut").hidden = !this.wizard;
        find("installation-sources-shortcut").hidden = !this.wizard;
        find("installation-wizard-actions").hidden = !wizardArea;
        find("installation-area").disabled = locked || this.editing;
    }

    /** Use source ownership and readiness to decide whether the selected section can be edited. */
    #canEditArea(hasPriceControls) {
        if (this.area === 5) return hasPriceControls;
        if (this.area === 4) return this.controls.get(find("strategy")) === false;
        return this.ready && physicalAreas.includes(this.area);
    }

    /** Apply the editor lock and wizard stage to the Save, Edit and Cancel controls. */
    #syncActions(wizardArea, locked, hasPriceControls) {
        const edit = find("edit-installation"), save = find("save"), discard = find("discard-installation");
        edit.hidden = wizardArea || this.editing || !this.#canEditArea(hasPriceControls);
        edit.disabled = locked;
        const wizardCanSave = !wizardArea || this.area === 3;
        save.hidden = !this.editing || !wizardCanSave;
        save.textContent = message(saveLabels[this.area] || "Save installation");
        this.#syncDiscard(discard, wizardArea, locked);
        this.#placeSaveBar(wizardArea, hasPriceControls);
    }

    /** Expose Cancel for open settings drafts and respect the active save lock. */
    #syncDiscard(discard, wizardArea, locked) {
        discard.hidden = !this.editing || wizardArea;
        discard.textContent = message("Cancel");
        if (this.editing && !locked) discard.disabled = false;
    }

    /** Move the existing SaveBar with its draft state between the wizard and settings actions. */
    #placeSaveBar(wizardArea, hasPriceControls) {
        const saveBar = find("installation-save-bar");
        const preferenceArea = this.area === 4 || (this.area === 5 && hasPriceControls);
        saveBar.hidden = !this.ready && !preferenceArea;
        // Move the existing SaveBar so it keeps the same saved/unsaved status.
        const actions = wizardArea ? find("installation-wizard-actions") : find("installation-toolbar").querySelector(".settings-actions");
        if (saveBar.parentElement !== actions) actions.append(saveBar);
    }

    /** Match editor panel visibility and device-selector placement to the current view. */
    #syncPanels(locked) {
        const readOnly = !this.editing && physicalAreas.includes(this.area);
        for (const panel of document.querySelectorAll("#wizard > [data-step]")) {
            panel.hidden = readOnly || Number(panel.dataset.step) !== this.area;
        }
        find("grid-field").hidden = false;
        find("annual-field").hidden = false;
        this.#syncWizardSteps(locked);
        for (const [area, selector, container] of deviceSelectors) {
            this.#placeDeviceSelector(area, find(selector).closest("label"), find(container));
        }
    }

    /** Move a device selector between its editor and the toolbar for the saved view. */
    #placeDeviceSelector(area, label, rows) {
        const useToolbar = !this.editing && this.area === area;
        const parent = useToolbar ? find("installation-device-toolbar") : rows.parentElement;
        if (label.parentElement !== parent) parent.insertBefore(label, useToolbar ? null : rows);
    }

    /** Keep the strategy panel in its active area and summarize the current saved goal. */
    #syncStrategy() {
        const strategyPanel = find("strategy-settings");
        const strategyParent = document.querySelector(`[data-step="${this.wizard && this.area < 4 ? 3 : 4}"]`);
        if (strategyPanel.parentElement !== strategyParent) strategyParent.append(strategyPanel);
        const strategyValue = find("installation-strategy-value");
        strategyValue.hidden = this.editing;
        strategyValue.replaceChildren();
        summaryFact(strategyValue, "Optimization goal", message(find("strategy").selectedOptions[0]?.textContent || "Unavailable"));
        this.#syncToleranceSummary();
        find("strategy-explanation").textContent = message(find("strategy").value === "minimize consumption"
            ? "Reduce grid import plus the grid energy needed to replace depleted starting battery stock."
            : find("strategy").value === "minimize cost" ? "Choose the plan with the lowest expected economic cost."
            : "Choose a supported optimization goal.");
    }

    /** Render the saved tolerance values while the numeric inputs are out of edit mode. */
    #syncToleranceSummary() {
        const values = find("strategy-tolerance-values");
        const absolute = find("strategy-absolute");
        const budget = find("strategy-budget").value;
        const relative = find("strategy-relative").dataset.precisePercentage;
        values.hidden = this.editing;
        values.replaceChildren();
        summaryFact(values, "Solver budget", budget ? `${budget} s` : message("Unavailable"));
        summaryFact(values, "Absolute cost tolerance", toleranceLabel(absolute.value, 0.01,
            amount => moneyWithCurrency(amount, absolute.dataset.currency)));
        summaryFact(values, "Relative cost tolerance", toleranceLabel(relative, 0.1, percentage));
        find("strategy-tolerance-editor").hidden = !this.editing;
    }

    /** Render wizard navigation and expose one current keyboard-accessible stage. */
    #syncWizardSteps(locked) {
        find("next").disabled = locked || !this.ready;
        find("next").hidden = this.area >= 3;
        find("back").disabled = locked || this.area === -1;
        find("progress").textContent = this.area === 3 ? message("Nothing is saved until you finish.") : message("Stage {0} of {1}", wizardAreas.indexOf(this.area) + 1, wizardAreas.length);
        const steps = find("installation-steps");
        if (!steps.children.length) this.#renderWizardSteps(steps);
        wizardAreas.forEach((area, index) => {
            const button = steps.children[index].firstElementChild;
            button.disabled = locked || (!this.ready && area > this.area);
            if (area === this.area) button.setAttribute("aria-current", "step");
            else button.removeAttribute("aria-current");
        });
    }

    /** Bind the stage buttons once and let setup own the navigation. */
    #renderWizardSteps(steps) {
        const labels = ["Home Assistant", "Connection", "Solar", "Battery", "Review"];
        steps.replaceChildren(...wizardAreas.map((area, index) => {
            const item = document.createElement("li"), button = document.createElement("button");
            button.type = "button";
            button.textContent = message(labels[index]);
            button.onclick = () => this.navigateWizard(area);
            item.append(button);
            return item;
        }));
    }

    /** Follow a device link through the same local setup navigation as the area and device selectors. */
    #visitDiagramDevice(device) {
        if (this.saveState.busy) return;
        const solar = device.kind === "solar";
        this.select(solar ? 1 : 2);
        const selector = solar ? "installation-solar" : "installation-battery";
        const container = solar ? "solar-rows" : "battery-rows";
        find(selector).value = String(device.index);
        this.selectDevice(selector, container);
        const focus = this.editing ? find(selector) : find("installation-summary-content").querySelector("h2");
        if (focus?.tagName === "H2") focus.tabIndex = -1;
        focus?.focus();
    }

    #bindConnectionTabs() {
        for (const tab of find("installation-connection-tabs").querySelectorAll('[role="tab"]')) {
            tab.addEventListener("click", () => this.#selectConnectionTab(tab));
            tab.addEventListener("keydown", event => {
                if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
                event.preventDefault();
                const settings = find("installation-connection-settings-tab");
                const diagram = find("installation-connection-diagram-tab");
                const target = event.key === "Home" ? diagram
                    : event.key === "End" ? settings : tab === settings ? diagram : settings;
                this.#selectConnectionTab(target);
                target.focus();
            });
        }
    }

    /** Switch views while leaving the existing setup draft and SaveBar in place. */
    #selectConnectionTab(button) {
        this.connectionTab = button.id === "installation-connection-diagram-tab" ? "diagram" : "settings";
        this.sync();
    }

    /** Make Connection fields visible before reporting a validation failure. */
    revealConnectionSettings() {
        if (this.connectionTab !== "settings") this.#selectConnectionTab(find("installation-connection-settings-tab"));
    }

    /** Show the diagram first in maintenance and keep connection settings first in the wizard. */
    #renderDiagram() {
        const tabs = find("installation-connection-tabs");
        const settingsTab = find("installation-connection-settings-tab");
        const diagramTab = find("installation-connection-diagram-tab");
        const editor = find("installation-connection-editor");
        const summary = find("installation-summary");
        const diagram = find("installation-diagram");
        tabs.hidden = !this.ready || this.area !== 0;
        const showDiagram = !tabs.hidden && (this.connectionTab ?? (this.wizard ? "settings" : "diagram")) === "diagram";
        const settings = this.editing ? editor : summary;
        this.#labelConnectionTabs(settingsTab, diagramTab, settings, [editor, summary], !tabs.hidden, showDiagram);
        diagram.hidden = !showDiagram;
        if (!showDiagram) return;
        editor.hidden = true;
        summary.hidden = true;
        find("installation-diagram-draft").hidden = !this.editing;
        this.diagram.render(this.config, this.draftInverterNames());
    }

    #labelConnectionTabs(settingsTab, diagramTab, settings, panels, visible, showDiagram) {
        settingsTab.setAttribute("aria-controls", settings.id);
        for (const [tab, active] of [[settingsTab, !showDiagram], [diagramTab, showDiagram]]) {
            tab.setAttribute("aria-selected", String(active));
            tab.tabIndex = active ? 0 : -1;
        }
        for (const panel of panels) {
            if (panel === settings && visible) {
                panel.setAttribute("role", "tabpanel");
                panel.setAttribute("aria-labelledby", settingsTab.id);
            } else {
                panel.removeAttribute("role");
                panel.removeAttribute("aria-labelledby");
            }
        }
    }

    /** Render a text-only summary of the selected saved editor. Unknown numeric values stay unknown. */
    summary() {
        const exportLimit = find("export").value;
        const explicitZeroExport = exportLimit !== "" && Number(exportLimit) === 0;
        const feedInDisabled = !find("allow-feed-in").checked || explicitZeroExport;
        find("feed-in-warning").hidden = !feedInDisabled;
        const panel = find("installation-summary");
        const summary = find("installation-summary-content");
        const visible = this.ready && !this.editing && physicalAreas.includes(this.area);
        panel.hidden = !visible;
        this.#renderDiagram();
        if (!visible) return;
        const focusedTab = summary.querySelector('.inverter-summary-tabs [role="tab"]:focus')?.id;
        summary.replaceChildren();
        const tag = document.createElement("span"), heading = document.createElement("h2"), list = document.createElement("dl");
        tag.className = "settings-tag"; tag.textContent = message("Saved settings");
        heading.textContent = message(areas.find(([key]) => key === this.area)[1]);
        const root = this.#summaryRoot(heading);
        list.className = "settings-summary";
        const panelSections = this.#appendSummaryFacts(root, list, feedInDisabled);
        summary.append(tag, heading);
        const device = document.createElement("div");
        device.append(list, ...panelSections);
        this.#appendSummaryStatus(device, root, feedInDisabled);
        this.#appendDeviceSummary(summary, device, root);
        if (focusedTab) find(focusedTab)?.focus({preventScroll:true});
    }

    /** Keep saved Solar and Battery facts separate from the inverter tab. */
    #appendDeviceSummary(summary, device, root) {
        const battery = this.area === 2 && root
            ? this.config.installation?.batteries?.find(item => item.device_id === root.dataset.batteryId)
            : null;
        appendSavedSocLimits(device.querySelector('[data-battery-section="power"]') || device, battery);
        const inverter = this.#inverterSummary(root, battery);
        if (!inverter) {
            summary.append(device);
            return;
        }
        const area = this.area;
        const tabs = inverterSummaryTabs(device, inverter, message(area === 1 ? "Solar" : "Battery"),
            this.inverterSummarySelection.get(area) ?? 0, index => this.inverterSummarySelection.set(area, index));
        summary.append(tabs, device, inverter);
    }

    /** Read the shared saved inverter through the selected source's stable reference. */
    #savedInverter(root, battery) {
        if (!root || this.area === 0) return null;
        const read = key => root.querySelector(`[data-key="${key}"]`)?.value.trim();
        if (this.area === 1) {
            return this.config.solar?.inverters?.find(inverter => inverter.inverter_id === read("inverter_id"));
        }
        return this.config.installation?.inverters?.find(inverter => inverter.inverter_id === battery?.inverter_id);
    }

    /** Present the grouped physical settings and both saved directional curves. */
    #inverterSummary(root, battery) {
        const inverter = this.#savedInverter(root, battery);
        if (!inverter) return null;
        const panel = document.createElement("section"), facts = document.createElement("dl");
        facts.className = "settings-summary";
        summaryFact(facts, "Inverter", this.#inverterTitle(root, inverter));
        summaryFact(facts, "Type", message(inverter.hybrid ? "Hybrid" : this.area === 1 ? "Solar inverter" : "Battery inverter"));
        summaryFact(facts, "AC rating", configuredRate(inverter.ac_limit_w / 1000) + " kW");
        summaryFact(facts, "Inverter phase", phaseLabel(inverter.phase));
        for (const input of root.querySelectorAll('[data-key="can_curtail"],[data-key="curtailment_entity_id"]')) {
            summaryFact(facts, summaryInputTitle(input), summaryInputValue(input, false));
        }
        panel.append(facts, savedInverterCurves(inverter, this.area === 2 || inverter.hybrid));
        return panel;
    }

    /** Display the shared alias or the default name the source chooser uses. */
    #inverterTitle(root, inverter) {
        const name = this.draftInverterNames().get(inverter.inverter_id);
        if (name) return name;
        if (this.area === 1 || inverter.hybrid) {
            return message(root.querySelector(".inverter-connection-fields select")?.selectedOptions[0]?.textContent
                || "Inverter");
        }
        const battery = find("installation-battery").selectedOptions[0]?.dataset.name;
        return battery ? message("{0} inverter", battery) : message("Battery inverter");
    }

    /** Collect the selected source's field, panel and ownership facts for the saved view. */
    #appendSummaryFacts(root, list, feedInDisabled) {
        const ownership = root?.querySelector("[data-panel-ownership]");
        if (ownership) summaryFact(list, "Panel settings", message(ownership.textContent));
        const groups = this.area === 1 && root ? root.querySelectorAll(".solar-panel") : [];
        const {panelLists, panelSections} = panelSummaries(groups);
        for (const editor of root?.querySelectorAll(".installation-battery-section") || []) {
            const {section, body} = batterySection(editor.dataset.batterySection);
            panelLists.set(editor, body);
            panelSections.push(section);
        }
        if (this.area === 0) summaryFact(list, "Grid connection", gridConnectionLabel());
        appendInputSummary(root, list, panelLists, feedInDisabled);
        const capacity = panelLists.get(root?.querySelector('[data-battery-section="capacity"]'));
        this.#appendCapacitySourceFacts(capacity || list, root);
        const power = panelLists.get(root?.querySelector('[data-battery-section="power"]'));
        if (power) {
            const battery = this.config.installation?.batteries.find(item => item.device_id === root.dataset.batteryId);
            appendBatteryTimeLimitFacts(power, battery, this.config);
        }
        return panelSections;
    }

    /** Record the provenance of grid inputs and read-only battery capacity. */
    #appendCapacitySourceFacts(list, root) {
        if (this.area === 0) {
            const gridMode = find("island-mode-status");
            if (!gridMode.hidden) summaryFact(list, "Grid operating mode", gridMode.textContent);
            this.#appendIslandInversionFact(list);
            for (const [title, value] of this.gridSources || []) summaryFact(list, title, value);
        } else if (this.area === 2 && root) {
            summaryFact(list, "Usable capacity source", message("Home Assistant Energy: Read-only"));
        }
    }

    /** Record an active island sensor inversion without adding another branch to the main summary. */
    #appendIslandInversionFact(list) {
        const invert = find("island-mode-invert");
        const sensor = find("island-mode-sensor")?.querySelector("select")?.value;
        if (invert?.checked && sensor) summaryFact(list, "Invert island mode sensor", message("Enabled"));
    }

    #summaryRoot(heading) {
        let root = document.querySelector(`[data-step="${this.area}"]`);
        if (this.area === 1 || this.area === 2) {
            const container = this.area === 1 ? "solar-rows" : "battery-rows";
            const selector = this.area === 1 ? "installation-solar" : "installation-battery";
            root = find(container).children[Number(find(selector).value)];
            heading.textContent = find(selector).selectedOptions[0]?.dataset.name || heading.textContent;
        }
        return root;
    }

    #appendSummaryStatus(summary, root, feedInDisabled) {
        for (const status of root?.querySelectorAll(".calibration-status") || []) summary.append(status.cloneNode(true));
        if (!root) { const empty = document.createElement("p"); empty.textContent = message(this.area === 1 ? "No solar sources configured in Home Assistant Energy." : "No batteries configured in Home Assistant Energy."); summary.append(empty); }
        if (this.area === 0 && feedInDisabled) {
            const warning = find("feed-in-warning").cloneNode(true); warning.removeAttribute("id"); summary.append(warning);
        }
    }

    /** Show exact configured totals and drafts, without claiming live or converter-limited power. */
    capacities() {
        const container = find("installation-capacities"); container.replaceChildren();
        const summary = summarizeCapacities();
        renderCapacityReview(summary);
        const quantity = (value, unit) => this.ready ? capacityQuantity(value, unit) : message("Unavailable");
        appendCapacityCard(container, "home", "Grid import limit", quantity(summary.gridImport, "kW"));
        appendCapacityCard(container, "home", "Grid export limit", quantity(summary.gridExport, "kW"));
        const connection = gridConnectionLabel();
        if (connection) appendCapacityCard(container, "grid", "Grid connection", connection);
        appendCapacityCard(container, "solar", "Panel capacity", quantity(summary.solarCapacity, "kWp"));
        appendCapacityCard(container, "battery", "Usable storage", quantity(summary.batteryCapacity, "kWh"));
        if (summary.batteryCount) appendBatteryCapacityCards(container, summary, this.ready);
        const goal = find("strategy");
        appendCapacityCard(container, "settings", "Optimization goal", goal.value ? message(goal.selectedOptions[0].textContent) : message("Unavailable"));
        const note = find("installation-capacity-note");
        note.textContent = message(this.saveState.dirty ? "Unsaved configuration values, not live measurements." : "Configured values, not live measurements.");
        if (summary.batteryCount) note.textContent += message(" Battery power totals are before converter limits.");
    }
}
