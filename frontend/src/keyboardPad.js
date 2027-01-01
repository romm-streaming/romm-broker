// A keyboard that looks like a W3C standard gamepad. Keys are matched by
// KeyboardEvent.code (position on the keyboard), so the layout works on
// AZERTY, Dvorak and so on.

export const PAD_ID = 'Keyboard pad (STANDARD GAMEPAD)';
const BUTTON_COUNT = 17;

// [axis, direction]: axes 0/1 left stick x/y, 2/3 right stick x/y.
export const AXIS_KEYS = {
    KeyA: [0, -1], KeyD: [0, 1], KeyW: [1, -1], KeyS: [1, 1],
    ArrowLeft: [2, -1], ArrowRight: [2, 1], ArrowUp: [3, -1], ArrowDown: [3, 1],
};

// WASD also presses the D-pad, for games that never read the stick.
export const DPAD_KEYS = { KeyW: 12, KeyS: 13, KeyA: 14, KeyD: 15 };

export const BUTTON_KEYS = {
    KeyJ: 0, KeyK: 1, KeyU: 2, KeyI: 3,
    KeyF: 4, KeyR: 5, KeyQ: 6, KeyE: 7,
    Backspace: 8, Enter: 9, KeyZ: 10, KeyX: 11,
    Numpad8: 12, Numpad2: 13, Numpad4: 14, Numpad6: 15,
    KeyH: 16,
};

/** True for a key the keyboard pad takes over. */
export const isMapped = (code) => code in AXIS_KEYS || code in BUTTON_KEYS;

/** Position of the pad with this id in a getGamepads() list, or -1. */
export const indexOfPad = (pads, id) => Array.from(pads || []).findIndex(pad => Boolean(pad) && pad.id === id);

/**
 * Notes where the pad sits on each poll.
 * @param {Function} onMove Called with (from, to) when a pad already seen changes index.
 * @returns {{seen: Function, reset: Function}} `reset` forgets the last index.
 */
export const createIndexTracker = (onMove) => {
    let last = -1;
    return {
        seen(index) {
            const from = last;
            last = index;
            if (from >= 0 && from !== index) onMove(from, index);
        },
        reset() { last = -1; },
    };
};

/**
 * Moves Selkies' key listeners behind the ones just added, so the pad can stop
 * a mapped key before Selkies sends it. Depends on Selkies internals
 * (`webrtcInput` and its input context), which can attach before the frame's
 * `load` event. A detached context (a viewer without mouse and keyboard) is
 * left detached.
 * @param {Window} win The stream frame's window.
 */
export const reattachSelkiesInput = (win) => {
    try {
        const input = win.webrtcInput;
        if (!input || typeof input.detach_context !== 'function' || typeof input.attach_context !== 'function') return;
        if (!input.inputAttached) return;
        input.detach_context();
        input.attach_context();
    } catch (err) {
        console.warn('[Keyboard] Could not reorder the stream key listeners:', err);
    }
};

/** True when typing there should never reach the pad (chat, name prompts). */
export const isTextTarget = (el) => {
    if (!el || !el.tagName) return false;
    // Selkies focuses this input to capture the stream's keyboard: it is the game, not a text field.
    if (el.id === 'overlayInput') return false;
    const tag = String(el.tagName).toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(el.isContentEditable);
};

/** Creates the key state; `snapshot(index)` renders it as a gamepad. */
export const createKeyboardPad = () => {
    const down = new Set();
    let timestamp = 0;
    const bump = () => { timestamp += 1; };

    const axisValue = (axis) => {
        let value = 0;
        down.forEach((code) => {
            const entry = AXIS_KEYS[code];
            if (entry && entry[0] === axis) value += entry[1];
        });
        return value;
    };

    // Opposite WASD keys cancel here too, as they do on the stick.
    const dpadFromStick = (button) => Object.keys(DPAD_KEYS).some((code) => {
        if (DPAD_KEYS[code] !== button || !down.has(code)) return false;
        const [axis, direction] = AXIS_KEYS[code];
        return axisValue(axis) === direction;
    });

    return {
        isMapped,
        press(code) {
            if (!isMapped(code) || down.has(code)) return false;
            down.add(code);
            bump();
            return true;
        },
        release(code) {
            if (!down.delete(code)) return false;
            bump();
            return true;
        },
        releaseAll() {
            if (!down.size) return false;
            down.clear();
            bump();
            return true;
        },
        snapshot(index) {
            const buttons = [];
            for (let i = 0; i < BUTTON_COUNT; i += 1) {
                const pressed = dpadFromStick(i)
                    || Object.keys(BUTTON_KEYS).some(code => BUTTON_KEYS[code] === i && down.has(code));
                buttons.push({ pressed, touched: pressed, value: pressed ? 1 : 0 });
            }
            return {
                id: PAD_ID,
                index,
                connected: true,
                mapping: 'standard',
                buttons,
                axes: [0, 1, 2, 3].map(axisValue),
                timestamp,
            };
        },
    };
};
