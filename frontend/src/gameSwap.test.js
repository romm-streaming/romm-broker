// Run with `npm test` in frontend/; no dependencies beyond Node itself.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { createSwapGeneration, renderSwapView, swapViewForMessage, swapViewForPhase } from './gameSwap.js';

const msg = (phase, extra = {}) => ({ type: 'game_swap', phase, rom_name: 'Game B', ...extra });
const hidden = { state: 'hidden', romName: null, oldGameKept: false };
const switching = { state: 'switching', romName: null, oldGameKept: false };

test('saving shows the generic overlay, since it carries the outgoing game', () => {
    assert.deepEqual(swapViewForMessage(msg('saving', { game_running: false })), switching);
});

test('launching shows the overlay with the incoming game name', () => {
    assert.deepEqual(swapViewForMessage(msg('launching', { game_running: false })), {
        state: 'switching', romName: 'Game B', oldGameKept: false,
    });
});

test('ready clears the overlay', () => {
    assert.deepEqual(swapViewForMessage(msg('ready', { game_running: true })), {
        ...hidden, romName: 'Game B',
    });
});

test('failed with the old game still running hides the overlay and flags it', () => {
    assert.deepEqual(swapViewForMessage(msg('failed', { game_running: true })), {
        state: 'hidden', romName: 'Game B', oldGameKept: true,
    });
});

test('failed with no game running keeps the overlay in the error state', () => {
    const expected = { state: 'failed', romName: 'Game B', oldGameKept: false };
    assert.deepEqual(swapViewForMessage(msg('failed', { game_running: false })), expected);
    assert.deepEqual(swapViewForMessage(msg('failed')), expected);
});

test('a missing, empty or non-string rom_name is null', () => {
    assert.equal(swapViewForMessage(msg('launching', { rom_name: null })).romName, null);
    assert.equal(swapViewForMessage(msg('launching', { rom_name: '' })).romName, null);
    assert.equal(swapViewForMessage(msg('launching', { rom_name: 7 })).romName, null);
});

test('unknown phases and malformed messages change nothing', () => {
    assert.equal(swapViewForMessage(msg('exploding')), null);
    assert.equal(swapViewForMessage(null), null);
    assert.equal(swapViewForMessage('x'), null);
    assert.equal(swapViewForMessage({}), null);
});

test('the context phase maps swapping to switching and playing to hidden', () => {
    assert.deepEqual(swapViewForPhase('swapping', 'hidden'), switching);
    assert.deepEqual(swapViewForPhase('playing', 'hidden'), hidden);
    assert.equal(swapViewForPhase(undefined, 'hidden'), null);
});

test('a live failed view is not overwritten by a swapping resync', () => {
    assert.equal(swapViewForPhase('swapping', 'failed'), null);
    assert.deepEqual(swapViewForPhase('swapping', 'switching'), switching);
    assert.deepEqual(swapViewForPhase('playing', 'failed'), hidden);
});

const fakeEl = () => {
    const classes = new Set(['hidden']);
    const attrs = {};
    return {
        textContent: '',
        classList: {
            toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
            contains: (c) => classes.has(c),
        },
        setAttribute: (k, v) => { attrs[k] = v; },
        getAttribute: (k) => attrs[k],
    };
};
const els = () => ({ overlay: fakeEl(), title: fakeEl(), detail: fakeEl() });
const t = (key, vars) => (vars ? `${key}:${vars.name}` : key);

test('render shows the named view and flags the error state', () => {
    const e = els();
    renderSwapView(e, swapViewForMessage(msg('launching')), t);
    assert.equal(e.overlay.classList.contains('hidden'), false);
    assert.equal(e.overlay.getAttribute('aria-hidden'), 'false');
    assert.equal(e.title.textContent, 'gameSwap.switchingTitle');
    assert.equal(e.detail.textContent, 'gameSwap.switchingNamed:Game B');

    renderSwapView(e, swapViewForMessage(msg('failed', { game_running: false })), t);
    assert.equal(e.overlay.classList.contains('failed'), true);
    assert.equal(e.title.textContent, 'gameSwap.failedTitle');
    assert.equal(e.detail.textContent, 'gameSwap.failedNamed:Game B');

    renderSwapView(e, swapViewForMessage(msg('failed', { game_running: false, rom_name: null })), t);
    assert.equal(e.detail.textContent, 'gameSwap.failedMessage');
});

test('render goes from switching to the kept-game view', () => {
    const e = els();
    renderSwapView(e, swapViewForMessage(msg('saving')), t);
    assert.equal(e.detail.textContent, 'gameSwap.switchingMessage');
    renderSwapView(e, swapViewForMessage(msg('failed', { game_running: true })), t);
    assert.equal(e.overlay.classList.contains('hidden'), true);
    assert.equal(e.overlay.classList.contains('failed'), false);
    assert.equal(e.overlay.getAttribute('aria-hidden'), 'true');
});

test('render clears an error view on ready', () => {
    const e = els();
    renderSwapView(e, swapViewForMessage(msg('failed', { game_running: false })), t);
    renderSwapView(e, swapViewForMessage(msg('ready')), t);
    assert.equal(e.overlay.classList.contains('hidden'), true);
    assert.equal(e.overlay.classList.contains('failed'), false);
    assert.equal(e.overlay.getAttribute('aria-hidden'), 'true');
});

test('render drops the error state when launching follows a failure', () => {
    const e = els();
    renderSwapView(e, swapViewForMessage(msg('failed', { game_running: false })), t);
    renderSwapView(e, swapViewForMessage(msg('launching')), t);
    assert.equal(e.overlay.classList.contains('failed'), false);
    assert.equal(e.overlay.classList.contains('hidden'), false);
    assert.equal(e.detail.textContent, 'gameSwap.switchingNamed:Game B');
});

test('a fetch superseded by a later fetch is stale', () => {
    const gen = createSwapGeneration();
    const first = gen.begin();
    const second = gen.begin();
    assert.equal(gen.isCurrent(first), false);
    assert.equal(gen.isCurrent(second), true);
});

test('a game_swap frame invalidates an in-flight fetch', () => {
    const gen = createSwapGeneration();
    const inFlight = gen.begin();
    gen.invalidate();
    assert.equal(gen.isCurrent(inFlight), false);
});

test('the refresh started after a ready or failed frame still applies', () => {
    const gen = createSwapGeneration();
    const onopenFetch = gen.begin();
    gen.invalidate();
    const readyFetch = gen.begin();
    assert.equal(gen.isCurrent(onopenFetch), false);
    assert.equal(gen.isCurrent(readyFetch), true);
});
