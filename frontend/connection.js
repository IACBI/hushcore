/* Everything that talks to the backend: REST for loading and engine control, a WebSocket for
   live metrics and for setting changes. */

const API_KEY = window.HUSHCORE_API_KEY || '';
const WS_URL = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws`;
const AUTH_FAILED_CODE = 4001;
// The backend also refuses a key that arrives too late, which a stalled browser tab can cause.
const AUTH_ATTEMPTS = 3;
const RETRY_MIN_MS = 1000;
const RETRY_MAX_MS = 10000;
// Changing a device restarts the engine before the backend answers.
const REPLY_TIMEOUT_MS = 30000;

let socket = null;
// Set between the backend's auth_ok and the socket closing. Otherwise settings go over REST.
let ready = false;
let retryDelay = RETRY_MIN_MS;
let refusals = 0;
let handlers = { onMetrics() {}, onState() {} };

let nextId = 1;
const replies = new Map(); // id -> { resolve, reject, timer }
const inFlight = new Set(); // every setting write that has not been answered yet

export class ApiError extends Error {
    constructor(message, status) {
        super(message);
        this.name = 'ApiError';
        this.status = status;
    }
}

/** REST call. Throws ApiError with the backend's own explanation. */
export async function api(path, { method = 'GET', body } = {}) {
    const headers = { 'X-API-Key': API_KEY };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    let res;
    try {
        res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    } catch {
        throw new ApiError('HushCore is not responding.', 0);
    }
    const text = await res.text();
    let data = null;
    if (text) {
        try {
            data = JSON.parse(text);
        } catch {
            data = text;
        }
    }
    if (res.status === 401) throw new ApiError('HushCore was restarted. Reload this page.', 401);
    if (!res.ok) {
        const detail = data && typeof data === 'object' ? data.detail : data;
        throw new ApiError(typeof detail === 'string' && detail ? detail : `HTTP ${res.status}`, res.status);
    }
    return data;
}

/** Sends one setting. Resolves to `{ warning }` once the backend applied it, rejects if it did not. */
export function sendSetting(key, value) {
    const write = ready
        ? sendOverSocket(key, value)
        : api('/api/settings', { method: 'POST', body: { key, value } });
    inFlight.add(write);
    const done = () => inFlight.delete(write);
    write.then(done, done);
    return write;
}

/** Resolves when every setting sent so far has been answered. */
export async function settingsSettled() {
    await Promise.allSettled([...inFlight]);
}

function sendOverSocket(key, value) {
    return new Promise((resolve, reject) => {
        const id = nextId++;
        const timer = setTimeout(() => {
            replies.delete(id);
            reject(new ApiError('HushCore did not answer in time.', 0));
        }, REPLY_TIMEOUT_MS);
        replies.set(id, { resolve, reject, timer });
        socket.send(JSON.stringify({ action: 'update_setting', id, key, value }));
    });
}

function onReply(msg) {
    const waiting = replies.get(msg.id);
    if (!waiting) return;
    replies.delete(msg.id);
    clearTimeout(waiting.timer);
    if (msg.ok) waiting.resolve({ warning: msg.warning });
    else waiting.reject(new ApiError(msg.error || 'The setting was rejected.', 400));
}

/** Opens the WebSocket and keeps it open. `onState` receives 'connected', 'retrying' or 'refused'. */
export function connect(callbacks) {
    handlers = callbacks;
    open();
}

function open() {
    const ws = new WebSocket(WS_URL);
    socket = ws;

    // The key goes in the first message, not in the URL, so it stays out of logs and history.
    ws.onopen = () => ws.send(JSON.stringify({ action: 'auth', token: API_KEY }));

    ws.onmessage = (event) => {
        let msg;
        try {
            msg = JSON.parse(event.data);
        } catch {
            return;
        }
        if (!ready) {
            if (msg.action === 'auth_ok') {
                ready = true;
                retryDelay = RETRY_MIN_MS;
                refusals = 0;
                handlers.onState('connected');
            }
        } else if (msg.action === 'setting_result') {
            onReply(msg);
        } else {
            handlers.onMetrics(msg);
        }
    };

    ws.onclose = (event) => {
        ready = false;
        for (const { reject, timer } of replies.values()) {
            clearTimeout(timer);
            reject(new ApiError('The connection to HushCore was lost.', 0));
        }
        replies.clear();
        if (event.code === AUTH_FAILED_CODE && ++refusals >= AUTH_ATTEMPTS) {
            // The key changes with every start of the backend and arrives with the page.
            handlers.onState('refused');
            return;
        }
        handlers.onState('retrying');
        setTimeout(open, retryDelay);
        retryDelay = Math.min(retryDelay * 2, RETRY_MAX_MS);
    };
}
