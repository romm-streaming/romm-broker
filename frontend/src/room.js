import '@fortawesome/fontawesome-free/css/all.min.css';
import './room.css';
import { getTranslator } from './translation.js';
import {
    MIN_TOUCH_OPACITY,
    STORAGE_KEY as TOUCH_OPACITY_KEY,
    applyTouchOpacity,
    parseTouchOpacity,
} from './touchOpacity.js';
import { showsMenuButton, toggleEmulatorMenu } from './emulatorMenu.js';
import { showsResetButton, requestCoreOptionsReset, resetPopoverPosition } from './coreOptionsReset.js';
import { slotsOf } from './gamepadSlots.js';
import { seatTokenRejected } from './seatToken.js';
import { createSwapGeneration, renderSwapView, swapViewForMessage, swapViewForPhase } from './gameSwap.js';
import {
    BUTTONS as REMAP_BUTTONS,
    CUSTOM as REMAP_CUSTOM,
    PRESETS as REMAP_PRESETS,
    STORAGE_PREFIX as REMAP_STORAGE_PREFIX,
    createController as createRemapController,
    installRemap,
    makeMapping,
    parseMapping,
    serializeMapping,
} from './gamepadRemap.js';
import { installGamepadHook, addProvider } from './gamepadHook.js';
import {
    createIndexTracker, createKeyboardPad, indexOfPad, isMapped, isTextTarget, reattachSelkiesInput, PAD_ID,
} from './keyboardPad.js';

// ---------------------------------------------------------------------------
// WebCodecs track plumbing: capture (MediaStreamTrack -> VideoFrame/AudioData for
// the encoders) and presentation (decoded VideoFrame -> MediaStreamTrack for a
// <video> element). The same two capabilities ship in three different shapes:
//
//   * Chromium exposes MediaStreamTrackProcessor and MediaStreamTrackGenerator on
//     Window only (non-standard), and both handle audio and video.
//   * Safari 18+ implements the standard, where MediaStreamTrackProcessor and
//     VideoTrackGenerator are exposed to a DedicatedWorker *only* and are
//     video-only; a MediaStreamTrack is transferred into the worker to reach them.
//   * Firefox has neither yet and intends to follow Safari, so it stays on the DOM
//     shims at the bottom of this block (as does Safari's audio, which the standard
//     processor does not cover).
//
// Note the shape difference: a VideoTrackGenerator *has* a .track, while a
// MediaStreamTrackGenerator *is* a track. Everything below is written against a
// { track, ... } pair so the paths stay interchangeable at the call sites.
// ---------------------------------------------------------------------------

const hasWindowTrackProcessor = (typeof MediaStreamTrackProcessor !== 'undefined');
const hasWindowTrackGenerator = (typeof MediaStreamTrackGenerator !== 'undefined');

// ---------------------------------------------------------------------------
// Camera orientation. Nothing downstream re-orients a frame (the receiver
// paints whatever arrives), so the sender has to hand the encoder upright
// pixels. Chromium stamps each VideoFrame with rotation/flip and applies them
// in drawImage. Mobile WebKit delivers sensor-fixed frames with no metadata
// at all, and the only thing that says which way is up is the window
// orientation relative to the one the sensor is upright in.
// ---------------------------------------------------------------------------

const hasFrameOrientation = typeof VideoFrame !== 'undefined'
    && typeof VideoFrame.prototype === 'object'
    && 'rotation' in VideoFrame.prototype;

// The window orientation at which the camera sensor delivers upright frames
// on the engines that hand its own orientation over.
const SENSOR_UPRIGHT_ORIENTATION = -90;

// Only mobile WebKit derives orientation: no frame metadata, but a numeric
// window.orientation to derive it from.
const canDeriveOrientation = () =>
    !hasFrameOrientation && typeof window.orientation === 'number';

// Clockwise degrees that make a sensor-orientation frame upright right now.
const deriveRotation = () =>
    ((window.orientation - SENSOR_UPRIGHT_ORIENTATION) % 360 + 360) % 360;

// Frames a worker-hosted generator may be behind before new ones are dropped, and
// the consecutive-drop count after which a generator is considered stalled for good.
const SINK_MAX_IN_FLIGHT = 3;
const SINK_STALL_DROP_LIMIT = 30;
// A worker that never reports its capabilities must not hang the media startup.
const MEDIA_WORKER_PROBE_TIMEOUT_MS = 3000;

// Hosts the DedicatedWorker-only halves of mediacapture-transform. Multiplexed by
// id so a single worker serves every capture source and every presentation sink.
const MEDIA_WORKER_SRC = `
const sources = new Map();
const sinks = new Map();
const MAX_IN_FLIGHT = ${SINK_MAX_IN_FLIGHT};
const STALL_DROP_LIMIT = ${SINK_STALL_DROP_LIMIT};

self.postMessage({
    type: 'caps',
    processor: (typeof MediaStreamTrackProcessor !== 'undefined'),
    generator: (typeof VideoTrackGenerator !== 'undefined')
});

async function startSource(id, track) {
    let reader;
    try {
        reader = new MediaStreamTrackProcessor({ track: track }).readable.getReader();
    } catch (err) {
        try { track.stop(); } catch (e) {}
        self.postMessage({ type: 'sourceFailed', id: id });
        return;
    }
    // Settles the page's rung choice before any frame: on failure it falls
    // through to its own processor in the same call instead of erroring later.
    self.postMessage({ type: 'sourceStarted', id: id });
    const state = { reader: reader, track: track, inFlight: 0 };
    sources.set(id, state);
    try {
        for (;;) {
            const result = await reader.read();
            if (result.done) break;
            const frame = result.value;
            // Stopped while a read was outstanding.
            if (sources.get(id) !== state) { frame.close(); return; }
            // The page has not drained what it already has, so this frame would only
            // add latency and pin GPU memory: drop it and keep reading fresher ones.
            if (state.inFlight >= MAX_IN_FLIGHT) { frame.close(); continue; }
            state.inFlight++;
            self.postMessage({ type: 'frame', id: id, frame: frame }, [frame]);
        }
    } catch (err) {}
    if (sources.get(id) === state) {
        sources.delete(id);
        try { track.stop(); } catch (e) {}
        self.postMessage({ type: 'sourceEnd', id: id });
    }
}

function stopSource(id) {
    const state = sources.get(id);
    if (!state) return;
    sources.delete(id);
    try { state.reader.cancel(); } catch (e) {}
    try { state.track.stop(); } catch (e) {}
}

function startSink(id) {
    let generator;
    try {
        generator = new VideoTrackGenerator();
    } catch (err) {
        self.postMessage({ type: 'sinkFailed', id: id });
        return;
    }
    sinks.set(id, { writer: generator.writable.getWriter(), drops: 0 });
    // The generator has a track rather than being one; the page needs it for
    // <video>.srcObject, and it is only reachable from here by transfer.
    self.postMessage({ type: 'sinkTrack', id: id, track: generator.track }, [generator.track]);
}

function presentToSink(id, frame) {
    const state = sinks.get(id);
    if (!state) { frame.close(); return; }
    // A generator whose consumer stopped pulling stays backpressured forever, so
    // drop rather than queue, and give the sink up once it is clearly stalled.
    if (state.writer.desiredSize !== null && state.writer.desiredSize <= 0) {
        frame.close();
        self.postMessage({ type: 'sinkAck', id: id });
        if (++state.drops >= STALL_DROP_LIMIT) {
            closeSink(id);
            self.postMessage({ type: 'sinkError', id: id });
        }
        return;
    }
    state.drops = 0;
    // write() consumes the frame on success; on rejection it does not, so it is
    // closed here to avoid leaking it.
    state.writer.write(frame).then(function () {
        self.postMessage({ type: 'sinkAck', id: id });
    }, function () {
        try { frame.close(); } catch (e) {}
        self.postMessage({ type: 'sinkAck', id: id });
        closeSink(id);
        self.postMessage({ type: 'sinkError', id: id });
    });
}

function closeSink(id) {
    const state = sinks.get(id);
    if (!state) return;
    sinks.delete(id);
    try { state.writer.close(); } catch (e) {}
}

self.onmessage = (e) => {
    const m = e.data;
    if (!m) return;
    switch (m.type) {
        case 'source': startSource(m.id, m.track); break;
        case 'sourceAck': {
            const state = sources.get(m.id);
            if (state && state.inFlight > 0) state.inFlight--;
            break;
        }
        case 'sourceStop': stopSource(m.id); break;
        case 'sink': startSink(m.id); break;
        case 'present': presentToSink(m.id, m.frame); break;
        case 'sinkClose': closeSink(m.id); break;
    }
};
`;

// Worklet for the shim capture path: hands raw channel data to the page, which
// packs it into AudioData. Kept tiny because it runs on the audio render thread.
const SHIM_AUDIO_WORKLET_SRC = `
registerProcessor('mstp-shim', class extends AudioWorkletProcessor {
    constructor() {
        super();
        // Handed a port, channel data goes straight to its holder (the socket
        // worker) instead of through the page.
        this.out = this.port;
        this.port.onmessage = (e) => {
            if (e.data && e.data.port) this.out = e.data.port;
        };
    }
    process(inputs) {
        const input = inputs[0];
        if (input && input.length > 0 && input[0] && input[0].length > 0) {
            this.out.postMessage(input);
        }
        return true;
    }
});
`;

let mediaWorker = null;
let mediaWorkerProbe = null;
let mediaWorkerSeq = 0;
// Set once the worker's processor failed to read a transferred track: a second
// track would fail the same way, so the worker capture rung is not offered again.
let mediaWorkerTrackUnsupported = false;
const mediaWorkerSources = new Map();
const mediaWorkerSinks = new Map();

// Which path a session settled on, said once: knowing that a client fell back to a
// canvas readback is the difference between explaining its CPU cost and guessing.
const loggedMediaPaths = new Set();
const logMediaPath = (message) => {
    if (loggedMediaPaths.has(message)) return;
    loggedMediaPaths.add(message);
    console.info(`[Media] ${message}`);
};

// Every client of the worker gives up when it dies; from then on callers fall back
// to the DOM shims and the canvas rather than restarting a worker that just failed.
const failMediaWorker = () => {
    mediaWorker = null;
    mediaWorkerProbe = Promise.resolve(null);
    const sources = Array.from(mediaWorkerSources.values());
    const sinks = Array.from(mediaWorkerSinks.values());
    mediaWorkerSources.clear();
    mediaWorkerSinks.clear();
    sources.forEach(source => source.onEnd(true));
    sinks.forEach(sink => sink.onFail());
};

// Create the shared media worker and resolve once it has reported which of the
// worker-only interfaces it actually has. Resolves null when there is no worker or
// it has neither, so callers can fall back without probing again.
const ensureMediaWorker = () => {
    if (mediaWorkerProbe) return mediaWorkerProbe;
    mediaWorkerProbe = new Promise((resolve) => {
        let worker;
        try {
            const workerURL = URL.createObjectURL(new Blob([MEDIA_WORKER_SRC], { type: 'text/javascript' }));
            worker = new Worker(workerURL);
            // The worker holds its own reference to the fetched script.
            URL.revokeObjectURL(workerURL);
        } catch (err) {
            console.warn('[Media] media worker unavailable:', err);
            resolve(null);
            return;
        }

        let settled = false;
        const settle = (caps) => {
            if (settled) return;
            settled = true;
            clearTimeout(probeTimer);
            if (!caps) {
                try { worker.terminate(); } catch (e) {}
            } else {
                mediaWorker = worker;
            }
            resolve(caps);
        };
        const probeTimer = setTimeout(() => settle(null), MEDIA_WORKER_PROBE_TIMEOUT_MS);

        worker.onerror = (event) => {
            if (!settled) {
                console.warn('[Media] media worker failed to start:', event.message || event);
                settle(null);
                return;
            }
            console.warn('[Media] media worker error:', event.message || event);
            try { worker.terminate(); } catch (e) {}
            failMediaWorker();
        };

        worker.onmessage = (e) => {
            const m = e.data;
            if (!m) return;
            switch (m.type) {
                case 'caps':
                    // Nothing worker-only here: not worth keeping the worker alive.
                    settle((m.processor || m.generator) ? m : null);
                    return;
                case 'frame': {
                    const source = mediaWorkerSources.get(m.id);
                    if (source) source.onFrame(m.frame);
                    else m.frame.close();
                    return;
                }
                case 'sourceStarted': {
                    const source = mediaWorkerSources.get(m.id);
                    if (source) source.onStart();
                    return;
                }
                case 'sourceEnd':
                case 'sourceFailed': {
                    if (m.type === 'sourceFailed') mediaWorkerTrackUnsupported = true;
                    const source = mediaWorkerSources.get(m.id);
                    if (source) source.onEnd(m.type === 'sourceFailed');
                    return;
                }
                case 'sinkTrack': {
                    const sink = mediaWorkerSinks.get(m.id);
                    if (sink) sink.onTrack(m.track);
                    else { try { m.track.stop(); } catch (err) {} }
                    return;
                }
                case 'sinkFailed':
                case 'sinkError': {
                    const sink = mediaWorkerSinks.get(m.id);
                    if (sink) sink.onFail();
                    return;
                }
                case 'sinkAck': {
                    const sink = mediaWorkerSinks.get(m.id);
                    if (sink) sink.onAck();
                    return;
                }
            }
        };
    });
    return mediaWorkerProbe;
};

// Standard capture path: the track is transferred into the worker, which reads it
// with the real MediaStreamTrackProcessor and transfers frames back one at a time.
// Resolves null when the worker cannot read the track, so the caller can take a
// page rung in the same call instead of erroring at the first read.
const createWorkerTrackProcessor = async (track) => {
    if (!mediaWorker) return null;
    // The page keeps the original track for the local preview and the enabled
    // toggle -- transferring it would detach it -- so the worker gets a clone.
    let clone;
    try {
        clone = track.clone();
    } catch (err) {
        console.warn('[Media] track clone failed:', err);
        return null;
    }

    const id = ++mediaWorkerSeq;
    let stopped = false;
    const stop = () => {
        if (stopped) return;
        stopped = true;
        mediaWorkerSources.delete(id);
        if (mediaWorker) mediaWorker.postMessage({ type: 'sourceStop', id });
        // A no-op once the clone has been transferred away; the worker stops its own.
        try { clone.stop(); } catch (err) {}
        // Lets a reader waiting on the next frame settle instead of hanging.
        if (streamController) { try { streamController.close(); } catch (err) {} }
    };

    let streamController = null;
    let settleStart = null;
    const started = new Promise((resolve) => { settleStart = resolve; });
    const readable = new ReadableStream({
        start(controller) {
            streamController = controller;
            mediaWorkerSources.set(id, {
                onStart() { settleStart(true); },
                onFrame(frame) {
                    if (stopped) { frame.close(); return; }
                    // Enqueue only what the encoder is keeping up with.
                    if (controller.desiredSize !== null && controller.desiredSize <= 0) frame.close();
                    else controller.enqueue(frame);
                    if (mediaWorker) mediaWorker.postMessage({ type: 'sourceAck', id });
                },
                onEnd(failed) {
                    settleStart(false);
                    mediaWorkerSources.delete(id);
                    if (stopped) return;
                    stopped = true;
                    try {
                        if (failed) controller.error(new Error('worker MediaStreamTrackProcessor failed'));
                        else controller.close();
                    } catch (err) {}
                }
            });
        },
        cancel() { stop(); }
    });

    try {
        mediaWorker.postMessage({ type: 'source', id, track: clone }, [clone]);
    } catch (err) {
        // No transferable MediaStreamTrack here after all.
        console.warn('[Media] track transfer failed:', err);
        mediaWorkerSources.delete(id);
        stopped = true;
        try { clone.stop(); } catch (e) {}
        return null;
    }

    if (!(await started)) return null;
    return { readable, close: stop };
};

// Shim capture path for engines with no processor at all (Firefox today).
const createShimVideoSource = (track, controller) => {
    const video = document.createElement('video');
    video.muted = true;
    video.playsInline = true;
    video.autoplay = true;
    video.disableRemotePlayback = true;
    // Visually inert but still in the DOM and painted: a fully detached <video> is
    // allowed to stop producing frames.
    video.style.cssText = 'position:fixed; top:0; left:0; width:1px; height:1px; opacity:0; pointer-events:none;';
    document.body.appendChild(video);
    video.srcObject = new MediaStream([track]);

    let closed = false;
    let usesFrameCallback = false;
    let handle = null;
    let canvas = null;
    let canvasCtx = null;
    let needsReadback = false;

    const teardown = () => {
        if (closed) return;
        closed = true;
        if (handle !== null) {
            if (usesFrameCallback) {
                try { video.cancelVideoFrameCallback(handle); } catch (err) {}
            } else {
                cancelAnimationFrame(handle);
            }
            handle = null;
        }
        try { video.srcObject = null; } catch (err) {}
        video.remove();
    };

    const schedule = () => {
        if (closed) return;
        usesFrameCallback = (typeof video.requestVideoFrameCallback === 'function');
        handle = usesFrameCallback ? video.requestVideoFrameCallback(onFrame) : requestAnimationFrame(onFrame);
    };

    function onFrame(now, metadata) {
        handle = null;
        if (closed) return;
        if (track.readyState === 'ended') {
            teardown();
            try { controller.close(); } catch (err) {}
            return;
        }
        // Skip the work entirely while the encoder is behind.
        const draining = (controller.desiredSize === null || controller.desiredSize > 0);
        if (draining && video.readyState >= 2 && video.videoWidth > 0) {
            const timestamp = Math.round(metadata && metadata.mediaTime != null
                ? metadata.mediaTime * 1e6
                : performance.now() * 1000);
            let frame = null;
            try {
                // Zero-copy where the engine takes a video element: no CPU readback.
                if (needsReadback) throw new Error('readback');
                frame = new VideoFrame(video, { timestamp });
            } catch (err) {
                // Engines that reject HTMLVideoElement fall back to a canvas readback,
                // latched so the rejection is not re-thrown on every single frame.
                needsReadback = true;
                if (!canvas) {
                    canvas = document.createElement('canvas');
                    canvasCtx = canvas.getContext('2d', { desynchronized: true, willReadFrequently: true });
                }
                if (canvas.width !== video.videoWidth || canvas.height !== video.videoHeight) {
                    canvas.width = video.videoWidth;
                    canvas.height = video.videoHeight;
                }
                try {
                    canvasCtx.drawImage(video, 0, 0);
                    frame = new VideoFrame(canvas, { timestamp });
                } catch (readbackErr) {
                    frame = null;
                }
            }
            if (frame) controller.enqueue(frame);
        }
        schedule();
    }

    const playback = video.play();
    if (playback && playback.catch) playback.catch(() => {});
    schedule();

    return teardown;
};

const createShimAudioSource = (track, controller) => {
    let closed = false;
    let audioCtx = null;
    let sourceNode = null;
    let workletNode = null;

    const teardown = () => {
        closed = true;
        if (workletNode) {
            workletNode.port.onmessage = null;
            try { workletNode.disconnect(); } catch (err) {}
            workletNode = null;
        }
        if (sourceNode) {
            try { sourceNode.disconnect(); } catch (err) {}
            sourceNode = null;
        }
        if (audioCtx) {
            const ctx = audioCtx;
            audioCtx = null;
            if (ctx.state !== 'closed') ctx.close().catch(() => {});
        }
    };

    (async () => {
        let workletURL = null;
        try {
            audioCtx = new (window.AudioContext || window.webkitAudioContext)();
            workletURL = URL.createObjectURL(new Blob([SHIM_AUDIO_WORKLET_SRC], { type: 'application/javascript' }));
            await audioCtx.audioWorklet.addModule(workletURL);
            if (closed) { teardown(); return; }

            sourceNode = audioCtx.createMediaStreamSource(new MediaStream([track]));
            workletNode = new AudioWorkletNode(audioCtx, 'mstp-shim');
            sourceNode.connect(workletNode);

            // AudioEncoder wants a gap-free, monotonic timeline, which a wall clock
            // read at message-delivery time does not give.
            let sampleCursor = 0;
            workletNode.port.onmessage = ({ data: channels }) => {
                if (closed || !channels || channels.length === 0) return;
                const numberOfFrames = channels[0].length;
                const numberOfChannels = channels.length;
                const timestamp = Math.round(sampleCursor / audioCtx.sampleRate * 1e6);
                sampleCursor += numberOfFrames;
                if (controller.desiredSize !== null && controller.desiredSize <= 0) return;

                // "f32" is the interleaved layout.
                const interleaved = new Float32Array(numberOfFrames * numberOfChannels);
                for (let i = 0; i < numberOfFrames; i++) {
                    for (let ch = 0; ch < numberOfChannels; ch++) {
                        interleaved[i * numberOfChannels + ch] = channels[ch][i];
                    }
                }
                controller.enqueue(new AudioData({
                    format: 'f32',
                    sampleRate: audioCtx.sampleRate,
                    numberOfFrames,
                    numberOfChannels,
                    timestamp,
                    data: interleaved
                }));
            };
        } catch (err) {
            teardown();
            try { controller.error(err); } catch (controllerErr) {}
        } finally {
            if (workletURL) URL.revokeObjectURL(workletURL);
        }
    })();

    return teardown;
};

const createShimTrackProcessor = (track) => {
    logMediaPath(`${track.kind} capture: DOM shim (no MediaStreamTrackProcessor in this browser).`);
    let teardown = () => {};
    let streamController = null;
    const readable = new ReadableStream({
        start(controller) {
            streamController = controller;
            teardown = (track.kind === 'video')
                ? createShimVideoSource(track, controller)
                : createShimAudioSource(track, controller);
        },
        cancel() { teardown(); }
    });
    return {
        readable,
        close: () => {
            teardown();
            // Lets a reader waiting on the next frame settle instead of hanging.
            try { streamController.close(); } catch (err) {}
        }
    };
};

// Capture side. Returns a MediaStreamTrackProcessor-alike: { readable, close() }.
// A worker reader keeps every frame off the page's thread, so it is asked first;
// the page's own processor is the rung below it, not above. The standard
// processor is worker-only and video-only, so audio starts at the page rung.
const createTrackProcessor = async (track) => {
    if (track.kind === 'video' && !mediaWorkerTrackUnsupported) {
        const caps = await ensureMediaWorker();
        if (caps && caps.processor) {
            const processor = await createWorkerTrackProcessor(track);
            if (processor) {
                logMediaPath('video capture: MediaStreamTrackProcessor in the media worker.');
                return processor;
            }
        }
    }
    if (hasWindowTrackProcessor) {
        try {
            const processor = new MediaStreamTrackProcessor({ track });
            logMediaPath(`${track.kind} capture: MediaStreamTrackProcessor on the page.`);
            // The native processor's readable ends with its track, so there is
            // nothing of our own to unwind.
            return { readable: processor.readable, close: () => {} };
        } catch (err) {
            console.warn('[Media] page MediaStreamTrackProcessor failed:', err);
        }
    }
    return createShimTrackProcessor(track);
};

// Chromium's generator, which is a track rather than having one.
const createWindowVideoSink = (onFail) => {
    let generator;
    let writer;
    try {
        generator = new MediaStreamTrackGenerator({ kind: 'video' });
        writer = generator.writable.getWriter();
    } catch (err) {
        console.warn('[Media] MediaStreamTrackGenerator unavailable:', err);
        if (generator) { try { generator.stop(); } catch (e) {} }
        return null;
    }

    let dead = false;
    let drops = 0;
    const die = () => {
        if (dead) return;
        dead = true;
        try { writer.close(); } catch (err) {}
        try { generator.stop(); } catch (err) {}
        if (onFail) onFail();
    };

    return {
        track: generator,
        get alive() { return !dead; },
        // Returns true when the sink took ownership of the frame.
        write(frame) {
            if (dead) return false;
            if (writer.desiredSize !== null && writer.desiredSize <= 0) {
                frame.close();
                if (++drops >= SINK_STALL_DROP_LIMIT) {
                    console.warn('[Media] video sink stalled; falling back to the canvas.');
                    die();
                }
                return true;
            }
            drops = 0;
            writer.write(frame).catch(() => {
                try { frame.close(); } catch (err) {}
                die();
            });
            return true;
        },
        close() {
            if (dead) return;
            dead = true;
            try { writer.close(); } catch (err) {}
            try { generator.stop(); } catch (err) {}
        }
    };
};

// Standard sink: the worker builds the generator and transfers its track back here
// for <video>.srcObject; decoded frames are transferred the other way.
const createWorkerVideoSink = async (onFail) => {
    if (!mediaWorker) return null;
    const id = ++mediaWorkerSeq;
    let dead = false;
    let inFlight = 0;

    const track = await new Promise((resolve) => {
        mediaWorkerSinks.set(id, {
            onTrack: resolve,
            onFail() {
                mediaWorkerSinks.delete(id);
                const wasLive = !dead;
                dead = true;
                resolve(null);
                if (wasLive && onFail) onFail();
            },
            onAck() { if (inFlight > 0) inFlight--; }
        });
        try {
            mediaWorker.postMessage({ type: 'sink', id });
        } catch (err) {
            console.warn('[Media] media worker sink request failed:', err);
            mediaWorkerSinks.delete(id);
            dead = true;
            resolve(null);
        }
    });
    if (!track) return null;

    const close = () => {
        if (dead) return;
        dead = true;
        mediaWorkerSinks.delete(id);
        if (mediaWorker) mediaWorker.postMessage({ type: 'sinkClose', id });
        try { track.stop(); } catch (err) {}
    };

    return {
        track,
        get alive() { return !dead; },
        write(frame) {
            if (dead) return false;
            // Backpressure: the worker acks each frame it hands to the generator.
            if (inFlight >= SINK_MAX_IN_FLIGHT) {
                frame.close();
                return true;
            }
            try {
                mediaWorker.postMessage({ type: 'present', id, frame }, [frame]);
                inFlight++;
            } catch (err) {
                try { frame.close(); } catch (e) {}
                close();
                if (onFail) onFail();
            }
            return true;
        },
        close
    };
};

// Presentation side. Resolves to { track, write(frame), close() }, or null when the
// browser has no generator at all and the caller should paint a canvas instead.
// onFail is called if a live sink dies later, so the caller can go back to canvas.
// The worker's VideoTrackGenerator outranks the page's MediaStreamTrackGenerator,
// so the worker is asked first and the page generator is taken only once it has
// reported it holds no generator of its own.
const createVideoSink = async (onFail) => {
    const caps = await ensureMediaWorker();
    if (caps && caps.generator) {
        const sink = await createWorkerVideoSink(onFail);
        if (sink) {
            logMediaPath('video sink: VideoTrackGenerator in the media worker.');
            return sink;
        }
    }
    if (hasWindowTrackGenerator) {
        const sink = createWindowVideoSink(onFail);
        if (sink) {
            logMediaPath('video sink: MediaStreamTrackGenerator on the page.');
            return sink;
        }
    }
    logMediaPath('video sink: 2D canvas - no track generator in this browser, so every '
        + 'frame is drawn by hand instead of being handed to a <video> element.');
    return null;
};

const MSG_TYPE = {
    VIDEO_FRAME: 0x01,
    AUDIO_FRAME: 0x02,
    VIDEO_CONFIG: 0x03,
    PCM_FRAME: 0x04,
};

// ---------------------------------------------------------------------------
// Room socket in a worker. The page's thread is otherwise between the socket
// and every remote voice: anything occupying it -- a getUserMedia prompt, a
// start-menu render -- stops audio being delivered for as long as it lasts.
// Here the worker owns the WebSocket, decodes AUDIO_FRAME (Opus) itself, and
// hands PCM straight down a port to the speaking tile's worklet; PCM_FRAME is
// upsampled the same way. Everything else -- JSON control, video -- reaches
// the page unchanged, and sends keep their order through the worker's port.
// The microphone runs here too: capture frames arrive over a transferred
// track-processor stream or the capture worklet's port, are encoded in this
// worker, and leave framed -- so a stalled page delays outgoing voice no
// more than incoming.
// Gecko still routes a worker's WebSocket delivery through the page's main
// thread, so there a page stall costs what the playback buffer cannot cover;
// Chromium and WebKit deliver to the worker directly.
// ---------------------------------------------------------------------------

const ROOM_SOCKET_WORKER_SRC = `
const AUDIO_FRAME = ${MSG_TYPE.AUDIO_FRAME};
const PCM_FRAME = ${MSG_TYPE.PCM_FRAME};
let ws = null;
const ports = new Map();
const muted = new Set();
const decoders = new Map();
const idDecoder = new TextDecoder();
const hasAudioDecoder = (typeof AudioDecoder !== 'undefined');

function portFor(publicId) {
    const port = ports.get(publicId);
    return (port && !muted.has(publicId)) ? port : null;
}

function decoderFor(publicId) {
    let dec = decoders.get(publicId);
    if (dec && dec.state === 'configured') return dec;
    if (dec) { try { dec.close(); } catch (e) {} }
    dec = new AudioDecoder({
        output: (frame) => {
            const port = portFor(publicId);
            if (!port) { frame.close(); return; }
            const pcm = new Float32Array(frame.allocationSize({ planeIndex: 0, format: 'f32' }) / 4);
            frame.copyTo(pcm, { planeIndex: 0, format: 'f32' });
            frame.close();
            port.postMessage(pcm, [pcm.buffer]);
        },
        // A fresh decoder recovers on the next packet.
        error: () => { decoders.delete(publicId); },
    });
    dec.configure({ codec: 'opus', sampleRate: 48000, numberOfChannels: 1 });
    decoders.set(publicId, dec);
    return dec;
}

// True when the frame was consumed here; anything else goes to the page.
function divertAudio(data) {
    if (data.byteLength < 10) return false;
    const type = new Uint8Array(data, 8, 1)[0];
    if (type !== AUDIO_FRAME && type !== PCM_FRAME) return false;
    const publicId = idDecoder.decode(new Uint8Array(data, 0, 8));
    if (!ports.has(publicId)) return false;
    if (muted.has(publicId)) return true;
    if (type === AUDIO_FRAME) {
        if (!hasAudioDecoder) return false;
        try {
            decoderFor(publicId).decode(new EncodedAudioChunk({
                type: 'key', timestamp: performance.now() * 1000, data: data.slice(10) }));
        } catch (err) {
            const dec = decoders.get(publicId);
            if (dec) { decoders.delete(publicId); try { dec.close(); } catch (e) {} }
        }
        return true;
    }
    // 16 kHz mono int16 from an iOS sender, tripled to the 48 kHz context rate.
    const int16 = new Int16Array(data.slice(9));
    const pcm = new Float32Array(int16.length * 3);
    for (let i = 0; i < int16.length; i++) {
        const s = int16[i] < 0 ? int16[i] / 0x8000 : int16[i] / 0x7FFF;
        const at = i * 3;
        pcm[at] = s; pcm[at + 1] = s; pcm[at + 2] = s;
    }
    const port = portFor(publicId);
    if (port) port.postMessage(pcm, [pcm.buffer]);
    return true;
}

// Microphone uplink: capture frames reach this worker directly (a
// transferred track-processor stream, or the capture worklet's port), are
// encoded here, and go out framed -- a stalled page then delays outgoing
// voice no more than incoming.
let micEncoder = null, micActive = false, micId = null, micCursor = 0;
const hasAudioEncoder = (typeof AudioEncoder !== 'undefined');

function micEnsureEncoder() {
    if (!hasAudioEncoder) return null;
    if (micEncoder && micEncoder.state === 'configured') return micEncoder;
    if (micEncoder) { try { micEncoder.close(); } catch (e) {} }
    micEncoder = new AudioEncoder({
        output: (chunk) => {
            if (!micActive || !micId || !ws || ws.readyState !== 1) return;
            const msg = new Uint8Array(10 + chunk.byteLength);
            msg.set(micId, 0);
            msg[8] = AUDIO_FRAME;
            msg[9] = 0x00;
            chunk.copyTo(msg.subarray(10));
            try { ws.send(msg.buffer); } catch (err) {}
        },
        error: () => { micEncoder = null; },
    });
    micEncoder.configure({ codec: 'opus', sampleRate: 48000, numberOfChannels: 1, bitrate: 128000 });
    return micEncoder;
}

function micEncode(frame) {
    const enc = micActive ? micEnsureEncoder() : null;
    if (enc) { try { enc.encode(frame); } catch (err) {} }
    frame.close();
}

self.onmessage = (e) => {
    const m = e.data;
    if (m.type === 'micState') {
        if (m.active !== undefined) micActive = !!m.active;
        if (m.id !== undefined) micId = m.id;
        return;
    }
    if (m.type === 'micStream') {
        const reader = m.readable.getReader();
        (async () => {
            for (;;) {
                let r;
                try { r = await reader.read(); } catch (err) { break; }
                if (r.done) break;
                micEncode(r.value);
            }
        })();
        return;
    }
    if (m.type === 'micPort') {
        // Channel arrays from the capture worklet; mono, at its context rate.
        const rate = m.sampleRate || 48000;
        micCursor = 0;
        m.port.onmessage = (ev) => {
            const channels = ev.data;
            if (!micActive || !channels || !channels[0]) return;
            const n = channels[0].length;
            const frame = new AudioData({
                format: 'f32', sampleRate: rate, numberOfFrames: n,
                numberOfChannels: 1,
                timestamp: Math.round(micCursor / rate * 1e6), data: channels[0] });
            micCursor += n;
            micEncode(frame);
        };
        return;
    }
    if (m.type === 'micStop') {
        micActive = false;
        if (micEncoder) { try { micEncoder.close(); } catch (err) {} micEncoder = null; }
        return;
    }
    if (m.type === 'audioPort') { ports.set(m.publicId, m.port); return; }
    if (m.type === 'audioState') { m.active ? muted.delete(m.publicId) : muted.add(m.publicId); return; }
    if (m.type === 'audioClose') {
        ports.delete(m.publicId);
        muted.delete(m.publicId);
        const dec = decoders.get(m.publicId);
        if (dec) { decoders.delete(m.publicId); try { dec.close(); } catch (err) {} }
        return;
    }
    if (m.type === 'open') {
        ws = new WebSocket(m.url);
        ws.binaryType = 'arraybuffer';
        ws.onopen = () => self.postMessage({ type: 'open' });
        ws.onerror = () => self.postMessage({ type: 'error' });
        ws.onclose = (ev) => {
            self.postMessage({ type: 'close', code: ev.code, reason: ev.reason, wasClean: ev.wasClean });
            ws = null;
        };
        ws.onmessage = (ev) => {
            const d = ev.data;
            if (d instanceof ArrayBuffer) {
                if (divertAudio(d)) return;
                self.postMessage({ type: 'message', data: d }, [d]);
                return;
            }
            self.postMessage({ type: 'message', data: d });
        };
        return;
    }
    if (!ws) return;
    if (m.type === 'send') {
        try { ws.send(m.data); } catch (err) { /* a closing socket reports through onclose */ }
        return;
    }
    if (m.type === 'close') { try { ws.close(m.code, m.reason); } catch (err) {} }
};
`;

// A WebSocket-shaped handle onto the socket the worker owns. Call sites keep
// the API they had; only the thread the bytes are read on changes.
class RoomSocket {
    constructor(url) {
        this.readyState = WebSocket.CONNECTING;
        this.binaryType = 'arraybuffer';
        this.onopen = this.onmessage = this.onerror = this.onclose = null;
        this._listeners = {};
        // Called instead of onclose when the worker itself dies before it ever
        // spoke: a policy that blocks blob workers reports there, not as a
        // synchronous throw, and the caller retries on a page socket.
        this.onworkerdead = null;
        this._workerSpoke = false;
        const workerURL = URL.createObjectURL(new Blob([ROOM_SOCKET_WORKER_SRC], { type: 'text/javascript' }));
        try {
            this._worker = new Worker(workerURL);
        } finally {
            URL.revokeObjectURL(workerURL);
        }
        this._worker.onmessage = (e) => {
            const m = e.data;
            this._workerSpoke = true;
            if (m.type === 'message') {
                const ev = { data: m.data };
                if (this.onmessage) this.onmessage(ev);
                this._emit('message', ev);
                return;
            }
            if (m.type === 'open') {
                this.readyState = WebSocket.OPEN;
                if (this.onopen) this.onopen();
                this._emit('open', {});
                return;
            }
            if (m.type === 'error') { if (this.onerror) this.onerror(m); this._emit('error', m); return; }
            if (m.type === 'close') {
                this.readyState = WebSocket.CLOSED;
                if (this.onclose) this.onclose(m);
                this._emit('close', m);
                this._retire();
            }
        };
        // A worker that died reports like a failed socket, not a silent hang.
        this._worker.onerror = (event) => {
            if (this.readyState === WebSocket.CLOSED) return;
            this.readyState = WebSocket.CLOSED;
            this._retire();
            if (!this._workerSpoke && this.onworkerdead) { this.onworkerdead(event); return; }
            if (this.onerror) this.onerror(event);
            if (this.onclose) this.onclose({ code: 1006, reason: '', wasClean: false });
        };
        this._worker.postMessage({ type: 'open', url });
    }

    send(data) {
        if (this.readyState !== WebSocket.OPEN) return;
        if (typeof data === 'string') {
            this._worker.postMessage({ type: 'send', data });
            return;
        }
        // An ArrayBuffer is transferred rather than copied, so a caller must
        // not keep it; a view is copied.
        const buf = data instanceof ArrayBuffer ? data
            : ArrayBuffer.isView(data)
                ? data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength)
                : data;
        this._worker.postMessage({ type: 'send', data: buf }, [buf]);
    }

    close(code, reason) {
        this.readyState = WebSocket.CLOSING;
        try { this._worker.postMessage({ type: 'close', code, reason }); } catch (err) { /* already gone */ }
        this._retire();
    }

    // Transfers a native track-processor stream for the worker to read,
    // encode and send: the whole microphone chain then skips the page.
    connectMicStream(readable) {
        try { this._worker.postMessage({ type: 'micStream', readable }, [readable]); } catch (err) {}
    }

    // The capture worklet's line, for engines with no page processor.
    connectMicPort(port, sampleRate) {
        try { this._worker.postMessage({ type: 'micPort', port, sampleRate }, [port]); } catch (err) {}
    }

    setMicActive(active) {
        try { this._worker.postMessage({ type: 'micState', active }); } catch (err) {}
    }

    setMicId(idBytes) {
        try { this._worker.postMessage({ type: 'micState', id: idBytes }); } catch (err) {}
    }

    stopMic() {
        try { this._worker.postMessage({ type: 'micStop' }); } catch (err) {}
    }

    addEventListener(type, fn) {
        (this._listeners[type] || (this._listeners[type] = [])).push(fn);
    }

    removeEventListener(type, fn) {
        const list = this._listeners[type];
        if (!list) return;
        const at = list.indexOf(fn);
        if (at >= 0) list.splice(at, 1);
    }

    // Calls every listener for the type; one throwing does not stop the rest.
    _emit(type, ev) {
        const list = this._listeners[type];
        if (!list) return;
        for (const fn of list.slice()) {
            try { fn(ev); } catch (err) {}
        }
    }

    // Hands the worker a speaking tile's line into its playback worklet.
    connectAudio(publicId, port) {
        try { this._worker.postMessage({ type: 'audioPort', publicId, port }, [port]); } catch (err) {}
    }

    setAudioActive(publicId, active) {
        try { this._worker.postMessage({ type: 'audioState', publicId, active }); } catch (err) {}
    }

    closeAudio(publicId) {
        try { this._worker.postMessage({ type: 'audioClose', publicId }); } catch (err) {}
    }

    // Ends the worker once, whichever side closed the socket.
    _retire() {
        if (this._retiring) return;
        this._retiring = true;
        setTimeout(() => { try { this._worker.terminate(); } catch (err) {} }, 2000);
    }
}

function applyTranslations(scope, t) {
  scope.querySelectorAll('[data-i18n]').forEach(el => {
    const key = el.getAttribute('data-i18n');
    el.innerHTML = t(key);
  });
  scope.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
    const key = el.getAttribute('data-i18n-placeholder');
    el.placeholder = t(key);
  });
  scope.querySelectorAll('[data-i18n-title]').forEach(el => {
    const key = el.getAttribute('data-i18n-title');
    el.title = t(key);
  });
}

document.addEventListener('DOMContentLoaded', async () => {
    const translator = getTranslator(navigator.language);
    const t = translator.t;
    document.title = t('pageTitle');

    // Bootstrap: resolve the arrival into our role and personal token. A
    // ?token= is a seat we already hold. An ?invite= is a shared link that
    // seats us on first use; the seat it hands back is kept for this tab so
    // a reload lands in the same seat instead of taking another.
    const params = new URLSearchParams(window.location.search);
    const arrivalToken = params.get('token');
    const inviteToken = params.get('invite');
    const seatKey = inviteToken ? `collab_seat_${inviteToken}` : null;
    const query = new URLSearchParams();
    if (arrivalToken) {
        query.set('token', arrivalToken);
    } else if (seatKey && sessionStorage.getItem(seatKey)) {
        query.set('token', sessionStorage.getItem(seatKey));
    } else if (inviteToken) {
        query.set('invite', inviteToken);
    }
    let COLLAB_DATA;
    try {
        const queryString = query.toString();
        const resp = await fetch(`api/session/context${queryString ? `?${queryString}` : ''}`);
        if (!resp.ok) throw new Error((await resp.json().catch(() => ({}))).detail || `HTTP ${resp.status}`);
        COLLAB_DATA = await resp.json();
        if (seatKey) sessionStorage.setItem(seatKey, COLLAB_DATA.userToken);
    } catch (err) {
        console.error('Session context unavailable:', err);
        document.getElementById('disconnection-overlay').classList.remove('hidden');
        document.querySelector('#disconnection-overlay h2').textContent = t('noSession.title');
        document.getElementById('disconnection-detail').textContent = `${t('noSession.message')} (${err.message})`;
        return;
    }

    const applyPageTitle = () => {
        document.title = COLLAB_DATA.gameName || t('pageTitle');
    };
    applyPageTitle();

    const swapEls = {
        overlay: document.getElementById('game-swap-overlay'),
        title: document.getElementById('game-swap-title'),
        detail: document.getElementById('game-swap-detail'),
    };
    let swapState = 'hidden';
    // Set once appendChatMessage exists; a swap view arriving earlier has no chat to write to.
    let postSwapKeptNotice = () => {};
    // Rebound next to setResetPopover.
    let closeResetPopover = () => {};
    const applyGameSwap = (view) => {
        if (!view) return;
        swapState = view.state;
        renderSwapView(swapEls, view, t);
        // The popover sits above the overlay, and a reset confirmed mid-swap gets a 409.
        if (view.state !== 'hidden') closeResetPopover();
        if (view.oldGameKept) postSwapKeptNotice();
    };
    // Rebound later; keeps the swap block independent of declaration order.
    let updateEmulatorMenuButton = () => {};
    let updateResetButton = () => {};
    const swapGeneration = createSwapGeneration();
    // The seat token path mints no new seat.
    const refreshGameContext = async () => {
        const id = swapGeneration.begin();
        try {
            const resp = await fetch(`api/session/context?token=${encodeURIComponent(COLLAB_DATA.userToken)}`);
            if (!resp.ok) throw new Error(`context returned HTTP ${resp.status}`);
            const ctx = await resp.json();
            if (!swapGeneration.isCurrent(id)) return;
            COLLAB_DATA.gameName = ctx.gameName;
            COLLAB_DATA.emulator = ctx.emulator;
            COLLAB_DATA.supportsSettingsReset = ctx.supportsSettingsReset;
            COLLAB_DATA.settingsResetPending = ctx.settingsResetPending;
            applyPageTitle();
            updateEmulatorMenuButton();
            updateResetButton();
            applyGameSwap(swapViewForPhase(ctx.phase, swapState));
        } catch (err) {
            console.warn('[Swap] context refresh failed:', err);
        }
    };
    applyGameSwap(swapViewForPhase(COLLAB_DATA.phase, swapState));
    document.getElementById('session-frame').dataset.src = COLLAB_DATA.iframeSrc;

    // A solo session hides chat, webcam and mic: nobody is there to use them.
    // The flag only sets the baseline. Presence can reveal the comms surface
    // but never hide it, so someone arriving on an invite link into a session
    // launched as singleplayer still lands somewhere they can talk.
    // Solo, the only chrome left is the invite tile in the corner of the
    // stream. It shows itself for a moment on entering solo mode so people
    // know it is there, then stays hidden until the corner is hovered.
    const SOLO_INVITE_PEEK_MS = 4000;
    let soloPeekTimer = null;
    const applyCommsVisibility = (viewers) => {
        const onlineCount = Array.isArray(viewers)
            ? viewers.filter((u) => u.online).length
            : 0;
        const visible = Boolean(COLLAB_DATA.multiplayer) || onlineCount > 1;
        const wasSolo = document.body.classList.contains('solo-mode');
        document.body.classList.toggle('solo-mode', !visible);
        if (!visible && !wasSolo) {
            document.body.classList.add('solo-peek');
            clearTimeout(soloPeekTimer);
            soloPeekTimer = setTimeout(() => document.body.classList.remove('solo-peek'), SOLO_INVITE_PEEK_MS);
        }
    };
    applyCommsVisibility(null);

    if (COLLAB_DATA.userPermission === 'readonly') {
        const localContainer = document.getElementById('local-user-container');
        if (localContainer) {
            localContainer.style.display = 'none';
        }
    }

    if (COLLAB_DATA.userRole === 'viewer') {
        const sourceBox = document.getElementById('gamepad-source-box');
        if (sourceBox) {
            sourceBox.style.display = 'none';
        }
    }


    let localStream = null;
    let audioEncoder = null;
    let videoEncoder = null;
    let audioProcessor = null;
    let videoProcessor = null;
    let remoteStreams = {};
    let mediaInitialized = false;
    let isInitializingMedia = false;
    let isMicOn = false;
    let isWebcamOn = false;
    // Set by a keyframe_request: a viewer lost one of our video frames and
    // cannot decode anything after it until the next keyframe.
    let keyFrameRequested = false;
    let preferredMicId = localStorage.getItem('collab_preferredMicId') || null;
    let preferredCamId = localStorage.getItem('collab_preferredCamId') || null;
    let localAudioAnalyser = null;
    let localAudioContext = null;
    let localSpeakingData = null;
    let animationFrameId = null;
    // Matches the tile size in room.css and the remote canvas below.
    const WEBCAM_WIDTH = 240;
    const WEBCAM_HEIGHT = 180;
    // Retro games mix far louder than a webcam mic, so a first visit starts the
    // game below full. A saved level wins, including 0 from RomM's bar.
    const DEFAULT_STREAM_VOLUME = 0.6;
    const savedVolume = parseFloat(localStorage.getItem('collab_iframe_volume'));
    let lastKnownVolume = Number.isFinite(savedVolume) ? savedVolume : DEFAULT_STREAM_VOLUME;
    let isIframeMuted = false;

    // RomM is normally same-origined under its SUBFOLDER, but it can also run
    // on its own hostname, so the parent's origin is whatever framed this page.
    // Pinning to it keeps the relay off a wildcard target without breaking the
    // cross-origin mount.
    let parentOrigin = null;
    if (window.parent !== window && document.referrer) {
        try {
            parentOrigin = new URL(document.referrer).origin;
        } catch (err) {
            console.warn('[Room] could not read the parent origin from the referrer:', err);
        }
    }

    const sendVolumeToIframe = () => {
        const iframe = document.getElementById('session-frame');
        if (iframe && iframe.contentWindow) {
            const vol = isIframeMuted ? 0 : lastKnownVolume;
            iframe.contentWindow.postMessage({ type: 'setVolume', value: vol }, window.location.origin);
            if (isIframeMuted) iframe.contentWindow.postMessage({ type: 'setMute', value: true }, window.location.origin);
        }
    };

    // Arrivals on an invite link have no RomM window around this one, so the
    // fader in the bar is their only way to turn the game down. RomM arrivals
    // see it as well, alongside the parent bar's own volume control.
    const streamVolume = document.getElementById('stream-volume');
    const roomTools = document.getElementById('room-tools');
    const streamMuteBtn = document.getElementById('stream-mute-btn');
    const streamVolumeSlider = document.getElementById('stream-volume-slider');
    const syncStreamVolumeControls = () => {
        streamMuteBtn.querySelector('i').className = isIframeMuted ? 'fas fa-volume-mute' : 'fas fa-volume-up';
        streamMuteBtn.classList.toggle('inactive', isIframeMuted);
        streamVolumeSlider.value = isIframeMuted ? 0 : lastKnownVolume;
    };
    if (inviteToken) document.body.classList.add('invited');
    syncStreamVolumeControls();
    streamVolumeSlider.addEventListener('input', (e) => {
        const value = parseFloat(e.target.value);
        isIframeMuted = value === 0;
        if (!isIframeMuted) {
            lastKnownVolume = value;
            localStorage.setItem('collab_iframe_volume', lastKnownVolume);
        }
        syncStreamVolumeControls();
        sendVolumeToIframe();
    });
    streamMuteBtn.addEventListener('click', () => {
        isIframeMuted = !isIframeMuted;
        syncStreamVolumeControls();
        sendVolumeToIframe();
    });

    // RomM's control bar owns game volume: it sits outside this frame and
    // cannot reach the stream across origins, so its volume and mute arrive
    // here as messages and are relayed on. Announcing on load is how the
    // parent learns it has somewhere to send them.
    window.addEventListener('message', (event) => {
        if (event.source !== window.parent) return;
        if (parentOrigin && event.origin !== parentOrigin) {
            console.warn('[Room] ignoring a parent message from an unexpected origin:', event.origin);
            return;
        }
        const data = event.data;
        if (!data || typeof data !== 'object') return;
        if (data.type === 'setVolume') {
            const value = Number(data.value);
            if (!Number.isFinite(value)) return;
            lastKnownVolume = Math.min(1, Math.max(0, value));
            localStorage.setItem('collab_iframe_volume', lastKnownVolume);
            isIframeMuted = lastKnownVolume === 0;
        } else if (data.type === 'setMute') {
            isIframeMuted = Boolean(data.value);
        } else {
            return;
        }
        syncStreamVolumeControls();
        sendVolumeToIframe();
    });

    if (window.parent !== window) {
        window.parent.postMessage({ type: 'roomReady' }, parentOrigin || '*');
    }

    const handlePageInteraction = () => {
        setTimeout(sendVolumeToIframe, 500);
        ['click', 'keydown', 'touchstart'].forEach(e => document.removeEventListener(e, handlePageInteraction));
    };
    ['click', 'keydown', 'touchstart'].forEach(e => document.addEventListener(e, handlePageInteraction));
    window.addEventListener('blur', handlePageInteraction);

    let ws;
    let reconnectTimer = null;
    let reconnectAttempts = 0;
    let socketOpened = false;
    let sessionEnded = false;
    const MAX_RECONNECT_ATTEMPTS = 8;
    let username = localStorage.getItem('collab_username');
    // Use the server-provided name and skip the join prompt; the prompt only
    // remains as a fallback when no name came with the token.
    if (COLLAB_DATA.username) {
        username = COLLAB_DATA.username;
        sessionStorage.setItem('collab_hasJoined_' + COLLAB_DATA.sessionId, 'true');
    }
    let isChatOpen = false;
    let messageStore = {};
    // A long-lived room otherwise grows messageStore and the chat DOM
    // forever -- both are pruned to this many most-recent entries.
    const MAX_STORED_MESSAGES = 200;
    let replyingTo = null;
    // How long a peeked message stays up, how many stack before the oldest
    // goes, and how long an invite button shows its copied/failed text.
    const PEEK_LIFETIME_MS = 6000;
    const MAX_PEEK_BUBBLES = 3;
    const INVITE_FLASH_MS = 1200;
    let notificationAudioCtx;
    let gamepadIcons = {};
    let mkIcon = null;
    const GAMEPAD_COUNT = 4;
    let currentUserState = [];
    let mediaIdToPublicIdMap = {};
    let currentDesignatedSpeaker = null;
    let localMediaId = null;
    let localMediaIdBytes = null;
    const textEncoder = new TextEncoder();
    let clientResolutions = {};
    let isResolutionLocked = false;
    let currentMkOwner = null;

    const applyAutoResolution = () => {
        if (COLLAB_DATA.userRole !== 'controller') return;
        const targetPublicId = currentMkOwner || COLLAB_DATA.userPublicId;
        const iframe = document.getElementById('session-frame');
        if (!iframe || !iframe.contentWindow) return;

        if (isResolutionLocked) return;

        if (targetPublicId === COLLAB_DATA.userPublicId) {
            console.log("[Controller] MK owner is controller. Resetting resolution to window.");
            iframe.contentWindow.postMessage({ type: 'resetResolutionToWindow' }, window.location.origin);
        } else {
            const res = clientResolutions[targetPublicId];
            if (res) {
                console.log(`[Controller] Auto-syncing resolution to MK owner (${targetPublicId}): ${res.width}x${res.height}`);
                iframe.contentWindow.postMessage({ type: 'setManualResolution', width: res.width, height: res.height }, window.location.origin);
            }
        }
    };

    const videoToggleHandle = document.getElementById('video-toggle-handle');
    let isVideoGridVisible = true;
    const settingsModalOverlay = document.getElementById('settings-modal-overlay');
    const settingsModalCloseBtn = document.getElementById('settings-modal-close');
    const usernameModalOverlay = document.getElementById('username-modal-overlay');
    const renameModalOverlay = document.getElementById('rename-modal-overlay');
    const audioInputSelect = document.getElementById('audio-input-select');
    const videoInputSelect = document.getElementById('video-input-select');
    const reloadStreamBtn = document.getElementById('reload-stream-btn');
    const emulatorMenuBtn = document.getElementById('emulator-menu-btn');
    // Stays hidden as it ships until the first state_update says who holds
    // mouse and keyboard; nobody can be offered the mode before that is known.
    const gamingModeBtn = document.getElementById('gaming-mode-btn');
    const videoGrid = document.getElementById('video-grid');
    const videoStrip = document.getElementById('video-strip');
    const videoGridContent = document.getElementById('video-grid-content');
    const localVideo = document.getElementById('local-video');
    const localContainer = document.getElementById('local-user-container');
    const toggleMicBtn = document.getElementById('toggle-mic-btn');
    const toggleVideoBtn = document.getElementById('toggle-video-btn');
    const settingsBtn = document.getElementById('settings-btn');
    const chatForm = document.getElementById('chat-form');
    const chatInput = document.getElementById('chat-input');
    const chatDock = document.getElementById('chat-dock');
    const chatTab = document.getElementById('chat-tab');
    const chatScroll = document.getElementById('chat-messages-scroll');
    const chatPeek = document.getElementById('chat-peek');
    const inviteTile = document.getElementById('invite-tile');
    const inviteBtn = document.getElementById('invite-btn');

    localContainer.dataset.userPublicId = COLLAB_DATA.userPublicId;

    const initNotificationAudio = () => {
        if (notificationAudioCtx) return;
        try {
            notificationAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
            console.log('Notification AudioContext initialized.');
        } catch (e) {
            console.error("Web Audio API is not supported in this browser.", e);
        }
    };

    // Tile contexts start suspended until a gesture; any gesture wakes them.
    const unlockAllAudio = () => {
        Object.values(remoteStreams).forEach(stream => {
            if (stream.audioContext && !stream.audioMuted && stream.audioContext.state === 'suspended') {
                stream.audioContext.resume().catch(() => {});
            }
        });
    };
    document.addEventListener('pointerdown', unlockAllAudio, true);
    document.addEventListener('keydown', unlockAllAudio, true);


    const audioWorkletCode = `
      class AudioPlayerProcessor extends AudioWorkletProcessor {
        constructor() {
          super();
          this.audioBufferQueue = [];
          this.currentAudioData = null;
          this.currentDataOffset = 0;
          // Adaptive jitter depth. Output starts once target packets are
          // queued; each mid-stream underrun deepens the target by one, a
          // clean stretch decays it back, and standing depth above it is
          // trimmed a packet at a time -- so steady latency sits at the
          // smallest depth the delivery path has recently proven to hold.
          this.TARGET_MIN = 2;
          this.TARGET_MAX = 4;
          this.MAX_BUFFER_PACKETS = 5;
          this.target = this.TARGET_MIN;
          this.priming = true;
          this.overCount = 0;
          this.cleanCount = 0;
          // Packets left at the moment one is pulled, tracked at its minimum:
          // the slack that proves a shallower target safe.
          this.shiftSlackMin = Infinity;

          this.enqueue = (pcmData) => {
            if (this.audioBufferQueue.length >= this.MAX_BUFFER_PACKETS) {
                this.audioBufferQueue.shift(); // Drop the oldest packet to reduce latency
            }
            this.audioBufferQueue.push(pcmData);
          };
          this.port.onmessage = (event) => {
            const data = event.data;
            // The socket worker's own line in: packets then reach this
            // processor whatever the page's thread is doing.
            if (data && data.port) {
                data.port.onmessage = (m) => this.enqueue(m.data);
                return;
            }
            this.enqueue(data);
          };
        }

        process(inputs, outputs, parameters) {
            const outputChannel = outputs[0][0];
            if (!outputChannel) return true;

            if (this.priming) {
                if (this.audioBufferQueue.length < this.target) {
                    outputChannel.fill(0);
                    return true;
                }
                this.priming = false;
            }

            const samplesPerBuffer = outputChannel.length;
            let currentSampleIndex = 0;

            while (currentSampleIndex < samplesPerBuffer) {
                if (!this.currentAudioData || this.currentDataOffset >= this.currentAudioData.length) {
                    if (this.audioBufferQueue.length > 0) {
                        const slack = this.audioBufferQueue.length - 1;
                        if (slack < this.shiftSlackMin) this.shiftSlackMin = slack;
                        this.currentAudioData = this.audioBufferQueue.shift();
                        this.currentDataOffset = 0;
                    } else {
                        outputChannel.fill(0, currentSampleIndex);
                        this.priming = true;
                        this.target = Math.min(this.target + 1, this.TARGET_MAX);
                        this.overCount = 0;
                        this.cleanCount = 0;
                        this.shiftSlackMin = Infinity;
                        return true;
                    }
                }

                const samplesToCopy = Math.min(samplesPerBuffer - currentSampleIndex, this.currentAudioData.length - this.currentDataOffset);
                const chunkToCopy = this.currentAudioData.subarray(this.currentDataOffset, this.currentDataOffset + samplesToCopy);

                outputChannel.set(chunkToCopy, currentSampleIndex);

                this.currentDataOffset += samplesToCopy;
                currentSampleIndex += samplesToCopy;
            }

            // Reclaims latency: depth held above target is a standing delay,
            // dropped one packet per window; long clean runs shrink the target.
            if (this.audioBufferQueue.length > this.target) {
                if (++this.overCount >= 250) {
                    this.audioBufferQueue.shift();
                    this.overCount = 0;
                }
            } else {
                this.overCount = 0;
            }
            if (++this.cleanCount >= 2000) {
                this.cleanCount = 0;
                // Decay only over proven slack: a whole packet must have
                // stayed spare at every pull, else a shallower target is a
                // periodic audible probe rather than a reclaim.
                if (this.target > this.TARGET_MIN && this.shiftSlackMin >= 2) this.target--;
                this.shiftSlackMin = Infinity;
            }

            return true;
        }
      }
      registerProcessor('audio-player-processor', AudioPlayerProcessor);
    `;

    // Browsers cap AudioContexts per page, so every device switch has to give
    // the previous analyser's context back rather than just drop the reference.
    const closeLocalAudioContext = () => {
        if (!localAudioContext) return;
        if (localAudioContext.state !== 'closed') {
            localAudioContext.close().catch(err => console.warn('[Media] local analyser context close failed:', err));
        }
        localAudioContext = null;
    };

    const startMedia = async () => {
        if (COLLAB_DATA.userPermission === 'readonly') {
            return false;
        }
        if (mediaInitialized) {
            stopMedia();
        }

        try {
            const audioConstraints = {
                deviceId: preferredMicId ? { exact: preferredMicId } : undefined,
                echoCancellation: true,
                noiseSuppression: true,
                autoGainControl: true,
                sampleRate: 48000,
                channelCount: 1,
            };

            // Tiles render at 240x180, so capturing and encoding anything
            // larger is bandwidth and CPU spent on pixels nobody sees.
            const videoConstraints = {
                deviceId: preferredCamId ? { exact: preferredCamId } : undefined,
                width: WEBCAM_WIDTH,
                height: WEBCAM_HEIGHT,
                frameRate: 30
            };

            try {
                localStream = await navigator.mediaDevices.getUserMedia({
                    audio: audioConstraints,
                    video: videoConstraints
                });
            } catch (err) {
                localStream = await navigator.mediaDevices.getUserMedia({
                    audio: audioConstraints,
                    video: false
                });
            }

            if (localStream.getVideoTracks().length > 0) {
                localVideo.srcObject = localStream;
                localVideo.onloadedmetadata = () => {
                    localVideo.play().catch(e => console.warn("Local video autoplay was blocked.", e));
                };
            }

            closeLocalAudioContext();
            localAudioContext = new AudioContext();
            const source = localAudioContext.createMediaStreamSource(localStream);
            localAudioAnalyser = localAudioContext.createAnalyser();
            localAudioAnalyser.fftSize = 512;
            localSpeakingData = null;
            source.connect(localAudioAnalyser);

            localStream.getAudioTracks().forEach(t => t.enabled = isMicOn);
            localStream.getVideoTracks().forEach(t => t.enabled = isWebcamOn);

            await setupAudioEncoder();

            if (localStream.getVideoTracks().length > 0) {
                await setupVideoEncoder();
            }

            mediaInitialized = true;
            return true;
        } catch (err) {
            console.error("Error getting user media:", err);
            alert(t('alerts.mediaAccessError', { message: err.message }));
            mediaInitialized = false;
            return false;
        }
    };

    const handleMediaToggle = async (type) => {
        if (isInitializingMedia) {
            console.warn("Media initialization is already in progress. Please wait.");
            return;
        }

        if (COLLAB_DATA.userPermission === 'readonly') return;
        unlockAllAudio();

        if (!mediaInitialized) {
            isInitializingMedia = true;
            try {
                const success = await startMedia();
                if (!success) {
                    return;
                }
            } finally {
                isInitializingMedia = false;
            }
        }

        if (type === 'mic') {
            isMicOn = !isMicOn;
            if (localStream) localStream.getAudioTracks().forEach(t => t.enabled = isMicOn);
            if (ws && ws.setMicActive) ws.setMicActive(isMicOn);
            sendControlMessage('audio_state', isMicOn);
        } else if (type === 'video') {
            if (localStream && localStream.getVideoTracks().length > 0) {
                isWebcamOn = !isWebcamOn;
                // Turning the camera off leaves the tile up: it holds the only
                // camera toggle, and a disabled track already blanks the preview.
                localStream.getVideoTracks().forEach(t => t.enabled = isWebcamOn);
                sendControlMessage('video_state', isWebcamOn);
            } else {
                isWebcamOn = false;
            }
        }

        updateMediaButtonUI();
    };

    const stopMedia = () => {
        if (localStream) {
            localStream.getTracks().forEach(track => track.stop());
            localStream = null;
        }
        // Unwinds whatever the processor owns beyond the track itself: the worker's
        // cloned track, or the shim's hidden <video> / AudioContext.
        if (videoProcessor) videoProcessor.close();
        if (audioProcessor) audioProcessor.close();
        videoProcessor = null;
        audioProcessor = null;
        if (videoEncoder && videoEncoder.state !== 'closed') videoEncoder.close();
        if (audioEncoder && audioEncoder.state !== 'closed') audioEncoder.close();
        videoEncoder = null;
        audioEncoder = null;
        localAudioAnalyser = null;
        localSpeakingData = null;
        closeLocalAudioContext();
        mediaInitialized = false;
    };

    // The device pickers restart capture, so they need the same in-flight guard
    // handleMediaToggle uses: two overlapping starts strand one start's
    // processors and encoders with nothing left holding a reference to close them.
    const restartMediaForDeviceChange = async () => {
        if (!mediaInitialized) return;
        if (isInitializingMedia) {
            console.warn('[Media] device switch ignored: media initialization is already in progress.');
            return;
        }
        isInitializingMedia = true;
        try {
            await startMedia();
        } finally {
            isInitializingMedia = false;
        }
    };

    // Every camera frame is drawn onto this canvas before it is encoded:
    // rotated upright where the engine does not do that itself, and fitted
    // inside the tile's aspect with black bars rather than stretched, so a
    // portrait phone camera arrives pillarboxed instead of smeared across
    // the tile. The encoder then only ever sees WEBCAM_WIDTH x WEBCAM_HEIGHT,
    // whatever size the camera actually settled on.
    const composeCanvas = typeof OffscreenCanvas !== 'undefined'
        ? new OffscreenCanvas(WEBCAM_WIDTH, WEBCAM_HEIGHT)
        : Object.assign(document.createElement('canvas'), { width: WEBCAM_WIDTH, height: WEBCAM_HEIGHT });
    const composeCtx = composeCanvas.getContext('2d', { alpha: false, desynchronized: true });
    let composeFailed = false;

    const composeFrame = (frame) => {
        const dw = frame.displayWidth || frame.codedWidth;
        const dh = frame.displayHeight || frame.codedHeight;
        const turn = canDeriveOrientation() ? deriveRotation() : 0;
        const sideways = turn % 180 === 90;
        const uprightW = sideways ? dh : dw;
        const uprightH = sideways ? dw : dh;
        const scale = Math.min(WEBCAM_WIDTH / uprightW, WEBCAM_HEIGHT / uprightH);
        composeCtx.fillStyle = '#000';
        composeCtx.fillRect(0, 0, WEBCAM_WIDTH, WEBCAM_HEIGHT);
        composeCtx.save();
        composeCtx.translate(WEBCAM_WIDTH / 2, WEBCAM_HEIGHT / 2);
        if (turn) composeCtx.rotate((turn * Math.PI) / 180);
        // Drawn at the frame's own proportions about the centre; the rotation
        // above is what turns a sideways box into the upright one measured.
        composeCtx.drawImage(frame, (-dw * scale) / 2, (-dh * scale) / 2, dw * scale, dh * scale);
        composeCtx.restore();
        return new VideoFrame(composeCanvas, { timestamp: frame.timestamp });
    };

    const setupVideoEncoder = async () => {
        // No VideoEncoder leaves the session audio-only; audio has a PCM floor.
        if (typeof VideoEncoder === 'undefined') return;
        const [videoTrack] = localStream.getVideoTracks();
        if (!videoTrack) return;

        const processor = await createTrackProcessor(videoTrack);
        // startMedia() may have been restarted while the processor was being set up.
        if (!localStream || localStream.getVideoTracks()[0] !== videoTrack) {
            processor.close();
            return;
        }
        videoProcessor = processor;
        const videoReader = processor.readable.getReader();

        let frameCounter = 0;

        videoEncoder = new VideoEncoder({
            output: (chunk, meta) => {
                if (!ws || ws.readyState !== WebSocket.OPEN || !localMediaIdBytes) return;

                if (meta && meta.decoderConfig && meta.decoderConfig.description) {
                    const description = meta.decoderConfig.description;
                    const message = new Uint8Array(8 + 1 + description.byteLength);
                    message.set(localMediaIdBytes, 0);
                    message[8] = MSG_TYPE.VIDEO_CONFIG;
                    message.set(new Uint8Array(description), 9);
                    ws.send(message.buffer);
                }
                
                if (chunk.byteLength === 0) return;
                // A keyframe still in the encoder when the camera went off would land
                // after video_state false and read to viewers as the camera coming
                // back, repainting the blanked tile. Anything dropped breaks the delta
                // chain, so the next frame encoded is a keyframe.
                if (!isWebcamOn) {
                    frameCounter = 0;
                    return;
                }

                const isKeyFrame = chunk.type === 'key';
                const chunkData = new Uint8Array(8 + chunk.byteLength + 2);
                chunkData.set(localMediaIdBytes, 0);
                chunkData[8] = MSG_TYPE.VIDEO_FRAME;
                chunkData[9] = isKeyFrame ? 0x01 : 0x00;
                chunk.copyTo(chunkData.subarray(10));
                ws.send(chunkData.buffer);
            },
            error: (e) => console.error('[Encoder] VideoEncoder error:', e),
        });

        videoEncoder.configure({
            codec: 'vp8',
            width: WEBCAM_WIDTH,
            height: WEBCAM_HEIGHT,
            bitrate: 1_000_000,
            framerate: 30,
            latencyMode: 'realtime',
        });

        const readFrame = () => {
            videoReader.read().then(({ done, value: frame }) => {
                if (done || !localStream) return;
                
                if (videoEncoder.state === 'configured' && isWebcamOn) {
                    const needsKeyFrame = keyFrameRequested || (frameCounter % 120 === 0);
                    keyFrameRequested = false;
                    let upright = frame;
                    if (!composeFailed) {
                        try {
                            upright = composeFrame(frame);
                        } catch (e) {
                            // Raw frames still stream, just as the camera delivered them.
                            composeFailed = true;
                            logMediaPath(`webcam compose: canvas path unavailable (${e.message}); encoding raw frames.`);
                        }
                    }
                    videoEncoder.encode(upright, { keyFrame: needsKeyFrame });
                    if (upright !== frame) upright.close();
                    frameCounter++;
                } else {
                    // The first frame back is a keyframe, so anyone who joined while
                    // the camera was off sees it at once instead of seconds later.
                    frameCounter = 0;
                }

                frame.close();
                readFrame();
            }).catch(e => console.error("[Encoder] Video reader error", e));
        };
        readFrame();
    };

    // Encode in the socket worker, else on the page; a ScriptProcessorNode
    // sending raw PCM is the floor, taken only where WebCodecs audio is
    // missing altogether (older iOS Safari).
    const setupAudioEncoder = async () => {
        const hasAudioCodec = (typeof AudioEncoder !== 'undefined' && typeof AudioData !== 'undefined');

        if (!hasAudioCodec) {
            logMediaPath('audio capture: ScriptProcessorNode PCM (no WebCodecs audio).');
            const ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
            const source = ctx.createMediaStreamSource(localStream);
            const processor = ctx.createScriptProcessor(1024, 1, 1);

            source.connect(processor);
            processor.connect(ctx.destination);

            processor.onaudioprocess = (e) => {
                if (!ws || ws.readyState !== WebSocket.OPEN || !isMicOn || !localMediaIdBytes) return;

                const inputData = e.inputBuffer.getChannelData(0);
                const pcm16 = new Int16Array(inputData.length);

                for (let i = 0; i < inputData.length; i++) {
                    const s = Math.max(-1, Math.min(1, inputData[i]));
                    pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
                }

                const chunkData = new Uint8Array(9 + pcm16.byteLength);
                chunkData.set(localMediaIdBytes, 0);
                chunkData[8] = MSG_TYPE.PCM_FRAME;
                chunkData.set(new Uint8Array(pcm16.buffer), 9);
                ws.send(chunkData.buffer);
            };

            audioEncoder = {
                state: 'configured',
                close: () => {
                    source.disconnect();
                    processor.disconnect();
                    ctx.close();
                }
            };
        } else if (ws && ws.connectMicStream) {
            const [audioTrack] = localStream.getAudioTracks();
            if (!audioTrack) return;
            ws.setMicActive(isMicOn);
            if (localMediaIdBytes) ws.setMicId(localMediaIdBytes);
            let wired = false;
            if (hasWindowTrackProcessor) {
                try {
                    const processor = new MediaStreamTrackProcessor({ track: audioTrack });
                    ws.connectMicStream(processor.readable);
                    logMediaPath('audio capture: MediaStreamTrackProcessor read in the socket worker.');
                    // The native readable ends with the track; the worker side is
                    // told to drop its encoder.
                    audioProcessor = { close: () => { try { ws.stopMic(); } catch (err) {} } };
                    wired = true;
                } catch (err) {
                    console.warn('[Media] mic stream transfer failed:', err);
                }
            }
            if (!wired) {
                const ctx = new (window.AudioContext || window.webkitAudioContext)();
                const workletURL = URL.createObjectURL(new Blob([SHIM_AUDIO_WORKLET_SRC], { type: 'application/javascript' }));
                try {
                    await ctx.audioWorklet.addModule(workletURL);
                } finally {
                    URL.revokeObjectURL(workletURL);
                }
                const source = ctx.createMediaStreamSource(new MediaStream([audioTrack]));
                const node = new AudioWorkletNode(ctx, 'mstp-shim');
                const line = new MessageChannel();
                node.port.postMessage({ port: line.port1 }, [line.port1]);
                ws.connectMicPort(line.port2, ctx.sampleRate);
                source.connect(node);
                logMediaPath('audio capture: worklet feeding the socket worker.');
                audioProcessor = { close: () => {
                    try { ws.stopMic(); } catch (err) {}
                    try { source.disconnect(); node.disconnect(); } catch (err) {}
                    if (ctx.state !== 'closed') ctx.close().catch(() => {});
                } };
            }
            audioEncoder = { state: 'configured', close: () => { try { ws.stopMic(); } catch (err) {} } };
        } else {
            const [audioTrack] = localStream.getAudioTracks();
            if (!audioTrack) return;

            const processor = await createTrackProcessor(audioTrack);
            // startMedia() may have been restarted while the processor was being set up.
            if (!localStream || localStream.getAudioTracks()[0] !== audioTrack) {
                processor.close();
                return;
            }
            audioProcessor = processor;
            const audioReader = processor.readable.getReader();

            audioEncoder = new AudioEncoder({
                output: (chunk, meta) => {
                    if (ws && ws.readyState === WebSocket.OPEN && isMicOn && localMediaIdBytes) {
                        const chunkData = new Uint8Array(8 + chunk.byteLength + 2);
                        chunkData.set(localMediaIdBytes, 0);
                        chunkData[8] = MSG_TYPE.AUDIO_FRAME;
                        chunkData[9] = 0x00;
                        chunk.copyTo(chunkData.subarray(10));
                        ws.send(chunkData.buffer);
                    }
                },
                error: (e) => console.error('[Encoder] AudioEncoder error:', e),
            });

            audioEncoder.configure({
                codec: 'opus',
                sampleRate: 48000,
                numberOfChannels: 1,
                bitrate: 128000,
            });

            const readFrame = () => {
                audioReader.read().then(({ done, value: frame }) => {
                    if (done || !localStream) return;
                    if (frame && isMicOn && audioEncoder.state === 'configured') {
                        audioEncoder.encode(frame);
                    }
                    if (frame) frame.close();
                    readFrame();
                }).catch(e => console.error("[Encoder] Audio reader error", e));
            };
            readFrame();
        }
    };

    const handleRemoteStream = (publicId, data) => {
        const stream = remoteStreams[publicId];
        if (!stream) return;

        const mediaType = new Uint8Array(data, 0, 1)[0];

        try {
            switch (mediaType) {
                case MSG_TYPE.VIDEO_CONFIG:
                    const description = data.slice(1);
                    const config = { codec: 'vp8', description: description };
                    if (stream.videoDecoder.state !== 'closed') {
                        stream.videoDecoder.configure(config);
                    }
                    break;

                case MSG_TYPE.VIDEO_FRAME:
                    if (stream.videoDecoder.state !== 'configured' || stream.videoMuted) return;

                    const frameType = new Uint8Array(data, 1, 1)[0];
                    const isKeyFrame = frameType === 0x01;
                    // Nothing is sent while a camera is off, so a keyframe means it is
                    // back even when its video_state true was lost across a reconnect.
                    if (isKeyFrame) stream.cameraOff = false;

                    if (!stream.hasReceivedKeyFrame) {
                        if (isKeyFrame) {
                            stream.hasReceivedKeyFrame = true;
                        } else {
                            return;
                        }
                    }

                    const chunkData = data.slice(2);
                    const chunk = new EncodedVideoChunk({
                        type: isKeyFrame ? 'key' : 'delta',
                        timestamp: performance.now() * 1000,
                        data: chunkData,
                    });
                    stream.videoDecoder.decode(chunk);
                    break;

                case MSG_TYPE.AUDIO_FRAME:
                    // The decoder lands a turn after the tile, once its worklet loads.
                    if (!stream.audioDecoder || stream.audioDecoder.state !== 'configured' || stream.audioMuted) return;
                    const audioChunkData = data.slice(2);
                    const audioChunk = new EncodedAudioChunk({
                        type: 'key',
                        timestamp: performance.now() * 1000,
                        data: audioChunkData
                    });
                    stream.audioDecoder.decode(audioChunk);
                    break;

                case MSG_TYPE.PCM_FRAME:
                    if (stream.audioMuted || !stream.workletNode) return;

                    const rawBytes = data.slice(1);
                    const int16Data = new Int16Array(rawBytes);
                    const float32Data = new Float32Array(int16Data.length * 3);

                    for (let i = 0; i < int16Data.length; i++) {
                        const sample = int16Data[i] < 0 ? int16Data[i] / 0x8000 : int16Data[i] / 0x7FFF;
                        const idx = i * 3;
                        float32Data[idx] = sample;
                        float32Data[idx + 1] = sample;
                        float32Data[idx + 2] = sample;
                    }

                    stream.workletNode.port.postMessage(float32Data, [float32Data.buffer]);
                    break;
            }
        } catch (e) {
            console.error(`[Decoder:${publicId}] Error handling remote stream data:`, e);
        }
    };

    // Decoded frames go to a track generator feeding a <video> element where the
    // browser has one, and to the tile's canvas otherwise. The canvas stays behind
    // the <video> as the fallback: it is what shows until the sink has actually
    // painted a frame, and what takes over again if the sink dies.
    const paintRemoteFrame = (stream, frame) => {
        stream.ctx.drawImage(frame, 0, 0, stream.canvas.width, stream.canvas.height);
    };

    const revealRemoteSink = (stream) => {
        stream.sinkShown = true;
        stream.video.style.display = 'block';
        const playback = stream.video.play();
        if (playback && playback.catch) playback.catch(() => {});
        if (typeof stream.video.requestVideoFrameCallback === 'function') {
            // Hiding the canvas on the first write instead flashes black: the first
            // track frame can arrive well before the <video> starts rendering.
            const generation = ++stream.sinkGeneration;
            stream.video.requestVideoFrameCallback(() => {
                if (generation !== stream.sinkGeneration || !stream.sink) return;
                stream.sinkRevealed = true;
                stream.canvas.style.display = 'none';
            });
        } else {
            // Rendering can't be observed here; assume the frame was presented.
            stream.sinkRevealed = true;
            stream.canvas.style.display = 'none';
        }
    };

    const hideRemoteSink = (stream) => {
        stream.sinkShown = false;
        stream.sinkRevealed = false;
        stream.sinkGeneration++;
        stream.video.style.display = 'none';
        stream.canvas.style.display = 'block';
    };

    const detachRemoteSink = (stream) => {
        if (stream.sink) {
            stream.sink.close();
            stream.sink = null;
        }
        hideRemoteSink(stream);
        try { stream.video.srcObject = null; } catch (err) {}
    };

    const presentRemoteFrame = (stream, frame) => {
        if (stream.sink) {
            if (stream.sink.alive) {
                if (!stream.sinkShown) revealRemoteSink(stream);
                if (!stream.sinkRevealed) paintRemoteFrame(stream, frame);
                if (stream.sink.write(frame)) return;
            }
            detachRemoteSink(stream);
        }
        paintRemoteFrame(stream, frame);
        frame.close();
    };

    const addRemoteStream = async (publicId, username, mediaId) => {
        if (remoteStreams[publicId]) return;

        const container = document.createElement('div');
        container.className = 'video-container reorderable';
        container.id = `container-${publicId}`;
        container.dataset.userPublicId = publicId;

        const canvas = document.createElement('canvas');
        canvas.width = WEBCAM_WIDTH;
        canvas.height = WEBCAM_HEIGHT;
        const ctx = canvas.getContext('2d', { desynchronized: true });
        ctx.fillStyle = '#222';
        ctx.fillRect(0, 0, WEBCAM_WIDTH, WEBCAM_HEIGHT);

        // Overlays the canvas, and is only shown once a track generator is feeding it.
        const video = document.createElement('video');
        video.className = 'remote-video';
        video.autoplay = true;
        video.muted = true;
        video.playsInline = true;
        video.disableRemotePlayback = true;
        video.style.display = 'none';

        let controllerControls = '';
        if (COLLAB_DATA.userRole === 'controller') {
            controllerControls = `
                <button class="remote-control-btn resize-to-client" data-public-id="${publicId}" title="${t('tooltips.resizeClient')}"><i class="fas fa-desktop"></i></button>
                <button class="remote-control-btn designate-speaker" data-public-id="${publicId}" title="${t('tooltips.designateSpeaker')}"><i class="fas fa-star"></i></button>
            `;
        }
        const overlay = document.createElement('div');
        overlay.className = 'video-overlay';
        overlay.innerHTML = `
            <span class="username">${escapeHTML(username)}</span>
            <div class="remote-controls">
                ${controllerControls}
                <button class="remote-control-btn mute-audio" data-public-id="${publicId}" title="${t('tooltips.toggleRemoteAudio')}"><i class="fas fa-microphone"></i></button>
                <button class="remote-control-btn mute-video" data-public-id="${publicId}" title="${t('tooltips.toggleRemoteVideo')}"><i class="fas fa-video"></i></button>
            </div>
        `;
        
        container.appendChild(canvas);
        container.appendChild(video);
        container.appendChild(overlay);
        // The invite tile stays the last thing in the row.
        videoGridContent.insertBefore(container, inviteTile);

        const stream = {
            username, container, canvas, ctx, video, mediaId,
            videoMuted: false, audioMuted: false,
            hasReceivedKeyFrame: false,
            sink: null, sinkShown: false, sinkRevealed: false, sinkGeneration: 0
        };

        const videoDecoder = new VideoDecoder({
            output: (frame) => {
                // Checked at output, not on receipt: a frame that arrived just before
                // video_state false can still finish decoding after the tile was blanked.
                if (remoteStreams[publicId] !== stream || stream.cameraOff) {
                    frame.close();
                    return;
                }
                presentRemoteFrame(stream, frame);
            },
            error: (e) => console.error(`[Decoder:${publicId}] VideoDecoder error:`, e)
        });

        videoDecoder.configure({ codec: 'vp8' });

        // Claims the slot before the worklet's module load: a second state_update
        // for this peer arriving mid-load would otherwise pass the guard above and
        // build a rival tile, decoder and AudioContext, orphaning this one.
        stream.videoDecoder = videoDecoder;
        remoteStreams[publicId] = stream;

        let audioContext;
        let workletNode;
        let analyser;
        try {
            audioContext = new AudioContext({ sampleRate: 48000 });
            if (audioContext.state === 'suspended') audioContext.resume().catch(() => {});

            const workletBlob = new Blob([audioWorkletCode], { type: 'application/javascript' });
            const workletURL = URL.createObjectURL(workletBlob);
            try {
                await audioContext.audioWorklet.addModule(workletURL);
            } finally {
                URL.revokeObjectURL(workletURL);
            }
            workletNode = new AudioWorkletNode(audioContext, 'audio-player-processor');

            analyser = audioContext.createAnalyser();
            analyser.fftSize = 512;
            workletNode.connect(analyser);
            analyser.connect(audioContext.destination);
        } catch (err) {
            console.error(`[Media] audio playback setup failed for ${publicId}:`, err);
            if (audioContext && audioContext.state !== 'closed') {
                audioContext.close().catch(e => console.warn(`[Media] audio context close failed for ${publicId}:`, e));
            }
            // A tile with no audio path is dead weight, so it goes rather than
            // sitting in the strip for the rest of the session.
            if (remoteStreams[publicId] === stream) removeRemoteStream(publicId);
            return;
        }

        // Removed while the module was loading.
        if (remoteStreams[publicId] !== stream) {
            workletNode.disconnect();
            if (audioContext.state !== 'closed') {
                audioContext.close().catch(e => console.warn(`[Media] audio context close failed for ${publicId}:`, e));
            }
            return;
        }

        const audioDecoder = new AudioDecoder({
            output: (frame) => {
                const buffer = new Float32Array(frame.allocationSize({ planeIndex: 0, format: "f32" }) / 4);
                frame.copyTo(buffer, { planeIndex: 0, format: "f32" });
                workletNode.port.postMessage(buffer, [buffer.buffer]);
                frame.close();
            },
            error: (e) => console.error(`[Decoder:${publicId}] AudioDecoder error:`, e),
        });
        audioDecoder.configure({ codec: 'opus', sampleRate: 48000, numberOfChannels: 1 });

        Object.assign(stream, { audioDecoder, audioContext, workletNode, analyser });

        // The socket worker decodes this speaker and feeds the worklet down its
        // own line; the in-page decoder above is the path for a page-owned socket.
        if (mediaId && ws && ws.connectAudio) {
            const line = new MessageChannel();
            workletNode.port.postMessage({ port: line.port1 }, [line.port1]);
            ws.connectAudio(mediaId, line.port2);
        }

        // The handshake can involve a worker round-trip, so the canvas renders until
        // it lands -- and again from wherever the sink gives out.
        createVideoSink(() => {
            if (remoteStreams[publicId] === stream) detachRemoteSink(stream);
        }).then((sink) => {
            if (!sink) return;
            // Removed, or the sink already gave out, while the handshake was in flight.
            if (remoteStreams[publicId] !== stream || !sink.alive) {
                sink.close();
                return;
            }
            try {
                video.srcObject = new MediaStream([sink.track]);
            } catch (err) {
                console.warn(`[Media] video sink attach failed for ${publicId}:`, err);
                sink.close();
                return;
            }
            stream.sink = sink;
        });
    };

    const removeRemoteStream = (publicId) => {
        const stream = remoteStreams[publicId];
        if (stream && stream.mediaId && ws && ws.closeAudio) ws.closeAudio(stream.mediaId);
        if (stream) {
            if (stream.sink) {
                stream.sink.close();
                stream.sink = null;
            }

            if (stream.videoDecoder && stream.videoDecoder.state !== 'closed') {
                stream.videoDecoder.close();
            }

            if (stream.audioDecoder && stream.audioDecoder.state !== 'closed') {
                stream.audioDecoder.close();
            }

            if (stream.audioContext) {
                if (stream.audioContext.state !== 'closed') {
                    stream.audioContext.close();
                }
            }
            if (stream.workletNode) {
                stream.workletNode.disconnect();
            }

            if (stream.container) {
                stream.container.remove();
            }

            delete remoteStreams[publicId];
        }
    };

    const populateDeviceLists = async () => {
        try {
            await navigator.mediaDevices.getUserMedia({audio:true, video:true});
        } catch (err) {
            console.warn("Could not get media stream for device enumeration:", err.message);
        }
        
        try {
            const devices = await navigator.mediaDevices.enumerateDevices();
            audioInputSelect.innerHTML = '';
            videoInputSelect.innerHTML = '';
            devices.forEach(device => {
                if(device.deviceId === 'default' || device.deviceId === '' || device.kind === 'audiooutput') return;
                const option = document.createElement('option');
                option.value = device.deviceId;
                option.textContent = device.label || t('devices.unlabeledDevice', { kind: device.kind, number: (device.kind === 'audioinput' ? audioInputSelect.length : videoInputSelect.length) + 1 });
                if (device.kind === 'audioinput') {
                    audioInputSelect.appendChild(option);
                } else if (device.kind === 'videoinput') {
                    videoInputSelect.appendChild(option);
                }
            });

            if (preferredMicId && audioInputSelect.querySelector(`option[value="${preferredMicId}"]`)) {
                audioInputSelect.value = preferredMicId;
            }
            if (preferredCamId && videoInputSelect.querySelector(`option[value="${preferredCamId}"]`)) {
                videoInputSelect.value = preferredCamId;
            }

        } catch (err) {
            console.error("Could not enumerate devices:", err);
        }
    };
    
    const updateSpeakingIndicators = () => {
        if (sessionEnded) {
            animationFrameId = null;
            return;
        }
        const speakingThreshold = 5;
        let isAnyoneSpeaking = false;

        // The buffers are kept per analyser: this runs every frame for every
        // tile, so a fresh Uint8Array each time is pure allocation churn.
        if (localAudioAnalyser && isMicOn) {
            if (!localSpeakingData || localSpeakingData.length !== localAudioAnalyser.frequencyBinCount) {
                localSpeakingData = new Uint8Array(localAudioAnalyser.frequencyBinCount);
            }
            const dataArray = localSpeakingData;
            localAudioAnalyser.getByteFrequencyData(dataArray);
            const avg = dataArray.reduce((a, b) => a + b, 0) / dataArray.length;
            localContainer.classList.toggle('speaking', avg > speakingThreshold);
            if (avg > speakingThreshold) isAnyoneSpeaking = true;
        } else {
            localContainer.classList.remove('speaking');
        }

        Object.values(remoteStreams).forEach(stream => {
            if (stream.analyser && !stream.audioMuted && stream.container) {
                if (!stream.speakingData || stream.speakingData.length !== stream.analyser.frequencyBinCount) {
                    stream.speakingData = new Uint8Array(stream.analyser.frequencyBinCount);
                }
                const dataArray = stream.speakingData;
                stream.analyser.getByteFrequencyData(dataArray);
                const avg = dataArray.reduce((a, b) => a + b, 0) / dataArray.length;
                stream.container.classList.toggle('speaking', avg > speakingThreshold);
                if (avg > speakingThreshold) isAnyoneSpeaking = true;
            } else if (stream.container) {
                stream.container.classList.remove('speaking');
            }
        });

        if (videoToggleHandle) {
            videoToggleHandle.classList.toggle('speaking-glow', isAnyoneSpeaking);
        }

        animationFrameId = requestAnimationFrame(updateSpeakingIndicators);
    };

    const toggleVideoGrid = () => {
        isVideoGridVisible = !isVideoGridVisible;

        if (isVideoGridVisible) {
            videoGrid.classList.remove('hidden');
        } else {
            videoGrid.classList.add('hidden');
        }
    };

    const updateGestureOverlay = () => {
        const gestureOverlay = document.getElementById('gesture-overlay');
        if (!gestureOverlay) return;

        if (COLLAB_DATA.userRole === 'controller') {
            gestureOverlay.classList.add('hidden');
            return;
        }

        const self = currentUserState.find(u => u.publicId === COLLAB_DATA.userPublicId);
        const hasInput = self && (self.slot || self.has_mk);

        if (hasInput) {
            gestureOverlay.classList.add('hidden');
        } else {
            gestureOverlay.classList.remove('hidden');
        }
    };

    const initGestures = () => {
        let vbTouchStartX = 0;
        let vbTouchStartY = 0;

        videoStrip.addEventListener('touchstart', (e) => {
            vbTouchStartX = e.changedTouches[0].screenX;
            vbTouchStartY = e.changedTouches[0].screenY;
        }, { passive: true });

        videoStrip.addEventListener('touchend', (e) => {
            const vbTouchEndX = e.changedTouches[0].screenX;
            const vbTouchEndY = e.changedTouches[0].screenY;

            const deltaY = vbTouchEndY - vbTouchStartY;
            const deltaX = Math.abs(vbTouchEndX - vbTouchStartX);

            if (deltaY > 50 && deltaX < 50) { 
                if (isVideoGridVisible) toggleVideoGrid();
            }
        }, { passive: true });

        const gestureOverlay = document.getElementById('gesture-overlay');
        if (gestureOverlay) {
            let lastTapTime = 0;
            gestureOverlay.addEventListener('touchstart', (e) => {
                const currentTime = new Date().getTime();
                const tapLength = currentTime - lastTapTime;
                if (tapLength < 300 && tapLength > 0) {
                    e.preventDefault();
                    toggleVideoGrid();
                }
                lastTapTime = currentTime;
            });
        }
    };

    // A reconnect leaves the mic encoding into a worker whose socket is already
    // closed, and a fresh worker knows none of the tiles, so both ends have to
    // be handed over again on every open after the first.
    const adoptSocketWorker = async () => {
        if (!ws) return;
        if (ws.connectAudio) {
            for (const stream of Object.values(remoteStreams)) {
                if (!stream.mediaId || !stream.workletNode) continue;
                const line = new MessageChannel();
                stream.workletNode.port.postMessage({ port: line.port1 }, [line.port1]);
                ws.connectAudio(stream.mediaId, line.port2);
                ws.setAudioActive(stream.mediaId, !stream.audioMuted);
            }
        }
        if (!mediaInitialized) return;
        if (audioProcessor) {
            try { audioProcessor.close(); } catch (err) { console.warn('[Media] mic teardown failed:', err); }
            audioProcessor = null;
        }
        if (audioEncoder && audioEncoder.state !== 'closed') {
            try { audioEncoder.close(); } catch (err) { console.warn('[Media] mic encoder teardown failed:', err); }
        }
        audioEncoder = null;
        await setupAudioEncoder();
    };

    const connectWebSocket = () => {
        socketOpened = false;
        const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        // Base-relative so the SUBFOLDER prefix carries through.
        const basePath = new URL('.', window.location.href).pathname;
        const url = `${proto}//${window.location.host}${basePath}ws/room?token=${encodeURIComponent(COLLAB_DATA.userToken)}`;
        // No worker to be had (a policy forbidding blob workers, say -- reported
        // as a throw or as the worker dying unspoken, depending on the engine).
        // The socket then runs here and audio takes the in-page decode path.
        const usePageSocket = () => {
            console.warn('[WS] socket worker unavailable, reading on the page.');
            ws = new WebSocket(url);
            ws.binaryType = 'arraybuffer';
            attachSocketHandlers();
        };
        try {
            ws = new RoomSocket(url);
            ws.onworkerdead = usePageSocket;
            attachSocketHandlers();
        } catch (err) {
            console.warn('[WS] socket worker could not start:', err);
            usePageSocket();
        }
        function attachSocketHandlers() {

            ws.onopen = () => {
                console.log('[WS] Collaboration WebSocket connected.');
                reconnectAttempts = 0;
                socketOpened = true;
                adoptSocketWorker();
                // A swap may have finished while the socket was closed.
                refreshGameContext();
                // The broker tracks these per connection.
                if (isMicOn) sendControlMessage('audio_state', true);
                if (isWebcamOn) sendControlMessage('video_state', true);
                if (COLLAB_DATA.userRole === 'controller') {
                    ws.send(JSON.stringify({ action: 'request_resolutions' }));
                }
                const iframe = document.getElementById('session-frame')
                if (iframe) {
                    ws.send(JSON.stringify({ action: 'client_resolution', width: iframe.clientWidth, height: iframe.clientHeight }));
                    if (COLLAB_DATA.userRole === 'controller') {
                        clientResolutions[COLLAB_DATA.userPublicId] = { width: iframe.clientWidth, height: iframe.clientHeight };
                    }
                }
            };

            const dispatchSocketMessage = (event) => {
                if (event.data instanceof ArrayBuffer) {
                    const mediaId = new TextDecoder().decode(event.data.slice(0, 8));
                    const publicId = mediaIdToPublicIdMap[mediaId];
                    if (!publicId) return;
                    const payload = event.data.slice(8);
                    handleRemoteStream(publicId, payload);
                    return;
                }

                let data;
                try {
                    data = JSON.parse(event.data);
                } catch (err) {
                    console.error('[WS] dropping an unparseable frame:', err);
                    return;
                }
                if (!data || typeof data !== 'object') {
                    console.warn('[WS] dropping a frame that is not a JSON object.');
                    return;
                }
                switch (data.type) {
                    case 'session_ended':
                        handleControllerDisconnect();
                        break;
                    case 'game_swap':
                        swapGeneration.invalidate();
                        applyGameSwap(swapViewForMessage(data));
                        if (data.phase === 'ready' || data.phase === 'failed') refreshGameContext();
                        break;
                    case 'keyframe_request':
                        keyFrameRequested = true;
                        break;
                    case 'request_resolutions': {
                        const reqIframe = document.getElementById('session-frame');
                        if (reqIframe && ws && ws.readyState === WebSocket.OPEN) {
                            ws.send(JSON.stringify({ action: 'client_resolution', width: reqIframe.clientWidth, height: reqIframe.clientHeight }));
                        }
                        break;
                    }
                    case 'resolution_update':
                        clientResolutions[data.public_id] = { width: data.width, height: data.height };
                        if (COLLAB_DATA.userRole === 'controller' && !isResolutionLocked && currentMkOwner === data.public_id) {
                            applyAutoResolution();
                        }
                        break;
                    case 'state_update':
                        if (!Array.isArray(data.viewers)) {
                            console.warn('[WS] dropping a state_update with no viewers list.');
                            break;
                        }
                        const hasJoined = sessionStorage.getItem('collab_hasJoined_' + COLLAB_DATA.sessionId);
                        if (COLLAB_DATA.userRole === 'viewer' && !hasJoined) {
                            return;
                        }
                        currentUserState = data.viewers;
                        showKeyboardPadState();
                        applyCommsVisibility(data.viewers);
                        const controllerUser = data.viewers.find(u => u.permission === 'controller');
                        const waitingOverlay = document.getElementById('waiting-overlay');
                        const iframe = document.getElementById('session-frame');
                        if (controllerUser && controllerUser.online) {
                            if (iframe && iframe.getAttribute('src') === 'about:blank' && iframe.dataset.src) {
                                iframe.src = iframe.dataset.src;
                            }
                            if (waitingOverlay && COLLAB_DATA.userRole === 'viewer') {
                                waitingOverlay.classList.add('hidden');
                            }
                        } else {
                            if (waitingOverlay && COLLAB_DATA.userRole === 'viewer') {
                                waitingOverlay.classList.remove('hidden');
                            }
                        }

                        currentDesignatedSpeaker = data.designated_speaker;

                        const self = data.viewers.find(u => u.publicId === COLLAB_DATA.userPublicId);
                        if (self && self.mediaId && self.mediaId !== localMediaId) {
                            localMediaId = self.mediaId;
                            localMediaIdBytes = textEncoder.encode(localMediaId);
                            if (ws && ws.setMicId) ws.setMicId(localMediaIdBytes);
                        }

                        mediaIdToPublicIdMap = {};
                        data.viewers.forEach(user => {
                            if (user.mediaId) mediaIdToPublicIdMap[user.mediaId] = user.publicId;
                        });

                        document.querySelectorAll('.video-container').forEach(el => el.classList.remove('designated-speaker'));
                        document.querySelectorAll('.designate-speaker').forEach(el => el.classList.remove('active'));
                        if (currentDesignatedSpeaker) {
                            const speakerContainer = document.querySelector(`[data-user-public-id="${currentDesignatedSpeaker}"]`);
                            if (speakerContainer) {
                                speakerContainer.classList.add('designated-speaker');
                                const speakerButton = speakerContainer.querySelector('.designate-speaker');
                                if (speakerButton) speakerButton.classList.add('active');
                            }
                        }

                        updateGestureOverlay();

                        const mkOwnerUser = data.viewers.find(u => u.has_mk);
                        const newMkOwner = mkOwnerUser ? mkOwnerUser.publicId : COLLAB_DATA.userPublicId;

                        // Gaming mode pointer-locks the stream, so it is only
                        // on offer to whoever currently holds mouse and
                        // keyboard: locking anyone else's pointer would feed
                        // it to a stream that routes none of their input.
                        const iHaveMk = (mkOwnerUser && mkOwnerUser.publicId === COLLAB_DATA.userPublicId)
                            || (!mkOwnerUser && COLLAB_DATA.userRole === 'controller');
                        const canGame = COLLAB_DATA.userPermission !== 'readonly' && iHaveMk;
                        gamingModeBtn.classList.toggle('hidden', !canGame);
                        // Handing mouse and keyboard on mid-session leaves the
                        // loser pointer-locked to a stream that no longer
                        // routes them, so the mode goes with the input.
                        if (!canGame) gamingMode.exitIfActive();

                        if (COLLAB_DATA.userRole === 'controller' && currentMkOwner !== newMkOwner) {
                            currentMkOwner = newMkOwner;
                            if (!isResolutionLocked) {
                                applyAutoResolution();
                            }
                        }

                        // The broker holds the seat's name, so a rename (or
                        // one refused for its cooldown) settles here.
                        if (self && self.username && self.username !== username) {
                            username = self.username;
                            localStorage.setItem('collab_username', username);
                            const selfNameEl = localContainer.querySelector('.video-overlay .username');
                            if (selfNameEl) selfNameEl.textContent = username;
                        }

                        const participantsToShow = data.viewers.filter(u =>
                            u.permission !== 'readonly' &&
                            u.online &&
                            u.publicId !== COLLAB_DATA.userPublicId
                        );
                        const serverPublicIds = new Set(participantsToShow.map(u => u.publicId));
                        const clientPublicIds = new Set(Object.keys(remoteStreams));

                        for (const publicId of clientPublicIds) {
                            if (!serverPublicIds.has(publicId)) {
                                removeRemoteStream(publicId);
                            }
                        }

                        for (const user of participantsToShow) {
                            const stream = remoteStreams[user.publicId];
                            if (!stream) {
                                addRemoteStream(user.publicId, user.username, user.mediaId);
                            } else if (stream.username !== user.username) {
                                stream.username = user.username;
                                const usernameEl = stream.container.querySelector('.username');
                                if (usernameEl) {
                                    usernameEl.textContent = user.username;
                                }
                            }
                        }

                        updateGamepadIcons(data.viewers);
                        renderPeople();
                        break;
                    case 'chat_message':
                        messageStore[data.messageId] = data;
                        while (Object.keys(messageStore).length > MAX_STORED_MESSAGES) {
                            delete messageStore[Object.keys(messageStore)[0]];
                        }
                        appendChatMessage(data, 'chat');
                        break;
                    case 'user_joined':
                    case 'user_left':
                    case 'username_changed':
                    case 'gamepad_change':
                    case 'mk_change':
                        appendChatMessage(data, 'system');
                        break;
                    case 'control':
                        handleControlMessage(data.payload);
                        break;
                    case 'error':
                         alert(data.message);
                         break;
                }
            };

            // One bad frame must not take the socket's reader down with it, or
            // every later message is lost along with the one that threw.
            ws.onmessage = (event) => {
                try {
                    dispatchSocketMessage(event);
                } catch (err) {
                    console.error('[WS] dropping a frame the handler could not process:', err);
                }
            };

            ws.onclose = (event) => {
                console.log('[WS] WebSocket closed.', event.code);
                // After accept, 1008 means this seat was taken away (room.py, session.py); a refused handshake arrives as 1006, like a blip, so only a socket that never opened is probed below.
                if (sessionEnded || event.code === 1008 || reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
                    handleControllerDisconnect();
                    return;
                }
                const scheduleReconnect = () => {
                    reconnectAttempts += 1;
                    const delay = Math.min(1000 * 2 ** (reconnectAttempts - 1), 10000);
                    reconnectTimer = setTimeout(connectWebSocket, delay);
                };
                // Seat tokens are minted per session, so one the broker no longer knows can never open again.
                if (!socketOpened) {
                    seatTokenRejected(COLLAB_DATA.userToken).then((rejected) => {
                        if (sessionEnded) return;
                        if (rejected) {
                            // Only a controller can relaunch; a viewer's seat may have been reclaimed while the session runs.
                            if (COLLAB_DATA.userRole === 'controller') {
                                document.getElementById('disconnection-detail').textContent = t('disconnect.relaunch');
                            }
                            handleControllerDisconnect();
                        } else {
                            scheduleReconnect();
                        }
                    });
                    return;
                }
                scheduleReconnect();
            };
            ws.onerror = (err) => console.error('[WS] WebSocket error:', err);
        }
    };

    const handleControllerDisconnect = () => {
        sessionEnded = true;
        if (reconnectTimer) {
            clearTimeout(reconnectTimer);
            reconnectTimer = null;
        }
        if (animationFrameId !== null) {
            cancelAnimationFrame(animationFrameId);
            animationFrameId = null;
        }
        document.getElementById('disconnection-overlay').classList.remove('hidden');
        const iframe = document.getElementById('session-frame');
        if (iframe) iframe.remove();
        if (ws && ws.readyState !== WebSocket.CLOSED) ws.close();
        // The camera light stays on until the tracks themselves are stopped, so
        // a session declared over has to release the devices here.
        stopMedia();
    };

    const handleControlMessage = (payload) => {
        const { action, sender_public_id, state } = payload;

        if (action === 'force_cursor_render') {
            if (COLLAB_DATA.userRole === 'controller') {
                const iframe = document.getElementById('session-frame');
                if (iframe && iframe.contentWindow && iframe.contentWindow.webrtcInput) {
                    iframe.contentWindow.webrtcInput.send(`SET_NATIVE_CURSOR_RENDERING,${state}`);
                }
            }
            return;
        }

        const stream = remoteStreams[sender_public_id];
        if (!stream) return;

        if (action === 'video_state') {
            // The tile stays up with the camera off: it carries this member's
            // mute buttons, host controls and drag target. The sender stops
            // encoding, so the last frame has to be blanked or it sits frozen.
            stream.cameraOff = !state;
            if (!state) {
                hideRemoteSink(stream);
                stream.ctx.fillStyle = '#222';
                stream.ctx.fillRect(0, 0, stream.canvas.width, stream.canvas.height);
            }
        }
    };
 
    const sendControlMessage = (action, state) => {
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ action, state }));
        }
    };

    const renderRoom = () => {
        const hasJoined = sessionStorage.getItem('collab_hasJoined_' + COLLAB_DATA.sessionId);
        if (COLLAB_DATA.userRole === 'viewer' && !hasJoined) {
            showUsernamePrompt();
        } else {
            renderMainRoom();
        }
    };

    const showRenamePrompt = () => {
        const renameInput = document.getElementById('rename-input');
        renameInput.value = username || '';
        renameModalOverlay.classList.remove('hidden');
        renameInput.focus();
        renameInput.select();
    };

    const closeRenamePrompt = () => renameModalOverlay.classList.add('hidden');

    // Only asks: the broker can refuse (cooldown, length), so the local name
    // follows the next state_update rather than what was typed here.
    const handleRenameSubmit = (e) => {
        e.preventDefault();
        const newUsername = document.getElementById('rename-input').value.trim();
        if (newUsername && newUsername !== username && ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ action: 'set_username', username: newUsername }));
        }
        closeRenamePrompt();
    };

    const showUsernamePrompt = () => {
        const usernameInput = document.getElementById('username-input');
        if (username) {
            usernameInput.value = username;
        }
        usernameModalOverlay.classList.remove('hidden');
        usernameInput.focus();
    };

    // The dock and the self view are static markup wired up once at
    // bootstrap; this only fills in what depends on who is looking: the
    // local tile's label and controller-only buttons, the invite button,
    // and the gamepad tray.
    const renderMainRoom = () => {
        usernameModalOverlay.classList.add('hidden');
        const isController = COLLAB_DATA.userRole === 'controller';
        const isParticipant = COLLAB_DATA.userRole === 'viewer' && COLLAB_DATA.userPermission === 'participant';

        let localControls = '';
        if (isController) {
            localControls = `
                <button class="remote-control-btn toggle-resolution-lock" title="${t('tooltips.lockResolution')}"><i class="fas fa-lock-open"></i></button>
                <button class="remote-control-btn resize-to-client" data-public-id="${COLLAB_DATA.userPublicId}" title="${t('tooltips.resizeClient')}"><i class="fas fa-desktop"></i></button>
                <button class="remote-control-btn designate-speaker" data-public-id="${COLLAB_DATA.userPublicId}" title="${t('tooltips.designateSpeaker')}"><i class="fas fa-star"></i></button>
            `;
        }
        // Only a viewer's name is theirs to change; the controller's comes
        // from their RomM account and the broker has no rename path for it.
        const renameBtn = isController ? '' : `
                <button class="rename-btn" title="${t('tooltips.renameSelf')}"><i class="fas fa-pen"></i></button>`;
        localContainer.querySelector('.video-overlay').innerHTML = `
            <span class="name-group">
                <span class="username">${escapeHTML(isController ? (COLLAB_DATA.controllerName || t('localUsername')) : (username || t('localUsername')))}</span>${renameBtn}
            </span>
            <div class="remote-controls">${localControls}</div>`;
        localContainer.querySelector('.rename-btn')?.addEventListener('click', showRenamePrompt);

        if (isController || isParticipant) {
            initGamepadControls();
        }
        inviteTile.classList.toggle('hidden', !isController);
        updateMediaButtonUI();
    };

    // --- chat: the bar's chat column grows up over the play space while it has focus ---
    const scrollChatToBottom = () => {
        chatScroll.scrollTop = chatScroll.scrollHeight;
    };

    const openChat = () => {
        if (isChatOpen) return;
        isChatOpen = true;
        chatTab.classList.remove('unread');
        chatDock.classList.add('open');
        // The height transition has to land before the bottom is the bottom.
        chatDock.addEventListener('transitionend', scrollChatToBottom, { once: true });
        scrollChatToBottom();
    };

    const closeChat = () => {
        if (!isChatOpen) return;
        isChatOpen = false;
        chatDock.classList.remove('open');
        chatDock.addEventListener('transitionend', scrollChatToBottom, { once: true });
        if (document.activeElement === chatInput) chatInput.blur();
    };

    // --- invite: the blank tile at the end of the row flips to the link buttons ---
    const isInviteOpen = () => inviteTile.classList.contains('open');
    const openInvite = () => inviteTile.classList.add('open');
    const closeInvite = () => inviteTile.classList.remove('open');

    // navigator.clipboard is gated by the clipboard-write Permissions-Policy,
    // which a cross-origin parent (e.g. RomM iframing this room from another
    // origin) has to opt this page into and usually does not. execCommand is
    // deprecated but isn't subject to that policy, so it still works there;
    // if even that is blocked, hand the link to the user directly rather than
    // reporting a failure when the link itself was created fine.
    const copyToClipboard = async (text) => {
        if (navigator.clipboard && window.isSecureContext) {
            try {
                await navigator.clipboard.writeText(text);
                return true;
            } catch (err) {
                console.warn('[Invite] Clipboard API write blocked, falling back:', err);
            }
        }
        const scratch = document.createElement('textarea');
        scratch.value = text;
        scratch.style.position = 'fixed';
        scratch.style.opacity = '0';
        document.body.appendChild(scratch);
        scratch.focus();
        scratch.select();
        let copied = false;
        try {
            copied = document.execCommand('copy');
        } catch (err) {
            console.warn('[Invite] execCommand copy blocked:', err);
        }
        scratch.remove();
        return copied;
    };

    const initInviteControls = () => {
        inviteBtn.addEventListener('click', openInvite);
        // The broker hands back the same link for a permission all session,
        // so one fetch per permission is all that is ever needed.
        const inviteUrls = {};
        inviteTile.querySelectorAll('.invite-copy').forEach((button) => {
            let resetTimer = null;
            const flash = (text) => {
                const label = button.textContent;
                button.textContent = text;
                clearTimeout(resetTimer);
                resetTimer = setTimeout(() => {
                    button.textContent = label;
                }, INVITE_FLASH_MS);
            };
            button.addEventListener('click', async () => {
                const permission = button.dataset.permission;
                let url;
                try {
                    if (!inviteUrls[permission]) {
                        const resp = await fetch(
                            `api/session/invite?token=${encodeURIComponent(COLLAB_DATA.userToken)}`,
                            {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({ permission }),
                            }
                        );
                        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                        const invited = await resp.json();
                        inviteUrls[permission] = new URL(invited.url, window.location.href).href;
                    }
                    url = inviteUrls[permission];
                } catch (err) {
                    console.error('[Invite] failed to create link:', err);
                    flash(t('inviteLinks.failed'));
                    return;
                }

                if (await copyToClipboard(url)) {
                    flash(t('inviteLinks.copied'));
                    // Long enough to read the confirmation before the panel goes.
                    setTimeout(closeInvite, INVITE_FLASH_MS);
                    return;
                }
                window.prompt(t('inviteLinks.copyManually'), url);
            });
        });
    };

    const initDock = () => {
        toggleMicBtn.addEventListener('click', () => handleMediaToggle('mic'));
        toggleVideoBtn.addEventListener('click', () => handleMediaToggle('video'));
        settingsBtn.addEventListener('click', () => {
            unlockAllAudio();
            populateDeviceLists();
            settingsModalOverlay.classList.remove('hidden');
        });
        // Touch has no hover, so a tap on the tile itself is what surfaces the
        // self-view controls; a tap anywhere else puts them away again.
        localContainer.addEventListener('click', (e) => {
            if (e.target.closest('button, .gamepad-icon')) return;
            localContainer.classList.toggle('controls-shown');
        });

        chatForm.addEventListener('submit', handleChatSubmit);
        chatInput.addEventListener('focus', openChat);
        chatInput.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') closeChat();
        });
        chatScroll.addEventListener('click', handleChatAreaClick);
        document.getElementById('username-form').addEventListener('submit', handleUsernameSubmit);
        document.getElementById('rename-form').addEventListener('submit', handleRenameSubmit);
        renameModalOverlay.addEventListener('click', (e) => {
            if (e.target === renameModalOverlay) closeRenamePrompt();
        });
        document.getElementById('rename-input').addEventListener('keydown', (e) => {
            if (e.key === 'Escape') closeRenamePrompt();
        });

        initInviteControls();

        reloadStreamBtn.addEventListener('click', () => {
            const iframe = document.getElementById('session-frame');
            if (iframe) {
                if (iframe.getAttribute('src') === 'about:blank' && iframe.dataset.src) {
                    iframe.src = iframe.dataset.src;
                } else {
                    const currentSrc = new URL(iframe.src);
                    currentSrc.searchParams.set('t', Date.now());
                    iframe.src = currentSrc.toString();
                }
            }
        });

        updateEmulatorMenuButton = () => {
            emulatorMenuBtn.classList.toggle('hidden', !showsMenuButton(COLLAB_DATA));
        };
        updateEmulatorMenuButton();
        emulatorMenuBtn.addEventListener('click', async () => {
            // One press in flight at a time: a double tap would open and
            // close the menu before the player saw it.
            emulatorMenuBtn.disabled = true;
            if (!await toggleEmulatorMenu(fetch, COLLAB_DATA.userToken)) {
                console.warn('Emulator menu toggle was refused.');
            }
            emulatorMenuBtn.disabled = false;
            // Back to the stream, so the keyboard steers the menu instead of
            // Enter or Space pressing this button again and closing it.
            sessionFrame()?.focus();
        });

        gamingModeBtn.addEventListener('click', () => gamingMode.toggle());

        // The open chat, the invite tile, the self-view controls and the
        // touch opacity popover all minimize the same way: interacting
        // anywhere outside them. Captured so it runs before a target's own
        // handler can re-open what it just closed.
        document.addEventListener('pointerdown', (e) => {
            if (isChatOpen && !e.target.closest('#chat-dock')) closeChat();
            if (isInviteOpen() && !e.target.closest('#invite-tile')) closeInvite();
            if (!e.target.closest('#local-user-container')) localContainer.classList.remove('controls-shown');
            if (isTouchOpacityOpen() && !e.target.closest('#touch-opacity-popover, #touch-opacity-btn')) setTouchOpacityPopover(false);
        }, true);
        // The chat column is fixed rather than in the bar's flow, so its
        // closed height tracks whatever the bar is currently laid out at.
        // The same pass decides whether the tiles are bumping into it: when
        // the tiles plus a full-width column would not fit the bar, the
        // column folds to a tab at the right edge and gives the strip the
        // room. Measured against the full column width, not the slot's
        // current one, so folding cannot un-crowd the bar and unfold itself.
        const updateBarLayout = () => {
            document.documentElement.style.setProperty('--bar-height', `${videoGrid.offsetHeight}px`);
            const styles = getComputedStyle(videoGrid);
            const gap = parseFloat(styles.columnGap) || 0;
            const padding = (parseFloat(styles.paddingLeft) || 0) + (parseFloat(styles.paddingRight) || 0);
            const fullDock = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--chat-dock-width')) || 0;
            const columns = [streamVolume, roomTools]
                .reduce((sum, el) => sum + (el.offsetWidth ? el.offsetWidth + gap : 0), 0);
            const needed = videoGridContent.scrollWidth + columns + gap + fullDock + padding;
            document.body.classList.toggle('chat-crowded', needed > videoGrid.clientWidth);
        };
        const barObserver = new ResizeObserver(updateBarLayout);
        barObserver.observe(videoGrid);
        barObserver.observe(videoGridContent);
        chatTab.addEventListener('click', () => {
            openChat();
            chatInput.focus();
        });
        // Clicking into the game stream never reaches this document as a
        // pointer event; the window losing focus is the only signal.
        window.addEventListener('blur', () => {
            closeChat();
            closeInvite();
            togglePeople(false);
        });
    };

    const escapeHTML = (str) => str.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#039;');

    const peopleBtn = document.getElementById('people-btn');
    const peoplePanel = document.getElementById('people-panel');
    const peopleList = document.getElementById('people-list');
    const PEOPLE_ROLE_ORDER = { controller: 0, participant: 1, readonly: 2 };

    const personHTML = (user) => {
        const role = user.permission in PEOPLE_ROLE_ORDER ? user.permission : 'participant';
        const isSelf = user.publicId === COLLAB_DATA.userPublicId;
        const name = String(user.username || '');
        const status = [];
        if (role !== 'readonly') {
            status.push(`<i class="fas fa-microphone${user.mic ? '' : '-slash off'}" title="${t(user.mic ? 'people.micOn' : 'people.micOff')}"></i>`);
            status.push(`<i class="fas fa-video${user.camera ? '' : '-slash off'}" title="${t(user.camera ? 'people.cameraOn' : 'people.cameraOff')}"></i>`);
        }
        if (user.has_mk) {
            status.push(`<i class="fas fa-keyboard held" title="${t('people.hasInput')}"></i>`);
        }
        if (user.slot) {
            const slot = Number(user.slot);
            status.push(`<span class="people-slot" title="${t('people.gamepad', { number: slot })}"><i class="fas fa-gamepad"></i>${slot}</span>`);
        }
        let action = '';
        if (COLLAB_DATA.userRole === 'controller' && role === 'participant' && user.online) {
            const target = user.has_mk ? COLLAB_DATA.userPublicId : user.publicId;
            action = `<button type="button" class="people-action${user.has_mk ? ' active' : ''}" data-public-id="${escapeHTML(target)}" title="${t(user.has_mk ? 'people.takeInput' : 'people.giveInput')}"><i class="fas fa-keyboard"></i></button>`;
        }
        return `
            <div class="people-row${user.online ? '' : ' offline'}">
                <span class="people-avatar">${escapeHTML((name.trim()[0] || '?').toUpperCase())}</span>
                <div class="people-info">
                    <span class="people-name">${escapeHTML(name)}${isSelf ? ` <em>${t('people.you')}</em>` : ''}</span>
                    <span class="people-role">${t(role === 'controller' && !user.online ? 'people.away' : `people.roles.${role}`)}</span>
                </div>
                <div class="people-status">${status.join('')}</div>
                ${action}
            </div>`;
    };

    const renderPeople = () => {
        const order = (user) => PEOPLE_ROLE_ORDER[user.permission] ?? PEOPLE_ROLE_ORDER.participant;
        const present = currentUserState
            .filter(u => u.online || u.permission === 'controller')
            .sort((a, b) => order(a) - order(b));
        const online = String(present.filter(u => u.online).length);
        document.getElementById('people-count').textContent = online;
        document.getElementById('people-panel-count').textContent = online;
        peopleList.innerHTML = present.map(personHTML).join('');
    };

    const togglePeople = (open) => {
        peoplePanel.classList.toggle('hidden', !open);
        peopleBtn.classList.toggle('open', open);
        peopleBtn.setAttribute('aria-expanded', String(open));
    };
    peopleBtn.addEventListener('click', () => togglePeople(peoplePanel.classList.contains('hidden')));
    document.addEventListener('click', (e) => {
        if (!e.target.closest('#people-panel, #people-btn')) togglePeople(false);
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') togglePeople(false);
    });
    peopleList.addEventListener('click', (e) => {
        const button = e.target.closest('.people-action');
        if (button && ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ action: 'assign_mk', public_id: button.dataset.publicId }));
        }
    });

    const linkify = (text) => {
        const urlRegex = /(\b(https?|ftp|file):\/\/[-A-Z0-9+&@#\/%?=~_|!:,.;]*[-A-Z0-9+&@#\/%=~_|])/ig;
        return text.replace(urlRegex, (url) => `<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`);
    };

    // A server-stamped sender id settles authorship outright. The name match is
    // only the fallback for a payload that carries none, and it is wrong for any
    // peer who picked the same name: their messages read as "You" and stay silent.
    const isOwnChatMessage = (data) => {
        const senderPublicId = data.senderPublicId || data.sender_public_id;
        if (senderPublicId) return senderPublicId === COLLAB_DATA.userPublicId;
        if (COLLAB_DATA.userRole === 'controller' && data.sender === COLLAB_DATA.controllerName) return true;
        return data.sender === username;
    };

    const createMessageHTML = (data) => {
        const isSelf = isOwnChatMessage(data);
        const senderName = isSelf ? t('chat.selfUsername') : escapeHTML(data.sender);
        
        let replyHTML = '';
        if (data.replyTo && messageStore[data.replyTo]) {
            const originalMessage = messageStore[data.replyTo];
            const originalSender = escapeHTML(originalMessage.sender);
            const originalMessageSnippet = escapeHTML(originalMessage.message.substring(0, 70)) + (originalMessage.message.length > 70 ? '...' : '');
            replyHTML = `
                <div class="reply-quote">
                    <span class="reply-sender">${originalSender}</span>
                    <span class="reply-content">${originalMessageSnippet}</span>
                </div>
            `;
        }
        
        const sanitizedMessage = escapeHTML(data.message);
        const linkedMessage = linkify(sanitizedMessage);
        const timestamp = new Date(data.timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

        return `
            <div class="chat-message" data-message-id="${data.messageId}">
                <div class="message-content">
                    ${replyHTML}
                    <div class="sender-info">
                        <span class="sender">${senderName}</span>
                        <span class="timestamp">${timestamp}</span>
                    </div>
                    <div class="bubble">${linkedMessage}</div>
                    <div class="message-actions">
                        <button class="reply-btn" title="${t('tooltips.reply')}"><i class="fas fa-reply"></i></button>
                    </div>
                </div>
            </div>
        `;
    };

    const appendChatMessage = (data, type) => {
        const messagesContainer = document.getElementById('chat-messages');
        if (!messagesContainer) return;

        const isScrolledToBottom = chatScroll.scrollHeight - chatScroll.clientHeight <= chatScroll.scrollTop + 50;

        const msgEl = document.createElement('div');
        let isOwnMessage = false;

        if (type === 'chat') {
            isOwnMessage = isOwnChatMessage(data);
            msgEl.innerHTML = createMessageHTML(data);
        } else {
            let content = '';
            switch (data.type) {
                case 'user_joined': content = t('systemMessages.userJoined', { username: escapeHTML(data.username) }); break;
                case 'user_left': content = t('systemMessages.userLeft', { username: escapeHTML(data.username) }); break;
                case 'username_changed': content = t('systemMessages.usernameChanged', { old_username: escapeHTML(data.old_username), new_username: escapeHTML(data.new_username) }); break;
                case 'gamepad_change': content = escapeHTML(data.message); break;
                case 'mk_change': content = escapeHTML(data.message); break;
                case 'game_swap_kept': content = t('gameSwap.keptNotice'); break;
            }
            msgEl.className = 'system-message';
            msgEl.innerHTML = `<span>${content}</span>`;
        }
        
        messagesContainer.appendChild(msgEl);
        while (messagesContainer.children.length > MAX_STORED_MESSAGES) {
            messagesContainer.removeChild(messagesContainer.firstChild);
        }

        if (isScrolledToBottom) {
            scrollChatToBottom();
        }

        if (type === 'chat' && !isOwnMessage) {
            playNotificationSound();
            if (!isChatOpen) {
                showChatPeek(data);
            }
        }
    };

    postSwapKeptNotice = () => appendChatMessage({ type: 'game_swap_kept' }, 'system');

    const handleUsernameSubmit = async (e) => {
        e.preventDefault();
        const input = document.getElementById('username-input');
        const newUsername = input.value.trim();
        if (newUsername) {
            unlockAllAudio();
            username = newUsername;
            localStorage.setItem('collab_username', username);
            sessionStorage.setItem('collab_hasJoined_' + COLLAB_DATA.sessionId, 'true');
            ws.send(JSON.stringify({ action: 'set_username', username: username }));
            renderRoom();

            if (!mediaInitialized) {
                await startMedia();
            }
            
            isMicOn = true;
            if (localStream) localStream.getAudioTracks().forEach(t => t.enabled = true);
            if (ws && ws.setMicActive) ws.setMicActive(true);
            sendControlMessage('audio_state', true);
            updateMediaButtonUI();

            await new Promise(r => setTimeout(r, 1000));

            isWebcamOn = true;
            if (localStream && localStream.getVideoTracks().length > 0) {
                localStream.getVideoTracks().forEach(t => t.enabled = true);
                sendControlMessage('video_state', true);
            }
            updateMediaButtonUI();
        }
    };

    const handleChatSubmit = (e) => {
        e.preventDefault();
        const message = chatInput.value.trim();
        if (!message) return;
        // RoomSocket.send drops anything written to a socket that is not open,
        // so a message typed during the reconnect backoff would vanish silently.
        // The text stays in the box and the form flinches: resending after the
        // reconnect costs a keystroke instead of retyping.
        if (!ws || ws.readyState !== WebSocket.OPEN) {
            console.warn('[Chat] message not sent: the room socket is not open.');
            chatForm.classList.remove('send-failed');
            // Restarting the animation needs the class gone for a frame first.
            requestAnimationFrame(() => chatForm.classList.add('send-failed'));
            return;
        }
        const payload = {
            action: 'send_chat_message',
            message
        };
        if (replyingTo) {
            payload.replyTo = replyingTo.messageId;
        }
        ws.send(JSON.stringify(payload));
        chatInput.value = '';
        cancelReply();
    };

    const handleChatAreaClick = (e) => {
        const replyBtn = e.target.closest('.reply-btn');
        if (replyBtn) {
            const messageEl = e.target.closest('.chat-message');
            const messageId = messageEl.dataset.messageId;
            if (messageStore[messageId]) {
                replyingTo = messageStore[messageId];
                renderReplyBanner();
                chatInput.focus();
            }
        }
    };

    const renderReplyBanner = () => {
        const banner = document.getElementById('chat-reply-banner');
        if (!banner) return;
        if (replyingTo) {
            banner.style.display = 'flex';
            banner.innerHTML = `
                <span class="reply-target-text">${t('chat.replyingTo', { sender: escapeHTML(replyingTo.sender) })}</span>
                <button id="cancel-reply-btn" title="${t('tooltips.cancelReply')}">&times;</button>
            `;
            document.getElementById('cancel-reply-btn').addEventListener('click', cancelReply);
        } else {
            banner.style.display = 'none';
            banner.innerHTML = '';
        }
    };

    const cancelReply = () => {
        replyingTo = null;
        renderReplyBanner();
    };
    
    const closeModal = () => settingsModalOverlay.classList.add('hidden');
    
    const updateMediaButtonUI = () => {
        if (!toggleMicBtn || !toggleVideoBtn) return;

        toggleMicBtn.classList.toggle('inactive', !isMicOn);
        toggleMicBtn.querySelector('i').className = isMicOn ? 'fas fa-microphone' : 'fas fa-microphone-slash';

        toggleVideoBtn.classList.toggle('inactive', !isWebcamOn);
        toggleVideoBtn.querySelector('i').className = isWebcamOn ? 'fas fa-video' : 'fas fa-video-slash';

        localContainer.classList.toggle('media-live', isMicOn || isWebcamOn);
    };

    const playNotificationSound = () => {
        if (!notificationAudioCtx || notificationAudioCtx.state !== 'running') return;
        const oscillator = notificationAudioCtx.createOscillator();
        const gainNode = notificationAudioCtx.createGain();
        oscillator.connect(gainNode);
        gainNode.connect(notificationAudioCtx.destination);
        
        oscillator.type = 'sine';
        oscillator.frequency.setValueAtTime(880, notificationAudioCtx.currentTime);
        gainNode.gain.setValueAtTime(0.1, notificationAudioCtx.currentTime);
        
        gainNode.gain.exponentialRampToValueAtTime(0.00001, notificationAudioCtx.currentTime + 0.1);
        oscillator.start(notificationAudioCtx.currentTime);
        oscillator.stop(notificationAudioCtx.currentTime + 0.1);
    };

    // A closed chat still shows what just arrived: the message surfaces as a
    // bubble above the dock's input and clears itself, and tapping it opens
    // the full history.
    const showChatPeek = (data) => {
        const bubble = document.createElement('div');
        bubble.className = 'chat-peek-bubble';
        bubble.innerHTML = `
            <div class="chat-peek-sender">${escapeHTML(data.sender)}</div>
            <div class="chat-peek-message">${linkify(escapeHTML(data.message))}</div>
        `;
        bubble.addEventListener('click', () => {
            openChat();
            chatInput.focus();
        });
        chatTab.classList.add('unread');
        chatPeek.appendChild(bubble);
        while (chatPeek.children.length > MAX_PEEK_BUBBLES) {
            chatPeek.removeChild(chatPeek.firstChild);
        }

        setTimeout(() => {
            bubble.classList.add('closing');
            bubble.addEventListener('animationend', () => bubble.remove());
        }, PEEK_LIFETIME_MS);
    };

    const initGamepadControls = () => {
        const sourceBox = document.getElementById('gamepad-source-box');
        if (!sourceBox) return;

        sourceBox.innerHTML = '';
        gamepadIcons = {};

        mkIcon = document.createElement('div');
        mkIcon.id = 'mk-icon';
        mkIcon.className = 'gamepad-icon mk-icon';
        if (COLLAB_DATA.userRole === 'controller') {
            mkIcon.classList.add('draggable');
        }
        mkIcon.innerHTML = `<i class="fas fa-keyboard"></i><i class="fas fa-mouse" style="margin-left: 3px; font-size: 0.8em;"></i>`;

        if (COLLAB_DATA.userRole === 'controller') {
            localContainer.appendChild(mkIcon);
        } else {
            sourceBox.appendChild(mkIcon);
        }

        for (let i = 1; i <= GAMEPAD_COUNT; i++) {
            const icon = document.createElement('div');
            icon.id = `gamepad-icon-${i}`;
            icon.className = 'gamepad-icon';
            if (COLLAB_DATA.userRole === 'controller') {
                icon.classList.add('draggable');
            }
            icon.dataset.gamepadId = i;
            icon.innerHTML = `<i class="fas fa-gamepad"></i><span class="gamepad-number">${i}</span>`;
            gamepadIcons[i] = icon;
            sourceBox.appendChild(icon);
        }
    };

    // Set by the Controls panel further down; told who holds which slot.
    let onRemapUsers = null;

    const updateGamepadIcons = (users) => {
        if (onRemapUsers) onRemapUsers(users);
        const sourceBox = document.getElementById('gamepad-source-box');
        if (!sourceBox || Object.keys(gamepadIcons).length === 0) return;

        const assignedGamepadIds = new Set();
        let mkAssigned = false;
        users.forEach(user => {
            const slotContainer = user.publicId === COLLAB_DATA.userPublicId
                ? document.getElementById('local-user-container')
                : document.getElementById(`container-${user.publicId}`);
            slotsOf(user.slot).forEach((slot, position) => {
                assignedGamepadIds.add(slot);
                const icon = gamepadIcons[slot];
                if (!icon || !slotContainer) return;
                // Side by side in the order the member's controllers take them.
                icon.style.setProperty('--slot-position', position);
                if (icon.parentElement !== slotContainer) {
                    slotContainer.appendChild(icon);
                }
            });

            if (user.has_mk) {
                mkAssigned = true;
                const container = user.publicId === COLLAB_DATA.userPublicId
                    ? document.getElementById('local-user-container')
                    : document.getElementById(`container-${user.publicId}`);

                if (mkIcon && container && mkIcon.parentElement !== container) {
                    container.appendChild(mkIcon);
                }
            }
        });

        for (let i = 1; i <= GAMEPAD_COUNT; i++) {
            if (!assignedGamepadIds.has(i)) {
                const icon = gamepadIcons[i];
                if (icon && icon.parentElement !== sourceBox) {
                    icon.style.removeProperty('--slot-position');
                    sourceBox.appendChild(icon);
                }
            }
        }

        if (!mkAssigned && mkIcon && mkIcon.parentElement !== sourceBox) {
            if (COLLAB_DATA.userRole === 'controller') {
                const localContainer = document.getElementById('local-user-container');
                if (localContainer) localContainer.appendChild(mkIcon);
            } else {
                sourceBox.appendChild(mkIcon);
            }
        }
    };

    // Gamepad/MK handoff and tile reordering are pointer-event drags with an
    // in-page ghost rather than native HTML5 drag-and-drop: the native drag
    // image is drawn by the OS outside the page and does not show over a
    // fullscreen element, and native DnD never worked on touch at all.
    const DRAG_START_PX = 5;
    let drag = null;

    const dragTargets = () => Array.from(document.querySelectorAll('.video-container')).filter((container) => {
        const user = currentUserState.find(u => u.publicId === container.dataset.userPublicId);
        return container.id === 'gamepad-source-box' || user;
    });

    const beginDrag = (pending) => {
        const { source, pointerId } = pending;
        const ghost = source.cloneNode(true);
        ghost.classList.add('drag-ghost');
        ghost.removeAttribute('id');
        const rect = source.getBoundingClientRect();
        ghost.style.width = `${rect.width}px`;
        ghost.style.height = `${rect.height}px`;
        document.body.appendChild(ghost);

        drag = { ...pending, ghost, offsetX: pending.startX - rect.left, offsetY: pending.startY - rect.top, over: null };
        source.setPointerCapture(pointerId);

        if (drag.kind === 'stream') {
            document.body.classList.add('dragging-stream');
            source.classList.add('reordering');
        } else {
            document.body.classList.add(drag.kind === 'mk' ? 'dragging-mk' : 'dragging-gamepad');
            source.classList.add('dragging');
            dragTargets().forEach(c => c.classList.add('can-drop-gamepad'));
        }
    };

    const moveGhost = (e) => {
        drag.ghost.style.transform = `translate(${e.clientX - drag.offsetX}px, ${e.clientY - drag.offsetY}px)`;
    };

    const containerUnder = (e) => {
        // The ghost ignores pointer events, so this sees through it.
        const el = document.elementFromPoint(e.clientX, e.clientY);
        return el ? el.closest('.video-container') : null;
    };

    const endDrag = (dropped) => {
        if (!drag) return;
        const { source, kind, ghost, over } = drag;
        drag = null;
        ghost.remove();
        document.body.classList.remove('dragging-gamepad', 'dragging-mk', 'dragging-stream');
        source.classList.remove('dragging', 'reordering');
        document.querySelectorAll('.can-drop-gamepad, .drop-target').forEach(el => el.classList.remove('can-drop-gamepad', 'drop-target'));
        if (!dropped || kind === 'stream' || !over) return;

        if (kind === 'mk') {
            const publicIdToAssign = (over.id === 'gamepad-source-box') ? COLLAB_DATA.userPublicId : over.dataset.userPublicId;
            ws.send(JSON.stringify({ action: 'assign_mk', public_id: publicIdToAssign }));
            return;
        }
        const gamepadId = parseInt(source.dataset.gamepadId, 10);
        if (over.id === 'gamepad-source-box') {
            const parentContainer = source.parentElement;
            if (parentContainer && parentContainer.id !== 'gamepad-source-box') {
                // Only this gamepad: its holder keeps any others.
                ws.send(JSON.stringify({ action: 'release_slot', slot: gamepadId }));
            }
        } else {
            const userPublicId = over.dataset.userPublicId;
            if (userPublicId) ws.send(JSON.stringify({ action: 'assign_slot', viewer_public_id: userPublicId, slot: gamepadId }));
        }
    };

    videoStrip.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 || drag) return;
        const icon = e.target.closest('.gamepad-icon.draggable');
        const tile = e.target.closest('.video-container.reorderable');
        let source, kind;
        if (icon) {
            source = icon;
            kind = icon.classList.contains('mk-icon') ? 'mk' : 'gamepad';
        } else if (tile && e.pointerType === 'mouse' && !e.target.closest('button')) {
            // Touch on a tile has to stay a scroll of the strip.
            source = tile;
            kind = 'stream';
        } else {
            return;
        }
        // Nothing moves until the pointer has travelled a little, so a plain
        // click on an icon or tile still behaves like one.
        const pending = { source, kind, pointerId: e.pointerId, startX: e.clientX, startY: e.clientY };
        const onMove = (ev) => {
            if (ev.pointerId !== pending.pointerId) return;
            if (!drag) {
                if (Math.hypot(ev.clientX - pending.startX, ev.clientY - pending.startY) < DRAG_START_PX) return;
                beginDrag(pending);
            }
            moveGhost(ev);
            const over = containerUnder(ev);
            if (drag.kind === 'stream') {
                if (over && !over.classList.contains('pinned') && over !== drag.source) {
                    const rect = over.getBoundingClientRect();
                    const before = ev.clientX - rect.left < rect.width / 2;
                    over.parentNode.insertBefore(drag.source, before ? over : over.nextSibling);
                }
                return;
            }
            const target = over && over.classList.contains('can-drop-gamepad') ? over : null;
            if (target !== drag.over) {
                drag.over?.classList.remove('drop-target');
                target?.classList.add('drop-target');
                drag.over = target;
            }
        };
        const onEnd = (ev) => {
            if (ev.pointerId !== pending.pointerId) return;
            source.removeEventListener('pointermove', onMove);
            source.removeEventListener('pointerup', onEnd);
            source.removeEventListener('pointercancel', onEnd);
            endDrag(ev.type === 'pointerup');
        };
        source.addEventListener('pointermove', onMove);
        source.addEventListener('pointerup', onEnd);
        source.addEventListener('pointercancel', onEnd);
    });

    let isBouncing = false;
    videoStrip.addEventListener('wheel', e => {
        if (videoStrip.scrollWidth > videoStrip.clientWidth) {
            e.preventDefault();
            videoStrip.scrollLeft += e.deltaY;
        } else {
            if (isBouncing || Math.abs(e.deltaY) < 5) return;
            e.preventDefault();
            const bounceAmount = 20;
            const direction = e.deltaY > 0 ? -1 : 1;

            isBouncing = true;
            videoGridContent.style.transform = `translateX(${bounceAmount * direction}px)`;
            
            setTimeout(() => {
                videoGridContent.style.transform = 'translateX(0)';
                setTimeout(() => { isBouncing = false; }, 150);
            }, 150);
        }
    });

    if (videoToggleHandle) {
        videoToggleHandle.addEventListener('click', toggleVideoGrid);
    }
    
    initGestures();

    settingsModalCloseBtn.addEventListener('click', closeModal);
    settingsModalOverlay.addEventListener('click', (e) => {
        if (e.target === settingsModalOverlay) closeModal();
    });

    audioInputSelect.addEventListener('change', (e) => {
        preferredMicId = e.target.value;
        localStorage.setItem('collab_preferredMicId', preferredMicId);
        restartMediaForDeviceChange().catch(err => console.error('[Media] microphone switch failed:', err));
    });
    videoInputSelect.addEventListener('change', (e) => {
        preferredCamId = e.target.value;
        localStorage.setItem('collab_preferredCamId', preferredCamId);
        restartMediaForDeviceChange().catch(err => console.error('[Media] webcam switch failed:', err));
    });

    const sessionFrame = () => document.getElementById('session-frame');
    // Null while the frame shows a document this page cannot reach, such as
    // a browser error page after a failed load.
    const sessionFrameDoc = () => {
        const el = sessionFrame();
        try { return el ? el.contentDocument : null; } catch (err) { return null; }
    };

    // Per viewer: each browser keeps its own level, and it reaches the touch
    // gamepad inside the stream frame on every (re)load.
    const touchOpacitySlider = document.getElementById('touch-opacity-slider');
    const touchOpacityValue = document.getElementById('touch-opacity-value');
    const touchOpacityPercent = new Intl.NumberFormat(navigator.language, { style: 'percent', maximumFractionDigits: 0 });
    touchOpacitySlider.min = MIN_TOUCH_OPACITY;
    // Blocked or full storage only costs remembering the level between visits.
    let touchOpacity = 1;
    try {
        touchOpacity = parseTouchOpacity(localStorage.getItem(TOUCH_OPACITY_KEY));
    } catch (err) {
        console.warn('[Touch] Could not read touch controls opacity:', err);
    }
    const applyTouchOpacityToFrame = () => applyTouchOpacity(sessionFrameDoc(), touchOpacity);
    const showTouchOpacity = () => {
        touchOpacityValue.textContent = touchOpacityPercent.format(touchOpacity);
    };
    touchOpacitySlider.value = touchOpacity;
    showTouchOpacity();
    touchOpacitySlider.addEventListener('input', (e) => {
        touchOpacity = Number(e.target.value);
        showTouchOpacity();
        applyTouchOpacityToFrame();
    });
    // Saved once the drag settles, not on every step of it.
    touchOpacitySlider.addEventListener('change', () => {
        try {
            localStorage.setItem(TOUCH_OPACITY_KEY, touchOpacity);
        } catch (err) {
            console.warn('[Touch] Could not save touch controls opacity:', err);
        }
    });
    sessionFrame().addEventListener('load', applyTouchOpacityToFrame);

    // Per viewer keyboard pad: the keys drive a virtual standard gamepad inside
    // the stream frame, so the seat's gamepad slot routing applies unchanged.
    // All getGamepads wrapping goes through gamepadHook.js, never anywhere else.
    const KEYBOARD_PAD_KEY = 'webstation_keyboard_pad';
    const keyboardPadBtn = document.getElementById('keyboard-pad-btn');
    const keyboardPad = createKeyboardPad();
    let keyboardPadOn = false;
    try {
        keyboardPadOn = localStorage.getItem(KEYBOARD_PAD_KEY) === '1';
    } catch (err) {
        console.warn('[Keyboard] Could not read keyboard pad setting:', err);
    }
    let keyboardPadFrameWin = null;
    let removeKeyboardPadProvider = null;
    const keyboardPadFrameWindow = () => {
        try {
            const el = sessionFrame();
            return el && el.contentWindow && el.contentDocument ? el.contentWindow : null;
        } catch (err) { return null; }
    };
    const keyboardPadHasSlot = () => {
        const self = currentUserState.find(u => u.publicId === COLLAB_DATA.userPublicId);
        return Boolean(self) && slotsOf(self.slot).length > 0;
    };
    const showKeyboardPadState = () => {
        const noSlot = keyboardPadOn && !keyboardPadHasSlot();
        keyboardPadBtn.classList.toggle('active', keyboardPadOn);
        keyboardPadBtn.classList.toggle('no-slot', noSlot);
        keyboardPadBtn.setAttribute('aria-pressed', String(keyboardPadOn));
        keyboardPadBtn.title = noSlot ? t('tooltips.keyboardPadNoSlot') : t('tooltips.keyboardPad');
    };
    // The pad sits after any physical ones, so its index has to be looked up.
    const keyboardPadIndex = (win) => {
        try {
            return indexOfPad(win.navigator.getGamepads(), PAD_ID);
        } catch (err) { return -1; }
    };
    const fireGamepadEvent = (win, type, index) => {
        if (index < 0) return;
        try {
            const ev = new win.Event(type);
            ev.gamepad = keyboardPad.snapshot(index);
            win.dispatchEvent(ev);
        } catch (err) { /* frame went away */ }
    };
    const releaseKeyboardPad = () => { keyboardPad.releaseAll(); };
    // A physical pad connecting can push the keyboard pad to another index, and
    // Selkies tracks pads by index. Events wait until the poll has returned.
    const keyboardPadPlace = createIndexTracker((from, to) => setTimeout(() => {
        const win = keyboardPadFrameWin;
        if (!win || !keyboardPadOn) return;
        fireGamepadEvent(win, 'gamepaddisconnected', from);
        fireGamepadEvent(win, 'gamepadconnected', to);
    }, 0));
    const provideKeyboardPad = (index) => {
        if (!keyboardPadOn) return null;
        keyboardPadPlace.seen(index);
        return keyboardPad.snapshot(index);
    };
    const attachKeyboardPadToFrame = () => {
        releaseKeyboardPad();
        if (removeKeyboardPadProvider) removeKeyboardPadProvider();
        removeKeyboardPadProvider = null;
        keyboardPadFrameWin = null;
        keyboardPadPlace.reset();
        const win = keyboardPadFrameWindow();
        if (!win) return;
        try {
            if (!installGamepadHook(win)) return;
            keyboardPadFrameWin = win;
            removeKeyboardPadProvider = addProvider(win, provideKeyboardPad);
            win.addEventListener('keydown', onKeyboardPadKey, true);
            win.addEventListener('keyup', onKeyboardPadKey, true);
            win.addEventListener('blur', releaseKeyboardPad);
            reattachSelkiesInput(win);
            if (keyboardPadOn) fireGamepadEvent(win, 'gamepadconnected', keyboardPadIndex(win));
        } catch (err) {
            console.warn('[Keyboard] Could not attach the keyboard pad to the stream:', err);
        }
    };
    function onKeyboardPadKey(e) {
        const isDown = e.type === 'keydown';
        if (isDown && e.ctrlKey && e.altKey && e.code === 'KeyK' && !isTextTarget(e.target)) {
            e.preventDefault();
            e.stopImmediatePropagation();
            if (!e.repeat) setKeyboardPad(!keyboardPadOn);
            return;
        }
        if (!keyboardPadOn || !isMapped(e.code)) return;
        // A key already held keeps releasing even if focus has since moved to chat.
        if (isDown && (isTextTarget(e.target) || e.ctrlKey || e.altKey || e.metaKey)) return;
        if (!isDown) {
            // Only swallow the release of a key the pad actually holds.
            if (keyboardPad.release(e.code)) {
                e.preventDefault();
                e.stopImmediatePropagation();
            }
            return;
        }
        e.preventDefault();
        e.stopImmediatePropagation();
        if (!e.repeat) keyboardPad.press(e.code);
    }
    const setKeyboardPad = (on) => {
        const win = keyboardPadFrameWin;
        // Once the pad is off it is gone from the list, so look it up first.
        const lastIndex = win && !on ? keyboardPadIndex(win) : -1;
        keyboardPadOn = on;
        keyboardPadPlace.reset();
        try {
            if (on) localStorage.setItem(KEYBOARD_PAD_KEY, '1'); else localStorage.removeItem(KEYBOARD_PAD_KEY);
        } catch (err) {
            console.warn('[Keyboard] Could not save keyboard pad setting:', err);
        }
        releaseKeyboardPad();
        if (win) fireGamepadEvent(win, on ? 'gamepadconnected' : 'gamepaddisconnected', on ? keyboardPadIndex(win) : lastIndex);
        showKeyboardPadState();
    };
    keyboardPadBtn.addEventListener('click', () => setKeyboardPad(!keyboardPadOn));
    window.addEventListener('keydown', onKeyboardPadKey, true);
    window.addEventListener('keyup', onKeyboardPadKey, true);
    window.addEventListener('blur', releaseKeyboardPad);
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') releaseKeyboardPad();
    });
    sessionFrame().addEventListener('load', attachKeyboardPadToFrame);
    showKeyboardPadState();

    // Opened from the stream controls because solo mode hides your own tile.
    const touchOpacityBtn = document.getElementById('touch-opacity-btn');
    const touchOpacityPopover = document.getElementById('touch-opacity-popover');
    const POPOVER_GAP = 8;
    const placeTouchOpacityPopover = () => {
        const btn = touchOpacityBtn.getBoundingClientRect();
        const width = touchOpacityPopover.offsetWidth;
        // Solo mode puts the cluster against the right edge, so flip left there.
        const fitsRight = btn.right + POPOVER_GAP + width + POPOVER_GAP <= window.innerWidth;
        const left = fitsRight ? btn.right + POPOVER_GAP : btn.left - POPOVER_GAP - width;
        touchOpacityPopover.style.left = `${Math.max(POPOVER_GAP, left)}px`;
        touchOpacityPopover.style.bottom = `${Math.max(POPOVER_GAP, window.innerHeight - btn.bottom)}px`;
    };
    const isTouchOpacityOpen = () => !touchOpacityPopover.classList.contains('hidden');
    const setTouchOpacityPopover = (open) => {
        touchOpacityPopover.classList.toggle('hidden', !open);
        touchOpacityBtn.setAttribute('aria-expanded', String(open));
        if (open) placeTouchOpacityPopover();
    };
    touchOpacityBtn.addEventListener('click', () => {
        setTouchOpacityPopover(!isTouchOpacityOpen());
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && isTouchOpacityOpen()) {
            setTouchOpacityPopover(false);
            touchOpacityBtn.focus();
        }
    });
    window.addEventListener('resize', () => {
        if (isTouchOpacityOpen()) placeTouchOpacityPopover();
    });

    // Resets the emulator's core options at the next launch. Controller only,
    // confirmed inline (no window.confirm) because the options are shared by
    // everyone who plays on this host.
    const resetBtn = document.getElementById('core-options-reset-btn');
    const resetPopover = document.getElementById('core-options-reset-popover');
    const resetConfirmBtn = document.getElementById('core-options-reset-confirm');
    const resetCancelBtn = document.getElementById('core-options-reset-cancel');
    const isResetPopoverOpen = () => !resetPopover.classList.contains('hidden');
    const placeResetPopover = () => {
        const pos = resetPopoverPosition(
            resetBtn.getBoundingClientRect(),
            document.getElementById('stream-buttons').getBoundingClientRect(),
            {width: resetPopover.offsetWidth, height: resetPopover.offsetHeight},
            {width: window.innerWidth, height: window.innerHeight},
            POPOVER_GAP,
        );
        resetPopover.style.left = `${pos.left}px`;
        resetPopover.style.bottom = `${pos.bottom}px`;
    };
    const setResetPopover = (open) => {
        resetPopover.classList.toggle('hidden', !open);
        resetBtn.setAttribute('aria-expanded', String(open));
        if (open) placeResetPopover();
    };
    closeResetPopover = () => setResetPopover(false);
    const setResetPending = () => {
        resetBtn.disabled = true;
        // applyTranslations runs later at startup and would put the idle
        // tooltip back over the pending one.
        resetBtn.removeAttribute('data-i18n-title');
        resetBtn.title = t('coreOptionsReset.pending');
        resetBtn.setAttribute('aria-label', t('coreOptionsReset.pending'));
        resetBtn.classList.add('pending');
    };
    const clearResetPending = () => {
        resetBtn.disabled = false;
        resetBtn.setAttribute('data-i18n-title', 'coreOptionsReset.tooltip');
        resetBtn.title = t('coreOptionsReset.tooltip');
        resetBtn.setAttribute('aria-label', t('coreOptionsReset.label'));
        resetBtn.classList.remove('pending');
    };
    updateResetButton = () => {
        const shown = showsResetButton(COLLAB_DATA);
        resetBtn.classList.toggle('hidden', !shown);
        if (COLLAB_DATA.settingsResetPending) setResetPending();
        else clearResetPending();
        if (!shown || COLLAB_DATA.settingsResetPending) setResetPopover(false);
    };
    updateResetButton();
    resetBtn.addEventListener('click', () => setResetPopover(!isResetPopoverOpen()));
    resetCancelBtn.addEventListener('click', () => {
        setResetPopover(false);
        resetBtn.focus();
    });
    resetConfirmBtn.addEventListener('click', async () => {
        resetConfirmBtn.disabled = true;
        const accepted = await requestCoreOptionsReset(fetch, COLLAB_DATA.userToken);
        resetConfirmBtn.disabled = false;
        setResetPopover(false);
        if (accepted) {
            COLLAB_DATA.settingsResetPending = true;
            // Supersedes an older fetch that would read the reset as not pending. Skipped
            // while the overlay is up: during saving the context still reads "playing".
            if (swapState === 'hidden') refreshGameContext();
            setResetPending();
        } else {
            alert(t('coreOptionsReset.error'));
            resetBtn.focus();
        }
    });
    document.addEventListener('pointerdown', (e) => {
        if (isResetPopoverOpen() && !e.target.closest('#core-options-reset-popover, #core-options-reset-btn')) setResetPopover(false);
    }, true);
    window.addEventListener('blur', () => {
        if (isResetPopoverOpen()) setResetPopover(false);
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && isResetPopoverOpen()) {
            setResetPopover(false);
            resetBtn.focus();
        }
    });
    window.addEventListener('resize', () => {
        if (isResetPopoverOpen()) placeResetPopover();
    });

    // Per player gamepad remap. The mapping lives in this tab (sessionStorage,
    // per session id) and is applied inside the stream frame before Selkies
    // reads the pads, so nothing on the host changes.
    const remapBtn = document.getElementById('remap-btn');
    const remapPopover = document.getElementById('remap-popover');
    const remapPresetsEl = document.getElementById('remap-presets');
    const remapRows = document.getElementById('remap-rows');
    const remapAssign = document.getElementById('remap-assign');
    const remapUnsupported = document.getElementById('remap-unsupported');
    const remapStorageKey = REMAP_STORAGE_PREFIX + COLLAB_DATA.sessionId;
    const remapController = createRemapController();
    // Blocked storage only costs remembering the mapping across a reload.
    try {
        remapController.setMapping(parseMapping(sessionStorage.getItem(remapStorageKey)));
    } catch (err) {
        console.warn('[Remap] Could not read the saved mapping:', err);
    }
    let remapHandle = null;
    const installRemapInFrame = () => {
        const el = sessionFrame();
        let win = null;
        try { win = el ? el.contentWindow : null; } catch (err) { win = null; }
        if (win) remapHandle = installRemap(win, remapController) || remapHandle;
    };
    sessionFrame().addEventListener('load', installRemapInFrame);
    installRemapInFrame();

    const REMAP_LABEL_KEYS = [
        'faceBottom', 'faceRight', 'faceLeft', 'faceTop', 'shoulderL', 'shoulderR',
        'triggerL', 'triggerR', 'select', 'start', 'stickL', 'stickR',
    ];
    const REMAP_PRESET_KEYS = {
        default: 'presetDefault', swapAB: 'presetSwapAB', swapXY: 'presetSwapXY', swapBoth: 'presetSwapBoth',
    };
    let remapListening = null;
    let remapSlotHeld = false;

    const saveRemap = () => {
        try {
            sessionStorage.setItem(remapStorageKey, serializeMapping(remapController.mapping));
        } catch (err) {
            console.warn('[Remap] Could not save the mapping:', err);
        }
    };
    const renderRemap = () => {
        const current = remapController.mapping;
        remapPresetsEl.replaceChildren();
        Object.keys(REMAP_PRESETS).forEach((name) => {
            const label = document.createElement('label');
            const input = document.createElement('input');
            input.type = 'radio';
            input.name = 'remap-preset';
            input.value = name;
            input.checked = current.preset === name;
            input.addEventListener('change', () => setRemap(makeMapping(REMAP_PRESETS[name])));
            label.append(input, document.createTextNode(t('remap.' + REMAP_PRESET_KEYS[name])));
            remapPresetsEl.appendChild(label);
        });
        const custom = document.createElement('label');
        const customInput = document.createElement('input');
        customInput.type = 'radio';
        customInput.name = 'remap-preset';
        customInput.checked = current.preset === REMAP_CUSTOM;
        customInput.disabled = true;
        custom.append(customInput, document.createTextNode(t('remap.custom')));
        remapPresetsEl.appendChild(custom);

        remapRows.replaceChildren();
        REMAP_BUTTONS.forEach((target) => {
            const li = document.createElement('li');
            const name = document.createElement('span');
            name.textContent = t('remap.' + REMAP_LABEL_KEYS[target]);
            const bind = document.createElement('button');
            bind.type = 'button';
            bind.dataset.target = target;
            bind.textContent = t('remap.' + REMAP_LABEL_KEYS[current.map[target]]);
            bind.classList.toggle('waiting', remapListening && remapListening.target === target);
            bind.addEventListener('click', () => startRemapCapture(target));
            li.append(name, bind);
            remapRows.appendChild(li);
        });
    };
    const setRemap = (mapping) => {
        stopRemapCapture();
        remapController.setMapping(mapping);
        saveRemap();
        renderRemap();
    };
    const standardPads = () => (remapHandle ? remapHandle.raw() : []).filter(p => p && p.mapping === 'standard');
    const refreshRemapNote = () => {
        const odd = remapHandle ? remapHandle.raw().some(p => p && p.connected && p.mapping !== 'standard') : false;
        remapUnsupported.classList.toggle('hidden', !odd);
    };

    // Press-to-assign: wait for a fresh press on a raw (unmapped) pad.
    const stopRemapCapture = () => {
        if (!remapListening) return;
        clearTimeout(remapListening.timer);
        clearInterval(remapListening.poll);
        remapListening = null;
        remapAssign.classList.add('hidden');
    };
    const startRemapCapture = (target) => {
        stopRemapCapture();
        const pressed = () => {
            const set = new Set();
            standardPads().forEach(p => REMAP_BUTTONS.forEach((i) => {
                if (p.buttons[i] && p.buttons[i].pressed) set.add(p.index + ':' + i);
            }));
            return set;
        };
        // Buttons already down when listening starts do not count.
        const held = pressed();
        const poll = setInterval(() => {
            const now = pressed();
            for (const key of now) {
                if (held.has(key)) continue;
                const source = Number(key.split(':')[1]);
                const map = remapController.mapping.map.slice();
                map[target] = source;
                setRemap(makeMapping(map));
                return;
            }
            held.forEach(key => { if (!now.has(key)) held.delete(key); });
        }, 30);
        const timer = setTimeout(() => { stopRemapCapture(); renderRemap(); }, 10000);
        remapListening = { target, poll, timer };
        remapAssign.classList.remove('hidden');
        renderRemap();
    };
    document.getElementById('remap-reset').addEventListener('click', () => setRemap(makeMapping(REMAP_PRESETS.default)));

    const REMAP_GAP = 8;
    const placeRemapPopover = () => {
        const btn = remapBtn.getBoundingClientRect();
        const width = remapPopover.offsetWidth;
        const fitsRight = btn.right + REMAP_GAP + width + REMAP_GAP <= window.innerWidth;
        const left = fitsRight ? btn.right + REMAP_GAP : btn.left - REMAP_GAP - width;
        remapPopover.style.left = `${Math.max(REMAP_GAP, left)}px`;
        remapPopover.style.bottom = `${Math.max(REMAP_GAP, window.innerHeight - btn.bottom)}px`;
    };
    const isRemapOpen = () => !remapPopover.classList.contains('hidden');
    const setRemapPopover = (open) => {
        remapPopover.classList.toggle('hidden', !open);
        remapBtn.setAttribute('aria-expanded', String(open));
        if (open) {
            renderRemap();
            refreshRemapNote();
            placeRemapPopover();
        } else {
            stopRemapCapture();
        }
    };
    remapBtn.addEventListener('click', () => setRemapPopover(!isRemapOpen()));
    // Escape cancels a capture in progress first; a second Escape closes the panel.
    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape' || !isRemapOpen()) return;
        if (remapListening) {
            stopRemapCapture();
            renderRemap();
        } else {
            setRemapPopover(false);
            remapBtn.focus();
        }
    });
    document.addEventListener('pointerdown', (e) => {
        if (isRemapOpen() && !e.target.closest('#remap-popover, #remap-btn')) setRemapPopover(false);
    }, true);
    // A click into the stream moves focus into the frame, which the parent only
    // sees as a window blur. Close then so the panel never blocks play.
    window.addEventListener('blur', () => {
        if (isRemapOpen()) setRemapPopover(false);
    });
    window.addEventListener('resize', () => {
        if (isRemapOpen()) placeRemapPopover();
    });
    // Only a player holding a gamepad slot gets the button; the saved mapping stays.
    onRemapUsers = (users) => {
        const self = users.find(u => u.publicId === COLLAB_DATA.userPublicId);
        remapSlotHeld = !!self && slotsOf(self.slot).length > 0;
        remapBtn.classList.toggle('hidden', !remapSlotHeld);
        if (!remapSlotHeld && isRemapOpen()) setRemapPopover(false);
    };

    videoStrip.addEventListener('click', (e) => {
        const btn = e.target.closest('.remote-control-btn');
        if (!btn) return;
    
        unlockAllAudio();
        const publicId = btn.dataset.publicId;
        const stream = remoteStreams[publicId];

        if (btn.classList.contains('mute-audio')) {
            if (!stream) return;
            stream.audioMuted = !stream.audioMuted;
            if (stream.mediaId && ws && ws.setAudioActive) ws.setAudioActive(stream.mediaId, !stream.audioMuted);
            if (stream.audioContext) {
                if (stream.audioMuted && stream.audioContext.state === 'running') {
                    stream.audioContext.suspend();
                } else if (!stream.audioMuted && stream.audioContext.state === 'suspended') {
                    stream.audioContext.resume();
                }
            }
            btn.classList.toggle('inactive', stream.audioMuted);
            btn.querySelector('i').className = stream.audioMuted ? 'fas fa-microphone-slash' : 'fas fa-microphone';
        } else if (btn.classList.contains('mute-video')) {
            if (!stream) return;
            stream.videoMuted = !stream.videoMuted;
            btn.classList.toggle('inactive', stream.videoMuted);
            btn.querySelector('i').className = stream.videoMuted ? 'fas fa-video-slash' : 'fas fa-video';
            
            if (stream.videoMuted) {
                // No further frames are decoded while muted, so the <video> would
                // otherwise sit frozen on the last one: hide it and blank the canvas.
                // The next frame after unmuting reveals the sink again.
                hideRemoteSink(stream);
                stream.ctx.fillStyle = '#222';
                stream.ctx.fillRect(0, 0, stream.canvas.width, stream.canvas.height);
            } else {
                stream.hasReceivedKeyFrame = false;
            }
        } else if (btn.classList.contains('resize-to-client')) {
            const res = clientResolutions[publicId];
            if (!res) {
                console.warn(`[Controller] No resolution data available for client ${publicId}`);
                return;
            }
            console.log(`[Controller] Manually resizing to client ${publicId}: ${res.width}x${res.height}`);
            const iframe = document.getElementById('session-frame');
            if (iframe && iframe.contentWindow) {
                iframe.contentWindow.postMessage({ type: 'setManualResolution', width: res.width, height: res.height }, window.location.origin);
            }
        } else if (btn.classList.contains('toggle-resolution-lock')) {
            isResolutionLocked = !isResolutionLocked;
            btn.querySelector('i').className = isResolutionLocked ? 'fas fa-lock' : 'fas fa-lock-open';
            console.log(`[Controller] Resolution Lock is now ${isResolutionLocked}`);
            if (!isResolutionLocked) {
                applyAutoResolution();
            }
        } else if (btn.classList.contains('designate-speaker')) {
            const publicIdToSet = (currentDesignatedSpeaker === publicId) ? null : publicId;
            ws.send(JSON.stringify({ action: 'set_designated_speaker', public_id: publicIdToSet }));
        }
    });

    applyTranslations(document.body, t);
    initDock();
    renderRoom();
    connectWebSocket();
    updateSpeakingIndicators();

    document.body.addEventListener('click', initNotificationAudio, { once: true });
    document.body.addEventListener('keydown', initNotificationAudio, { once: true });

    // A seat token is personal and comes out of the address bar; an invite
    // token is the shared link and can stay, since reloading on it is what
    // brings this tab back to its own seat.
    if (window.history.replaceState) {
        const url = new URL(window.location);
        url.searchParams.delete('token');
        url.searchParams.delete('access_token');
        window.history.replaceState({ path: url.href }, '', url.href);
    }

    const iframeEl = document.getElementById('session-frame');
    if (iframeEl) {
        // Trailing debounce: fullscreen entry and edge drags pass through
        // intermediate sizes, each of which would restart the stream.
        const RESIZE_SETTLE_MS = 250;
        let resizeTimer = null;
        const reportResolution = () => {
            resizeTimer = null;
            if (ws && ws.readyState === WebSocket.OPEN) {
                const width = iframeEl.clientWidth;
                const height = iframeEl.clientHeight;
                ws.send(JSON.stringify({ action: 'client_resolution', width, height }));
                if (COLLAB_DATA.userRole === 'controller') {
                    clientResolutions[COLLAB_DATA.userPublicId] = { width, height };
                    if (!isResolutionLocked && currentMkOwner === COLLAB_DATA.userPublicId) {
                        applyAutoResolution();
                    }
                }
            }
        };
        const resizeObserver = new ResizeObserver(() => {
            if (resizeTimer) clearTimeout(resizeTimer);
            resizeTimer = setTimeout(reportResolution, RESIZE_SETTLE_MS);
        });
        resizeObserver.observe(iframeEl);
        // Re-applied on every stream (re)load so a reload keeps RomM's volume.
        iframeEl.addEventListener('load', sendVolumeToIframe);
    }

    // Replicates selkies gaming mode from the top-level page: fullscreen the
    // frame, pointer lock the core's overlay inside it, keyboard lock from here.
    // Avoids the permission click-through of activating it in the child frame.
    const gamingMode = (() => {
        const LOCKED_KEYS = ['AltLeft', 'AltRight', 'Tab', 'Escape', 'MetaLeft', 'MetaRight', 'ContextMenu'];
        const LOCK_RETRY_MS = 60;
        const LOCK_RETRIES = 5;
        // Waiting for a target is not the same wait as waiting out a refusal:
        // a refusal is the few frames a fullscreen transition takes, while a
        // missing target is the frame still loading and selkies not having
        // attached its input element yet, which is a page load away. One
        // budget for both gave up on the stream before it had come up.
        const LOCK_TARGET_WAIT_MS = 250;
        const LOCK_TARGET_WAITS = 20;
        const ESCAPE_PRESSES = 3;
        const ESCAPE_WINDOW_MS = 1000;
        let boundDoc = null;
        let active = false;
        let escapePresses = 0;
        let lastEscapeAt = 0;
        let lockAttempt = 0;
        let targetWait = 0;
        let lockTimer = null;
        // One retry is ever pending: every entry point below asks for a lock
        // and refills the budgets, and without this each of them would leave
        // its own chain running against the same two counters, none of them
        // able to exhaust a budget the others keep resetting.
        const scheduleLock = (delay) => {
            if (lockTimer !== null) clearTimeout(lockTimer);
            lockTimer = setTimeout(() => { lockTimer = null; requestLock(); }, delay);
        };
        // Both budgets are reset at every point the user asks for a lock, so
        // each request gets a full one rather than inheriting a spent one.
        const resetLockBudgets = () => {
            lockAttempt = 0;
            targetWait = 0;
            if (lockTimer !== null) { clearTimeout(lockTimer); lockTimer = null; }
        };

        const isFullscreen = () => {
            const el = sessionFrame();
            return !!el && document.fullscreenElement === el;
        };
        const lockTarget = () => {
            const el = sessionFrame();
            const doc = sessionFrameDoc();
            if (!el || !doc) return null;
            const input = el.contentWindow && el.contentWindow.webrtcInput;
            return (input && input.element) || doc.getElementById('overlayInput');
        };

        const requestLock = () => {
            if (!isFullscreen()) return;
            const doc = sessionFrameDoc();
            const target = lockTarget();
            if (!doc || !target || typeof target.requestPointerLock !== 'function') {
                waitForTarget();
                return;
            }
            if (doc.pointerLockElement === target) return;
            try {
                // Chromium hands back a promise and rejects it on refusal;
                // Firefox and Safari hand back nothing at all. Every engine
                // fires pointerlockerror either way, so that event is what
                // drives the retry and the rejection is swallowed only to
                // keep an unhandled one out of the console.
                const request = target.requestPointerLock();
                if (request && typeof request.catch === 'function') request.catch(() => {});
            } catch (err) {
                // A synchronous throw is the one case that fires no
                // pointerlockerror, so the next attempt has to be kicked by
                // hand. On the target budget, not the refusal one: what throws
                // here is a document swapped out between lockTarget() and the
                // call, leaving a detached element, and the replacement is a
                // page load away just as a target that never existed is.
                console.warn('[Gaming] Pointer lock threw:', err);
                waitForTarget();
            }
        };
        // Nothing was asked for, so nothing will fire pointerlockerror and the
        // next attempt has to be kicked by hand. This is the frame between
        // documents or selkies not having attached its input element yet,
        // neither of which is over in the time a refusal takes to settle, so
        // it waits longer and on a budget of its own.
        const waitForTarget = () => {
            if (!isFullscreen()) return;
            if (targetWait >= LOCK_TARGET_WAITS) {
                console.warn('[Gaming] No pointer lock target in the stream frame; giving up.');
                return;
            }
            targetWait += 1;
            scheduleLock(LOCK_TARGET_WAIT_MS);
        };
        // Chrome refuses a lock while fullscreen is still settling, so a
        // refusal is retried on a short timer before it is called a failure.
        const onFrameLockError = () => {
            if (!isFullscreen()) return;
            if (lockAttempt >= LOCK_RETRIES) {
                console.warn('[Gaming] Pointer lock refused; giving up after', LOCK_RETRIES, 'retries.');
                return;
            }
            lockAttempt += 1;
            scheduleLock(LOCK_RETRY_MS);
        };
        const releaseLock = () => {
            const doc = sessionFrameDoc();
            if (doc && doc.pointerLockElement && typeof doc.exitPointerLock === 'function') doc.exitPointerLock();
        };
        const lockKeyboard = () => {
            if (navigator.keyboard && typeof navigator.keyboard.lock === 'function') {
                navigator.keyboard.lock(LOCKED_KEYS).catch((err) => console.warn('[Gaming] Keyboard lock refused:', err));
            }
        };
        const unlockKeyboard = () => {
            if (navigator.keyboard && typeof navigator.keyboard.unlock === 'function') {
                try { navigator.keyboard.unlock(); } catch (err) { /* nothing was locked */ }
            }
        };

        // Clicks in the stream wake audio and re-lock after an Escape release.
        const onFrameMouseDown = (e) => {
            unlockAllAudio();
            if (e.button !== 0) return;
            resetLockBudgets();
            requestLock();
        };
        // Selkies escape hatch: three quick Escapes exit, third press swallowed.
        // Bound at frame load so it runs before the core's keydown listener.
        const onFrameKeyDown = (e) => {
            if (!isFullscreen() || e.repeat) return;
            const now = performance.now();
            if (e.code !== 'Escape' || now - lastEscapeAt > ESCAPE_WINDOW_MS) escapePresses = 0;
            lastEscapeAt = now;
            if (e.code !== 'Escape') return;
            escapePresses += 1;
            if (escapePresses < ESCAPE_PRESSES) return;
            escapePresses = 0;
            e.preventDefault();
            e.stopImmediatePropagation();
            leave();
        };
        // Keyed by document; the window proxy survives a reload, listeners do not.
        const unbindFrame = () => {
            if (!boundDoc) return;
            try {
                const win = boundDoc.defaultView;
                if (win) win.removeEventListener('keydown', onFrameKeyDown, true);
                boundDoc.removeEventListener('mousedown', onFrameMouseDown, true);
                boundDoc.removeEventListener('pointerlockerror', onFrameLockError);
            } catch (err) { /* frame gone */ }
            boundDoc = null;
        };
        const bindFrame = () => {
            const doc = sessionFrameDoc();
            if (!doc || doc === boundDoc) return;
            unbindFrame();
            const win = doc.defaultView;
            if (!win) return;
            win.addEventListener('keydown', onFrameKeyDown, true);
            doc.addEventListener('mousedown', onFrameMouseDown, true);
            doc.addEventListener('pointerlockerror', onFrameLockError);
            boundDoc = doc;
        };

        const setActive = (next) => {
            if (active === next) return;
            active = next;
            if (COLLAB_DATA.userRole !== 'controller' && ws && ws.readyState === WebSocket.OPEN) {
                ws.send(JSON.stringify({ action: 'force_cursor_render', state: next ? 1 : 0 }));
            }
        };

        const enter = () => {
            const el = sessionFrame();
            if (!el || typeof el.requestFullscreen !== 'function') return;
            // Locks are taken on fullscreenchange; the transition cancels an earlier lock.
            el.requestFullscreen().catch((err) => console.error('[Gaming] Fullscreen refused:', err));
            el.focus();
        };
        // Scoped to the frame: with some other element fullscreen this is not
        // gaming mode's to close, and toggle falls through to entering instead.
        const leave = () => {
            if (isFullscreen() && document.exitFullscreen) {
                document.exitFullscreen().catch((err) => console.error('[Gaming] Fullscreen exit refused:', err));
            }
        };

        document.addEventListener('fullscreenchange', () => {
            if (isFullscreen()) {
                bindFrame();
                resetLockBudgets();
                requestLock();
                lockKeyboard();
                setActive(true);
            } else {
                unlockKeyboard();
                releaseLock();
                setActive(false);
                // There is nothing to lock outside fullscreen, so a pending
                // retry would only wake up to find that out.
                resetLockBudgets();
            }
        });
        // Bind every frame document as it loads; handlers idle outside gaming mode.
        const el = sessionFrame();
        if (el) {
            el.addEventListener('load', () => {
                bindFrame();
                // A reload swaps the document out from under an active lock and
                // the new one starts unlocked, with nothing left retrying by
                // then. The load is where the new document first exists, so the
                // lock is asked for again there with both budgets fresh.
                if (isFullscreen()) {
                    resetLockBudgets();
                    requestLock();
                }
            });
            bindFrame();
        }

        return {
            toggle: () => (isFullscreen() ? leave() : enter()),
            exitIfActive: () => { if (active) leave(); },
        };
    })();
});
