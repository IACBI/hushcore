// Tells when the computer is too slow for the chosen noise suppression. Above LIMIT percent a single
// slow moment uses up the rest of a period, and the voice drops out.
const LIMIT = 80;
const RELAXED = 60;
const AFTER_MS = 3000;

/** Returns `update(load, running, now)`, which is true from 3 s above the limit until 3 s well below it. */
export function createOverloadWatch() {
    let overloaded = false;
    let since = null;
    return (load, running, now) => {
        if (!running || !Number.isFinite(load)) {
            overloaded = false;
            since = null;
            return false;
        }
        const turning = overloaded ? load < RELAXED : load >= LIMIT;
        if (!turning) since = null;
        else if (since === null) since = now;
        else if (now - since >= AFTER_MS) {
            overloaded = !overloaded;
            since = null;
        }
        return overloaded;
    };
}
