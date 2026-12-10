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
