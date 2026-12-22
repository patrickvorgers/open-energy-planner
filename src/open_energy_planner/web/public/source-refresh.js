/** Explicit source reads poll only request progress, never schedule background metadata audits. */
import {message} from "./app-language.js";
export const SOURCE_WAIT_MS = 65000;
const SOURCE_STATUS_MS = 1000;
const refreshProgress = new EventTarget();
let activeRefreshes = 0;

/** Report whether the current page is waiting for Home Assistant source choices. */
export function sourceRefreshPending() {
    return activeRefreshes > 0;
}

/** Notify the shared picker when the page begins or finishes fetching sources. */
export function onSourceRefreshChange(listener) {
    refreshProgress.addEventListener("change", listener);
}

/** Balance each refresh start with one finish and notify only when aggregate pending state changes. */
function changeActiveRefreshes(delta) {
    const wasPending = sourceRefreshPending();
    activeRefreshes += delta;
    if (wasPending !== sourceRefreshPending()) refreshProgress.dispatchEvent(new Event("change"));
}

const nativeEditingEvents = ["focus", "blur"];

function inputControls() {
    return [...document.querySelectorAll("input[data-field], input[data-hour]")];
}

function fieldControls(field) {
    return [...document.querySelectorAll("[data-field]")].filter(control => control.dataset.field === field);
}

function inputIdentity({dataset}) {
    return dataset.field === undefined ? "hour:" + dataset.hour : "field:" + dataset.field;
}

/** Preserve native editing and match repeated inputs only within the same field. */
function restoreInputDraft(previous, focused) {
    for (const input of inputControls()) {
        const saved = previous.get(inputIdentity(input))?.shift();
        if (!saved) continue;
        // An incomplete number and its caret cannot be recovered from .value.
        if (saved.input === focused && input !== focused) input.replaceWith(focused);
        else input.value = saved.value;
    }
}

/** Restore focus without scrolling, falling back to the matching field and position. */
function restoreInputFocus(focused, field, fieldIndex) {
    if (focused?.isConnected) focused.focus({preventScroll: true});
    else if (fieldIndex >= 0) fieldControls(field)[fieldIndex]?.focus({preventScroll: true});
}

function captureDraftInputs(inputs) {
    const previous = new Map();
    for (const input of inputs) {
        const identity = inputIdentity(input);
        if (!previous.has(identity)) previous.set(identity, []);
        previous.get(identity).push({input, value: input.value});
    }
    return previous;
}

function guardNativeEditing(focused) {
    const keepNativeEditing = event => event.stopImmediatePropagation();
    for (const type of nativeEditingEvents) focused.addEventListener(type, keepNativeEditing, true);
    return () => {
        for (const type of nativeEditingEvents) focused.removeEventListener(type, keepNativeEditing, true);
    };
}

/** Rebuild source options while retaining draft input text, invalid values and keyboard focus. */
export function retainInputs(render) {
    const inputs = inputControls(), focused = document.activeElement;
    const previous = captureDraftInputs(inputs);
    const retainsNativeFocus = inputs.includes(focused);
    const field = focused?.dataset.field;
    const fieldIndex = field ? fieldControls(field).indexOf(focused) : -1;
    const releaseNativeEditing = retainsNativeFocus ? guardNativeEditing(focused) : null;
    try {
        render();
        restoreInputDraft(previous, focused);
        restoreInputFocus(focused, field, fieldIndex);
    } finally {
        releaseNativeEditing?.();
    }
}

/** Poll the same explicit refresh until Home Assistant reports its final result. */
async function requestSourceRefresh(api, path, signal) {
    let result = await api(path, {}, signal);
    while (result.pending) {
        await new Promise(resolve => setTimeout(resolve, SOURCE_STATUS_MS));
        signal.throwIfAborted();
        result = await api(path, undefined, signal);
    }
    signal.throwIfAborted();
    return result;
}

/** Request one explicit chooser scope and return complete accepted candidates. */
export async function fetchSourceChoice(api, scope, signal, apply) {
    changeActiveRefreshes(1);
    try {
        const result = await requestSourceRefresh(api, `v1/ha/source-choices/${scope}`, signal);
        if (result.failed || !result.catalogue) throw new Error();
        return await apply(result.catalogue, signal);
    } finally {
        changeActiveRefreshes(-1);
    }
}

/** Wait for one deliberate HA read, retaining the last accepted choices on failure. */
export function sourceRefresh(api, scope, button, status, apply) {
    let busy = false;
    return async () => {
        if (busy) return;
        busy = true; button.disabled = true;
        status.textContent = message("Refreshing Home Assistant sources. Your edits are retained.");
        changeActiveRefreshes(1);
        try {
            const signal = AbortSignal.timeout(SOURCE_WAIT_MS);
            const path = scope ? `v1/ha/source-choices/${scope}` : "v1/ha/catalogue/refresh";
            const result = await requestSourceRefresh(api, path, signal);
            if (result.failed || (scope && !result.catalogue)) throw new Error();
            const catalogue = await apply(result.catalogue, signal) ?? result.catalogue;
            signal.throwIfAborted();
            status.textContent = catalogue?.entities?.length
                ? message("Home Assistant sources refreshed. Your edits are retained.")
                : message("Home Assistant returned no sources. Your edits are retained. Check the integration and configured sources.");
        } catch { status.textContent = message("Home Assistant sources could not be refreshed. Your edits are retained. Check the integration connection and choose Refresh Home Assistant sources to retry."); }
        finally {
            changeActiveRefreshes(-1);
            busy = false;
            button.disabled = false;
        }
    };
}
