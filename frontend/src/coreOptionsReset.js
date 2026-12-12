// The room's button that resets the emulator's core options to their defaults.
// The broker applies the reset at the next game start, so the request only
// marks it pending.

/**
 * Whether the room shows the button: the controller only, and only when the
 * emulator has core options to reset. The reset is shared by everyone on the
 * host, so viewers are left out even with input permission.
 */
export const showsResetButton = (ctx) =>
    Boolean(ctx) && ctx.userRole === 'controller' && ctx.supportsSettingsReset === true;

/**
 * Asks the broker to reset the core options at the next launch. Resolves to
 * whether it was accepted (202); a refusal or a network failure is false,
 * never a throw.
 */
export const requestCoreOptionsReset = async (fetchImpl, token) => {
    const query = new URLSearchParams({ token });
    try {
        const resp = await fetchImpl(`api/retroarch/reset-options?${query}`, { method: 'POST' });
        return resp.status === 202;
    } catch {
        return false;
    }
};

/**
 * Where to put the reset popover: right of the reset button, else left of the
 * button row, else above the row. A candidate is kept only if it fits the
 * viewport and stays off the keep-clear rect (the stream buttons, Controls
 * among them). Above the row is the last resort.
 *
 * Rects are {left, right, top, bottom}; size is {width, height}; viewport is
 * {width, height}. Returns {left, bottom} in CSS pixels (bottom is measured
 * from the viewport bottom).
 */
export const resetPopoverPosition = (btn, keepClear, size, viewport, gap = 8) => {
    const { width, height } = size;
    const clampLeft = (left) => Math.max(gap, Math.min(left, viewport.width - width - gap));
    const rowLeft = keepClear ? Math.min(btn.left, keepClear.left) : btn.left;
    const rowTop = keepClear ? Math.min(btn.top, keepClear.top) : btn.top;
    const sideBottom = Math.max(gap, viewport.height - btn.bottom);
    const candidates = [
        { left: btn.right + gap, bottom: sideBottom },
        { left: rowLeft - gap - width, bottom: sideBottom },
    ].map((c) => ({ left: clampLeft(c.left), bottom: c.bottom }));
    const above = { left: clampLeft(btn.left), bottom: viewport.height - rowTop + gap };
    const overlaps = (c) => {
        if (!keepClear) return false;
        const top = viewport.height - c.bottom - height;
        return c.left < keepClear.right && c.left + width > keepClear.left
            && top < keepClear.bottom && top + height > keepClear.top;
    };
    const fits = (c) => c.left >= gap && c.left + width <= viewport.width - gap
        && viewport.height - c.bottom - height >= 0;
    return [...candidates, above].find((c) => fits(c) && !overlaps(c)) || above;
};
