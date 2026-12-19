/** Render saved, type-specific configuration with the shared Settings presentation. */
import {message} from "./app-language.js";

export function settingsSummary(parent, sections) {
    parent.replaceChildren();
    for (const [heading, facts] of sections) {
        const group = document.createElement("section"), title = document.createElement("h3"), list = document.createElement("dl");
        group.className = "settings-facts-group"; title.textContent = message(heading); list.className = "settings-summary";
        for (const [label, value, code = false] of facts) {
            const row = document.createElement("div"), term = document.createElement("dt"), description = document.createElement("dd"), text = document.createElement(code ? "code" : "span");
            term.textContent = message(label); text.textContent = value ?? message("Unavailable");
            description.append(text); row.append(term, description); list.append(row);
        }
        if (heading) group.append(title);
        group.append(list); parent.append(group);
    }
}
