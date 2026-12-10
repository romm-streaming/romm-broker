// Per-player gamepad button remap. Pure helpers plus a hook that sits in front
// of `navigator.getGamepads` inside the stream frame, so Selkies reads the
// remapped pads. No DOM access here; tests run with `npm test` in frontend/.

/** Remappable standard-layout button indices (D-pad 12-15 and Guide 16 pass through). */
export const BUTTONS = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11];

export const STORAGE_PREFIX = 'gamepadRemap_';

/** Marks a navigator that already carries the hook. */
export const INSTALLED = Symbol.for('romm.gamepadRemap');

/** How long a changed button is reported released, in ms and in polls. */
export const RELEASE_MS = 50;
export const RELEASE_POLLS = 3;

const identity = () => BUTTONS.slice();

const swapped = (pairs) => {
    const map = identity();
    pairs.forEach(([a, b]) => {
        map[a] = b;
        map[b] = a;
    });
    return map;
};

/** `map[target] = source`: output button `target` reads physical button `source`. */
export const PRESETS = {
    default: identity(),
    swapAB: swapped([[0, 1]]),
    swapXY: swapped([[2, 3]]),
    swapBoth: swapped([[0, 1], [2, 3]]),
};

export const CUSTOM = 'custom';

const sameMap = (a, b) => a.length === b.length && a.every((v, i) => v === b[i]);

/** True when the map changes nothing. */
export const isIdentity = (map) => sameMap(map, PRESETS.default);

/** Name of the preset a map equals, else `custom`. */
export const presetOf = (map) => {
    const name = Object.keys(PRESETS).find(key => sameMap(PRESETS[key], map));
    return name || CUSTOM;
};

/** Builds a mapping object from a button map. */
export const makeMapping = (map) => ({ preset: presetOf(map), map: map.slice() });

const isButtonIndex = (v) => Number.isInteger(v) && v >= 0 && v < BUTTONS.length;

/**
 * Turns stored JSON into a valid mapping. Anything malformed gives the default.
 * @param {*} raw Value read from storage.
 * @returns {{preset: string, map: number[]}} A valid mapping; never throws.
 */
export const parseMapping = (raw) => {
    try {
        const data = typeof raw === 'string' ? JSON.parse(raw) : raw;
        if (!data || typeof data !== 'object' || !Array.isArray(data.map)) return makeMapping(identity());
        if (data.map.length !== BUTTONS.length || !data.map.every(isButtonIndex)) return makeMapping(identity());
        return makeMapping(data.map);
    } catch (err) {
        return makeMapping(identity());
    }
};

/** Storage form of a mapping. */
export const serializeMapping = (mapping) => JSON.stringify({ preset: mapping.preset, map: mapping.map });

const RELEASED = Object.freeze({ pressed: false, touched: false, value: 0 });

/**
 * Returns a snapshot of `pad` with its buttons remapped.
 * @param {?Gamepad} pad A pad as the browser reports it.
 * @param {number[]} map Button map, `map[target] = source`.
 * @param {?Set<number>} releaseSet Targets reported released this poll.
 * @returns {?Object} The same pad when nothing applies, else a plain snapshot.
 */
export const remapPad = (pad, map, releaseSet) => {
    if (!pad || pad.mapping !== 'standard') return pad;
    const release = releaseSet && releaseSet.size > 0 ? releaseSet : null;
    if (!release && isIdentity(map)) return pad;
    const src = pad.buttons || [];
    const buttons = Array.from(src, (button, target) => {
        if (release && release.has(target)) return RELEASED;
        if (target >= map.length) return button;
        return src[map[target]] || button;
    });
    return {
        id: pad.id,
        index: pad.index,
        connected: pad.connected,
        mapping: pad.mapping,
        timestamp: pad.timestamp,
        axes: pad.axes,
        buttons,
        vibrationActuator: pad.vibrationActuator,
        hapticActuators: pad.hapticActuators,
    };
};

/**
 * Holds the active mapping and the short release window after a change.
 * @param {function(): number} now Clock in ms.
 * @returns {Object} Controller for `installRemap`.
 */
export const createController = (now = Date.now) => {
    let mapping = makeMapping(identity());
    let pending = null;
    return {
        get mapping() { return mapping; },
        /** Switches mapping; buttons whose source changed are released briefly. */
        setMapping(next) {
            const targets = new Set();
            BUTTONS.forEach((target) => {
                if (next.map[target] !== mapping.map[target]) targets.add(target);
            });
            if (targets.size > 0) {
                const merged = pending ? new Set([...pending.targets, ...targets]) : targets;
                pending = { targets: merged, at: now(), polls: 0 };
            }
            mapping = next;
        },
        /** Called once per poll: the map to apply and the buttons to hold released. */
        frame() {
            if (!pending) return { map: mapping.map, releaseSet: null };
            const releaseSet = pending.targets;
            pending.polls += 1;
            if (now() >= pending.at + RELEASE_MS && pending.polls >= RELEASE_POLLS) pending = null;
            return { map: mapping.map, releaseSet };
        },
    };
};

const padKey = (pad) => `${pad.id}|${pad.index}`;

/**
 * Puts one accessor on `win.navigator.getGamepads`. Wrappers installed later by
 * plain assignment (the touch pad, a keyboard pad) become the inner function
 * instead of replacing ours, and a wrapper that captured ours as its "original"
 * reaches the native pads rather than looping back.
 * @param {Window} win The stream frame's window.
 * @param {Object} controller From `createController`.
 * @returns {?{raw: function(): Array}} Handle with a raw pad reader, or null on failure.
 */
export const installRemap = (win, controller) => {
    try {
        const nav = win.navigator;
        if (nav[INSTALLED]) return nav[INSTALLED];
        const native = win.Navigator && win.Navigator.prototype && win.Navigator.prototype.getGamepads;
        if (typeof native !== 'function') return null;
        const raw = () => Array.from(native.call(nav) || []);

        const existing = Object.getOwnPropertyDescriptor(nav, 'getGamepads');
        let inner = existing && typeof existing.value === 'function' ? existing.value : null;
        let inside = false;
        let warned = false;

        const outer = function getGamepads() {
            if (inside) return native.call(nav);
            inside = true;
            try {
                const base = Array.from((inner ? inner.call(nav) : native.call(nav)) || []);
                try {
                    const { map, releaseSet } = controller.frame();
                    const nativePads = inner ? raw() : base;
                    const keys = new Set(nativePads.filter(Boolean).map(padKey));
                    return base.map(pad => (pad && keys.has(padKey(pad)) ? remapPad(pad, map, releaseSet) : pad));
                } catch (err) {
                    if (!warned) console.warn('[Remap] Leaving pads unmapped:', err);
                    warned = true;
                    return base;
                }
            } finally {
                inside = false;
            }
        };

        Object.defineProperty(nav, 'getGamepads', {
            configurable: true,
            enumerable: false,
            get: () => outer,
            set: (fn) => {
                if (typeof fn === 'function' && fn !== outer) inner = fn;
            },
        });
        const handle = { raw };
        Object.defineProperty(nav, INSTALLED, { value: handle, configurable: true });
        return handle;
    } catch (err) {
        console.warn('[Remap] Could not install the gamepad hook:', err);
        return null;
    }
};
