/** One save state and floating action pattern for editable configuration pages. */
import {message} from "./app-language.js";
import {confirmAction} from "./confirmation.js";

const MODIFIED_CLICK_KEYS = ["ctrlKey", "metaKey", "shiftKey", "altKey"];

/** Compare each editable control's persisted value, including precise percentage drafts. */
function readForm(form) {
    return [...form.elements]
        .filter(control => ["INPUT", "SELECT", "TEXTAREA"].includes(control.tagName))
        .map(control => [
            control.name || control.id || control.dataset.field || "",
            control.type,
            control.type === "checkbox" ? control.checked : control.dataset.precisePercentage ?? control.value,
        ]);
}

/** Leave modified clicks, downloads and unrelated browsing contexts to the browser. */
export function navigationLink(event, frameTarget) {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0) return null;
    if (MODIFIED_CLICK_KEYS.some(key => event[key])) return null;
    if (link.hasAttribute("download")) return null;
    const allowedTargets = ["", "_self", frameTarget];
    return allowedTargets.includes(link.target) ? link : null;
}

/** Recognize destinations within this app instance, including trusted ingress prefixes. */
export function appNavigationUrl(href, base) {
    const destination = new URL(href);
    if (destination.origin !== base.origin || !destination.pathname.startsWith(base.pathname)) return null;
    return destination;
}

function appDestination(link) {
    const base = new URL(document.querySelector('meta[name="oep-api-base"]').content, location.href);
    const destination = appNavigationUrl(link.href, base);
    if (!destination) return null;
    const localFragment = destination.href.includes("#") && destination.href.split("#")[0] === location.href.split("#")[0];
    return localFragment ? null : destination;
}

/** Let the loaded document guard app navigation without sharing its draft with the workspace shell. */
export function guardNavigation(navigate, content = document, reason = "navigation") {
    return !content.dispatchEvent(new CustomEvent("oep-before-navigation", {cancelable: true, detail: {navigate, reason}}));
}

/** Exempt only the imminent approved reload from native unload protection. */
export function allowUnloadAfterConsent(content = document) {
    content.dispatchEvent(new CustomEvent("oep-allow-unload"));
}

/** Lock the active draft editor while a confirmed sign-out request is pending. */
export function lockSignOutNavigation(content = document) {
    let locked = false;
    content.dispatchEvent(new CustomEvent("oep-lock-for-signout", {
        detail: {onLock: () => { locked = true; }},
    }));
    return locked;
}

/** Restore editor controls when a pending sign-out request fails. */
export function releaseSignOutLock(content = document) {
    content.dispatchEvent(new CustomEvent("oep-release-signout-lock"));
}

/** Ask the draft owner only before a link leaves the loaded app page. */
function guardStandaloneLink(event) {
    const link = navigationLink(event);
    if (!link) return;
    const destination = appDestination(link);
    if (!destination) return;
    const navigate = () => {
        if (!link.isConnected || link.href !== destination.href) return false;
        location.assign(destination.href);
    };
    if (guardNavigation(navigate)) event.preventDefault();
}

export class SaveBar {
    /** Bind persistence state, custom app navigation consent and native browser unload protection. */
    constructor({form, bar, save, discard, status, canSave = () => true, canDiscard = dirty => dirty, read}) {
        this.form = document.getElementById(form);
        this.bar = document.getElementById(bar);
        this.save = document.getElementById(save);
        this.discard = document.getElementById(discard);
        this.status = document.getElementById(status);
        this.canSave = canSave;
        this.canDiscard = canDiscard;
        this.read = read || (() => readForm(this.form));
        this.ready = false;
        this.busy = false;
        this.activity = "";
        this.locked = new Map();
        this.baseline = null;
        this.detail = "";
        this.navigationPending = false;
        this.allowUnload = false;
        this.configureBar();
        this.bindNavigation();
        this.watchForm();
        this.update();
    }

    /** Preserve space for the bar and expose its live persistence status. */
    configureBar() {
        this.bar.classList.add("save-bar");
        document.body.classList.add("has-save-bar");
        new ResizeObserver(() => {
            document.body.style.setProperty("--save-bar-height", `${this.bar.getBoundingClientRect().height}px`);
        }).observe(this.bar);
        this.bar.setAttribute("aria-label", message("Save changes"));
        this.status.setAttribute("role", "status");
        this.status.setAttribute("aria-live", "polite");
        this.discard.textContent = message("Discard changes");
    }

    /** Keep native unload protection separate from app navigation consent. */
    bindNavigation() {
        window.addEventListener("beforeunload", event => {
            if (this.allowUnload) { this.allowUnload = false; return; }
            if (this.busy || this.dirty) { event.preventDefault(); event.returnValue = ""; }
        });
        document.addEventListener("oep-before-navigation", event => {
            if (!this.busy && !this.dirty) return;
            event.preventDefault();
            this.leave(event.detail.navigate);
        });
        document.addEventListener("oep-allow-unload", () => {
            this.allowUnload = true;
            setTimeout(() => { this.allowUnload = false; }, 0);
        });
        document.addEventListener("oep-lock-for-signout", event => {
            if (this.busy) return;
            this.begin(message("Signing out…"));
            event.detail?.onLock?.();
        });
        document.addEventListener("oep-release-signout-lock", () => {
            if (this.busy) this.end();
        });
        document.addEventListener("click", event => guardStandaloneLink(event));
    }

    /** Clear obsolete status detail when this form changes and report native validation failures. */
    watchForm() {
        const edit = event => {
            if (event.target.form !== this.form) return;
            this.detail = "";
            this.update();
        };
        document.addEventListener("input", edit);
        document.addEventListener("change", edit);
        this.form.addEventListener("invalid", () => {
            this.detail = message("Complete the highlighted fields."); this.update();
        }, true);
    }
    /** Compare the current draft with confirmed persistence, only after loading. */
    get dirty() { return this.ready && JSON.stringify(this.read()) !== this.baseline; }
    /** Ask once for a stable draft. Consent permits only the immediate app navigation, never a later browser unload. */
    async leave(navigate) {
        if (this.busy) { this.update(message("Wait for the current save or refresh to finish before leaving this page.")); return; }
        if (this.navigationPending) return;
        this.navigationPending = true;
        const draft = JSON.stringify(this.read());
        try {
            const accepted = await confirmAction({title: "Leave without saving?", message: "Your unsaved changes on this page will be discarded. Saved settings will stay unchanged.", confirmLabel: "Discard and leave"});
            if (!accepted) return;
            if (this.busy || JSON.stringify(this.read()) !== draft) { this.update(message("Settings changed while confirmation was open. Review your changes before leaving.")); return; }
            this.allowUnload = true;
            try { if (navigate() === false) this.allowUnload = false; }
            catch (error) { this.allowUnload = false; throw error; }
            finally { setTimeout(() => { this.allowUnload = false; }, 0); }
        } finally { this.navigationPending = false; }
    }
    /** Capture confirmed values from the form or a partial save. False leaves a null baseline. */
    loaded(saved = true, confirmedValues) {
        this.ready = true;
        this.baseline = saved ? JSON.stringify(confirmedValues ?? this.read()) : null;
        this.detail = "";
        if (this.busy) this.lock();
        this.update();
    }
    /** Render state and failure detail without changing the persistence baseline. */
    update(detail) {
        if (detail !== undefined) this.detail = message(detail);
        const [state, text] = this.presentation();
        this.bar.dataset.saveState = state;
        this.status.textContent = [message(text), this.detail].filter(Boolean).join(" ");
        this.save.disabled = state !== "dirty" || !this.canSave();
        this.discard.disabled = !this.ready || this.busy || !this.canDiscard(state === "dirty");
    }
    /** Decide the bar state once, with busy work taking precedence over draft changes. */
    presentation() {
        if (this.busy) return ["saving", this.activity];
        if (!this.ready) return ["loading", "Load settings to edit."];
        return this.dirty ? ["dirty", "Unsaved changes."] : ["saved", "All changes saved."];
    }
    /** Remember each control's disabled state once, including controls rebuilt by a reload. */
    lock() {
        for (const control of this.form.elements) {
            if (!this.locked.has(control)) this.locked.set(control, control.disabled);
            control.disabled = true;
        }
    }
    /** Lock editing for a write/reload. Every begin must be paired with end in finally. */
    begin(activity = "Saving changes…") {
        this.busy = true;
        this.activity = message(activity);
        this.detail = "";
        this.locked.clear();
        this.lock();
        this.update();
    }
    /** Restore captured disabled states, overriding interim disabled edits, then recompute action availability. */
    end() {
        for (const [control, disabled] of this.locked) if (control.isConnected) control.disabled = disabled;
        this.busy = false;
        this.update();
    }
    /** Ignore busy refreshes. Refuse dirty drafts unless discard is explicit. Keep failures by the actions. */
    async refresh(load, {discard = false} = {}) {
        if (this.busy) return;
        if (this.dirty && !discard) { this.update(message("Save or discard your changes before reloading settings.")); return; }
        this.begin(discard ? message("Discarding changes…") : message("Refreshing settings…"));
        try { await load(); } catch (error) { this.update(message(error.message)); }
        finally { this.end(); }
    }
}
