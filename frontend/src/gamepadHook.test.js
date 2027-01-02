import test from 'node:test';
import assert from 'node:assert/strict';
import { installGamepadHook, addProvider, addTransform } from './gamepadHook.js';

const makeWin = (pads = []) => {
    class Navigator {
        getGamepads() { return this.pads; }
    }
    const navigator = new Navigator();
    navigator.pads = pads;
    return { Navigator, navigator };
};
const pad = (id) => ({ id, connected: true, buttons: [], axes: [] });
const virtual = () => (index) => ({ id: 'virtual', index });

test('install is idempotent per window and fresh on a new one', () => {
    const a = makeWin();
    assert.equal(installGamepadHook(a), installGamepadHook(a));
    assert.notEqual(installGamepadHook(makeWin()), installGamepadHook(a));
});

test('a window without the gamepad API is skipped', () => {
    assert.equal(installGamepadHook({}), null);
    assert.equal(installGamepadHook(null), null);
});

test('provider pads come after the physical ones, virtual last', () => {
    const win = makeWin([pad('a'), null, pad('c')]);
    addProvider(win, virtual());
    const pads = win.navigator.getGamepads();
    assert.deepEqual(pads.map(p => p && p.id), ['a', null, 'c', 'virtual']);
    assert.equal(pads[3].index, 3);
});

test('no physical pads: virtual pad takes index 0, empty slots stay', () => {
    const win = makeWin([null, null, null, null]);
    addProvider(win, virtual());
    const pads = win.navigator.getGamepads();
    assert.equal(pads.length, 4);
    assert.equal(pads[0].id, 'virtual');
});

test('a touch wrapper assigned after install does not recurse', () => {
    const win = makeWin([pad('a')]);
    addProvider(win, virtual());
    const captured = win.navigator.getGamepads;
    win.navigator.getGamepads = () => [...captured.call(win.navigator), pad('touch')];
    const ids = win.navigator.getGamepads().map(p => p.id);
    assert.ok(ids.includes('a') && ids.includes('touch'));
});

test('a wrapper installed first and the hook second do not recurse', () => {
    const win = makeWin([pad('a')]);
    const original = win.navigator.getGamepads;
    win.navigator.getGamepads = () => [...original.call(win.navigator), pad('touch')];
    addProvider(win, virtual());
    const ids = win.navigator.getGamepads().map(p => p.id);
    assert.deepEqual(ids, ['a', 'touch', 'virtual']);
});

test('a wrapper that captured the getter and calls it back terminates', () => {
    const win = makeWin([pad('a')]);
    addProvider(win, virtual());
    const viaGetter = () => win.navigator.getGamepads();
    win.navigator.getGamepads = () => viaGetter();
    const pads = win.navigator.getGamepads();
    assert.ok(pads.length >= 1);
});

test('the getter keeps answering with the hook after reassignment', () => {
    const win = makeWin();
    installGamepadHook(win);
    const first = win.navigator.getGamepads;
    win.navigator.getGamepads = () => [];
    assert.equal(win.navigator.getGamepads, first);
});

const mark = (pads) => pads.map(p => p && { ...p, remapped: true });

test('a transform runs once per poll on the whole list, virtual pads included', () => {
    const win = makeWin([pad('a'), pad('b')]);
    addProvider(win, virtual());
    let calls = 0;
    addTransform(win, (pads) => { calls += 1; return mark(pads); });
    const pads = win.navigator.getGamepads();
    assert.equal(calls, 1);
    assert.equal(pads.length, 3);
    assert.ok(pads.every(p => p.remapped));
});

test('isPhysical is true for native pads only', () => {
    const win = makeWin([{ ...pad('a'), index: 0 }]);
    const original = win.navigator.getGamepads;
    win.navigator.getGamepads = () => [...original.call(win.navigator), { ...pad('touch'), index: 1 }];
    addProvider(win, virtual());
    let physical;
    addTransform(win, (pads, ctx) => { physical = pads.map(p => ctx.isPhysical(p)); return pads; });
    win.navigator.getGamepads();
    assert.deepEqual(physical, [true, false, false]);
});

test('a throwing transform warns once and hands the pads on', (t) => {
    const warn = t.mock.method(console, 'warn', () => {});
    const win = makeWin([pad('a')]);
    addTransform(win, () => { throw new Error('boom'); });
    assert.equal(win.navigator.getGamepads()[0].id, 'a');
    assert.equal(win.navigator.getGamepads()[0].id, 'a');
    assert.equal(warn.mock.callCount(), 1);
});

test('raw reads native pads only', () => {
    const win = makeWin([pad('a')]);
    addProvider(win, virtual());
    assert.deepEqual(installGamepadHook(win).raw().map(p => p.id), ['a']);
});

test('removing a provider or transform stops it', () => {
    const win = makeWin([pad('a')]);
    const removeProvider = addProvider(win, virtual());
    const removeTransform = addTransform(win, mark);
    removeProvider();
    removeTransform();
    const pads = win.navigator.getGamepads();
    assert.equal(pads.length, 1);
    assert.equal(pads[0].remapped, undefined);
});

test('a provider returning null adds nothing', () => {
    const win = makeWin([pad('a')]);
    addProvider(win, () => null);
    assert.equal(win.navigator.getGamepads().length, 1);
});
