/** Manage the administrator's one local recording without changing planning settings. */
import {when} from "./display.js";
import {message} from "./app-language.js";

const get = id => document.getElementById(id);
const STATUS_POLL_MS = 5000;
const REQUEST_TIMEOUT_MS = 5000;
const DOWNLOAD_TIMEOUT_MS = 60000;
const DOWNLOAD_URL_LIFETIME_MS = 5000;
const SCHEDULED_LABELS = {
 failure: message("Scheduled: Waiting for the next failed calculation"),
 next: message("Scheduled: Waiting for the next calculation"),
};

/** Request the app-owned same-origin capture API under the current ingress session. */
function requestCapture(base, suffix, options, timeout = REQUEST_TIMEOUT_MS) {
 return fetch(base + "v1/solver-capture" + suffix, {
  ...options, redirect: "error", cache: "no-store", mode: "same-origin",
  signal: AbortSignal.timeout(timeout),
 });
}

/** Require complete file evidence before enabling review or download. */
function validFileIdentity({capture_id, sha256, recorded_at}) {
 if (![capture_id, sha256, recorded_at].every(value => typeof value === "string")) return false;
 return /^(?:[a-f0-9]{32}|[a-f0-9]{64})$/.test(capture_id)
  && /^[a-f0-9]{64}$/.test(sha256)
  && Number.isFinite(Date.parse(recorded_at));
}

/** Lock controls if the server does not supply a complete capture state. */
function validatedStatus(state) {
 if (![null, "next", "failure"].includes(state?.pending)) throw new Error();
 const {status, capture_id, sha256, recorded_at} = state;
 if (status === "available") {
  if (validFileIdentity(state)) return state;
 } else if (["not_captured", "unavailable"].includes(status)
   && [capture_id, sha256, recorded_at].every(value => value === null)) {
  return state;
 }
 throw new Error();
}

/** Require a JSON request for an explicit recording or download operation. */
function jsonRequest(method, payload) {
 return {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)};
}

/** Name the reviewed bytes using their recorded UTC time through HA ingress. */
function saveFile(file, recordedAt) {
 const [date, time] = new Date(recordedAt).toISOString().slice(0, 19).split("T");
 const url = URL.createObjectURL(file);
 const link = document.createElement("a");
 link.href = url;
 link.download = `solver-capture-${date}_${time.replaceAll(":", "-")}Z.json`;
 link.click();
 setTimeout(() => URL.revokeObjectURL(url), DOWNLOAD_URL_LIFETIME_MS);
}

/** Explain the latest observed state without inferring a solver outcome. */
function statusLabel(state) {
 if (state.pending) return SCHEDULED_LABELS[state.pending];
 if (state.capture_id) return message("Capture ready to download");
 return message(state.status === "unavailable" ? "Solver capture unavailable" : "No solver capture recorded");
}

/** State whether the worker is waiting or when a local capture was stored. */
function statusDescription(state, recordedAt) {
 if (state.pending) return message("OEP will save one recording automatically and store it on this installation.");
 return recordedAt ? message("{0}: Stored on this installation", when(recordedAt)) : "";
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
 let state = null, calculation = null, reviewed = null, active = null, statusFailed = false, poll;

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
  controls.forEach(control => {control.disabled = Boolean(active);});
 }

 /** Expose fixed recovery text without forwarding any server response body. */
 function showFeedback(text) {
  feedback.hidden = !text;
  feedback.textContent = text;
 }

 /** Check for completion periodically while a recording is pending. */
 function schedulePoll() {
  clearTimeout(poll);
  if (state?.pending) poll = setTimeout(refresh, STATUS_POLL_MS);
 }

 /** Refresh the chart identity and close privileged dialogs when status is lost. */
 function setState(next) {
  const previous = state;
  state = next;
  if (!next) {
   recordDialog.close();
   downloadDialog.close();
   reviewed = null;
  }
  onChange(next?.capture_id ?? null);
  if (next?.capture_id && previous?.capture_id !== next.capture_id) onRecorded(next.capture_id);
 }

 /** Read one complete status under current authorization and clear stale evidence on failure. */
 async function readState(options) {
  try {
   statusFailed = false;
   const response = await requestCapture(base, "", options);
   if ([401, 403].includes(response.status)) {
    setState(null);
    return;
   }
   if (!response.ok) throw new Error();
   setState(validatedStatus(await response.json()));
  } catch (error) {
   statusFailed = true;
   setState(null);
   throw error;
  }
 }

 /** Serialize operations locally so a late poll cannot replace a confirmed write. */
 function run(action, failure) {
  if (active) return active;
  active = Promise.resolve().then(action).catch(() => showFeedback(message(failure))).finally(() => {
   active = null;
   schedulePoll();
   render();
  });
  render();
  showFeedback("");
  return active;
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
   const {recorded_at, ...identity} = reviewed;
   const response = await requestCapture(base, "/download", jsonRequest("POST", identity), DOWNLOAD_TIMEOUT_MS);
   if ([401, 403].includes(response.status)) setState(null);
   if (response.status === 404) {
    await readState();
    showFeedback(message("The reviewed capture is no longer available. Review the current capture."));
    return;
   }
   if (!response.ok) throw new Error();
   saveFile(await response.blob(), recorded_at);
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
  const {capture_id, sha256, recorded_at} = state;
  reviewed = {capture_id, sha256, recorded_at};
  get("solver-download-time").textContent = when(captureTime());
  downloadDialog.showModal();
 });
 download.addEventListener("click", downloadReviewedFile);
 window.addEventListener("focus", () => {if (state) refresh();});
 window.addEventListener("pagehide", () => clearTimeout(poll));
 return {
  refresh,
  statusReadFailed() {
   return statusFailed;
  },
  match(rows) {
   const identity = state?.capture_id;
   calculation = identity ? rows.find(row => row.capture_id === identity) : null;
   render();
  },
 };
}
