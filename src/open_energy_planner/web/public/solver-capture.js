/** Manage the administrator's one local recording without changing planning settings. */
import {when} from "./display.js";

const get = id => document.getElementById(id);
const STATUS_POLL_MS = 5000;
const REQUEST_TIMEOUT_MS = 5000;

/** Request only the app-owned same-origin capture API under the current ingress session. */
async function requestCapture(base, suffix = "", method = "GET", body) {
 const response = await fetch(base + "v1/solver-capture" + suffix, {
  method, redirect: "error", cache: "no-store", mode: "same-origin",
  signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  ...(body && {headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}),
 });
 if (response.status === 403 || response.status === 401) return null;
 if (!response.ok) throw new Error();
 return suffix ? response.blob() : response.json();
}

/** Download only the bytes explicitly requested in the review dialog. */
function saveFile(file) {
 const url = URL.createObjectURL(file);
 const link = document.createElement("a");
 link.href = url;
 link.download = "solver-failure.json";
 link.click();
 setTimeout(() => URL.revokeObjectURL(url), STATUS_POLL_MS);
}

/** Keep capture scheduling independent of the currently inspected calculation. */
export function bindSolverCapture(base, {onChange, onRecorded, onView}) {
 const panel = get("solver-capture");
 const record = get("solver-capture-record"), cancel = get("solver-capture-cancel");
 const view = get("solver-capture-view"), review = get("solver-capture-review");
 const recordDialog = get("solver-record-dialog"), downloadDialog = get("solver-download-dialog");
 const form = get("solver-record-form"), download = get("solver-download-file");
 const status = get("solver-capture-status"), description = get("solver-capture-description");
 const feedback = get("solver-capture-feedback");
 let state = null, calculation = null, reviewedId = null, busy = false, poll, authorized = false;

 /** Keep button state and feedback in sync with the latest authorized status. */
 function render() {
  panel.hidden = !authorized;
  if (!authorized) return;
  const pending = state?.pending;
  const saved = state?.capture_id;
  status.textContent = pending
   ? (pending === "failure" ? "Scheduled: Waiting for the next failed calculation" : "Scheduled: Waiting for the next calculation")
   : (saved ? "Capture ready to download" : (state?.status === "unavailable" ? "Solver capture unavailable" : "No solver capture recorded"));
  description.textContent = pending
   ? "OEP will save one recording automatically and store it on this installation."
   : (saved ? `${when(calculation?.started_at || state.recorded_at)}: Stored on this installation` : "");
  record.hidden = Boolean(pending);
  cancel.hidden = !pending;
  review.hidden = Boolean(pending) || !saved;
  view.hidden = review.hidden || !calculation;
  for (const control of [record, cancel, review, view, download, form.querySelector('button[type="submit"]')]) {
   control.disabled = busy;
  }
 }

 /** Expose fixed recovery text without forwarding any server response body. */
 function message(text) {
  feedback.hidden = !text;
  feedback.textContent = text;
 }

 /** Preview one confirmed state and only poll while a recording is pending. */
 function apply(next) {
  const recorded = state?.pending && next?.capture_id && state.capture_id !== next.capture_id;
  state = next;
  authorized = Boolean(next);
  render();
  onChange(next?.capture_id ?? null);
  clearTimeout(poll);
  if (next?.pending) poll = setTimeout(refresh, STATUS_POLL_MS);
  if (recorded) onRecorded();
 }

 /** Read current status without overwriting an in-flight scheduling operation. */
 async function refresh() {
  if (busy) return;
  busy = true;
  try {
   apply(await requestCapture(base));
  } catch {
   if (authorized) message("Solver capture status could not be refreshed. Try Refresh.");
   if (state?.pending) poll = setTimeout(refresh, STATUS_POLL_MS);
  } finally {
   busy = false;
   render();
  }
 }

 /** Submit one explicit scheduling change and read back its confirmed status. */
 async function update(mode) {
  if (busy) return;
  busy = true;
  render();
  message("");
  recordDialog.close();
  try {
   apply(await requestCapture(base, "", "PUT", {mode}));

  } catch {
   message("Solver capture could not be changed. Refresh its status and try again.");
  } finally {
   busy = false;
   render();
   if (authorized) (state?.pending ? cancel : record).focus();
  }
 }

 record.addEventListener("click", () => {form.reset(); recordDialog.showModal();});
 cancel.addEventListener("click", () => update("cancel"));
 form.addEventListener("submit", event => {
  event.preventDefault();
  update(new FormData(form).get("mode"));
 });
 for (const dialog of [recordDialog, downloadDialog]) {
  dialog.querySelector("[data-solver-close]").addEventListener("click", () => dialog.close());
 }
 view.addEventListener("click", () => {if (calculation) onView(calculation);});
 review.addEventListener("click", () => {
  reviewedId = state.capture_id;
  get("solver-download-time").textContent = when(calculation?.started_at || state.recorded_at);
  downloadDialog.showModal();
 });
 download.addEventListener("click", async () => {
  if (busy) return;
  busy = true;
  render();
  message("");
  try {
   const file = await requestCapture(base, "/download", "POST", {capture_id: reviewedId});
   if (!file) throw new Error();
   saveFile(file);
   downloadDialog.close();
  } catch {
   downloadDialog.close();
   message("The reviewed capture could not be downloaded. Refresh and review the current capture.");
  } finally {
   busy = false;
   render();
   review.focus();
  }
 });
 window.addEventListener("pagehide", () => clearTimeout(poll));
 return {
  refresh,
  match(rows) {
   calculation = state?.capture_id ? rows.find(row => row.capture_id === state.capture_id) : null;
   render();
  },
 };
}
