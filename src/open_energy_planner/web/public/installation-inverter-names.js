/** Edit a display name without changing the configured inverter reference. */

let nextDialog = 0;

/** Present a solar inverter relationship separately from its technical identifier. */
export function inverterConnectionSelect(parent) {
    const label = document.createElement("label");
    const caption = document.createElement("span");
    caption.textContent = "Connected inverter";
    const select = document.createElement("select");
    select.setAttribute("aria-label", caption.textContent);
    select.dataset.inverterConnection = "";
    select.dataset.viewControl = "";
    label.append(caption, select);
    parent.append(label);
    return select;
}

/** Place the stable ID behind its own disclosure for installations that need to inspect it. */
export function inverterIdentityDetails(parent) {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Inverter ID details";
    details.append(summary);
    parent.append(details);
    return details;
}

/** Make an action that can open the same rename flow from any source card. */
export function inverterRenameButton(parent, readName, saveName) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = "Rename inverter";
    button.setAttribute("aria-haspopup", "dialog");
    button.onclick = () => openRenameDialog(button, readName(), saveName);
    parent.append(button);
    return button;
}

/** Keep temporary dialog fields outside the physical settings draft. */
function openRenameDialog(button, currentName, saveName) {
    const dialog = document.createElement("dialog");
    dialog.className = "installation-stage-dialog";
    const title = document.createElement("h3");
    title.id = "rename-inverter-" + (++nextDialog);
    title.textContent = "Rename inverter";
    dialog.setAttribute("aria-labelledby", title.id);
    const label = document.createElement("label");
    label.textContent = "Display name";
    const name = document.createElement("input");
    name.type = "text";
    name.required = true;
    name.maxLength = 100;
    name.value = currentName;
    name.dataset.viewControl = "";
    label.append(name);
    const footer = document.createElement("div");
    footer.className = "installation-stage-footer";
    const apply = action("Apply name", () => {
        if (!name.value.trim()) name.value = "";
        if (!name.reportValidity()) return;
        saveName(name.value.trim());
        dialog.close();
    });
    footer.append(action("Cancel", () => dialog.close()), apply);
    dialog.append(title, label, footer);
    button.closest("form").append(dialog);
    dialog.addEventListener("close", () => {
        dialog.remove();
        button.focus();
    }, {once:true});
    name.addEventListener("keydown", event => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        apply.click();
    });
    dialog.showModal();
}

/** Prevent a popup action from submitting the surrounding Installation form. */
function action(label, run) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = label;
    button.onclick = run;
    return button;
}
