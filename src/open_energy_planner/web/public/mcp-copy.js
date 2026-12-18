/** Copy a non-secret value with a selectable fallback when clipboard access is unavailable. */
import {message} from "./app-language.js";

export function bindCopy(button, value, input, status, label) {
    button.onclick = async () => {
        const text = value();
        if (!text) return;
        status.textContent = "";
        try {
            await navigator.clipboard.writeText(text);
            if (value() !== text) return;
            status.textContent = message("{0} copied to clipboard.", message(label));
        } catch {
            if (value() !== text) return;
            input.value = text;
            input.hidden = false;
            input.focus();
            input.select();
            status.textContent = message("Copy the selected {0}.", message(label));
        }
    };
}
