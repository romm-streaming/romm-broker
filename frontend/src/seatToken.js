// Tells a seat token the broker will never accept again from a socket that merely failed to open.

/** A hung probe would stall reconnecting: past this the attempt counts as a network error. */
const PROBE_TIMEOUT_MS = 5000;
/** Statuses from `api/session/context` that mean the token cannot become valid again (401 unknown token, 409 no session). */
const REJECTED_STATUSES = [401, 409];

/**
 * Asks the broker whether the seat token is still known; only a 401 or 409 counts as rejected.
 * Network errors, timeouts, 5xx and proxy 403/404 answer false so the normal backoff carries on.
 * `fetchFn` is injectable for tests.
 */
export const seatTokenRejected = async (token, fetchFn = fetch) => {
    try {
        const resp = await fetchFn(`api/session/context?token=${encodeURIComponent(token)}`, {
            signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
        });
        return REJECTED_STATUSES.includes(resp.status);
    } catch (err) {
        // Deliberate fallback (also hit where AbortSignal.timeout is missing): keep the old backoff.
        console.warn('[WS] seat token probe failed', err);
        return false;
    }
};
