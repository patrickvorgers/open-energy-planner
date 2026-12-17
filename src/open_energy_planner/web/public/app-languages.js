/** Register each supported app locale with its display names and message catalogue. */
import {dutch} from "./dutch.js";

export const defaultLanguage = "en";
export const appLanguages = {
    nl: {name: "Dutch", nativeName: "Nederlands", messages: dutch},
    en: {name: "English", nativeName: "English", messages: {}},
};
