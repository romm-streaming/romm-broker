// Maps the broker's `game_swap` message and the context `phase` to the swap overlay, and guards context fetches with a counter.

/**
 * Works out the overlay for one `game_swap` message; `saving` carries the outgoing game, so it gets no name.
 * `failed` with `game_running` true is `oldGameKept` (overlay hidden); with it false the overlay shows the error.
 */
export const swapViewForMessage = (msg) => {
    if (!msg || typeof msg !== 'object') return null;
    const romName = typeof msg.rom_name === 'string' && msg.rom_name ? msg.rom_name : null;
    switch (msg.phase) {
        case 'saving':
            return { state: 'switching', romName: null, oldGameKept: false };
        case 'launching':
            return { state: 'switching', romName, oldGameKept: false };
        case 'ready':
            return { state: 'hidden', romName, oldGameKept: false };
        case 'failed':
            return msg.game_running === true
                ? { state: 'hidden', romName, oldGameKept: true }
                : { state: 'failed', romName, oldGameKept: false };
        default:
            return null;
    }
};

/**
 * The view for the context route's `phase`. A live `failed` view is never replaced by `switching`:
 * the context has no failed flag, so it would only report `swapping`.
 */
export const swapViewForPhase = (phase, currentState) => {
    if (phase === 'playing') return { state: 'hidden', romName: null, oldGameKept: false };
    if (phase === 'swapping' && currentState !== 'failed') {
        return { state: 'switching', romName: null, oldGameKept: false };
    }
    return null;
};

/** Applies a view to the overlay element's classes and text. `t` is the translator. */
export const renderSwapView = (els, view, t) => {
    const { overlay, title, detail } = els;
    overlay.classList.toggle('hidden', view.state === 'hidden');
    overlay.classList.toggle('failed', view.state === 'failed');
    overlay.setAttribute('aria-hidden', String(view.state === 'hidden'));
    if (view.state === 'hidden') return;
    const key = view.state === 'failed' ? 'gameSwap.failed' : 'gameSwap.switching';
    title.textContent = t(`${key}Title`);
    // textContent keeps a game name from being read as markup.
    detail.textContent = view.romName
        ? t(`${key}Named`, { name: view.romName })
        : t(`${key}Message`);
};

/**
 * Tells a context fetch whether a newer swap frame or fetch has superseded it.
 * `begin()` starts a fetch and returns its id; `invalidate()` supersedes any fetch in flight.
 */
export const createSwapGeneration = () => {
    let current = 0;
    return {
        begin: () => ++current,
        invalidate: () => { current += 1; },
        isCurrent: (id) => id === current,
    };
};
