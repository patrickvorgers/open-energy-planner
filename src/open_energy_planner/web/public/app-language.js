/** Choose UI language separately from the Home Assistant date and timezone preferences. */
import {appLanguages, defaultLanguage} from "./app-languages.js";

const choices = new Set(["auto", ...Object.keys(appLanguages)]);
const preferencePrefix = "oep.app-language.";

/** Read the nearest accessible Home Assistant profile, including from an embedded page. */
function homeAssistantContext() {
    try {
        let frame = window;
        while (true) {
            const hass = frame.document.querySelector("home-assistant")?.hass;
            if (hass?.locale) return hass;
            if (frame.parent === frame) break;
            frame = frame.parent;
        }
    } catch { /* Cross-origin and standalone pages use the browser preference. */ }
    return {};
}

const hass = homeAssistantContext();
const preferenceKey = preferencePrefix + (hass.user?.id || "standalone");

/** Return null for no saved preference and undefined when browser storage cannot be read. */
function storedLanguage() {
    try { return localStorage.getItem(preferenceKey); }
    catch { return undefined; }
}

function languagePreference() {
    const saved = storedLanguage();
    return choices.has(saved) ? saved : "auto";
}

/** Apply an explicit choice or match Home Assistant and browser locales to registered catalogues. */
function resolveLanguage(preference, homeAssistantLanguage, browserLanguage) {
    if (Object.hasOwn(appLanguages, preference)) return preference;
    try {
        const locale = new Intl.Locale(homeAssistantLanguage || browserLanguage || defaultLanguage);
        const supported = [locale.baseName.toLowerCase(), locale.language]
            .find(code => Object.hasOwn(appLanguages, code));
        return supported ?? defaultLanguage;
    } catch { return defaultLanguage; }
}

const preference = languagePreference();
const language = resolveLanguage(preference, hass.locale?.language, globalThis.navigator?.language);

const catalogue = appLanguages[language].messages;

/** Fill placeholders in one localized or source template. */
function fill(template, values) {
    return values.length ? template.replace(/\{(\d+)\}/g, (match, index) => values[Number(index)] ?? match) : template;
}

function directMessage(english, ...values) {
    const template = Object.hasOwn(catalogue, english) ? catalogue[english] : english;
    return fill(template, values);
}

/** Translate app-owned measurement roles inside a comma-separated server list. */
function translatedMeasurementRoles(sensors) {
    return sensors.split(", ").map(entry => {
        const match = /^(.*) \(([^()]+)\)$/.exec(entry);
        return match ? `${directMessage(match[1])} (${match[2]})` : directMessage(entry);
    }).join(", ");
}

const DYNAMIC_MESSAGES = [
    {
        pattern: /^Solar model weather data: (\d+) to retrieve\.$/,
        template: "Solar model weather data: {0} to retrieve.",
        values: match => [match[1]],
    },
    {
        pattern: /^Solar model weather data: (\d+) awaiting retry\.$/,
        template: "Solar model weather data: {0} awaiting retry.",
        values: match => [match[1]],
    },
    {
        pattern: /^(Household meter history|Device meter history|Solar meter history|Appliance cycle scans|Historical outdoor temperatures|Solar model weather data|Device model comparisons|First usable forecasts|First published plan): (\d+) of (\d+) complete\.$/,
        template: "{0}: {1} of {2} complete.",
        values: match => [directMessage(match[1]), match[2], match[3]],
    },
    {
        pattern: /^(Household meter history|Device meter history|Solar meter history|Appliance cycle scans|Historical outdoor temperatures|Solar model weather data|Device model comparisons|First usable forecasts|First published plan): determining workload\.$/,
        template: "{0}: determining workload.",
        values: match => [directMessage(match[1])],
    },
    {
        pattern: /^Recent forecasts are missing for part of the horizon\. Planning can use older prices from (.+) while refresh retries\.$/,
        template: "Recent forecasts are missing for part of the horizon. Planning can use older prices from {0} while refresh retries.",
        values: match => [match[1]],
    },
    {
        pattern: /^No current forecast has been available from (.+) for at least 24 hours\. Planning can continue wherever prices from other sources are available\.$/,
        template: "No current forecast has been available from {0} for at least 24 hours. Planning can continue wherever prices from other sources are available.",
        values: match => [match[1]],
    },
    {
        pattern: /^The captured readings for (.+) expired before the plan could be published\. Planning retries automatically\. If this keeps happening, check these sensors and their bindings in Installation\.$/,
        template: "The captured readings for {0} expired before the plan could be published. Planning retries automatically. If this keeps happening, check these sensors and their bindings in Installation.",
        values: match => [translatedMeasurementRoles(match[1])],
    },
    {
        pattern: /^The Open Energy Planner integration has not supplied a current measurement report\. Reports must be less than (\d+) minutes old\. Check that the Open Energy Planner integration is loaded and connected\. This concerns communication between Home Assistant and this app, not the age of an unchanged sensor value\. Planning retries automatically\.$/,
        template: "The Open Energy Planner integration has not supplied a current measurement report. Reports must be less than {0} minutes old. Check that the Open Energy Planner integration is loaded and connected. This concerns communication between Home Assistant and this app, not the age of an unchanged sensor value. Planning retries automatically.",
        values: match => [match[1]],
    },
];

/** Translate controlled server sentences that embed a sensor identity or measurement role. */
function translateParagraph(paragraph) {
    return Object.hasOwn(catalogue, paragraph) ? catalogue[paragraph] : translateDynamic(paragraph);
}

function translateDynamic(english) {
    if (typeof english !== "string") return english;
    const paragraphs = english.split("\n\n");
    if (paragraphs.length > 1) return paragraphs.map(translateParagraph).join("\n\n");
    const separator = english.lastIndexOf(": ");
    if (separator > 0) {
        const problem = english.slice(separator + 2);
        if (Object.hasOwn(catalogue, problem)) return english.slice(0, separator + 2) + catalogue[problem];
    }
    for (const rule of DYNAMIC_MESSAGES) {
        const match = rule.pattern.exec(english);
        if (match && Object.hasOwn(catalogue, rule.template)) return directMessage(rule.template, ...rule.values(match));
    }
    return english;
}

/** Return the localized message or its English source text, filling optional `{0}` style values. */
export function message(english, ...values) {
    if (values.length || Object.hasOwn(catalogue, english)) return directMessage(english, ...values);
    return translateDynamic(english);
}

/** Return the selected app override, or undefined when following the installation language. */
export function languageOverride() {
    return preference === "auto" ? undefined : preference;
}

/** Translate only explicitly marked product copy. Dynamic and user-supplied values are untouched. */
export function localizePage() {
    document.documentElement.lang = language;
    document.documentElement.dataset.appLanguagePreference = preference;
    for (const element of document.querySelectorAll("[data-i18n]")) {
        const source = element.dataset.i18n || element.textContent.replace(/\s+/g, " ").trim();
        const translation = message(source);
        if (translation === source) continue;
        if (element.tagName === "OPTION" && !element.hasAttribute("value")) element.setAttribute("value", element.value);
        element.textContent = translation;
    }
    for (const element of document.querySelectorAll("[data-i18n-label]")) {
        element.setAttribute("aria-label", message(element.getAttribute("aria-label")));
    }
    for (const element of document.querySelectorAll("[data-i18n-title]")) {
        element.setAttribute("title", message(element.getAttribute("title")));
    }
    const prefix = "Open Energy Planner: ";
    if (document.title.startsWith(prefix)) document.title = prefix + message(document.title.slice(prefix.length));
}

function languageName(code) {
    return message(appLanguages[code].name);
}

function addLanguageChoices(fieldset) {
    const template = fieldset.querySelector("template");
    for (const [code, {nativeName}] of Object.entries(appLanguages)) {
        const label = template.content.querySelector("label").cloneNode(true);
        label.querySelector("input").value = code;
        const name = label.querySelector("span");
        name.lang = code;
        name.textContent = nativeName;
        template.before(label);
    }
}

function prepareLanguageDialog(template) {
    const trigger = template.content.querySelector("button").cloneNode(true);
    const dialog = template.content.querySelector("dialog").cloneNode(true);
    const form = dialog.querySelector("form");
    trigger.querySelector("span").textContent = language.toUpperCase();
    trigger.setAttribute("aria-label", message("Language") + ": " + languageName(language));
    dialog.querySelector("h2").textContent = message("Language");
    form.querySelector("legend").textContent = message("App language");
    addLanguageChoices(form.querySelector("fieldset"));
    form.querySelector(".language-cancel").textContent = message("Cancel");
    form.querySelector('[type="submit"]').textContent = message("Apply");
    const inherited = resolveLanguage("auto", hass.locale?.language, globalThis.navigator?.language);
    form.querySelector("#language-follow").textContent =
        message("Follow Home Assistant") + " (" + languageName(inherited) + ")";
    return {trigger, dialog, form};
}

function storeLanguage(requested) {
    if (requested === "auto") localStorage.removeItem(preferenceKey);
    else localStorage.setItem(preferenceKey, requested);
}

/** Save the preference before reloading. On failure, reopen the dialog and keep the active draft. */
function saveLanguageSelection(requested, dialog, error) {
    const expectedStorage = requested === "auto" ? null : requested;
    try {
        if (storedLanguage() !== expectedStorage) storeLanguage(requested);
        return true;
    } catch {
        error.textContent = message("The language preference could not be saved in this browser.");
        error.hidden = false;
        dialog.showModal();
        return false;
    }
}

/** Show one app-level language control and consult the active document before reloading. */
export function bindLanguageControl(guardNavigation, closeMenu) {
    const versionRow = document.querySelector(".sidebar-version");
    const template = document.getElementById("app-language-template");
    if (!template || !versionRow || document.body.classList.contains("embedded-workspace")) return;
    const {trigger, dialog, form} = prepareLanguageDialog(template);
    const error = form.querySelector(".language-error");
    versionRow.append(trigger);
    document.body.append(dialog);

    trigger.addEventListener("click", () => {
        closeMenu(true);
        form.elements.language.value = languagePreference();
        error.hidden = true;
        dialog.showModal();
    });
    form.querySelector(".language-cancel").addEventListener("click", () => dialog.close());
    form.addEventListener("submit", event => {
        event.preventDefault();
        const requested = form.elements.language.value;
        dialog.close();
        if (!choices.has(requested)) return;
        const frame = document.getElementById("workspace-content");
        const frameDocument = frame?.contentDocument;
        const content = frameDocument ?? document;
        const contentPreference = content.documentElement?.dataset.appLanguagePreference ?? preference;
        if (requested === preference && requested === contentPreference) {
            saveLanguageSelection(requested, dialog, error);
            return;
        }
        const apply = () => {
            if (frame?.contentDocument !== frameDocument) return false;
            if (!saveLanguageSelection(requested, dialog, error)) return false;
            // Keep the active workspace route even while the child is still loading assets.
            frame?.dispatchEvent(new Event("oep-view-change"));
            location.reload();
            return true;
        };
        if (!guardNavigation(apply, content, "language")) apply();
    });
}
