/* HushCore dashboard: settings, devices, presets and engine control.
   connection.js talks to the backend, visualizer.js draws the live signal. */

import { api, connect, sendSetting, settingsSettled } from './connection.js';
import { createOverloadWatch } from './overload.js';
import { createVisualizer, meterPosition } from './visualizer.js';

const SETTING_SEND_INTERVAL_MS = 50; // caps slider traffic at about 20 messages/s per control
// Float settings pass through JSON and backend coercion, so exact equality would miss
// presets that were applied correctly.
const FLOAT_TOLERANCE = 1e-4;
const TOAST_LIMIT = 3;
const DELETE_ARM_MS = 3000;
const METER_TEXT_INTERVAL_MS = 250;
const HQ_AI_SAMPLE_RATE = 48000;
const SILENCE_DB = -120;

const BUILTIN_LABELS = { off: 'Bypass', voice: 'Clean voice', gaming: 'Gaming', broadcaster: 'Broadcaster' };
const ENGINE_LABELS = { auto: 'Auto', native: 'Native', python: 'Python' };
// Easy-view tone slider steps. These shape the EQ only and are not presets.
const TONE_STEPS = [
    { label: 'Warm', low: 4.0, mid: 0.5, high: -3.0 },
    { label: 'Natural', low: 0.0, mid: 0.0, high: 0.0 },
    { label: 'Bright', low: -2.0, mid: 1.0, high: 4.5 },
];
// The engine writes to this endpoint; applications read HushCore Microphone instead.
const HUSHCORE_SINK_NAME = 'hushcore sink';

// --- State ----------------------------------------------------------------
let settings = {};
let presets = { builtin: {}, user: {} };
let virtualDevice = null;
let engineState = null; // reply of /api/engine
let live = null; // latest metrics frame, null while disconnected
let powerBusy = false;
let engineBusy = false;
let armedDelete = null;
let shownNotice = null;
let shownReconnect = null;
let lastSaveErrorAt = 0;
// Order of local changes per setting, so an older reply of the backend cannot undo a newer one.
let changeCount = 0;
const changedAt = new Map();
let reloadTimer = 0;
let powerPending = null; // status text while a start is on its way
let refreshing = false;
let vstBusy = false;
let vstState = { loaded: false, failed: false };
let saveFailedShown = false;
let lastWarning = null;
let meterTextAt = 0;
let connectedBefore = false;
const throttles = new Map();

const $ = (id) => document.getElementById(id);
const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

const dom = {
    app: $('app-wrapper'),
    stage: $('stage'),
    powerBtn: $('power-btn'),
    engineStatus: $('engine-status'),
    aiStatus: $('ai-status'),
    connection: $('connection-indicator'),
    toastRegion: $('toast-region'),
    refreshDevicesBtn: $('refresh-devices-btn'),
    inputSelect: $('input-device-select'),
    outputSelect: $('output-device-select'),
    monitorSelect: $('monitor-device-select'),
    routingNotice: $('routing-tip-box'),
    installCommand: $('install-command'),
    installCommandText: $('install-command-text'),
    copyCommandBtn: $('virtual-device-copy'),
    bufferSizeSelect: $('buffer-size-select'),
    audioModeCheckbox: $('audio-mode-checkbox'),
    engineModeGroup: $('engine-mode-group'),
    engineModeNote: $('engine-mode-note'),
    statusRate: $('status-rate'),
    statusLatency: $('status-latency'),
    statusCpu: $('status-cpu'),
    statusEngine: $('status-engine'),
    statusXruns: $('status-xruns'),
    statusXrunsItem: $('status-xruns-item'),
    inputMeter: $('input-meter'),
    inputMeterVal: $('input-meter-val'),
    outputMeter: $('output-meter'),
    outputMeterVal: $('output-meter-val'),
    gateMarker: $('gate-threshold-marker'),
    clipIndicator: $('clip-indicator'),
    gateLed: $('gate-led'),
    gateText: $('gate-text'),
    userPresetList: $('user-preset-list'),
    savePresetForm: $('save-preset-form'),
    savePresetInput: $('save-preset-input'),
    savePresetBtn: $('save-preset-btn'),
    easyToneSlider: $('easy-tone-slider'),
    easyToneVal: $('easy-tone-val'),
    nsInfo: $('df-availability-info'),
    fxTabs: $('fx-tabs'),
    vstPathInput: $('vst-path-input'),
    vstLoadBtn: $('vst-load-btn'),
    vstEditorBtn: $('vst-editor-btn'),
    vstStatus: $('vst-status'),
    themeBtn: $('theme-btn'),
    themeMenu: $('theme-menu'),
};

const VIEW_BUTTONS = { simple: $('view-mode-simple'), adv: $('view-mode-adv') };
const NS_BUTTONS = { off: $('ns-mode-off'), eco: $('ns-mode-eco'), high: $('ns-mode-high') };
const VIZ_BUTTONS = { spec: $('viz-tab-spec'), pulse: $('viz-tab-pulse'), cascade: $('viz-tab-cascade') };
// Tells whether the effect behind each tab is on.
const EFFECT_TABS = {
    'fx-ns': (s) => s.ns_mode !== 'off',
    'fx-gate': (s) => s.gate_enabled,
    'fx-eq': (s) => s.eq_enabled,
    'fx-comp': (s) => s.compressor_enabled,
    'fx-deess': (s) => s.deesser_enabled,
    'fx-excite': (s) => s.exciter_enabled,
    'fx-vst': (s) => s.vst_enabled,
};

const overloadWatch = createOverloadWatch();
const visualizer = createVisualizer({
    canvas: $('visualizer-canvas'),
    inputFill: $('input-meter-fill'),
    outputFill: $('output-meter-fill'),
    reduceMotion,
});

// --- Helpers --------------------------------------------------------------
function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
}

function setPressed(buttons, active) {
    for (const [name, btn] of Object.entries(buttons)) btn.setAttribute('aria-pressed', String(name === active));
}

// `disabled` would drop the keyboard focus from the control that was just used.
function setBusy(control, busy) {
    if (busy) control.setAttribute('aria-disabled', 'true');
    else control.removeAttribute('aria-disabled');
}

const finiteOr = (v, fallback) => (typeof v === 'number' && Number.isFinite(v) ? v : fallback);
const sentence = (text) => text.charAt(0).toUpperCase() + text.slice(1);

// The view and the display mode are conveniences; without storage they start at the default.
function remember(name, value) {
    try {
        localStorage.setItem(`hushcore.${name}`, value);
    } catch {
        // Private windows may refuse storage.
    }
}

function recall(name, allowed) {
    try {
        const value = localStorage.getItem(`hushcore.${name}`);
        return Object.hasOwn(allowed, value) ? value : null;
    } catch {
        return null;
    }
}

function showToast(message, variant = 'info', durationMs = 4000) {
    const region = dom.toastRegion;
    while (region.children.length >= TOAST_LIMIT) region.firstElementChild.remove();
    const el = document.createElement('div');
    el.className = `toast toast-${variant}`;
    el.textContent = message;
    region.append(el);
    requestAnimationFrame(() => el.classList.add('show'));
    setTimeout(() => {
        el.classList.remove('show');
        setTimeout(() => el.remove(), 300);
    }, durationMs);
}

function showFailure(what, err) {
    console.error(`${what}:`, err);
    showToast(`${what.replace(/\.$/, '')}. ${err.message}`, 'error', 6000);
}

// --- Range controls -------------------------------------------------------
const fmtGain = (v) => `${v.toFixed(2)}x`;
const fmtPct = (v) => `${v}%`;
const fmtDb = (v) => `${v} dB`;
const fmtSignedDb = (v) => `${v > 0 ? '+' : ''}${v.toFixed(1)} dB`;
const fmtMs = (v) => `${v} ms`;
const fmtRatio = (v) => `${v.toFixed(1)}:1`;
const fmtHz = (v) => `${v} Hz`;
const PERCENT = { toUI: (v) => Math.round(v * 100), toStored: (v) => v / 100 };

// Each suppressor has a strength of its own; the sliders set the one that is heard.
const strengthKey = () => (hqAiActive() ? 'ns_high_strength' : 'ns_eco_strength');

// `key` is a setting name, or a function returning one.
function range(key, id, fmt, opts = {}) {
    const same = (v) => v;
    return { key, slider: $(`${id}-slider`), out: $(`${id}-val`), fmt, toUI: same, toStored: same, ...opts };
}

const syncTone = () => syncToneSlider();
const RANGE_CONTROLS = [
    range('input_gain', 'input-gain', fmtGain, { onInput: () => endGainReview() }),
    range('output_gain', 'output-gain', fmtGain),
    range(strengthKey, 'easy-ns', fmtPct, {
        ...PERCENT,
        onInput: () => { if (settings.ns_mode === 'off') setNSMode('eco'); },
    }),
    range(strengthKey, 'ns-strength', fmtPct, PERCENT),
    range('gate_threshold_db', 'gate-thresh', fmtDb, { onInput: () => renderGateMarker() }),
    range('gate_release_ms', 'gate-release', fmtMs),
    range('eq_low_gain_db', 'eq-low', fmtSignedDb, { onInput: syncTone }),
    range('eq_mid_gain_db', 'eq-mid', fmtSignedDb, { onInput: syncTone }),
    range('eq_high_gain_db', 'eq-high', fmtSignedDb, { onInput: syncTone }),
    range('compressor_threshold_db', 'comp-thresh', fmtDb),
    range('compressor_ratio', 'comp-ratio', fmtRatio),
    range('compressor_attack_ms', 'comp-attack', fmtMs),
    range('compressor_release_ms', 'comp-release', fmtMs),
    range('deesser_threshold_db', 'deesser-thresh', fmtDb),
    range('deesser_amount', 'deesser-amount', fmtPct, PERCENT),
    range('exciter_frequency', 'exciter-freq', fmtHz),
    range('exciter_amount', 'exciter-amount', fmtPct, PERCENT),
    range('exciter_mix', 'exciter-mix', fmtPct, PERCENT),
];
const keyOf = (c) => (typeof c.key === 'function' ? c.key() : c.key);

function renderRange(c) {
    const stored = settings[keyOf(c)];
    if (stored === undefined) return;
    c.slider.value = c.toUI(stored);
    renderSliderText(c.slider, c.out, c.fmt(c.toUI(stored)));
}

function renderSliderText(slider, out, text) {
    setText(out, text);
    slider.setAttribute('aria-valuetext', text);
    const min = Number(slider.min);
    const max = Number(slider.max);
    const at = ((Number(slider.value) - min) / (max - min)) * 100;
    // A scale around zero fills from its middle, any other from its start.
    const origin = slider.dataset.centre !== undefined || (min < 0 && max > 0) ? 50 : 0;
    slider.style.setProperty('--lo', `${Math.min(origin, at)}%`);
    slider.style.setProperty('--hi', `${Math.max(origin, at)}%`);
}

function bindRange(c) {
    c.slider.addEventListener('input', () => {
        const key = keyOf(c);
        sendThrottled(key, c.toStored(Number(c.slider.value)));
        for (const control of RANGE_CONTROLS) if (keyOf(control) === key) renderRange(control);
        if (c.onInput) c.onInput();
    });
}

const CHECK_CONTROLS = [
    { key: 'monitor_enabled', el: $('monitor-enabled-checkbox') },
    { key: 'gate_enabled', el: $('gate-enabled-checkbox') },
    { key: 'eq_enabled', el: $('eq-enabled-checkbox') },
    { key: 'compressor_enabled', el: $('compressor-enabled-checkbox') },
    { key: 'deesser_enabled', el: $('deesser-enabled-checkbox') },
    { key: 'exciter_enabled', el: $('exciter-enabled-checkbox') },
];
const vstCheckbox = $('vst-enabled-checkbox');

// --- Writing settings -----------------------------------------------------
function reportWarning(warning) {
    // The same warning comes back with every step of a slider; say it once.
    if (warning && warning !== lastWarning) showToast(warning, 'error', 7000);
    lastWarning = warning || null;
}

function noteChange(key, value) {
    settings[key] = value;
    changedAt.set(key, ++changeCount);
}

/** Takes over the backend's settings, except what was changed here after `since`. */
function takeSettings(snapshot, since) {
    const newer = [...changedAt].filter(([, at]) => at > since).map(([key]) => [key, settings[key]]);
    settings = { ...snapshot, ...Object.fromEntries(newer) };
    renderSettings();
}

function pushSetting(key, value) {
    return sendSetting(key, value).then(
        (reply) => reportWarning(reply && reply.warning),
        (err) => {
            console.error(`Failed to save ${key}:`, err);
            // Show what the backend really uses, not what was refused.
            clearTimeout(reloadTimer);
            reloadTimer = setTimeout(() => loadSettings().catch(() => {}), 100);
            const now = Date.now();
            if (now - lastSaveErrorAt < 5000) return;
            lastSaveErrorAt = now;
            showToast(`Setting not saved. ${err.message}`, 'error', 6000);
        }
    );
}

function changeSetting(key, value) {
    noteChange(key, value);
    renderSettings();
    return pushSetting(key, value);
}

// Sends the first change at once, then at most one message per interval, always the latest value.
function sendThrottled(key, value) {
    noteChange(key, value);
    updateActivePreset();
    const waiting = throttles.get(key);
    if (waiting) {
        waiting.value = value;
        waiting.pending = true;
        return;
    }
    const slot = { value, pending: true, timer: 0 };
    throttles.set(key, slot);
    flushSlot(key, slot);
}

function flushSlot(key, slot) {
    if (!slot.pending) {
        throttles.delete(key);
        return;
    }
    slot.pending = false;
    pushSetting(key, slot.value);
    slot.timer = setTimeout(flushSlot, SETTING_SEND_INTERVAL_MS, key, slot);
}

/** Sends what the sliders still hold back and waits until the backend has everything. */
async function finishSliderWrites() {
    for (const [key, slot] of throttles) {
        clearTimeout(slot.timer);
        if (slot.pending) pushSetting(key, slot.value);
    }
    throttles.clear();
    await settingsSettled();
}

// --- Rendering settings ---------------------------------------------------
function renderSettings() {
    for (const c of CHECK_CONTROLS) c.el.checked = Boolean(settings[c.key]);
    vstCheckbox.checked = Boolean(settings.vst_enabled);
    for (const c of RANGE_CONTROLS) renderRange(c);
    dom.monitorSelect.disabled = !settings.monitor_enabled;
    dom.audioModeCheckbox.checked = settings.audio_mode === 'exclusive';
    dom.bufferSizeSelect.value = String(settings.buffer_size);
    setPressed(NS_BUTTONS, settings.ns_mode);
    renderGateMarker();
    renderNoiseInfo();
    syncToneSlider();
    renderEffectTabs();
    renderVstStatus();
    renderEngineMode();
    renderGainReview();
    updateActivePreset();
}

// Older native engines applied the input gain twice, so 2x sounded like 4x.
const formerGain = () => Math.min(settings.input_gain ** 2, 4);

function renderGainReview() {
    const box = $('gain-review');
    box.hidden = !(settings.input_gain_review && live && live.engine === 'native');
    if (box.hidden) return;
    const now = fmtGain(settings.input_gain);
    const before = fmtGain(settings.input_gain ** 2);
    const limited = settings.input_gain ** 2 > 4 ? ', the maximum' : '';
    setText($('gain-review-text'),
        `Input gain used to be applied twice, so your ${now} sounded like ${before}. It is now exactly ${now}.`);
    setText($('gain-review-raise'), `Set ${fmtGain(formerGain())}${limited}`);
    setText($('gain-review-keep'), `Keep ${now}`);
}

// The backend ends the review itself when it receives an input gain.
function endGainReview() {
    settings.input_gain_review = false;
    renderGainReview();
}

function answerGainReview(gain) {
    $('input-gain-slider').focus(); // the button that had it is about to go
    settings.input_gain_review = false;
    // Sent even if unchanged here: another tab may have set something else.
    changeSetting('input_gain', gain);
}

function renderGateMarker() {
    dom.gateMarker.hidden = !settings.gate_enabled;
    dom.gateMarker.style.bottom = `${meterPosition(finiteOr(settings.gate_threshold_db, SILENCE_DB)) * 100}%`;
}

function renderEffectTabs() {
    for (const [id, isOn] of Object.entries(EFFECT_TABS)) {
        const tab = $(id);
        const on = Boolean(isOn(settings));
        tab.classList.toggle('on', on);
        tab.setAttribute('aria-label', `${tab.textContent}, ${on ? 'on' : 'off'}`);
    }
}

function setNSMode(mode) {
    // The load until now says nothing about the new mode.
    renderOverload(overloadWatch(NaN, false, 0));
    return changeSetting('ns_mode', mode);
}

function hqAiActive() {
    return Boolean(
        settings.ns_mode === 'high' && live && live.df_available && live.sample_rate === HQ_AI_SAMPLE_RATE
    );
}

function renderNoiseInfo() {
    let short = 'Off';
    let text = 'Noise suppression is off.';
    if (settings.ns_mode === 'eco') {
        text = 'Eco DSP: light spectral noise reduction, no AI.';
    } else if (settings.ns_mode === 'high') {
        short = 'Not in use';
        if (hqAiActive()) {
            short = live.is_running ? 'Active' : 'Ready';
            text = 'HQ AI: DeepFilterNet runs on this computer’s CPU.';
        } else if (!live) {
            short = '--';
            text = 'Waiting for the audio engine.';
        } else if (!live.df_available) {
            const launcher = virtualDevice && virtualDevice.platform === 'windows' ? 'run.bat --rebuild' : './run.sh --rebuild';
            text = `Eco DSP is used instead: HQ AI needs an up-to-date native engine. “${launcher}” builds it if Rust is installed.`;
        } else {
            text = `Eco DSP is used instead: HQ AI needs 48 kHz, and the microphone runs at ${live.sample_rate / 1000} kHz.`;
        }
    }
    setText(dom.aiStatus, short);
    setText(dom.nsInfo, text);
}

// The Easy view's tone slider reflects the EQ shape.
function syncToneSlider() {
    let idx = 1;
    if (settings.eq_enabled) {
        if (settings.eq_low_gain_db > 2.0 && settings.eq_high_gain_db < -1.0) idx = 0;
        else if (settings.eq_low_gain_db < 0.0 && settings.eq_high_gain_db > 2.0) idx = 2;
    }
    dom.easyToneSlider.value = idx;
    renderSliderText(dom.easyToneSlider, dom.easyToneVal, TONE_STEPS[idx].label);
}

function applyToneStep(idx) {
    const step = TONE_STEPS[idx];
    const updates = { eq_enabled: true, eq_low_gain_db: step.low, eq_mid_gain_db: step.mid, eq_high_gain_db: step.high };
    for (const [key, value] of Object.entries(updates)) noteChange(key, value);
    renderSettings();
    for (const [key, value] of Object.entries(updates)) pushSetting(key, value);
}

// --- Loading --------------------------------------------------------------
async function loadSettings() {
    // A change still on its way would be missing from the reply.
    await finishSliderWrites();
    const since = changeCount;
    takeSettings(await api('/api/settings'), since);
}

async function loadDevices() {
    const list = await api('/api/devices');
    virtualDevice = list.virtual_device;
    fillDevices(dom.inputSelect, list.inputs, 'System default microphone', settings.input_device);
    fillDevices(dom.outputSelect, list.outputs, 'Automatic (HushCore Sink if installed)', settings.output_device);
    // Monitoring through the sink would send the voice to other apps twice.
    const speakers = list.outputs.filter((d) => !isHushCoreSink(d.name));
    fillDevices(dom.monitorSelect, speakers, 'System default output', settings.monitor_device);
    renderRouting();
    renderNoiseInfo();
}

async function loadPresets() {
    const data = await api('/api/presets');
    presets = { builtin: data.builtin || {}, user: data.user || {} };
    renderUserPresets();
}

async function loadEngine() {
    engineState = await api('/api/engine');
    renderEngineMode();
    renderNoiseInfo();
}

async function loadAll() {
    const failed = [];
    const load = async (name, step) => {
        try {
            await step();
        } catch (err) {
            console.error(`Failed to load ${name}:`, err);
            failed.push(name);
        }
    };
    await load('settings', loadSettings); // the device lists need the saved device names
    await Promise.all([load('devices', loadDevices), load('presets', loadPresets), load('engine', loadEngine)]);
    if (failed.length) showToast(`Could not load: ${failed.join(', ')}. Check that HushCore is running.`, 'error', 7000);
}

// --- Devices and routing --------------------------------------------------
const isHushCoreSink = (name) => String(name).toLowerCase().includes(HUSHCORE_SINK_NAME);

function fillDevices(select, items, defaultLabel, saved) {
    const options = [new Option(defaultLabel, ''), ...items.map((d) => new Option(d.name, d.name))];
    // An unplugged device stays selected, so the list shows what the engine will look for.
    if (saved && !items.some((d) => d.name === saved)) options.push(new Option(`${saved} (not connected)`, saved));
    select.replaceChildren(...options);
    select.value = saved || '';
}

function renderRouting() {
    const selected = dom.outputSelect.value;
    const installed = Boolean(virtualDevice && virtualDevice.installed);
    let ok = false;
    let title;
    let body;
    if (selected && !isHushCoreSink(selected)) {
        title = 'Other apps cannot hear you';
        body = `Your voice plays on “${selected}” only. Choose HushCore Sink to use it as a microphone in other apps.`;
    } else if (installed) {
        ok = true;
        title = 'Virtual microphone ready';
        body = 'In Discord, OBS or Zoom, choose “HushCore Microphone” as the microphone.';
    } else {
        title = 'Virtual microphone not installed';
        body = virtualDevice && virtualDevice.install_command
            ? 'Other apps need it to receive your voice. Run this command in the HushCore folder, then press Refresh.'
            : 'Other apps need it to receive your voice. Install it for this platform, then press Refresh.';
    }
    const strong = document.createElement('strong');
    strong.textContent = title;
    dom.routingNotice.replaceChildren(strong, body);
    dom.routingNotice.classList.toggle('success', ok);

    const command = !installed && virtualDevice ? virtualDevice.install_command : null;
    dom.installCommand.hidden = !command;
    setText(dom.installCommandText, command || '');
}

async function copyInstallCommand() {
    try {
        await navigator.clipboard.writeText(dom.installCommandText.textContent);
        showToast('Command copied.', 'success', 2500);
    } catch {
        window.getSelection().selectAllChildren(dom.installCommandText);
        showToast('Could not copy. The command is selected; press Ctrl+C or Cmd+C.', 'error');
    }
}

async function refreshDevices() {
    if (refreshing) return;
    refreshing = true;
    setBusy(dom.refreshDevicesBtn, true);
    dom.refreshDevicesBtn.classList.add('spinning');
    try {
        await loadDevices();
    } catch (err) {
        showFailure('Could not refresh the devices', err);
    } finally {
        refreshing = false;
        setBusy(dom.refreshDevicesBtn, false);
        dom.refreshDevicesBtn.classList.remove('spinning');
    }
}

// --- Live metrics ---------------------------------------------------------
function onMetrics(m) {
    const before = live;
    live = m;
    const running = Boolean(m.is_running);
    const level = (v) => finiteOr(v, SILENCE_DB);

    visualizer.update({
        running,
        gateOpen: Boolean(m.gate_state),
        input: level(m.input_rms),
        output: level(m.output_rms),
        bands: Array.isArray(m.fft_data) ? m.fft_data : [],
    });
    renderPowerState(running, Boolean(m.reconnecting));
    renderGateState(running, Boolean(m.gate_state));
    dom.clipIndicator.hidden = !m.clipping; // the backend holds it long enough to be seen
    renderMeterText(running, level(m.input_rms), level(m.output_rms), Boolean(m.clipping));
    renderReadout(m, running);
    renderOverload(overloadWatch(m.cpu_load, running, performance.now()));
    announceEvents(m);

    if (!before || before.engine !== m.engine) {
        // The engine can change on its own: VST3, or a native engine that failed to start.
        loadEngine().catch((err) => console.error('Failed to load engine:', err));
    }
    if (!before || ['engine', 'is_running', 'df_available', 'sample_rate'].some((key) => before[key] !== m[key])) {
        renderNoiseInfo();
        for (const c of RANGE_CONTROLS) if (c.key === strengthKey) renderRange(c);
        renderGainReview();
    }
    if (vstState.loaded !== Boolean(m.vst_loaded) || vstState.failed !== Boolean(m.vst_failed)) {
        vstState = { loaded: Boolean(m.vst_loaded), failed: Boolean(m.vst_failed) };
        renderVstStatus();
    }
}

function renderPowerState(running, reconnecting = false) {
    let status = 'Not connected';
    if (powerPending) status = powerPending;
    else if (reconnecting) status = 'Reconnecting to the audio device...';
    else if (live) status = running ? 'Live' : 'Stopped';
    setText(dom.engineStatus, status);
    setText(dom.powerBtn, running ? 'Stop' : 'Start');
    dom.powerBtn.classList.toggle('stop', running);
    dom.stage.classList.toggle('running', running && !reconnecting);
    dom.stage.classList.toggle('reconnecting', reconnecting);
}

function renderGateState(running, open) {
    dom.gateLed.classList.toggle('open', running && open);
    let text = 'Nothing is sent while stopped';
    if (running) {
        if (!settings.gate_enabled) text = 'Noise gate off, always sending';
        else text = open ? 'Gate open, sending your voice' : 'Gate closed, muted';
    }
    setText(dom.gateText, text);
}

function renderMeterText(running, input, output, clipping) {
    const now = performance.now();
    if (now - meterTextAt < METER_TEXT_INTERVAL_MS) return;
    meterTextAt = now;
    const show = (meter, label, db, note = '') => {
        const silent = !running || db <= -100;
        const text = silent ? 'Silent' : `${Math.round(db)} dB`;
        setText(label, silent ? '--' : text);
        meter.setAttribute('aria-valuenow', String(Math.round(Math.min(0, Math.max(-60, db)))));
        meter.setAttribute('aria-valuetext', text + note);
    };
    show(dom.inputMeter, dom.inputMeterVal, input);
    show(dom.outputMeter, dom.outputMeterVal, output, clipping ? ', clipping' : '');
}

function renderReadout(m, running) {
    const native = m.engine === 'native';
    const mode = m.engine_mode === 'exclusive' ? 'exclusive' : 'shared';
    setText(dom.statusEngine, native ? `Native, ${mode}` : 'Python');
    const value = (v, text) => (running && Number.isFinite(v) ? text(v) : '--');
    setText(dom.statusRate, value(m.sample_rate, (v) => `${Number((v / 1000).toFixed(1))} kHz`));
    setText(dom.statusLatency, value(m.latency_ms, (v) => `${Math.round(v)} ms`));
    setText(dom.statusCpu, value(m.cpu_load, (v) => `${Math.round(Math.min(100, Math.max(0, v)))}%`));
    const dropouts = Math.max(0, Math.trunc(finiteOr(m.xruns, 0)));
    dom.statusXrunsItem.hidden = dropouts === 0;
    setText(dom.statusXruns, String(dropouts));
    dom.bufferSizeSelect.disabled = native;
}

function renderOverload(overloaded) {
    const hqAi = hqAiActive();
    if (overloaded) {
        setText($('overload-text'), hqAi
            ? 'HQ AI uses almost all the time this computer has for it, so your voice may drop out. Eco DSP needs far less.'
            : 'Audio processing uses almost all the time this computer has for it, so your voice may drop out. Close other programs or turn off a VST3 plugin.');
        $('overload-eco').hidden = !hqAi;
    }
    $('overload').hidden = !overloaded;
}

function announceEvents(m) {
    const notice = typeof m.engine_notice === 'string' && m.engine_notice ? m.engine_notice : null;
    if (notice !== shownNotice) {
        shownNotice = notice;
        if (notice) showToast(sentence(notice), 'info', 6000);
    }
    if (Boolean(m.save_failed) !== saveFailedShown) {
        saveFailedShown = Boolean(m.save_failed);
        if (saveFailedShown) showToast('Settings could not be written to disk. They will be lost on exit.', 'error', 7000);
    }
    const reconnect = m.reconnecting === true ? m.reconnect_reason || 'audio device lost' : null;
    if (reconnect !== shownReconnect) {
        shownReconnect = reconnect;
        if (reconnect) showToast(`Audio interrupted: ${reconnect}. Trying to reconnect.`, 'error', 6000);
    }
}

function onConnectionState(state) {
    const connected = state === 'connected';
    dom.connection.className = `connection-status ${connected ? 'connected' : 'disconnected'}`;
    if (connected) {
        setText(dom.connection, 'Connected');
        // Settings may have changed while the connection was down.
        if (connectedBefore) loadAll();
        connectedBefore = true;
        return;
    }
    setText(
        dom.connection,
        state === 'refused' ? 'HushCore was restarted. Reload this page.' : 'Not connected. Trying again...'
    );
    live = null;
    visualizer.update({ running: false, gateOpen: false, input: SILENCE_DB, output: SILENCE_DB, bands: [] });
    renderPowerState(false);
    renderGateState(false, false);
    setText(dom.gateText, 'No live signal');
    dom.clipIndicator.hidden = true;
    renderOverload(overloadWatch(NaN, false, 0));
    renderNoiseInfo();
}

// --- Presets --------------------------------------------------------------
function valuesEqual(a, b) {
    if (typeof a === 'number' && typeof b === 'number') return Math.abs(a - b) <= FLOAT_TOLERANCE;
    return a === b;
}

function findActivePreset() {
    for (const group of ['builtin', 'user']) {
        for (const [name, values] of Object.entries(presets[group])) {
            const entries = Object.entries(values);
            if (entries.length && entries.every(([k, v]) => valuesEqual(settings[k], v))) return `${group}:${name}`;
        }
    }
    return null;
}

function updateActivePreset() {
    const active = findActivePreset();
    for (const btn of document.querySelectorAll('[data-preset]')) {
        btn.setAttribute('aria-pressed', String(active === `builtin:${btn.dataset.preset}`));
    }
    for (const btn of dom.userPresetList.querySelectorAll('[data-user-preset]')) {
        btn.setAttribute('aria-pressed', String(active === `user:${btn.dataset.userPreset}`));
    }
}

async function applyPreset(name) {
    const label = Object.hasOwn(BUILTIN_LABELS, name) ? BUILTIN_LABELS[name] : name;
    try {
        // A slider value arriving late would overwrite the preset.
        await finishSliderWrites();
        const since = changeCount;
        const data = await api('/api/presets/apply', { method: 'POST', body: { name } });
        takeSettings(data.settings, since);
        reportWarning(data.warning);
        showToast(`${label} applied.`, 'info', 2500);
    } catch (err) {
        showFailure(`Could not apply ${label}`, err);
    }
}

function renderUserPresets() {
    disarmDelete();
    const names = Object.keys(presets.user).sort((a, b) => a.localeCompare(b));
    if (!names.length) {
        const empty = document.createElement('p');
        empty.className = 'presets-empty';
        empty.textContent = 'None yet. Adjust the sound, then save it under a name.';
        dom.userPresetList.replaceChildren(empty);
        return;
    }
    dom.userPresetList.replaceChildren(...names.map((name) => {
        const chip = document.createElement('div');
        chip.className = 'preset-chip';

        const apply = document.createElement('button');
        apply.type = 'button';
        apply.className = 'chip-apply';
        apply.textContent = name;
        apply.dataset.userPreset = name;
        apply.addEventListener('click', () => applyPreset(name));

        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'chip-delete';
        remove.textContent = '×';
        remove.setAttribute('aria-label', `Delete preset ${name}`);
        remove.addEventListener('click', () => onDeleteClick(remove, name));

        chip.append(apply, remove);
        return chip;
    }));
    updateActivePreset();
}

// Delete takes two clicks: the first arms the button, the second confirms.
function onDeleteClick(btn, name) {
    if (armedDelete && armedDelete.btn === btn) {
        disarmDelete();
        deletePreset(name);
        return;
    }
    disarmDelete();
    armedDelete = { btn, name, timer: setTimeout(disarmDelete, DELETE_ARM_MS) };
    btn.classList.add('armed');
    btn.textContent = 'Delete?';
    btn.setAttribute('aria-label', `Confirm: delete preset ${name}`);
}

function disarmDelete() {
    if (!armedDelete) return;
    const { btn, name, timer } = armedDelete;
    armedDelete = null;
    clearTimeout(timer);
    btn.classList.remove('armed');
    btn.textContent = '×';
    btn.setAttribute('aria-label', `Delete preset ${name}`);
}

async function deletePreset(name) {
    try {
        await api(`/api/presets/${encodeURIComponent(name)}`, { method: 'DELETE' });
        await loadPresets();
        showToast(`Preset “${name}” deleted.`);
    } catch (err) {
        showFailure('Could not delete the preset', err);
    }
}

async function saveCurrentAsPreset(event) {
    event.preventDefault();
    const name = dom.savePresetInput.value.trim();
    if (dom.savePresetBtn.getAttribute('aria-disabled')) return;
    setBusy(dom.savePresetBtn, true);
    try {
        // The backend saves its own settings, so it needs the last slider values first.
        await finishSliderWrites();
        await api('/api/presets', { method: 'POST', body: { name } });
        dom.savePresetInput.value = '';
        await loadPresets();
        showToast(`Preset “${name}” saved.`, 'success');
    } catch (err) {
        showFailure('Could not save the preset', err);
    } finally {
        setBusy(dom.savePresetBtn, false);
    }
}

// --- Engine and VST3 ------------------------------------------------------
const engineModeButtons = () => dom.engineModeGroup.querySelectorAll('[data-engine]');

function renderEngineMode() {
    if (!engineState) return;
    const nativeInstalled = engineState.available.includes('native');
    for (const btn of engineModeButtons()) {
        const mode = btn.dataset.engine;
        btn.setAttribute('aria-pressed', String(mode === engineState.mode));
        btn.disabled = mode === 'native' && !nativeInstalled;
        setBusy(btn, engineBusy);
    }
    let note = '';
    if (!nativeInstalled) {
        note = 'The native engine is not installed, so the Python engine is used.';
    } else if (engineState.active === 'python' && engineState.mode !== 'python') {
        if (settings.vst_enabled) note = 'The Python engine is running because a VST3 plugin is on.';
        else note = 'The native engine could not start, so the Python engine is running.';
    }
    setText(dom.engineModeNote, note);
}

async function setEngineMode(mode) {
    if (engineBusy) return;
    engineBusy = true;
    renderEngineMode();
    try {
        engineState = await api('/api/engine', { method: 'POST', body: { engine: mode } });
        reportWarning(engineState.warning);
        showToast(`Audio engine set to ${ENGINE_LABELS[mode]}. ${ENGINE_LABELS[engineState.active]} is in use.`);
    } catch (err) {
        showFailure('Could not change the audio engine', err);
    } finally {
        engineBusy = false;
        renderEngineMode();
        renderNoiseInfo();
    }
}

async function togglePower() {
    if (powerBusy) return;
    powerBusy = true;
    setBusy(dom.powerBtn, true);
    const starting = !(live && live.is_running);
    powerPending = starting ? 'Starting...' : null;
    if (starting) setText(dom.engineStatus, powerPending);
    try {
        await api(starting ? '/api/start' : '/api/stop', { method: 'POST' });
        powerPending = null;
        if (live) onMetrics({ ...live, is_running: starting, reconnecting: false, clipping: false });
    } catch (err) {
        powerPending = null;
        renderPowerState(Boolean(live && live.is_running), Boolean(live && live.reconnecting));
        const hint = err.status === 500 ? ' Check the selected devices.' : '';
        showFailure(starting ? hint ? `Could not start.${hint}` : 'Could not start' : 'Could not stop', err);
    } finally {
        powerBusy = false;
        setBusy(dom.powerBtn, false);
    }
}

function renderVstStatus() {
    const { loaded, failed } = vstState;
    let text = 'Plugins run in the Python engine; HushCore switches to it while one is on.';
    if (settings.vst_enabled && loaded) text = 'Plugin loaded.';
    else if (settings.vst_enabled && failed) text = 'The plugin could not be loaded. Check the path; HushCore needs a 64-bit .vst3 file.';
    else if (settings.vst_enabled && !settings.vst_path) text = 'Enter the path of a .vst3 file and press Load.';
    else if (settings.vst_path) text = 'Turn on VST3 plugin to load this file.';
    setText(dom.vstStatus, text);
    dom.vstEditorBtn.disabled = !(settings.vst_enabled && loaded);
}

// REST rather than the socket: its reply says whether the plugin loaded.
async function changeVst(key, value) {
    if (vstBusy) {
        renderSettings(); // the switch has already flipped on screen
        return;
    }
    vstBusy = true;
    setBusy(dom.vstLoadBtn, true);
    setBusy(vstCheckbox, true);
    try {
        const data = await api('/api/settings', { method: 'POST', body: { key, value } });
        settings = { ...settings, vst_enabled: data.settings.vst_enabled, vst_path: data.settings.vst_path };
        reportWarning(data.warning);
        vstState = { loaded: data.vst.loaded, failed: data.vst.failed };
        await loadEngine();
    } catch (err) {
        showFailure('Could not change the plugin', err);
    } finally {
        vstBusy = false;
        setBusy(dom.vstLoadBtn, false);
        setBusy(vstCheckbox, false);
        renderSettings();
    }
}

function loadVst() {
    const path = dom.vstPathInput.value.trim();
    if (path) changeVst('vst_path', path);
    else showToast('Enter the path of a .vst3 file first.', 'error');
}

async function openVstEditor() {
    try {
        await api('/api/vst/show-editor', { method: 'POST' });
    } catch (err) {
        showFailure('Could not open the plugin editor', err);
    }
}

// --- Theme, view, tabs ----------------------------------------------------
const theme = window.HushCoreTheme;

function applyTheme(name) {
    // Without this every control would fade between the two themes at its own pace.
    const root = document.documentElement;
    root.classList.add('switching-theme');
    theme.apply(name);
    visualizer.refreshColours(); // reads computed styles, which settles the new colours
    root.classList.remove('switching-theme');
    document.querySelector('meta[name="theme-color"]').content =
        getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
}

function setupThemes() {
    const selected = () => dom.themeMenu.querySelector('input:checked').value;
    dom.themeMenu.querySelector(`input[value="${theme.choice()}"]`).checked = true;
    applyTheme(theme.choice());
    dom.themeMenu.addEventListener('change', () => {
        theme.save(selected());
        applyTheme(selected());
    });
    dom.themeMenu.addEventListener('toggle', (event) => {
        if (event.newState !== 'open') return;
        const button = dom.themeBtn.getBoundingClientRect();
        dom.themeMenu.style.top = `${button.bottom + 8}px`;
        dom.themeMenu.style.right = `${Math.max(12, document.documentElement.clientWidth - button.right)}px`;
        dom.themeMenu.querySelector('input:checked').focus();
    });
    window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', () => {
        if (selected() === 'system') applyTheme('system');
    });
}

function setView(view) {
    dom.app.classList.toggle('mode-simple', view === 'simple');
    dom.app.classList.toggle('mode-adv', view === 'adv');
    setPressed(VIEW_BUTTONS, view);
    remember('view', view);
}

function setVizMode(mode) {
    visualizer.setMode(mode);
    setPressed(VIZ_BUTTONS, mode);
    remember('display', mode);
}

function setupEffectTabs() {
    const tabs = [...dom.fxTabs.querySelectorAll('[role="tab"]')];
    const select = (tab) => {
        for (const t of tabs) {
            const on = t === tab;
            t.setAttribute('aria-selected', String(on));
            t.tabIndex = on ? 0 : -1;
            $(t.getAttribute('aria-controls')).hidden = !on;
        }
    };
    dom.fxTabs.addEventListener('click', (event) => {
        const tab = event.target.closest('[role="tab"]');
        if (tab) select(tab);
    });
    dom.fxTabs.addEventListener('keydown', (event) => {
        const at = tabs.indexOf(document.activeElement);
        const to = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: tabs.length - 1 }[event.key];
        if (at < 0 || to === undefined) return;
        event.preventDefault();
        const tab = tabs[(to + tabs.length) % tabs.length];
        select(tab);
        tab.focus();
    });
}

// --- Start ----------------------------------------------------------------
function setupControls() {
    for (const [name, btn] of Object.entries(VIEW_BUTTONS)) btn.addEventListener('click', () => setView(name));
    for (const [name, btn] of Object.entries(VIZ_BUTTONS)) btn.addEventListener('click', () => setVizMode(name));
    for (const [name, btn] of Object.entries(NS_BUTTONS)) btn.addEventListener('click', () => setNSMode(name));
    for (const btn of engineModeButtons()) btn.addEventListener('click', () => setEngineMode(btn.dataset.engine));

    dom.powerBtn.addEventListener('click', togglePower);
    dom.refreshDevicesBtn.addEventListener('click', refreshDevices);
    dom.copyCommandBtn.addEventListener('click', copyInstallCommand);

    dom.inputSelect.addEventListener('change', () => changeSetting('input_device', dom.inputSelect.value));
    dom.outputSelect.addEventListener('change', () => {
        changeSetting('output_device', dom.outputSelect.value);
        renderRouting();
    });
    dom.monitorSelect.addEventListener('change', () => changeSetting('monitor_device', dom.monitorSelect.value));
    dom.audioModeCheckbox.addEventListener('change', () => {
        changeSetting('audio_mode', dom.audioModeCheckbox.checked ? 'exclusive' : 'shared');
    });
    dom.bufferSizeSelect.addEventListener('change', () => {
        changeSetting('buffer_size', dom.bufferSizeSelect.value);
        if (live && live.is_running) showToast('The new buffer size is used after Stop and Start.', 'info', 5000);
    });

    for (const c of CHECK_CONTROLS) c.el.addEventListener('change', () => changeSetting(c.key, c.el.checked));
    for (const c of RANGE_CONTROLS) bindRange(c);
    $('overload-eco').addEventListener('click', () => {
        setNSMode('eco');
        // This button disappears, so the keyboard goes on at the noise control of the view that is shown.
        [NS_BUTTONS.eco, $('easy-ns-slider')].find((control) => control.offsetParent)?.focus();
    });
    $('gain-review-raise').addEventListener('click', () => answerGainReview(formerGain()));
    $('gain-review-keep').addEventListener('click', () => answerGainReview(settings.input_gain));
    dom.easyToneSlider.addEventListener('input', () => applyToneStep(Number(dom.easyToneSlider.value)));

    for (const btn of document.querySelectorAll('[data-preset]')) {
        btn.addEventListener('click', () => applyPreset(btn.dataset.preset));
    }
    dom.savePresetForm.addEventListener('submit', saveCurrentAsPreset);

    vstCheckbox.addEventListener('change', () => changeVst('vst_enabled', vstCheckbox.checked));
    dom.vstLoadBtn.addEventListener('click', loadVst);
    dom.vstPathInput.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') loadVst();
    });
    dom.vstEditorBtn.addEventListener('click', openVstEditor);
}

setupThemes();
setupEffectTabs();
setupControls();
setView(recall('view', VIEW_BUTTONS) || 'simple');
setVizMode(recall('display', VIZ_BUTTONS) || 'spec');
loadAll().then(() => {
    dom.vstPathInput.value = settings.vst_path || '';
    renderVstStatus();
});
connect({ onMetrics, onState: onConnectionState });
