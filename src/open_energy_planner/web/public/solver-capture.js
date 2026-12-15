/** Manage the administrator's one local recording without changing planning settings. */
import {when} from "./display.js";

const get = id => document.getElementById(id);
const STATUS_POLL_MS = 5000;
const REQUEST_TIMEOUT_MS = 5000;
const DOWNLOAD_URL_LIFETIME_MS = 5000;
const SCHEDULED_LABELS = {
 failure: "Scheduled: Waiting for the next failed calculation",
 next: "Scheduled: Waiting for the next calculation",
};

/** Request the app-owned same-origin capture API under the current ingress session. */
async function requestCapture(base, suffix = "", options = {}) {
 const response = await fetch(base + "v1/solver-capture" + suffix, {
  ...options, redirect: "error", cache: "no-store", mode: "same-origin",
  signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
 });
 if ([401, 403].includes(response.status)) return null;
 if (!response.ok) throw new Error();
 return response;
}

/** Require a JSON request for an explicit recording or download operation. */
function jsonRequest(method, payload) {
 return {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)};
}

/** Download only the bytes explicitly requested in the review dialog. */
function saveFile(file) {
 const url = URL.createObjectURL(file);
 const link = document.createElement("a");
 link.href = url;
 link.download = "solver-failure.json";
 link.click();
 setTimeout(() => URL.revokeObjectURL(url), DOWNLOAD_URL_LIFETIME_MS);
}

/** Explain the latest observed state without inferring a solver outcome. */
function statusLabel(state) {
 if (state.pending) return SCHEDULED_LABELS[state.pending];
 if (state.capture_id) return "Capture ready to download";
 return state.status === "unavailable" ? "Solver capture unavailable" : "No solver capture recorded";
}

/** State whether the worker is waiting or when a local capture was stored. */
function statusDescription(state, recordedAt) {
 if (state.pending) return "OEP will save one recording automatically and store it on this installation.";
 return recordedAt ? `${when(recordedAt)}: Stored on this installation` : "";
}

/** Close modal dialogs with their explicit cancel button or native Escape behavior. */
function bindDismiss(dialog) {
 dialog.querySelector("[data-solver-close]").addEventListener("click", () => dialog.close());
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
 const controls = [record, cancel, review, view, download, form.querySelector('button[type="submit"]')];
 let state = null, calculation = null, reviewedId = null, busy = false, poll;

 /** Prefer the actual start time once history has linked the local file. */
 function captureTime() {
  return calculation?.started_at ?? state.recorded_at;
 }

 /** Keep button state and feedback in sync with the latest authorized status. */
 function render() {
  panel.hidden = !state;
  if (!state) return;
  const pending = Boolean(state.pending);
  status.textContent = statusLabel(state);
  description.textContent = statusDescription(state, captureTime());
  record.hidden = pending;
  cancel.hidden = !pending;
  review.hidden = pending || !state.capture_id;
  view.hidden = review.hidden || !calculation;
  controls.forEach(control => {control.disabled = busy;});
 }

 /** Expose fixed recovery text without forwarding any server response body. */
 function message(text) {
  feedback.hidden = !text;
  feedback.textContent = text;
 }

 /** Check for completion periodically while a recording is pending. */
 function schedulePoll() {
  clearTimeout(poll);
  if (state?.pending) poll = setTimeout(refresh, STATUS_POLL_MS);
 }

 /** Read one authorized state and refresh history only after a new capture arrives. */
 async function readState(options) {
  const response = await requestCapture(base, "", options);
  const next = response ? await response.json() : null;
  const previous = state;
  state = next;
  onChange(next?.capture_id ?? null);
  if (previous && next?.capture_id && previous.capture_id !== next.capture_id) onRecorded(next.capture_id);
 }

 /** Serialize operations locally so a late poll cannot replace a confirmed write. */
 async function run(action, failure) {
  if (busy) return;
  busy = true;
  render();
  message("");
  try {
   await action();
  } catch {
   message(failure);
  } finally {
   busy = false;
   schedulePoll();
   render();
  }
 }

 /** Refresh status without automatically opening dialogs or moving focus. */
 function refresh() {
  return run(() => readState(), "Solver capture status could not be refreshed. Try Refresh.");
 }

 /** Change the one-shot request and return focus to the available control. */
 async function update(mode) {
  recordDialog.close();
  await run(
   () => readState(jsonRequest("PUT", {mode})),
   "Solver capture could not be changed. Refresh its status and try again.",
  );
  if (state) (state.pending ? cancel : record).focus();
 }

 /** Open the exact file reviewed by the user, never a later replacement. */
 async function downloadReviewedFile() {
  downloadDialog.close();
  await run(async () => {
   const response = await requestCapture(base, "/download", jsonRequest("POST", {capture_id: reviewedId}));
   if (!response) throw new Error();
   saveFile(await response.blob());
  }, "The reviewed capture could not be downloaded. Refresh and review the current capture.");
  review.focus();
 }

 record.addEventListener("click", () => {form.reset(); recordDialog.showModal();});
 cancel.addEventListener("click", () => update("cancel"));
 form.addEventListener("submit", event => {
  event.preventDefault();
  update(new FormData(form).get("mode"));
 });
 bindDismiss(recordDialog);
 bindDismiss(downloadDialog);
 view.addEventListener("click", () => onView(calculation));
 review.addEventListener("click", () => {
  reviewedId = state.capture_id;
  get("solver-download-time").textContent = when(captureTime());
  downloadDialog.showModal();
 });
 download.addEventListener("click", downloadReviewedFile);
 window.addEventListener("pagehide", () => clearTimeout(poll));
 return {
  refresh,
  match(rows) {
   const identity = state?.capture_id;
   calculation = identity ? rows.find(row => row.capture_id === identity) : null;
   render();
  },
 };
}
