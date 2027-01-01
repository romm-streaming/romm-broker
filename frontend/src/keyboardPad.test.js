import test from 'node:test';
import assert from 'node:assert/strict';
import { createIndexTracker, reattachSelkiesInput, createKeyboardPad, indexOfPad, isMapped, isTextTarget, BUTTON_KEYS, PAD_ID } from './keyboardPad.js';

test('every button code presses its own standard button', () => {
    Object.entries(BUTTON_KEYS).forEach(([code, index]) => {
        const pad = createKeyboardPad();
        assert.ok(pad.press(code));
        const snap = pad.snapshot(0);
        snap.buttons.forEach((b, i) => assert.equal(b.pressed, i === index, `${code} -> ${i}`));
        assert.equal(snap.buttons[index].value, 1);
    });
});

test('axis keys move the sticks, opposite keys cancel', () => {
    const pad = createKeyboardPad();
    pad.press('KeyD');
    pad.press('KeyW');
    pad.press('ArrowLeft');
    pad.press('ArrowDown');
    assert.deepEqual(pad.snapshot(0).axes, [1, -1, -1, 1]);
    pad.press('KeyA');
    pad.press('ArrowRight');
    assert.deepEqual(pad.snapshot(0).axes, [0, -1, 0, 1]);
});

test('WASD drives the D-pad with the left stick, opposite keys cancel', () => {
    const held = (...codes) => {
        const pad = createKeyboardPad();
        codes.forEach(code => pad.press(code));
        const { axes, buttons } = pad.snapshot(0);
        return { axes: axes.slice(0, 2), dpad: [12, 13, 14, 15].filter(i => buttons[i].pressed) };
    };
    assert.deepEqual(held('KeyW'), { axes: [0, -1], dpad: [12] });
    assert.deepEqual(held('KeyS'), { axes: [0, 1], dpad: [13] });
    assert.deepEqual(held('KeyA'), { axes: [-1, 0], dpad: [14] });
    assert.deepEqual(held('KeyD'), { axes: [1, 0], dpad: [15] });
    assert.deepEqual(held('KeyA', 'KeyD'), { axes: [0, 0], dpad: [] });
    assert.deepEqual(held('KeyW', 'KeyS', 'KeyD'), { axes: [1, 0], dpad: [15] });
    assert.deepEqual(held('Numpad6'), { axes: [0, 0], dpad: [15] });
    assert.deepEqual(held('KeyA', 'KeyD', 'Numpad6'), { axes: [0, 0], dpad: [15] });
});

test('snapshot is gamepad shaped', () => {
    const snap = createKeyboardPad().snapshot(2);
    assert.equal(snap.id, PAD_ID);
    assert.equal(snap.index, 2);
    assert.equal(snap.connected, true);
    assert.equal(snap.mapping, 'standard');
    assert.equal(snap.buttons.length, 17);
    assert.equal(snap.axes.length, 4);
});

test('releaseAll clears every key and bumps the timestamp once', () => {
    const pad = createKeyboardPad();
    pad.press('KeyD');
    pad.press('KeyJ');
    const before = pad.snapshot(0).timestamp;
    assert.ok(pad.releaseAll());
    const snap = pad.snapshot(0);
    assert.ok(snap.timestamp > before);
    assert.deepEqual(snap.axes, [0, 0, 0, 0]);
    assert.ok(snap.buttons.every(b => !b.pressed));
    assert.equal(pad.releaseAll(), false);
});

test('timestamp bumps on change only', () => {
    const pad = createKeyboardPad();
    const t0 = pad.snapshot(0).timestamp;
    pad.press('KeyJ');
    const t1 = pad.snapshot(0).timestamp;
    assert.ok(t1 > t0);
    assert.equal(pad.press('KeyJ'), false);
    assert.equal(pad.snapshot(0).timestamp, t1);
    assert.ok(pad.release('KeyJ'));
    assert.ok(pad.snapshot(0).timestamp > t1);
    assert.equal(pad.release('KeyJ'), false);
});

test('unmapped codes are ignored', () => {
    const pad = createKeyboardPad();
    ['F5', 'Tab', 'KeyP', 'Space'].forEach((code) => {
        assert.equal(isMapped(code), false);
        assert.equal(pad.press(code), false);
    });
});

test('isTextTarget', () => {
    assert.ok(isTextTarget({ tagName: 'INPUT' }));
    assert.ok(isTextTarget({ tagName: 'textarea' }));
    assert.ok(isTextTarget({ tagName: 'DIV', isContentEditable: true }));
    assert.equal(isTextTarget({ tagName: 'BUTTON' }), false);
    assert.equal(isTextTarget(null), false);
    assert.equal(isTextTarget({ tagName: 'INPUT', id: 'overlayInput' }), false);
    assert.ok(isTextTarget({ tagName: 'INPUT', id: 'keyboard-input-assist' }));
});

test('indexOfPad finds the pad behind physical ones and holes', () => {
    assert.equal(indexOfPad([{ id: 'physical' }, null, { id: PAD_ID }], PAD_ID), 2);
    assert.equal(indexOfPad([{ id: 'physical' }, null], PAD_ID), -1);
    assert.equal(indexOfPad(null, PAD_ID), -1);
});

test('the index tracker reports a move, not the first sighting or after a reset', () => {
    const moves = [];
    const tracker = createIndexTracker((from, to) => moves.push([from, to]));
    tracker.seen(0);
    tracker.seen(0);
    tracker.seen(1);
    tracker.reset();
    tracker.seen(0);
    assert.deepEqual(moves, [[0, 1]]);
});

test('Selkies input is re-attached only when its context is attached', () => {
    const calls = [];
    const input = {
        inputAttached: true,
        detach_context: () => calls.push('detach'),
        attach_context: () => calls.push('attach'),
    };
    reattachSelkiesInput({ webrtcInput: input });
    assert.deepEqual(calls, ['detach', 'attach']);
    reattachSelkiesInput({ webrtcInput: { ...input, inputAttached: false } });
    reattachSelkiesInput({ webrtcInput: null });
    reattachSelkiesInput({});
    assert.equal(calls.length, 2);
});
