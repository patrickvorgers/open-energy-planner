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

function languagePreference() {
    try {
        const saved = localStorage.getItem(preferenceKey);
        if (choices.has(saved)) return saved;
    } catch { /* Storage can be unavailable in an embedded browser. */ }
    return "auto";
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

/** The workspace owns navigation consent for the page whose draft would be unloaded. */
export function bindLanguageControl(guardNavigation, closeMenu) {
    const control = document.getElementById("app-language");
    if (!control) return;
    control.value = languagePreference();
    control.addEventListener("change", () => {
        const requested = control.value;
        control.value = languagePreference();
        control.setCustomValidity("");
        if (!choices.has(requested) || requested === control.value) return;
        const apply = () => {
            try {
                if (requested === "auto") localStorage.removeItem(preferenceKey);
                else localStorage.setItem(preferenceKey, requested);
            } catch {
                control.setCustomValidity(message("The language preference could not be saved in this browser."));
                control.reportValidity();
                return false;
            }
            location.reload();
            return true;
        };
        const frame = document.getElementById("workspace-content");
        if (guardNavigation(apply, frame?.contentDocument || document)) {
            control.closest("details").open = false;
            closeMenu();
        }
        else apply();
    });
}
