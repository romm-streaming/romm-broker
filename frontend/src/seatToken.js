// Tells a seat token the broker will never accept again from a socket that merely failed to open.

/** Statuses from `api/session/context` that mean the token cannot become valid again (401 unknown token, 409 no session). */
const REJECTED_STATUSES = [401, 403, 404, 409];

/**
 * Asks the broker whether the seat token is still known. A handshake refusal reaches the page as a bare 1006,
 * so this is how it tells a dead token from a network blip. Only an explicit rejection counts: a network
 * error or a 5xx answers false, so the normal reconnect backoff carries on.
 * `fetchFn` is injectable for tests.
 */
export const seatTokenRejected = async (token, fetchFn = fetch) => {
    try {
        const resp = await fetchFn(`api/session/context?token=${encodeURIComponent(token)}`);
        return REJECTED_STATUSES.includes(resp.status);
    } catch (err) {
        return false;
    }
};

/** Whether a close deserves the token probe: the socket never opened and no other rule has already ended the room. */
export const shouldProbeToken = (everOpened, code, sessionEnded) =>
    !everOpened && !sessionEnded && code !== 1008;
