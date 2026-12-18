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

/** Return the localized message or its English source text, filling optional `{0}` style values. */
export function message(english, ...values) {
    const template = Object.hasOwn(catalogue, english) ? catalogue[english] : english;
    return values.length ? template.replace(/\{(\d+)\}/g, (match, index) => values[Number(index)] ?? match) : template;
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
