import assert from 'node:assert/strict';
import { test } from 'node:test';

let frames = [];
const context = new Proxy({}, {
    get: (target, name) => target[name] ?? (() => ({ addColorStop() {} })),
    set: (target, name, value) => ((target[name] = value), true),
});
globalThis.window = { devicePixelRatio: 1 };
globalThis.document = { hidden: false, documentElement: {}, addEventListener() {} };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '#000000' });
globalThis.ResizeObserver = class { observe() {} };
globalThis.requestAnimationFrame = (callback) => frames.push(callback);

const { createVisualizer, meterPosition } = await import('./visualizer.js');

const element = () => ({ style: {} });
const canvas = { getContext: () => context, getBoundingClientRect: () => ({ width: 600, height: 200 }), parentElement: {} };
const SILENT = { running: false, gateOpen: false, input: -120, output: -120, bands: [] };
const LOUD = { running: true, gateOpen: true, input: -12, output: -9, bands: new Array(64).fill(0.7) };

let clock = 1000;
function run(maxFrames) {
    let drawn = 0;
    while (frames.length && drawn < maxFrames) {
        const due = frames;
        frames = [];
        clock += 16.7;
        for (const callback of due) callback(clock);
        drawn += 1;
    }
    return drawn;
}

test('the meter scale runs from -60 dB to 0 dB', () => {
    assert.equal(meterPosition(-120), 0);
    assert.equal(meterPosition(-30), 0.5);
    assert.equal(meterPosition(6), 1);
});

for (const mode of ['spec', 'pulse', 'cascade']) {
    test(`${mode}: draws while running and schedules no frame once stopped and settled`, () => {
        const inputFill = element();
        const visualizer = createVisualizer({ canvas, inputFill, outputFill: element(), reduceMotion: { matches: false } });
        visualizer.setMode(mode);
        visualizer.update(LOUD);
        assert.equal(run(120), 120);
        assert.equal(inputFill.style.transform, 'scaleY(0.19999999999999996)');

        visualizer.update(SILENT);
        assert.ok(run(300) < 200, 'the levels should fade out within a few seconds');
        assert.equal(inputFill.style.transform, 'scaleY(1)');

        visualizer.update(SILENT); // the backend keeps sending while stopped
        assert.equal(frames.length, 0);
        visualizer.update(LOUD);
        assert.equal(frames.length, 1);
        frames = [];
    });
}
