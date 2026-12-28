// Run with `npm test` in frontend/; no dependencies beyond Node itself.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { showsResetButton, requestCoreOptionsReset } from './coreOptionsReset.js';

test('the controller sees the button when the emulator supports the reset', () => {
    assert.equal(showsResetButton({ userRole: 'controller', supportsSettingsReset: true }), true);
});

test('viewers never see it, whatever their permission', () => {
    assert.equal(showsResetButton({ userRole: 'viewer', userPermission: 'participant', supportsSettingsReset: true }), false);
    assert.equal(showsResetButton({ userRole: 'viewer', userPermission: 'readonly', supportsSettingsReset: true }), false);
});

test('an emulator without core options hides it from the controller', () => {
    assert.equal(showsResetButton({ userRole: 'controller', emulator: 'dolphin', supportsSettingsReset: false }), false);
});

test('a broker too old to send the flag, or no context, hides it', () => {
    assert.equal(showsResetButton({ userRole: 'controller' }), false);
    assert.equal(showsResetButton({ userRole: 'controller', emulator: 'retroarch' }), false);
    assert.equal(showsResetButton(null), false);
    assert.equal(showsResetButton(undefined), false);
});

test('a request posts the seat token to the reset route and accepts 202', async () => {
    const calls = [];
    const fetchImpl = async (url, init) => {
        calls.push({ url, init });
        return { ok: true, status: 202 };
    };
    assert.equal(await requestCoreOptionsReset(fetchImpl, 'a b&c'), true);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, 'api/retroarch/reset-options?token=a+b%26c');
    assert.equal(calls[0].init.method, 'POST');
});

test('a refusal is false', async () => {
    for (const status of [400, 403, 409, 500]) {
        const fetchImpl = async () => ({ ok: false, status });
        assert.equal(await requestCoreOptionsReset(fetchImpl, 't'), false, String(status));
    }
});

test('a network failure is false, not a throw', async () => {
    const fetchImpl = async () => {
        throw new TypeError('network down');
    };
    assert.equal(await requestCoreOptionsReset(fetchImpl, 't'), false);
});

import { resetPopoverPosition } from './coreOptionsReset.js';

const intersects = (pos, size, vh, r) => {
    const top = vh - pos.bottom - size.height;
    return pos.left < r.right && pos.left + size.width > r.left && top < r.bottom && top + size.height > r.top;
};

test('solo 1280x577: the popover stays off the Controls button', () => {
    const size = { width: 280, height: 185 };
    const btn = { left: 1074, right: 1102, top: 537, bottom: 565 };
    const row = { left: 1036, right: 1064, top: 473, bottom: 533 };
    const pos = resetPopoverPosition(btn, row, size, { width: 1280, height: 577 });
    assert.equal(intersects(pos, size, 577, row), false);
    assert.ok(pos.left >= 8 && pos.left + size.width <= 1280 - 8);
});

test('normal layout: the popover sits right of the reset button', () => {
    const size = { width: 280, height: 185 };
    const btn = { left: 400, right: 428, top: 700, bottom: 728 };
    const row = { left: 300, right: 330, top: 640, bottom: 690 };
    const pos = resetPopoverPosition(btn, row, size, { width: 1920, height: 1080 });
    assert.deepEqual(pos, { left: 436, bottom: 1080 - 728 });
});
