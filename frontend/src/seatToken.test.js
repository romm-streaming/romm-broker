// Run with `npm test` in frontend/; no dependencies beyond Node itself.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { seatTokenRejected, shouldProbeToken } from './seatToken.js';

const answering = (status) => async () => ({ status });

test('401, 403, 404 and 409 mean the token is dead', async () => {
    for (const s of [401, 403, 404, 409]) {
        assert.equal(await seatTokenRejected('t', answering(s)), true, String(s));
    }
});

test('200 and 5xx keep retrying', async () => {
    for (const s of [200, 500, 502, 503]) {
        assert.equal(await seatTokenRejected('t', answering(s)), false, String(s));
    }
});

test('a network error keeps retrying', async () => {
    assert.equal(await seatTokenRejected('t', async () => { throw new TypeError('offline'); }), false);
});

test('the token is URL-encoded in the query', async () => {
    let url = '';
    await seatTokenRejected('a b&c', async (u) => { url = u; return { status: 200 }; });
    assert.equal(url, 'api/session/context?token=a%20b%26c');
});

test('only a socket that never opened is probed', () => {
    assert.equal(shouldProbeToken(false, 1006, false), true);
    assert.equal(shouldProbeToken(true, 1006, false), false);
    assert.equal(shouldProbeToken(false, 1008, false), false);
    assert.equal(shouldProbeToken(false, 1006, true), false);
});
