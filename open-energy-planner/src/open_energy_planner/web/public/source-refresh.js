/** Explicit source reads poll only request progress, never schedule background metadata audits. */
const SOURCE_WAIT_MS = 65000;
const SOURCE_STATUS_MS = 1000;

const nativeEditingEvents = ["focus", "blur"];

function inputControls() {
    return [...document.querySelectorAll("input[data-field], input[data-hour]")];
}

function fieldControls(field) {
    return [...document.querySelectorAll("[data-field]")].filter(control => control.dataset.field === field);
}

/** Restore draft values by position and retain the focused input for native editing. */
function restoreInputDraft(values, focused, focusIndex) {
    const replacement = inputControls();
    // Keep the native input itself: incomplete numbers and their caret cannot be read through .value.
    const focusedReplacement = replacement[focusIndex];
    if (focusedReplacement && focusedReplacement !== focused) focusedReplacement.replaceWith(focused);
    replacement.forEach((input, index) => {
        if (index < values.length && index !== focusIndex) input.value = values[index];
    });
}

/** Restore focus without scrolling, falling back to the matching field and position. */
function restoreInputFocus(focused, field, fieldIndex) {
    if (focused?.isConnected) focused.focus({preventScroll: true});
    else if (fieldIndex >= 0) fieldControls(field)[fieldIndex]?.focus({preventScroll: true});
}

/** Rebuild source options while retaining draft input text, invalid values and keyboard focus. */
export function retainInputs(render) {
    const previous = inputControls();
    const values = previous.map(input => input.value);
    const focused = document.activeElement;
    const focusIndex = previous.indexOf(focused);
    const field = focused?.dataset.field;
    const fieldIndex = field ? fieldControls(field).indexOf(focused) : -1;
    const keepNativeEditing = event => event.stopImmediatePropagation();
    if (focusIndex >= 0) for (const type of nativeEditingEvents) focused.addEventListener(type, keepNativeEditing, true);
    try {
        render();
        restoreInputDraft(values, focused, focusIndex);
        restoreInputFocus(focused, field, fieldIndex);
    } finally {
        if (focusIndex >= 0) for (const type of nativeEditingEvents) focused.removeEventListener(type, keepNativeEditing, true);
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

/** Wait for one deliberate HA read, retaining the last accepted choices on failure. */
export function sourceRefresh(api, scope, button, status, apply) {
    let busy = false;
    return async () => {
        if (busy) return;
        busy = true; button.disabled = true;
        status.textContent = "Refreshing Home Assistant sources. Your edits are retained.";
        try {
            const signal = AbortSignal.timeout(SOURCE_WAIT_MS);
            const path = scope ? `v1/ha/source-choices/${scope}` : "v1/ha/catalogue/refresh";
            const result = await requestSourceRefresh(api, path, signal);
            if (result.failed || (scope && !result.catalogue)) throw new Error();
            const catalogue = await apply(result.catalogue, signal) ?? result.catalogue;
            signal.throwIfAborted();
            status.textContent = catalogue?.entities?.length
                ? "Home Assistant sources refreshed. Your edits are retained."
                : "Home Assistant returned no sources. Your edits are retained. Check the integration and configured sources.";
        } catch { status.textContent = "Home Assistant sources could not be refreshed. Your edits are retained. Check the integration connection and choose Refresh Home Assistant sources to retry."; }
        finally { busy = false; button.disabled = false; }
    };
}
