// The one place that wraps `navigator.getGamepads` on the stream frame window.
// Selkies' touch gamepad assigns its own wrapper there. Two independent
// wrappers can call each other forever or bypass one another, so features
// register a pad PROVIDER (adds a pad) or a TRANSFORM (rewrites the pad list)
// here and never wrap `getGamepads` themselves.
// Each poll runs: inner wrapper or native, then providers, then transforms.

const STATE = Symbol.for('webstation.gamepadHook');

/** Highest index holding a pad, plus one. */
const lengthOf = (pads) => {
    let length = 0;
    pads.forEach((pad, i) => { if (pad) length = i + 1; });
    return length;
};

const padKey = (pad) => `${pad.id}|${pad.index}`;

const removable = (list, item) => () => {
    const at = list.indexOf(item);
    if (at >= 0) list.splice(at, 1);
};

const install = (win) => {
    const nav = win.navigator;
    if (!nav) return null;
    if (nav[STATE]) return nav[STATE];
    const native = win.Navigator && win.Navigator.prototype && win.Navigator.prototype.getGamepads;
    if (typeof native !== 'function') return null;
    const raw = () => Array.from(native.call(nav) || []);
    const state = { providers: [], transforms: [], inner: null, busy: false, raw };
    const warned = new WeakSet();
    // A wrapper assigned before we got here (an own property) becomes the inner source.
    const existing = Object.getOwnPropertyDescriptor(nav, 'getGamepads');
    if (existing && typeof existing.value === 'function') state.inner = existing.value;

    const applyTransforms = (pads, sourced) => {
        let keys = null;
        const ctx = {
            // True for a pad the browser itself reports, not a virtual one.
            isPhysical: (pad) => {
                if (!keys) keys = new Set((state.inner ? raw() : sourced).filter(Boolean).map(padKey));
                return Boolean(pad) && keys.has(padKey(pad));
            },
        };
        return state.transforms.reduce((current, transform) => {
            try {
                return transform(current, ctx);
            } catch (err) {
                if (!warned.has(transform)) console.warn('[Gamepad] Skipping a failing transform:', err);
                warned.add(transform);
                return current;
            }
        }, pads);
    };

    const outer = function getGamepads() {
        // Something below us called navigator.getGamepads again (a wrapper
        // that captured our getter): answer from the browser, do not loop.
        if (state.busy) return native.call(nav);
        state.busy = true;
        try {
            const sourced = Array.from((state.inner || native).call(nav) || []);
            const pads = sourced.slice();
            state.providers.forEach((provider) => {
                const index = lengthOf(pads);
                const pad = provider(index);
                if (pad) pads[index] = pad;
            });
            return state.transforms.length ? applyTransforms(pads, sourced) : pads;
        } finally {
            state.busy = false;
        }
    };

    // Whatever is assigned later becomes the inner source; the getter keeps
    // answering with the outer function so the chain cannot be bypassed.
    Object.defineProperty(nav, 'getGamepads', {
        // Configurable on purpose: a later defineProperty still works, but it bypasses the chain.
        configurable: true,
        get: () => outer,
        set: (fn) => {
            if (typeof fn === 'function' && fn !== outer) state.inner = fn;
        },
    });
    Object.defineProperty(nav, STATE, { value: state, configurable: true });
    return state;
};

/**
 * Installs the chain on a window; a second call on the same window is a no-op.
 * @param {Window} win The window whose `navigator.getGamepads` is replaced.
 * @returns {?object} The chain state (`raw()` reads native pads), or null when it cannot be installed.
 */
export const installGamepadHook = (win) => {
    if (!win) return null;
    try {
        return install(win);
    } catch (err) {
        console.warn('[Gamepad] Could not install the gamepad hook:', err);
        return null;
    }
};

/**
 * Adds a virtual pad after the physical ones.
 * @param {Window} win Window with the hook installed.
 * @param {Function} fn Called with the index the pad would take; returns a pad or null.
 * @returns {Function} Removes the provider.
 */
export const addProvider = (win, fn) => {
    const state = installGamepadHook(win);
    if (!state) return () => {};
    state.providers.push(fn);
    return removable(state.providers, fn);
};

/**
 * Rewrites the pad list, once per poll.
 * @param {Window} win Window with the hook installed.
 * @param {Function} fn `(pads, ctx) => pads`; `ctx.isPhysical(pad)` tells real pads from virtual ones.
 * @returns {Function} Removes the transform.
 */
export const addTransform = (win, fn) => {
    const state = installGamepadHook(win);
    if (!state) return () => {};
    state.transforms.push(fn);
    return removable(state.transforms, fn);
};
