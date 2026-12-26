/** Notify page modules that hold an installation token when another view signs out. */
export const BROWSER_SIGN_OUT_EVENT = "oep-browser-session-signed-out";
export const BROWSER_SIGN_IN_EVENT = "oep-browser-session-signed-in";

/** Clear a module's retained credential synchronously, including when a dirty view cancels reload. */
export function onBrowserSignOut(clear) {
    window.addEventListener(BROWSER_SIGN_OUT_EVENT, clear);
}
