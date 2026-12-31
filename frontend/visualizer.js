/* Level meters and the live display. Draws only while there is something to show: once the engine
   is stopped and the levels have settled, no animation frame is scheduled. */

export const FLOOR_DB = -60;
const BANDS = 64;
const SHOWN_BANDS = 40; // the rest is above the range of a voice
const BARS = 36;
const LEVEL_MS = 90; // time constants, so the motion is the same at 60 and 144 Hz
const BAND_MS = 75;
const MIN_FRAME_MS = 14; // no more than about 60 frames a second
const CALM_FRAME_MS = 200; // with "reduce motion"
const HISTORY = 30;
const HISTORY_STEP_MS = 33;

/** Position of a level on the meter scale, 0 to 1. */
export function meterPosition(db) {
    return Math.min(1, Math.max(0, (db - FLOOR_DB) / -FLOOR_DB));
}

export function createVisualizer({ canvas, inputFill, outputFill, reduceMotion }) {
    const ctx = canvas.getContext('2d');
    const target = new Float32Array(BANDS);
    const bands = new Float32Array(BANDS);
    const history = Array.from({ length: HISTORY }, () => new Float32Array(BARS));
    let historyHead = 0;
    let historyAge = 0;
    const input = { target: FLOOR_DB, now: FLOOR_DB, el: inputFill, shown: -1 };
    const output = { target: FLOOR_DB, now: FLOOR_DB, el: outputFill, shown: -1 };

    let mode = 'spec';
    let running = false;
    let resting = false; // stopped and faded out, so nothing changes until the engine runs again
    let gateOpen = false;
    let width = 0;
    let height = 0;
    let colours = {};
    let gradient = null;
    let frame = 0;
    let lastDraw = 0;

    function wake() {
        if (!frame && !document.hidden) frame = requestAnimationFrame(tick);
    }

    function tick(now) {
        frame = 0;
        const elapsed = now - lastDraw;
        if (elapsed < (reduceMotion.matches ? CALM_FRAME_MS : MIN_FRAME_MS)) {
            wake();
            return;
        }
        lastDraw = now;
        advance(Math.min(elapsed, 250));
        resting = !running && settle();
        draw(now);
        if (!resting) wake();
    }

    function advance(ms) {
        const levelStep = 1 - Math.exp(-ms / LEVEL_MS);
        for (const level of [input, output]) {
            level.now += (level.target - level.now) * levelStep;
            showLevel(level);
        }
        const bandStep = 1 - Math.exp(-ms / BAND_MS);
        for (let i = 0; i < BANDS; i++) bands[i] += (target[i] - bands[i]) * bandStep;

        historyAge += ms;
        if (historyAge >= HISTORY_STEP_MS) {
            historyAge = 0;
            historyHead = (historyHead + 1) % HISTORY;
            const newest = history[historyHead];
            for (let i = 0; i < BARS; i++) newest[i] = bandAt(i);
        }
    }

    function showLevel(level) {
        const position = Math.round(meterPosition(level.now) * 500) / 500;
        if (position === level.shown) return;
        level.shown = position;
        level.el.style.transform = `scaleY(${1 - position})`;
    }

    // True once everything has faded out; snaps the remainder to rest.
    function settle() {
        if (input.now > FLOOR_DB + 0.2 || output.now > FLOOR_DB + 0.2) return false;
        if (bands.some((v) => v > 0.004)) return false;
        bands.fill(0);
        for (const row of history) row.fill(0);
        return true;
    }

    const bandAt = (bar) => bands[Math.floor((bar / BARS) * SHOWN_BANDS)];

    function draw(now) {
        ctx.fillStyle = colours.well;
        ctx.fillRect(0, 0, width, height);
        if (mode === 'spec') drawSpectrum();
        else if (mode === 'pulse') drawPulse(now);
        else drawCascade();
    }

    function drawSpectrum() {
        const gap = 3;
        const barWidth = (width - (BARS + 1) * gap) / BARS;
        ctx.fillStyle = gradient;
        for (let i = 0; i < BARS; i++) {
            const barHeight = Math.max(2, bandAt(i) * (height - 12));
            ctx.fillRect(gap + i * (barWidth + gap), height - barHeight, barWidth, barHeight);
        }
    }

    // Not a waveform: the backend sends bands only, so their energy drives the line.
    function drawPulse(now) {
        const points = 96;
        let energy = 0;
        if (gateOpen) {
            for (const v of bands) energy += v;
            energy /= BANDS;
        }
        const time = reduceMotion.matches ? 0 : now * 0.006;
        ctx.beginPath();
        for (let i = 0; i < points; i++) {
            const pos = i / (points - 1);
            const wave = Math.sin(i * 0.2 + time) * bands[4] + 0.6 * Math.sin(i * 0.4 - time * 1.2) * bands[10];
            const y = height / 2 + wave * Math.sin(pos * Math.PI) * Math.min(1, energy * 3) * height * 0.4;
            ctx.lineTo(pos * width, y);
        }
        ctx.lineWidth = 2.5;
        ctx.strokeStyle = colours.accent;
        ctx.stroke();
    }

    function drawCascade() {
        const rows = reduceMotion.matches ? 1 : HISTORY;
        const depth = Math.min(3, (height * 0.45) / HISTORY);
        for (let age = rows - 1; age >= 0; age--) {
            const row = history[(historyHead - age + HISTORY) % HISTORY];
            const nearness = 1 - age / HISTORY;
            ctx.beginPath();
            for (let i = 0; i < BARS; i++) {
                const x = age * 0.8 + (i / (BARS - 1)) * (width - HISTORY * 0.8);
                ctx.lineTo(x, height - 10 - age * depth - row[i] * height * 0.42);
            }
            ctx.globalAlpha = 0.12 + nearness * 0.88;
            ctx.lineWidth = 1 + nearness;
            ctx.strokeStyle = age < 6 ? colours.accent : colours.accent2;
            ctx.stroke();
        }
        ctx.globalAlpha = 1;
    }

    function resize() {
        const ratio = window.devicePixelRatio || 1;
        const rect = canvas.getBoundingClientRect();
        width = rect.width;
        height = rect.height;
        canvas.width = Math.max(1, Math.round(width * ratio));
        canvas.height = Math.max(1, Math.round(height * ratio));
        // Setting the size resets the context; setTransform cannot compound the way scale() would.
        ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
        refreshColours();
    }

    function refreshColours() {
        const css = getComputedStyle(document.documentElement);
        const token = (name) => css.getPropertyValue(name).trim();
        colours = { well: token('--well'), accent: token('--accent'), accent2: token('--accent-2') };
        gradient = ctx.createLinearGradient(0, height, 0, 0);
        gradient.addColorStop(0, colours.accent);
        gradient.addColorStop(1, colours.accent2);
        draw(performance.now());
        wake();
    }

    new ResizeObserver(resize).observe(canvas.parentElement);
    document.addEventListener('visibilitychange', wake);
    resize();

    return {
        refreshColours,
        setMode(name) {
            mode = name;
            wake();
        },
        update(metrics) {
            running = metrics.running;
            gateOpen = metrics.gateOpen;
            input.target = metrics.input;
            output.target = metrics.output;
            for (let i = 0; i < BANDS; i++) target[i] = metrics.bands[i] || 0;
            if (running || !resting) wake();
        },
    };
}
