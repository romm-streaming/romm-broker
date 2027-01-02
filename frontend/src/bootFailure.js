// Maps the broker's `boot_failed` WebSocket message and session context flags to the boot-failure overlay.

/**
 * Works out the overlay view for one `boot_failed` WebSocket message.
 * Returns null for anything other than a valid `{ type: 'boot_failed' }` object.
 */
export const bootFailureViewForMessage = (msg) => {
    if (!msg || typeof msg !== 'object' || msg.type !== 'boot_failed') return null;
    const romName = typeof msg.rom_name === 'string' && msg.rom_name ? msg.rom_name : null;
    return {
        visible: true,
        romName,
        dismissible: msg.dismissible === true,
    };
};

/**
 * Works out the overlay view for the `GET /api/session/context` payload.
 */
export const bootFailureViewForContext = (ctx) => {
    if (!ctx || typeof ctx !== 'object' || ctx.bootFailed !== true) {
        return { visible: false, romName: null, dismissible: false };
    }
    const romName = typeof ctx.gameName === 'string' && ctx.gameName ? ctx.gameName : null;
    return {
        visible: true,
        romName,
        dismissible: ctx.bootFailureDismissible === true,
    };
};

/** Applies a boot-failure view to the overlay elements. `t` is the translator. */
export const renderBootFailureView = (els, view, t) => {
    const { overlay, title, detail, dismissBtn } = els;
    const hidden = !view || !view.visible;
    overlay.classList.toggle('hidden', hidden);
    overlay.setAttribute('aria-hidden', String(hidden));
    if (dismissBtn) {
        dismissBtn.classList.toggle('hidden', hidden || !view.dismissible);
    }
    if (hidden) return;
    title.textContent = t('bootFailed.title');
    // textContent keeps a game name from being read as markup.
    detail.textContent = view.romName
        ? t('bootFailed.named', { name: view.romName })
        : t('bootFailed.message');
};
