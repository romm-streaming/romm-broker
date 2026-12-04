// Run with `npm test` in frontend/; no dependencies beyond Node itself.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { slotBadgesHTML, slotsOf } from './gamepadSlots.js';

test('one gamepad is its number, as the room always sent it', () => {
    assert.deepEqual(slotsOf(2), [2]);
});

test('several keep the order their pads take them in', () => {
    assert.deepEqual(slotsOf([3, 4]), [3, 4]);
});

test('no gamepad is an empty list', () => {
    assert.deepEqual(slotsOf(null), []);
    assert.deepEqual(slotsOf(undefined), []);
    assert.deepEqual(slotsOf([]), []);
});

test('anything that is no slot is left out', () => {
    assert.deepEqual(slotsOf([0, '2', true, 1.5, 3]), [3]);
    assert.deepEqual(slotsOf('1'), []);
});

const label = (n) => `Gamepad ${n}`;
const badge = (n) => `<span class="people-slot" title="Gamepad ${n}"><i class="fas fa-gamepad"></i>${n}</span>`;

test('a one-pad seat gets one badge', () => {
    assert.equal(slotBadgesHTML(2, label), badge(2));
});

test('a multi-pad seat gets a badge per slot, never NaN', () => {
    const html = slotBadgesHTML([2, 3], label);
    assert.equal(html, badge(2) + badge(3));
    assert.ok(!html.includes('NaN'));
});

test('a seat with no gamepad gets no badge', () => {
    assert.equal(slotBadgesHTML(null, label), '');
    assert.equal(slotBadgesHTML(undefined, label), '');
    assert.equal(slotBadgesHTML([], label), '');
});
