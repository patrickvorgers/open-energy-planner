/** Share authenticated appliance requests, bounded reads and safe token-rejection advice. */
import {message} from "./app-language.js";

const READ_TIMEOUT_MILLISECONDS = 30000;

/** Only errors with an acknowledged HTTP outcome may bypass transport recovery advice. */
class SettingsRejected extends Error {}

async function responseFailure(response, body, validationMessages) {
    if (response.status === 401) return new SettingsRejected(message("The installation token was rejected."));
    if (!body || ![400, 409].includes(response.status)) return new Error();
    if (response.status === 400 && validationMessages.length) {
        const text = await response.text();
        if (validationMessages.includes(text)) return new SettingsRejected(message("{0}. Your edits are retained.", message(text)));
    }
    return new SettingsRejected(message("Settings were rejected. Your edits are retained. Refresh before saving and review the selected sources and physical settings."));
}

function requestOptions(method, token, body, signal) {
    return {
        method,
        headers: {Authorization: `Bearer ${token}`, "Content-Type": "application/json"},
        body: body ? JSON.stringify(body) : undefined,
        redirect: "error",
        cache: "no-store",
        signal,
    };
}

function transportFailure(body, signal) {
    return new Error(message(body && !signal
        ? "Save could not be confirmed. Your edits are retained. Settings may already be saved. Reload before retrying."
        : "Home Assistant data could not be read. Check the connection and retry."));
}

/** Read with the current editor token; supplied deadlines and write acknowledgements stay authoritative. */
export function applianceSettingsApi(base, token, validationMessages = []) {
    return async (path, body, signal, method = body ? "POST" : "GET") => {
        signal ??= body ? undefined : AbortSignal.timeout(READ_TIMEOUT_MILLISECONDS);
        try {
            const response = await fetch(base + path, requestOptions(method, token(), body, signal));
            if (!response.ok) throw await responseFailure(response, body, validationMessages);
            const data = await response.json();
            signal?.throwIfAborted();
            return data;
        } catch (error) {
            if (error instanceof SettingsRejected) throw error;
            throw transportFailure(body, signal);
        }
    };
}
