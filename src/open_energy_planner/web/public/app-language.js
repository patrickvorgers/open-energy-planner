/** Choose UI language separately from the Home Assistant date and timezone preferences. */
import {dutch} from "./dutch.js";

const choices = new Set(["auto", "en", "nl"]);
const preferencePrefix = "oep.app-language.";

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

function storedLanguage() {
    try { return localStorage.getItem(preferenceKey); }
    catch { return undefined; }
}

function languagePreference() {
    const saved = storedLanguage();
    return choices.has(saved) ? saved : "auto";
}

function resolveLanguage(preference, homeAssistantLanguage, browserLanguage) {
    if (preference === "nl" || preference === "en") return preference;
    const language = homeAssistantLanguage || browserLanguage;
    return /^nl(?:-|$)/i.test(language || "") ? "nl" : "en";
}

const preference = languagePreference();
const language = resolveLanguage(preference, hass.locale?.language, globalThis.navigator?.language);

export function message(english) {
    return language === "nl" && Object.hasOwn(dutch, english) ? dutch[english] : english;
}

export function languageOverride() {
    return preference === "auto" ? undefined : preference;
}

/** Translate only explicitly marked product copy. Dynamic and user-supplied values are untouched. */
export function localizePage() {
    document.documentElement.lang = language;
    document.documentElement.dataset.appLanguagePreference = preference;
    for (const element of document.querySelectorAll("[data-i18n]")) {
        const source = element.dataset.i18n || element.textContent.trim();
        const translation = message(source);
        if (translation === source) continue;
        if (element.tagName === "OPTION" && !element.hasAttribute("value")) element.setAttribute("value", element.value);
        element.textContent = translation;
    }
    for (const element of document.querySelectorAll("[data-i18n-label]")) {
        element.setAttribute("aria-label", message(element.getAttribute("aria-label")));
    }
    const prefix = "Open Energy Planner: ";
    if (document.title.startsWith(prefix)) document.title = prefix + message(document.title.slice(prefix.length));
}

function languageName(code) {
    return message(code === "nl" ? "Dutch" : "English");
}

function prepareLanguageDialog(template) {
    const trigger = template.content.querySelector("button").cloneNode(true);
    const dialog = template.content.querySelector("dialog").cloneNode(true);
    const form = dialog.querySelector("form");
    trigger.querySelector("span").textContent = language.toUpperCase();
    trigger.setAttribute("aria-label", message("Language") + ": " + languageName(language));
    dialog.querySelector("h2").textContent = message("Language");
    form.querySelector("legend").textContent = message("App language");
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
