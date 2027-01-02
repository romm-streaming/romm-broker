// Run with `npm test` in frontend/; no dependencies beyond Node itself.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { createSwapGeneration } from './gameSwap.js';
import {
    bootFailureViewForContext,
    bootFailureViewForMessage,
    renderBootFailureView,
} from './bootFailure.js';

test('bootFailureViewForMessage parses named and dismissible flags', () => {
    assert.deepEqual(
        bootFailureViewForMessage({ type: 'boot_failed', rom_name: 'Gran Turismo 4', dismissible: false }),
        { visible: true, romName: 'Gran Turismo 4', dismissible: false },
    );
    assert.deepEqual(
        bootFailureViewForMessage({ type: 'boot_failed', rom_name: 'Gran Turismo 4', dismissible: true }),
        { visible: true, romName: 'Gran Turismo 4', dismissible: true },
    );
});

test('bootFailureViewForMessage treats missing, empty, or non-string rom_name as null and non-true dismissible as false', () => {
    assert.deepEqual(
        bootFailureViewForMessage({ type: 'boot_failed', rom_name: null }),
        { visible: true, romName: null, dismissible: false },
    );
    assert.deepEqual(
        bootFailureViewForMessage({ type: 'boot_failed', rom_name: '', dismissible: 'yes' }),
        { visible: true, romName: null, dismissible: false },
    );
    assert.deepEqual(
        bootFailureViewForMessage({ type: 'boot_failed', rom_name: 42, dismissible: 1 }),
        { visible: true, romName: null, dismissible: false },
    );
});

test('bootFailureViewForMessage returns null for invalid inputs', () => {
    assert.equal(bootFailureViewForMessage(null), null);
    assert.equal(bootFailureViewForMessage(undefined), null);
    assert.equal(bootFailureViewForMessage('boot_failed'), null);
    assert.equal(bootFailureViewForMessage({}), null);
    assert.equal(bootFailureViewForMessage({ type: 'game_swap', phase: 'failed' }), null);
});

test('bootFailureViewForContext maps bootFailed and bootFailureDismissible accurately', () => {
    assert.deepEqual(
        bootFailureViewForContext({ gameName: 'Silent Hill 2', bootFailed: true, bootFailureDismissible: false }),
        { visible: true, romName: 'Silent Hill 2', dismissible: false },
    );
    assert.deepEqual(
        bootFailureViewForContext({ gameName: 'Silent Hill 2', bootFailed: true, bootFailureDismissible: true }),
        { visible: true, romName: 'Silent Hill 2', dismissible: true },
    );
    assert.deepEqual(
        bootFailureViewForContext({ gameName: '', bootFailed: true }),
        { visible: true, romName: null, dismissible: false },
    );
    assert.deepEqual(
        bootFailureViewForContext({ gameName: 'Silent Hill 2', bootFailed: false, bootFailureDismissible: true }),
        { visible: false, romName: null, dismissible: false },
    );
    assert.deepEqual(
        bootFailureViewForContext({ gameName: 'Silent Hill 2' }),
        { visible: false, romName: null, dismissible: false },
    );
    assert.deepEqual(
        bootFailureViewForContext(null),
        { visible: false, romName: null, dismissible: false },
    );
});

const fakeEl = () => {
    const classes = new Set(['hidden']);
    const attrs = {};
    let innerHtmlSet = false;
    return {
        textContent: '',
        set innerHTML(_v) { innerHtmlSet = true; },
        get innerHtmlSet() { return innerHtmlSet; },
        classList: {
            toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
            contains: (c) => classes.has(c),
        },
        setAttribute: (k, v) => { attrs[k] = v; },
        getAttribute: (k) => attrs[k],
    };
};

const els = () => ({
    overlay: fakeEl(),
    title: fakeEl(),
    detail: fakeEl(),
    dismissBtn: fakeEl(),
});
const t = (key, vars) => (vars ? `${key}:${vars.name}` : key);

test('renderBootFailureView shows named view and toggles dismiss button', () => {
    const e = els();
    renderBootFailureView(e, { visible: true, romName: 'Shadow of the Colossus', dismissible: false }, t);
    assert.equal(e.overlay.classList.contains('hidden'), false);
    assert.equal(e.overlay.getAttribute('aria-hidden'), 'false');
    assert.equal(e.title.textContent, 'bootFailed.title');
    assert.equal(e.detail.textContent, 'bootFailed.named:Shadow of the Colossus');
    assert.equal(e.dismissBtn.classList.contains('hidden'), true);

    renderBootFailureView(e, { visible: true, romName: null, dismissible: true }, t);
    assert.equal(e.overlay.classList.contains('hidden'), false);
    assert.equal(e.detail.textContent, 'bootFailed.message');
    assert.equal(e.dismissBtn.classList.contains('hidden'), false);
});

test('renderBootFailureView hides overlay and dismiss button when not visible', () => {
    const e = els();
    renderBootFailureView(e, { visible: true, romName: 'Game A', dismissible: true }, t);
    renderBootFailureView(e, { visible: false, romName: null, dismissible: false }, t);
    assert.equal(e.overlay.classList.contains('hidden'), true);
    assert.equal(e.overlay.getAttribute('aria-hidden'), 'true');
    assert.equal(e.dismissBtn.classList.contains('hidden'), true);
});

test('renderBootFailureView uses textContent only and never innerHTML', () => {
    const e = els();
    const xss = '<img src=x onerror=alert(1)>';
    renderBootFailureView(e, { visible: true, romName: xss, dismissible: false }, t);
    assert.equal(e.detail.textContent, `bootFailed.named:${xss}`);
    assert.equal(e.detail.innerHtmlSet, false);
    assert.equal(e.title.innerHtmlSet, false);
});

test('stale context fetch invalidated by a live boot_failed frame cannot hide the overlay', () => {
    const swapGen = createSwapGeneration();
    const bfGen = createSwapGeneration();
    const e = els();

    // Context fetch begins before boot_failed arrives.
    const swapId = swapGen.begin();
    const bfId = bfGen.begin();

    // Live boot_failed WS frame arrives while fetch is in flight.
    bfGen.invalidate();
    renderBootFailureView(e, bootFailureViewForMessage({
        type: 'boot_failed',
        rom_name: 'Bad Disc',
        dismissible: false,
    }), t);

    // Stale context response arrives with bootFailed: false.
    assert.equal(swapGen.isCurrent(swapId), true);
    assert.equal(bfGen.isCurrent(bfId), false);
    if (bfGen.isCurrent(bfId)) {
        renderBootFailureView(e, bootFailureViewForContext({ gameName: 'Bad Disc', bootFailed: false }), t);
    }

    assert.equal(e.overlay.classList.contains('hidden'), false);
    assert.equal(e.detail.textContent, 'bootFailed.named:Bad Disc');
});
