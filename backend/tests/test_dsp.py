import contextlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time

import numpy as np
import pytest
import scipy.signal as signal

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Loaded under its own name: test_api.py replaces sys.modules["audio_processor"] with a stub.
_spec = importlib.util.spec_from_file_location(
    "hushcore_audio_processor", os.path.join(BACKEND_DIR, "audio_processor.py")
)
ap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ap)

AudioProcessor = ap.AudioProcessor
DynamicsCompressor = ap.DynamicsCompressor
Equalizer3Band = ap.Equalizer3Band
Limiter = ap.Limiter
NoiseGate = ap.NoiseGate
RingBuffer = ap.RingBuffer
SpectralSubtractedNoiseSuppression = ap.SpectralSubtractedNoiseSuppression
VocalDeEsser = ap.VocalDeEsser
VocalExciter = ap.VocalExciter

from config import DEFAULT_SETTINGS  # noqa: E402

STATUS_KEYS = {
    "input_rms", "output_rms", "gate_state", "fft_data", "is_running", "df_available",
    "vst_loaded", "vst_failed", "sample_rate", "latency_ms", "cpu_load", "clipping",
}


def sine(freq, amp, sr, n_samples):
    t = np.arange(n_samples) / sr
    return (amp * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


def frames_of(x, n):
    return [x[i:i + n] for i in range(0, len(x) - n + 1, n)]


def rms(x):
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))


def eco_hop(sr):
    block = int(sr * 0.01)
    return (block + 1) // 2


def eco_run(sr, x, strength):
    hop = eco_hop(sr)
    eco = SpectralSubtractedNoiseSuppression(block_size=2 * hop, hop_size=hop, sr=sr)
    n = len(x) // hop * hop
    return np.concatenate([eco.process(x[i:i + hop], strength) for i in range(0, n, hop)])


@pytest.fixture
def no_deepfilter(monkeypatch):
    monkeypatch.setattr(AudioProcessor, "_init_deep_filter", lambda self: None)


@pytest.fixture
def processor(no_deepfilter):
    return AudioProcessor(dict(DEFAULT_SETTINGS))


def test_ring_buffer_drops_oldest_on_overflow():
    rb = RingBuffer(4)
    rb.write(np.array([0, 1, 2], dtype=np.float32))
    rb.write(np.array([3, 4, 5], dtype=np.float32))
    assert rb.available == 4
    assert np.array_equal(rb.read(4), np.array([2, 3, 4, 5], dtype=np.float32))


def test_ring_buffer_wraps_and_zero_fills_underrun():
    rb = RingBuffer(5)
    rb.write(np.array([0, 1, 2, 3], dtype=np.float32))
    assert np.array_equal(rb.read(2), np.array([0, 1], dtype=np.float32))
    rb.write(np.array([4, 5, 6], dtype=np.float32))
    assert np.array_equal(rb.read(5), np.array([2, 3, 4, 5, 6], dtype=np.float32))
    out = np.ones(3, dtype=np.float32)
    assert rb.read_into(out) == 0
    assert np.array_equal(out, np.zeros(3, dtype=np.float32))


@pytest.mark.parametrize("sr", [44100, 48000])
def test_eq_zero_gain_is_identity(sr):
    eq = Equalizer3Band(sr=sr)
    eq.update_gains(0.0, 0.0, 0.0)
    x = np.random.default_rng(0).uniform(-0.5, 0.5, 4800).astype(np.float32)
    assert np.max(np.abs(eq.process(x) - x)) < 1e-5


def test_high_shelf_has_unity_dc_and_full_boost_at_high_frequency():
    sr = 48000
    for gain_db in (6.0, -6.0):
        b, a = ap._high_shelf(sr, 4000.0, 0.707, gain_db)
        _, h = signal.freqz(b, a, worN=[1.0, 23000.0], fs=sr)
        db = 20.0 * np.log10(np.abs(h))
        assert abs(db[0]) < 0.1
        assert db[1] == pytest.approx(gain_db, abs=0.5)


def test_limiter_never_exceeds_threshold_on_loud_sine():
    sr, block = 48000, 480
    threshold = 10.0 ** (-1.0 / 20.0)
    lim = Limiter(sr, block)
    x = sine(1000.0, 1.0, sr, block * 200)
    peaks = [float(np.max(np.abs(lim.process(f, threshold)))) for f in frames_of(x, block)]
    assert max(peaks) <= threshold + 1e-4
    assert max(peaks) > 0.9 * threshold


def test_limiter_recovers_in_about_its_release_time():
    lim = Limiter(48000, 480, release_ms=100.0)
    lim.process(np.full(480, 1.0, dtype=np.float32), 0.5)
    assert lim.gain == pytest.approx(0.5)
    quiet = np.full(480, 0.1, dtype=np.float32)
    for _ in range(10):  # 100 ms
        lim.process(quiet, 0.5)
    assert 0.75 < lim.gain < 0.9


def test_gate_closes_on_silence_and_opens_on_loud_sine():
    sr, block = 48000, 480
    gate = NoiseGate(sr, block)
    silence = np.zeros(block, dtype=np.float32)
    for _ in range(50):
        gate.process(silence, -45.0, 150.0)
    assert not gate.is_open

    loud = sine(1000.0, 0.5, sr, block)
    out = gate.process(loud, -45.0, 150.0)
    assert gate.is_open
    assert rms(out) > 0.9 * rms(loud)


def test_gate_holds_open_for_20ms_after_signal_drops():
    sr, block = 48000, 480
    gate = NoiseGate(sr, block)
    gate.process(sine(1000.0, 0.5, sr, block), -45.0, 150.0)
    silence = np.zeros(block, dtype=np.float32)
    states = []
    for _ in range(3):
        gate.process(silence, -45.0, 150.0)
        states.append(gate.is_open)
    assert states == [True, True, False]


def test_compressor_reduces_loud_tone():
    sr, block = 48000, 480
    comp = DynamicsCompressor(sr, block)
    frames = frames_of(sine(1000.0, 0.5, sr, block * 100), block)
    outs = [comp.process(f) for f in frames]
    reduction_db = 20.0 * np.log10(rms(outs[-1]) / rms(frames[-1]))
    assert reduction_db < -3.0


def test_deesser_bypass_is_exact_passthrough_without_sibilance():
    sr, block = 48000, 480
    de = VocalDeEsser(sr, block)
    de.update_params(-25.0, 0.8)
    x = sine(200.0, 0.3, sr, block)
    assert np.array_equal(de.process(x), x)


@pytest.mark.parametrize("sr", [44100, 48000])
def test_modules_preserve_frame_length(sr):
    block = int(sr * 0.01)
    hop = (block + 1) // 2
    rng = np.random.default_rng(1)

    eco = SpectralSubtractedNoiseSuppression(block_size=2 * hop, hop_size=hop, sr=sr)
    eq = Equalizer3Band(sr)
    eq.update_gains(3.0, -2.0, 4.0)
    comp = DynamicsCompressor(sr, block)
    gate = NoiseGate(sr, block)
    deesser = VocalDeEsser(sr, block)
    deesser.update_params(-25.0, 0.8)
    exciter = VocalExciter(sr)
    exciter.update_params(3000.0, 0.5, 0.5)
    lim = Limiter(sr, block)

    for _ in range(5):
        x = rng.uniform(-0.3, 0.3, block).astype(np.float32)
        assert len(eco.process(x[:hop])) == hop
        stages = {
            "eq": eq.process(x),
            "compressor": comp.process(x),
            "gate": gate.process(x, -45.0, 150.0),
            "deesser": deesser.process(x),
            "exciter": exciter.process(x),
            "limiter": lim.process(x, 0.9),
        }
        for name, out in stages.items():
            assert len(out) == block, name
            assert out.dtype == np.float32, name


@pytest.mark.parametrize("sr", [44100, 48000])
@pytest.mark.parametrize("ns_mode", ["off", "eco", "high"])
def test_processor_frame_length_and_finite(processor, sr, ns_mode):
    processor._configure(sr)
    processor.update_settings(dict(
        DEFAULT_SETTINGS, ns_mode=ns_mode, deesser_enabled=True, exciter_enabled=True,
        eq_low_gain_db=3.0, eq_high_gain_db=-4.0,
    ))
    rng = np.random.default_rng(2)
    for _ in range(5):
        frame = rng.uniform(-0.2, 0.2, processor.block_size).astype(np.float32)
        out = processor._process_frame(frame)
        assert out.shape == (processor.block_size,)
        assert out.dtype == np.float32
        assert np.all(np.isfinite(out))
        assert np.max(np.abs(out)) <= 1.0


def test_update_settings_applies_while_running_without_rebuild(processor):
    rng = np.random.default_rng(3)
    frame = rng.uniform(-0.1, 0.1, processor.block_size).astype(np.float32)
    processor._process_frame(frame)
    eq_before = processor.eq
    processor.update_settings(dict(DEFAULT_SETTINGS, eq_high_gain_db=6.0))
    processor._process_frame(frame)
    assert processor.eq is eq_before
    assert processor.eq.high_gain == pytest.approx(6.0)


class _FakeTensor:
    def __init__(self, arr):
        self.arr = np.asarray(arr)

    def float(self):
        return self

    def unsqueeze(self, dim):
        return _FakeTensor(np.expand_dims(self.arr, dim))

    def detach(self):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return self.arr


class _FakeTorch:
    @staticmethod
    def from_numpy(arr):
        return _FakeTensor(arr)

    @staticmethod
    def no_grad():
        return contextlib.nullcontext()


class _FakeDeepFilter:
    """Three frames late, like the real one, and silent at full strength."""
    latency_frames, latency_samples = 3, 1440

    def __init__(self):
        self.resets = 0

    def reset(self):
        self.resets += 1
        self.queue = [np.zeros(480, dtype=np.float32)] * 3

    def process(self, frame, strength):
        self.queue.append(frame)
        return self.queue.pop(0) * (1.0 - strength)


def test_hq_ai_strength_and_reset(processor):
    fake = processor.deep_filter = _FakeDeepFilter()
    frame = np.full(480, 0.5, dtype=np.float32)
    hq = {**DEFAULT_SETTINGS, "ns_mode": "high", "ns_high_strength": 0.25}
    for _ in range(4):
        y = processor._run_noise_suppression(frame, hq)
    np.testing.assert_allclose(y, 0.375)
    processor._run_noise_suppression(frame, {**hq, "ns_mode": "off"})
    processor._run_noise_suppression(frame, hq)
    assert fake.resets == 2, "the model must forget the audio from before it was switched off"


def test_changing_the_noise_suppression_does_not_click(processor):
    processor.deep_filter = _FakeDeepFilter()
    tone = 0.3 * np.sin(2 * np.pi * 230 * np.arange(480 * 60) / 48000).astype(np.float32)
    modes = ["off"] * 10 + ["high"] * 10 + ["eco"] * 10 + ["high"] * 10 + ["off"] * 10 + ["eco"] * 10
    out = [processor._run_noise_suppression(tone[i * 480:(i + 1) * 480], {
        **DEFAULT_SETTINGS, "ns_mode": mode, "ns_high_strength": 0.0, "ns_eco_strength": 0.0,
    }) for i, mode in enumerate(modes)]
    # The tone itself moves by 0.009 per sample.
    assert _largest_step(np.concatenate(out)) < 0.012


def test_latency_is_steady_while_hq_ai_works_on_a_frame(processor):
    fake = processor.deep_filter = _FakeDeepFilter()
    seen, process = [], fake.process
    fake.process = lambda *a: (seen.append(processor._latency_ms()), process(*a))[1]
    for _ in range(3):
        processor._process_frame(np.zeros(480, dtype=np.float32), {**DEFAULT_SETTINGS, "ns_mode": "high"})
    assert len(set(seen)) == 1


def test_gate_and_latency_account_for_the_delay_of_hq_ai(processor):
    processor.deep_filter = _FakeDeepFilter()
    cfg = {**DEFAULT_SETTINGS, "ns_mode": "high", "ns_high_strength": 0.0, "gate_release_ms": 10.0,
           "eq_enabled": False, "compressor_enabled": False}
    word = np.full(480, 0.5, dtype=np.float32)
    silence = np.zeros(480, dtype=np.float32)
    before = processor._latency_ms()
    out = [processor._process_frame(f, cfg) for f in [silence] * 10 + [word] * 10 + [silence] * 20]
    assert processor._latency_ms() == pytest.approx(before + 30.0)
    np.testing.assert_allclose(np.concatenate(out[13:23]), 0.5, atol=0.01)
    assert not np.any(out[-1])


def test_hq_ai_failure_falls_back_to_eco(processor, caplog):
    processor.deep_filter = _FakeDeepFilter()
    processor.deep_filter.process = lambda *a: 1 / 0
    y = processor._run_noise_suppression(np.full(480, 0.5, dtype=np.float32), {**DEFAULT_SETTINGS, "ns_mode": "high"})
    assert y.shape == (480,)
    assert "using Eco DSP" in caplog.text
    assert processor.get_status()["df_available"] is False


def test_get_status_schema_types_and_json(processor):
    initial = processor.get_status()
    assert set(initial) == STATUS_KEYS
    assert all(v is not None for v in initial.values())

    rng = np.random.default_rng(5)
    processor._process_frame(rng.uniform(-0.5, 0.5, processor.block_size).astype(np.float32))
    status = processor.get_status()
    assert set(status) == STATUS_KEYS
    for key in ("input_rms", "output_rms", "latency_ms", "cpu_load"):
        assert type(status[key]) is float, key
    for key in ("gate_state", "is_running", "df_available", "vst_loaded", "vst_failed", "clipping"):
        assert type(status[key]) is bool, key
    assert type(status["sample_rate"]) is int
    assert status["sample_rate"] == processor.sr
    assert len(status["fft_data"]) == 64
    assert all(type(v) is float and 0.0 <= v <= 1.0 for v in status["fft_data"])
    assert 0.0 <= status["cpu_load"] <= 100.0
    assert status["is_running"] is False
    json.dumps(status)


def test_clipping_flag_latches_for_about_one_second(processor):
    processor.update_settings(dict(DEFAULT_SETTINGS, output_gain=4.0, gate_enabled=False, eq_enabled=False,
                                   compressor_enabled=False, ns_mode="off"))
    processor._process_frame(sine(1000.0, 0.5, processor.sr, processor.block_size))
    assert processor.get_status()["clipping"] is True
    processor.update_settings(dict(DEFAULT_SETTINGS, output_gain=0.0, gate_enabled=False, eq_enabled=False,
                                   compressor_enabled=False, ns_mode="off"))
    quiet = np.zeros(processor.block_size, dtype=np.float32)
    for _ in range(int(1.0 / processor.FRAME_SECONDS) - 1):
        processor._process_frame(quiet)
    assert processor.get_status()["clipping"] is True
    processor._process_frame(quiet)
    processor._process_frame(quiet)
    assert processor.get_status()["clipping"] is False


def test_show_vst_editor_without_plugin_raises(processor):
    with pytest.raises(RuntimeError, match="No VST3 plugin loaded"):
        processor.show_vst_editor()


def test_stop_is_idempotent_without_start(processor):
    processor.stop()
    processor.stop()
    assert not processor.running.is_set()
    assert processor.get_status()["is_running"] is False


def test_failed_start_leaves_clean_stopped_state(processor, monkeypatch):
    monkeypatch.setattr(AudioProcessor, "_find_device_idx", lambda self, *a, **k: None)
    monkeypatch.setattr(AudioProcessor, "_negotiate_sample_rate", lambda self, *a, **k: 48000)

    class BrokenInputStream:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("no input device (test)")

    monkeypatch.setattr(ap.sd, "InputStream", BrokenInputStream)

    assert processor.start() is False
    assert not processor.running.is_set()
    assert processor.processor_thread is None
    assert processor.input_stream is None
    assert processor.output_stream is None
    processor.stop()


def test_eco_ns_keeps_steady_tone_and_cuts_noise():
    sr = 48000
    rng = np.random.default_rng(6)
    t = np.arange(sr) / sr
    tone = 0.1 * np.sin(2.0 * np.pi * 440.0 * t)  # -20 dBFS peak
    noise = 0.001 * rng.standard_normal(sr)       # -60 dBFS RMS
    warm = int(0.3 * sr)

    out = eco_run(sr, tone + noise, 0.8)
    basis = np.stack([np.sin(2.0 * np.pi * 440.0 * t[warm:]), np.cos(2.0 * np.pi * 440.0 * t[warm:])], axis=1)
    coef = np.linalg.lstsq(basis, out[warm:len(t)].astype(np.float64), rcond=None)[0]
    tone_energy_ratio = float(np.hypot(*coef) ** 2 / 0.1 ** 2)
    assert tone_energy_ratio >= 0.8

    noise_out = eco_run(sr, noise, 0.8)
    drop_db = 20.0 * np.log10(rms(noise_out[warm:]) / rms(noise[warm:len(noise_out)]))
    assert drop_db <= -6.0


@pytest.mark.parametrize("sr", [44100, 48000])
def test_eco_ns_silence_in_silence_out(sr):
    out = eco_run(sr, np.zeros(sr, dtype=np.float32), 0.8)
    assert np.all(np.isfinite(out))
    assert np.array_equal(out, np.zeros_like(out))


@pytest.mark.parametrize("sr", [44100, 48000])
def test_eco_ns_returns_hop_samples_per_call(sr):
    hop = eco_hop(sr)
    eco = SpectralSubtractedNoiseSuppression(block_size=2 * hop, hop_size=hop, sr=sr)
    rng = np.random.default_rng(7)
    for _ in range(100):
        out = eco.process(rng.uniform(-0.2, 0.2, hop).astype(np.float32), 0.8)
        assert out.shape == (hop,)
        assert out.dtype == np.float32
        assert np.all(np.isfinite(out))


@pytest.mark.parametrize("sr", [44100, 48000])
def test_eco_ns_is_cheap_per_10ms_frame(sr):
    hop = eco_hop(sr)
    eco = SpectralSubtractedNoiseSuppression(block_size=2 * hop, hop_size=hop, sr=sr)
    rng = np.random.default_rng(8)
    frames = rng.uniform(-0.1, 0.1, (300, 2 * hop)).astype(np.float32)
    start = time.perf_counter()
    for frame in frames:
        eco.process(frame[:hop], 0.8)
        eco.process(frame[hop:], 0.8)
    per_frame_ms = (time.perf_counter() - start) * 1000.0 / len(frames)
    assert per_frame_ms < 2.0, per_frame_ms


def test_init_com_is_safe_on_worker_threads():
    import threading

    errors = []

    def run():
        try:
            ap._init_com()
            ap._init_com()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert not errors


@pytest.fixture
def vst_dir():
    # pytest's default temp root is not writable on some Windows profiles
    with tempfile.TemporaryDirectory(prefix="hushcore-vst-") as directory:
        yield directory


@pytest.fixture
def vst_loads(monkeypatch):
    loads = []

    class FakePlugin:
        name = "fake"

        def __init__(self, path):
            loads.append(path)

        def reset(self):
            pass

    monkeypatch.setattr(ap, "VST3Plugin", FakePlugin)
    return loads


def _vst_settings(path):
    return {**DEFAULT_SETTINGS, "vst_enabled": True, "vst_path": path}


class _DelayPlugin:
    """Stereo only, 480 samples late and, like pedalboard, short until its buffer is full."""
    reported_latency_samples = 480

    def __init__(self):
        self.reset()

    def reset(self):
        self.held = None

    def process(self, audio, sample_rate, reset=True):
        if audio.shape[0] != 2:
            raise ValueError("does not support 1-channel output")
        if reset:
            self.reset()
        held, self.held = self.held, audio
        return audio[:, :0] if held is None else held


def test_vst_plugin_keeps_its_state_and_may_be_stereo_only(processor):
    processor._vst = ap._VstSlot(_DelayPlugin())
    cfg = {**DEFAULT_SETTINGS, "vst_enabled": True}
    before = processor._latency_ms() - 10.0
    frames = [np.full(480, v, dtype=np.float32) for v in (0.1, 0.2, 0.3)]
    out = [processor._run_vst(f, cfg) for f in frames]
    assert processor.vst_failed is False
    np.testing.assert_allclose(np.concatenate(out), np.repeat([0.0, 0.1, 0.2], 480).astype(np.float32))
    processor._configure(48000)
    assert not np.any(processor._run_vst(frames[0], cfg)), "a new session must not start with old audio"
    processor._vst = ap._VstSlot()
    assert processor._latency_ms() == pytest.approx(before)


def test_vst_plugin_that_fails_is_bypassed(processor):
    class Instrument:
        def process(self, audio, sample_rate, reset=True):
            raise ValueError("does not accept audio input")

    processor._vst = ap._VstSlot(Instrument())
    x = np.full(480, 0.1, dtype=np.float32)
    assert processor._run_vst(x, {**DEFAULT_SETTINGS, "vst_enabled": True}) is x
    assert processor.vst_failed is True


@pytest.mark.skipif(sys.platform != "win32", reason="a Windows scheduler class")
def test_processing_thread_gets_the_audio_priority():
    seen = []
    thread = threading.Thread(target=lambda: seen.append(ap._enter_pro_audio()))
    thread.start()
    thread.join()
    assert seen == [True]


def test_vst_plugin_that_returns_nan_is_bypassed(processor):
    class Broken:
        def process(self, audio, sample_rate, reset=True):
            return np.full_like(audio, np.nan)

    processor._vst = ap._VstSlot(Broken())
    out = processor._process_frame(np.full(480, 0.1, dtype=np.float32), {**DEFAULT_SETTINGS, "vst_enabled": True})
    assert np.isfinite(out).all()
    assert processor.vst_failed is True


def test_nan_from_the_microphone_does_not_silence_what_follows(processor):
    tone = sine(300.0, 0.3, 48000, 480)
    broken = tone.copy()
    broken[7], broken[8] = np.nan, np.inf
    for frame in [tone, broken] + [tone] * 20:
        out = processor._process_frame(frame)
        assert np.isfinite(out).all()
    assert np.max(np.abs(out)) > 0.01


def test_plugin_calls_share_one_thread_and_a_failed_reset_does_not_fail_the_start(processor, vst_dir, monkeypatch):
    threads = []

    class Picky:
        name = "picky"

        def __init__(self, path):
            threads.append(threading.current_thread())

        def reset(self):
            threads.append(threading.current_thread())
            raise RuntimeError("must be reloaded on the main thread")

        def show_editor(self, close):
            threads.append(threading.current_thread())
            opened.set()
            assert close.wait(5)

    opened = threading.Event()
    monkeypatch.setattr(ap, "VST3Plugin", Picky)
    path = os.path.join(vst_dir, "picky.vst3")
    open(path, "wb").close()

    def on_new_thread(function, *args):
        thread = threading.Thread(target=function, args=args)
        thread.start()
        return thread

    on_new_thread(processor.update_settings, _vst_settings(path)).join(5)
    on_new_thread(processor._configure, 48000).join(5)
    editor = on_new_thread(processor.show_vst_editor)
    assert opened.wait(5)
    processor._configure(48000)  # START leaves the editor open
    assert editor.is_alive()
    processor.reload_vst()  # loading needs the thread, so it closes the editor
    editor.join(5)
    assert not editor.is_alive()
    assert len(threads) == 4 and len(set(threads)) == 1
    assert processor.vst_plugin is not None and processor.vst_failed is False


@pytest.mark.parametrize("kind", [
    "relative", "wrong_suffix", "missing",
    pytest.param("directory", marks=pytest.mark.skipif(
        sys.platform != "win32", reason="pedalboard opens the bundle directory itself")),
])
def test_vst_path_that_is_not_a_plugin_file_is_rejected(processor, vst_loads, vst_dir, kind):
    if kind == "relative":
        path = "plugin.vst3"
    elif kind == "wrong_suffix":
        path = os.path.join(vst_dir, "plugin.dll")
        open(path, "wb").close()
    elif kind == "missing":
        path = os.path.join(vst_dir, "missing.vst3")
    else:
        path = os.path.join(vst_dir, "bundle.vst3")
        os.mkdir(path)

    processor.update_settings(_vst_settings(path))
    assert processor.vst_plugin is None
    assert processor.vst_failed is True
    assert vst_loads == []


@pytest.mark.parametrize("folder, loads", [("x86_64-win", True), ("arm64-win", False)])
def test_vst_bundle_on_windows_loads_the_binary_for_this_machine(processor, vst_loads, vst_dir, monkeypatch, folder, loads):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("sysconfig.get_platform", lambda: "win-amd64")
    bundle = os.path.join(vst_dir, "bundle.vst3")
    binary = os.path.join(bundle, "Contents", folder, "bundle.vst3")
    os.makedirs(os.path.dirname(binary))
    open(binary, "wb").close()
    processor.update_settings(_vst_settings(bundle))
    assert processor.vst_failed is not loads
    assert vst_loads == ([os.path.realpath(binary)] if loads else [])


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_vst_bundle_directory_is_accepted_elsewhere(processor, vst_loads, vst_dir, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    path = os.path.join(vst_dir, "bundle.vst3")
    os.mkdir(path)
    processor.update_settings(_vst_settings(path))
    assert processor.vst_failed is False
    assert vst_loads == [os.path.realpath(path)]


def test_vst_file_with_uppercase_suffix_is_loaded_from_its_resolved_path(processor, vst_loads, vst_dir):
    path = os.path.join(vst_dir, "Plugin.VST3")
    open(path, "wb").close()
    processor.update_settings(_vst_settings(path))
    assert processor.vst_failed is False
    assert processor.vst_plugin is not None
    assert vst_loads == [os.path.realpath(path)]


def test_failed_vst_path_is_tried_once_until_reloaded(processor, vst_dir, monkeypatch):
    path = os.path.join(vst_dir, "broken.vst3")
    with open(path, "wb"):
        pass
    attempts = []

    def fail(name):
        attempts.append(name)
        raise RuntimeError("broken plugin")

    monkeypatch.setattr(ap, "VST3Plugin", fail, raising=False)
    settings = _vst_settings(path)
    for gain in (1.0, 1.1, 1.2):
        processor.update_settings({**settings, "input_gain": gain})
    assert len(attempts) == 1
    assert processor.vst_failed is True
    processor.reload_vst()
    assert len(attempts) == 2


@pytest.mark.parametrize("sr", [44100, 48000])
def test_eco_ns_at_zero_strength_only_delays_the_signal(processor, sr):
    processor.settings = {
        **DEFAULT_SETTINGS, "ns_mode": "eco", "ns_eco_strength": 0.0, "gate_enabled": False,
        "eq_enabled": False, "compressor_enabled": False, "limiter_threshold_db": 0.0,
    }
    processor._configure(sr)
    x = sine(440, 0.3, sr, processor.block_size * 60)
    y = np.concatenate([processor._process_frame(f) for f in frames_of(x, processor.block_size)])
    errors = [np.max(np.abs(y[2000:] - x[2000 - d:len(x) - d])) for d in range(processor.block_size * 2)]
    assert min(errors) < 2e-3


def test_noise_suppression_keeps_working_across_gated_pauses(processor):
    sr = 48000

    def phrase_noise(strength):
        processor.settings = {
            **DEFAULT_SETTINGS, "ns_mode": "eco", "ns_eco_strength": strength, "gate_threshold_db": -45.0,
            "eq_enabled": False, "compressor_enabled": False,
        }
        processor._configure(sr)
        noise = 0.0015 * np.random.default_rng(3).standard_normal(sr * 8).astype(np.float32)
        t = np.arange(len(noise)) / sr
        talking = (t % 2.0) >= 1.0  # one second of pause, one second of speech
        x = noise + (talking * 0.2 * np.sin(2 * np.pi * 300 * t)).astype(np.float32)
        y = np.concatenate([processor._process_frame(f) for f in frames_of(x, processor.block_size)])
        last = y[int(7.3 * sr):int(7.9 * sr)]
        spectrum = np.abs(np.fft.rfft(last * np.hanning(len(last))))
        freqs = np.fft.rfftfreq(len(last), 1 / sr)
        return 20 * np.log10(np.sqrt(np.mean(spectrum[(freqs > 2000) & (freqs < 10000)] ** 2)))

    assert phrase_noise(1.0) - phrase_noise(0.0) < -6.0


@pytest.mark.parametrize("sr", [8000, 11025, 16000])
def test_filters_stay_stable_at_low_sample_rates(processor, sr):
    processor.settings = {
        **DEFAULT_SETTINGS, "deesser_enabled": True, "deesser_threshold_db": -60.0, "deesser_amount": 1.0,
        "exciter_enabled": True, "exciter_frequency": 8000.0, "eq_low_gain_db": 12.0, "eq_mid_gain_db": 12.0,
        "eq_high_gain_db": 12.0, "gate_enabled": False,
    }
    processor._configure(sr)
    noise = 0.3 * np.random.default_rng(1).standard_normal(sr * 2).astype(np.float32)
    out = np.concatenate([processor._process_frame(f) for f in frames_of(noise, processor.block_size)])
    assert np.isfinite(out).all()
    assert 0.01 < rms(out[len(out) // 2:]) <= 1.0


@pytest.mark.parametrize("output_gain, peak", [(0.0, 0.0), (4.0, 1.0)])
def test_mute_and_limit_hold_when_the_dsp_chain_fails(processor, monkeypatch, output_gain, peak):
    processor._configure(48000)
    processor.settings["output_gain"] = output_gain
    monkeypatch.setattr(processor, "_process_frame", lambda *a: 1 / 0)
    block = processor.block_size
    session = processor._session = object()
    processor.running.set()
    loop = threading.Thread(target=processor._processing_loop, args=(session,), daemon=True)
    loop.start()
    try:
        before = processor._output_ring.available
        processor._input_ring.write(sine(440, 0.5, 48000, block))
        processor._frame_ready.set()
        deadline = time.monotonic() + 5
        while processor._output_ring.available < before + block and time.monotonic() < deadline:
            time.sleep(0.005)
        out = processor._output_ring.read(before + block)[-block:]
        assert np.max(np.abs(out)) == pytest.approx(peak, abs=1e-3)
    finally:
        processor.running.clear()
        processor._frame_ready.set()
        loop.join(5)


def test_start_is_refused_while_the_previous_dsp_thread_hangs(processor, monkeypatch):
    release = threading.Event()
    processor.processor_thread = threading.Thread(target=release.wait, daemon=True)
    processor.processor_thread.start()
    processor.stop()  # gives up on the thread after a second
    monkeypatch.setattr(ap.sd, "query_devices", lambda *a, **k: pytest.fail("start went on to open devices"))
    try:
        assert processor.start() is False
        assert processor.running.is_set() is False
    finally:
        release.set()


def test_meters_fall_silent_on_stop(processor):
    processor._configure(48000)
    processor.running.set()
    processor._process_frame(sine(440, 1.0, 48000, 480))
    assert processor.get_status()["input_rms"] > -10
    processor.stop()
    status = processor.get_status()
    assert status["input_rms"] == status["output_rms"] == -120.0
    assert status["clipping"] is False
    assert not any(status["fft_data"])


def _largest_step(x):
    return float(np.max(np.abs(np.diff(x))))


def test_gains_move_smoothly_across_frame_edges():
    # A constant signal shows the gain itself: a gain that jumps at a frame edge is a step in the output.
    ones = np.ones(480, dtype=np.float32)
    gate = ap.NoiseGate()
    gated = []
    for i in range(60):
        gate.update(ones * (0.5 if i < 10 else 0.0), -45.0, 10.0)
        gated.append(gate.apply(ones))
    assert gated[9][-1] == pytest.approx(1.0, abs=1e-3)
    assert gated[-1][-1] == 0.0
    assert _largest_step(np.concatenate(gated)) < 0.003

    comp = ap.DynamicsCompressor()
    comp.threshold_db, comp.ratio, comp.attack_ms = -40.0, 20.0, 1.0
    squeezed = np.concatenate([comp.process(ones * 0.5) for _ in range(20)])
    assert squeezed[-1] < 0.05
    assert _largest_step(squeezed) < 0.002

    limiter = ap.Limiter()
    limiter.process(ones * 4.0, 0.9)
    assert _largest_step(np.concatenate([limiter.process(ones * 0.5, 0.9) for _ in range(20)])) < 0.001


def test_limiter_never_passes_its_ceiling():
    rng = np.random.default_rng(21)
    loudness = np.array([0.1, 3.0, 0.5, 8.0])[np.arange(48000) // 336 % 4]
    x = (rng.standard_normal(48000) * loudness).astype(np.float32)
    limiter = ap.Limiter()
    y = np.concatenate([limiter.process(x[i:i + 480], 0.891) for i in range(0, 48000, 480)])
    assert np.max(np.abs(y)) <= 0.891 + 1e-6


def test_moving_a_gain_or_switching_a_stage_does_not_click(processor):
    cfg = {**DEFAULT_SETTINGS, "gate_enabled": False, "ns_mode": "off", "eq_enabled": False,
           "compressor_threshold_db": -40.0}
    changes = {100: ("output_gain", 0.2), 130: ("input_gain", 0.5), 160: ("compressor_enabled", False)}
    frame = np.full(480, 0.3, dtype=np.float32)
    out = []
    for i in range(200):
        if i in changes:
            cfg[changes[i][0]] = changes[i][1]
        out.append(processor._process_frame(frame, cfg))
    assert _largest_step(np.concatenate(out[50:])) < 0.002
