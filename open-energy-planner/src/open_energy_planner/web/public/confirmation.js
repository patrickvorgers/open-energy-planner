/** Show one app-owned confirmation using native modal focus and keyboard behavior. */
import {message as translate} from "./app-language.js";

let pending = false;

/** Exclude detached, hidden and disabled controls from focus restoration. */
function visibleFocusTarget(element) {
    return element && element !== document.body && element.isConnected && !element.disabled && element.getClientRects().length > 0;
}

/** Wrap keyboard focus between the cancel and confirm buttons. */
function wrapConfirmationFocus(event) {
    if (event.key !== "Tab") return;
    const [cancel, confirm] = event.currentTarget.querySelectorAll("button");
    const origin = event.shiftKey ? cancel : confirm;
    if (document.activeElement !== origin) return;
    event.preventDefault();
    const destination = event.shiftKey ? confirm : cancel;
    destination.focus();
}

/** Cancel a click on the native backdrop outside the dialog bounds. */
function dismissConfirmationBackdrop(event) {
    const dialog = event.currentTarget;
    if (event.target !== dialog) return;
    const bounds = dialog.getBoundingClientRect();
    const outsideHorizontally = event.clientX < bounds.left || event.clientX > bounds.right;
    const outsideVertically = event.clientY < bounds.top || event.clientY > bounds.bottom;
    if (outsideHorizontally || outsideVertically) dialog.close("cancel");
}

/** Build the native dialog and bind its keyboard and backdrop dismissals. */
function createConfirmationDialog({title, message, confirmLabel, destructive}) {
    const dialog = document.createElement("dialog");
    dialog.className = "confirmation-dialog";
    dialog.setAttribute("role", "alertdialog");
    dialog.setAttribute("aria-labelledby", "confirmation-title");
    dialog.setAttribute("aria-describedby", "confirmation-message");
    dialog.innerHTML = '<form method="dialog"><h2 id="confirmation-title"></h2><p id="confirmation-message"></p><footer class="confirmation-actions"><button type="submit" value="cancel" class="secondary" autofocus>Cancel</button><button type="submit" value="confirm" class="confirmation-accept"></button></footer></form>';
    dialog.querySelector("h2").textContent = translate(title);
    dialog.querySelector("p").textContent = translate(message);
    const accept = dialog.querySelector(".confirmation-accept");
    accept.textContent = translate(confirmLabel);
    accept.classList.toggle("danger", destructive);
    dialog.querySelector('[value="cancel"]').textContent = translate("Cancel");
    dialog.addEventListener("keydown", wrapConfirmationFocus);
    dialog.addEventListener("click", dismissConfirmationBackdrop);
    return dialog;
}

/** Restore focus to its opener or the visible content heading. */
function restoreConfirmationFocus(opener) {
    const heading = document.querySelector("main h1");
    const target = visibleFocusTarget(opener) ? opener : heading;
    if (visibleFocusTarget(target)) {
        if (target === heading) heading.setAttribute("tabindex", "-1");
        target.focus({preventScroll: true});
    }
}

/** Return explicit consent only. Concurrent requests and every dismissal cancel safely. */
export async function confirmAction({title, message, confirmLabel, destructive = true, returnFocus = document.activeElement}) {
    if (pending) return false;
    pending = true;
    const opener = returnFocus;
    const dialog = createConfirmationDialog({title, message, confirmLabel, destructive});
    document.body.append(dialog);
    try {
        return await new Promise(resolve => {
            dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), {once: true});
            dialog.showModal();
        });
    } finally {
        const focused = document.activeElement;
        const preserveFocus = focused !== opener && !dialog.contains(focused) && visibleFocusTarget(focused);
        dialog.remove();
        pending = false;
        if (!preserveFocus) restoreConfirmationFocus(opener);
    }
}
