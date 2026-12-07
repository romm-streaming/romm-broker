// Run with `npm test` in frontend/; no dependencies beyond Node itself.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { seatTokenRejected } from './seatToken.js';

const answering = (status) => async () => ({ status });

test('401 and 409 mean the token is dead', async () => {
    for (const s of [401, 409]) {
        assert.equal(await seatTokenRejected('t', answering(s)), true, String(s));
    }
});

test('200, proxy 403/404 and 5xx keep retrying', async () => {
    for (const s of [200, 403, 404, 500, 502, 503]) {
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

test('a hung probe is aborted by a timeout signal and keeps retrying', async () => {
    let signal;
    const hung = (u, opts) => {
        signal = opts.signal;
        return new Promise((_, reject) => {
            if (signal.aborted) reject(signal.reason);
            signal.addEventListener('abort', () => reject(signal.reason));
        });
    };
    const orig = AbortSignal.timeout;
    let ms;
    AbortSignal.timeout = (n) => { ms = n; return AbortSignal.abort(); };
    try {
        assert.equal(await seatTokenRejected('t', hung), false);
    } finally {
        AbortSignal.timeout = orig;
    }
    assert.equal(signal.aborted, true);
    assert.equal(ms, 5000);
});
