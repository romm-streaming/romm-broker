// Run with `npm test` in frontend/; no dependencies beyond Node itself.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
    BUTTONS,
    PRESETS,
    createController,
    installRemap,
    isIdentity,
    makeMapping,
    parseMapping,
    presetOf,
    remapPad,
    serializeMapping,
} from './gamepadRemap.js';
import { addProvider } from './gamepadHook.js';
import { createKeyboardPad } from './keyboardPad.js';

const button = (n) => ({ pressed: n > 0, touched: n > 0, value: n });
// Button i reports value (i + 1) / 100 so every index is distinguishable.
const makePad = (extra = {}) => ({
    id: 'Xbox pad',
    index: 0,
    connected: true,
    mapping: 'standard',
    timestamp: 42,
    axes: [0.1, -0.2, 0, 0],
    buttons: Array.from({ length: 17 }, (_, i) => button((i + 1) / 100)),
    vibrationActuator: { type: 'dual-rumble' },
    hapticActuators: [],
    ...extra,
});
const values = (pad) => pad.buttons.map(b => b.value);

test('presets give the expected button order', () => {
    const pad = makePad();
    const base = values(pad);
    const swap = (order, a, b) => {
        const out = order.slice();
        [out[a], out[b]] = [out[b], out[a]];
        return out;
    };
    assert.deepEqual(values(remapPad(pad, PRESETS.default)), base);
    assert.deepEqual(values(remapPad(pad, PRESETS.swapAB)), swap(base, 0, 1));
    assert.deepEqual(values(remapPad(pad, PRESETS.swapXY)), swap(base, 2, 3));
    assert.deepEqual(values(remapPad(pad, PRESETS.swapBoth)), swap(swap(base, 0, 1), 2, 3));
});

test('d-pad and guide always pass through', () => {
    const out = remapPad(makePad(), PRESETS.swapBoth);
    [12, 13, 14, 15, 16].forEach(i => assert.equal(out.buttons[i].value, (i + 1) / 100));
});

test('axes, id, index, timestamp, connected and actuators pass through', () => {
    const pad = makePad();
    const out = remapPad(pad, PRESETS.swapAB);
    assert.equal(out.id, pad.id);
    assert.equal(out.index, pad.index);
    assert.equal(out.connected, true);
    assert.equal(out.timestamp, 42);
    assert.equal(out.mapping, 'standard');
    assert.equal(out.axes, pad.axes);
    assert.equal(out.vibrationActuator, pad.vibrationActuator);
    assert.equal(out.hapticActuators, pad.hapticActuators);
    assert.equal(out.buttons.length, 17);
});

test('null, non-standard and identity pads come back unchanged', () => {
    assert.equal(remapPad(null, PRESETS.swapAB), null);
    const odd = makePad({ mapping: '' });
    assert.equal(remapPad(odd, PRESETS.swapAB), odd);
    const pad = makePad();
    assert.equal(remapPad(pad, PRESETS.default), pad);
    assert.equal(remapPad(pad, PRESETS.default, new Set()), pad);
});

test('a release set reports those buttons released', () => {
    const out = remapPad(makePad(), PRESETS.default, new Set([0, 5]));
    assert.deepEqual(out.buttons[0], { pressed: false, touched: false, value: 0 });
    assert.equal(out.buttons[5].value, 0);
    assert.equal(out.buttons[1].value, 0.02);
});

test('custom map: right shoulder bound to A', () => {
    const map = PRESETS.default.slice();
    map[0] = 5;
    assert.equal(remapPad(makePad(), map).buttons[0].value, 0.06);
    assert.equal(presetOf(map), 'custom');
    assert.equal(isIdentity(map), false);
});

test('parseMapping falls back to default on bad input', () => {
    const def = PRESETS.default;
    [undefined, null, '', 'nope', '{}', '[]', 5, '{"map":[1,2]}', { map: 'x' }].forEach((raw) => {
        assert.deepEqual(parseMapping(raw).map, def, String(raw));
    });
    const bad = PRESETS.default.slice();
    bad[3] = 99;
    assert.deepEqual(parseMapping({ map: bad }).map, def);
    bad[3] = 1.5;
    assert.deepEqual(parseMapping({ map: bad }).map, def);
    assert.deepEqual(parseMapping({ map: PRESETS.default.concat([0]) }).map, def);
});

test('serialize and parse round trip', () => {
    const m = makeMapping(PRESETS.swapBoth);
    assert.equal(m.preset, 'swapBoth');
    const back = parseMapping(serializeMapping(m));
    assert.deepEqual(back, m);
    assert.equal(BUTTONS.length, 12);
});

test('controller releases changed buttons for the window, then applies', () => {
    let t = 1000;
    const c = createController(() => t);
    assert.equal(c.frame().releaseSet, null);
    c.setMapping(makeMapping(PRESETS.swapAB));
    // Time passed but too few polls.
    t = 2000;
    let f = c.frame();
    assert.deepEqual([...f.releaseSet].sort(), [0, 1]);
    f = c.frame();
    assert.ok(f.releaseSet);
    f = c.frame();
    assert.ok(f.releaseSet);
    assert.equal(c.frame().releaseSet, null);
    // Enough polls but too little time.
    c.setMapping(makeMapping(PRESETS.default));
    for (let i = 0; i < 5; i++) assert.ok(c.frame().releaseSet);
    t = 2100;
    assert.ok(c.frame().releaseSet);
    assert.equal(c.frame().releaseSet, null);
});

test('setting the same mapping releases nothing', () => {
    const c = createController(() => 0);
    c.setMapping(makeMapping(PRESETS.default));
    assert.equal(c.frame().releaseSet, null);
});

// A window with a Navigator prototype and a navigator that inherits getGamepads.
const fakeWin = (pads) => {
    class Navigator {
        getGamepads() { return pads; }
    }
    return { Navigator, navigator: new Navigator() };
};

// Fast clock past the window.
const settled = (preset) => {
    let t = 0;
    const c = createController(() => t);
    c.setMapping(makeMapping(PRESETS[preset]));
    t = 1000;
    for (let i = 0; i < 4; i++) c.frame();
    return c;
};

test('hook remaps pads from the native accessor', () => {
    const win = fakeWin([makePad()]);
    installRemap(win, settled('swapAB'));
    const [pad] = win.navigator.getGamepads();
    assert.equal(pad.buttons[0].value, 0.02);
    assert.equal(pad.buttons[1].value, 0.01);
});

test('hook keeps null slots and array length', () => {
    const win = fakeWin([null, makePad(), null, null]);
    installRemap(win, settled('swapAB'));
    const out = win.navigator.getGamepads();
    assert.equal(out.length, 4);
    assert.equal(out[0], null);
    assert.equal(out[1].buttons[0].value, 0.02);
});

test('installing twice on one window is a no-op', () => {
    const win = fakeWin([makePad()]);
    const first = installRemap(win, settled('swapAB'));
    const getter = win.navigator.getGamepads;
    const second = installRemap(win, settled('default'));
    assert.equal(second, first);
    assert.equal(win.navigator.getGamepads, getter);
});

test('a touch-pad style wrapper assigned later does not recurse', () => {
    const win = fakeWin([makePad()]);
    installRemap(win, settled('swapAB'));
    const virtual = makePad({ id: 'touch', index: 1 });
    // Binds the current accessor (ours) as its original, like Selkies does.
    const original = win.navigator.getGamepads.bind(win.navigator);
    win.navigator.getGamepads = function () {
        return [...original(), virtual];
    };
    const out = win.navigator.getGamepads();
    assert.equal(out.length, 2);
    // Physical pad is remapped, the virtual one is not.
    assert.equal(out[0].buttons[0].value, 0.02);
    assert.equal(out[1], virtual);
    assert.equal(out[1].buttons[0].value, 0.01);
});

test('two wrappers assigned later still do not recurse', () => {
    const win = fakeWin([makePad()]);
    installRemap(win, settled('swapXY'));
    const a = makePad({ id: 'a', index: 1 });
    const b = makePad({ id: 'b', index: 2 });
    const origA = win.navigator.getGamepads.bind(win.navigator);
    win.navigator.getGamepads = () => [...origA(), a];
    const origB = win.navigator.getGamepads.bind(win.navigator);
    win.navigator.getGamepads = () => [...origB(), b];
    const out = win.navigator.getGamepads();
    assert.ok(out.length >= 2);
    assert.equal(out[0].buttons[2].value, 0.04);
    assert.ok(out.includes(b));
});

test('a wrapper present before install becomes the inner accessor', () => {
    const win = fakeWin([makePad()]);
    const virtual = makePad({ id: 'kbd', index: 3 });
    const native = win.Navigator.prototype.getGamepads;
    win.navigator.getGamepads = function () {
        return [...native.call(win.navigator), virtual];
    };
    installRemap(win, settled('swapAB'));
    const out = win.navigator.getGamepads();
    assert.equal(out.length, 2);
    assert.equal(out[0].buttons[0].value, 0.02);
    assert.equal(out[1], virtual);
});

test('a fresh snapshot of the same pad is still remapped', () => {
    let calls = 0;
    class Navigator {
        getGamepads() { calls += 1; return [makePad()]; }
    }
    const win = { Navigator, navigator: new Navigator() };
    installRemap(win, settled('swapAB'));
    const wrapper = win.navigator.getGamepads.bind(win.navigator);
    win.navigator.getGamepads = () => wrapper().map(p => ({ ...p }));
    const out = win.navigator.getGamepads();
    assert.equal(out[0].buttons[0].value, 0.02);
    assert.ok(calls >= 1);
});

test('hook failure leaves the window untouched', () => {
    const win = { navigator: {} };
    assert.equal(installRemap(win, settled('swapAB')), null);
    assert.equal(installRemap(null, settled('swapAB')), null);
});

test('raw reads native pads without the remap', () => {
    const win = fakeWin([makePad()]);
    const handle = installRemap(win, settled('swapAB'));
    assert.equal(handle.raw()[0].buttons[0].value, 0.01);
});

test('with the keyboard pad: physical remapped, keyboard pad not, either install order', () => {
    const keyboard = createKeyboardPad();
    keyboard.press('KeyJ');
    const steps = [
        win => installRemap(win, settled('swapAB')),
        win => addProvider(win, index => keyboard.snapshot(index)),
    ];
    [steps, steps.slice().reverse()].forEach((order) => {
        const win = fakeWin([makePad()]);
        order.forEach(step => step(win));
        const [physical, virtual] = win.navigator.getGamepads();
        assert.equal(physical.buttons[0].value, 0.02);
        assert.equal(virtual.buttons[0].value, 1);
        assert.equal(virtual.buttons[1].value, 0);
    });
});
