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
