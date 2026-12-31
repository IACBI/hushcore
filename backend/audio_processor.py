import collections
import ctypes
import logging
import math
import os
import queue
import sys
import sysconfig
import threading
import time
from concurrent.futures import Future

import numpy as np
import scipy.ndimage as ndi
import scipy.signal as signal
import sounddevice as sd

import virtual_device
from config import DEFAULT_SETTINGS
from hq_ai import HqAiProcess

try:
    from pedalboard import VST3Plugin
except ImportError:
    VST3Plugin = None

logger = logging.getLogger("hushcore.audio")

_EPS = 1e-12
_SILENCE_DB = -120.0


def _init_com():
    """Initialise COM (MTA) on the calling thread.

    PortAudio's WASAPI backend only opens streams on threads that already have COM
    initialised. The web server calls start/stop from short-lived pool threads, where
    opening a WASAPI stream otherwise fails with a bogus WDM-KS host error.
    """
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.ole32.CoInitializeEx(None, 0)
    except Exception:
        logger.debug("CoInitializeEx failed", exc_info=True)


def _rms_db(x):
    if x.size == 0:
        return _SILENCE_DB
    return float(20.0 * np.log10(np.sqrt(np.mean(x * x) + _EPS)))


def _ramp(data, start, end, length=None):
    """Multiply by a gain that moves linearly from `start` to `end` over `length` samples, then stays.

    A gain that jumped at every frame edge would be heard as clicks and roughness.
    """
    if start == end:
        return (data * end).astype(np.float32)
    n = data.shape[0]
    length = n if length is None else min(max(length, 1), n)
    gain = np.full(n, end, dtype=np.float64)
    gain[:length - 1] = start + (end - start) / length * np.arange(1, length)
    return (data * gain).astype(np.float32)


def _resolve_vst_path(path):
    """Resolved path of a VST3 plugin, or ValueError.

    Loading a plugin runs native code, so only existing .vst3 files and bundles are accepted. A bundle
    is a folder with one binary per platform; on Windows pedalboard opens only the binary itself.
    """
    if not path or not os.path.isabs(path):
        raise ValueError("the path must be absolute")
    resolved = os.path.realpath(path)
    if not resolved.lower().endswith(".vst3"):
        raise ValueError("the file must have a .vst3 extension")
    if os.path.isfile(resolved):
        return resolved
    if os.path.isdir(resolved):
        if sys.platform != "win32":
            return resolved
        folder = "arm64-win" if sysconfig.get_platform() == "win-arm64" else "x86_64-win"
        binary = os.path.join(resolved, "Contents", folder, os.path.basename(resolved))
        if os.path.isfile(binary):
            return binary
        raise ValueError("the bundle has no plugin for " + folder)
    raise ValueError("no such .vst3 file (resolved to " + resolved + ")")


def _enter_pro_audio():
    """Give the calling thread the Windows scheduler class for audio until it ends, as the native engine does.

    Without it other programs push HQ AI past its 10 ms per frame. Returns whether it worked.
    """
    if sys.platform != "win32":
        return False
    try:
        avrt = ctypes.WinDLL("avrt")
        avrt.AvSetMmThreadCharacteristicsW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
        avrt.AvSetMmThreadCharacteristicsW.restype = ctypes.c_void_p
        avrt.AvSetMmThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        handle = avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(ctypes.c_ulong(0)))
        critical = 2
        return bool(handle and avrt.AvSetMmThreadPriority(handle, critical))
    except (OSError, AttributeError):
        return False


class _PluginThread:
    """Loads and resets plugins and shows their editors, all on one thread that never ends.

    The plugin framework (JUCE) lets only the first thread that used it do these things. On the web
    server's threads, which come and go, that worked until the first one had ended.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._calls = queue.SimpleQueue()
        self._thread = None
        self._close_editor = None

    def run(self, function, *args):
        """Return function(*args). Closes an open editor, which would keep the thread busy."""
        return self._submit(None, function, *args)

    def show_editor(self, plugin):
        """Return when the user closes the window or another call needs the thread."""
        close = threading.Event()
        try:
            self._submit(close, plugin.show_editor, close)
        finally:
            with self._lock:
                if self._close_editor is close:
                    self._close_editor = None

    @property
    def editor_open(self):
        return self._close_editor is not None

    def _submit(self, close, function, *args):
        done = Future()
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name="vst3-plugins", daemon=True)
                self._thread.start()
            if self._close_editor is not None:
                self._close_editor.set()
            self._close_editor = close
            self._calls.put((done, function, args))
        return done.result()

    def _work(self):
        while True:
            done, function, args = self._calls.get()
            try:
                done.set_result(function(*args))
            except BaseException as e:
                done.set_exception(e)
            del done, function, args  # would keep an unloaded plugin alive until the next call


_plugin_thread = _PluginThread()


class _VstSlot:
    """A plugin and what the audio thread learned about it, so that both are replaced at once."""

    def __init__(self, plugin=None, failed=False):
        self.plugin = plugin
        self.failed = failed
        self.channels = 1


def _usable_default_idx(devices, is_input):
    idx = sd.default.device[0 if is_input else 1]
    channels = "max_input_channels" if is_input else "max_output_channels"
    if idx is None or not 0 <= idx < len(devices) or devices[idx][channels] <= 0:
        return None
    return idx


def _auto_device_idx(devices, is_input):
    """Device for an empty selection, or None to leave the choice to the generic lookup."""
    if not is_input:
        for idx, dev in enumerate(devices):
            if dev["max_output_channels"] > 0 and virtual_device.is_sink(dev["name"]):
                logger.info("Auto-selected HushCore Sink for default output: %s", dev["name"])
                return idx
        return _usable_default_idx(devices, is_input=False)

    # The HushCore Microphone plays the engine's own output, so capturing it would feed back.
    default = _usable_default_idx(devices, is_input=True)
    if default is not None and not virtual_device.is_microphone(devices[default]["name"]):
        return default
    for idx, dev in enumerate(devices):
        if dev["max_input_channels"] > 0 and not virtual_device.is_microphone(dev["name"]):
            return idx
    return None


def _normalize(b, a):
    a0 = a[0]
    return np.asarray(b, dtype=np.float64) / a0, np.asarray(a, dtype=np.float64) / a0


# RBJ Audio EQ Cookbook biquads. Coefficients are float64: near-DC poles lose accuracy in float32.

def _w0(sr, f0):
    # A corner at or above Nyquist puts the poles outside the unit circle (8 kHz headset microphones).
    return 2.0 * np.pi * min(max(f0, 10.0), 0.45 * sr) / sr


def _low_shelf(sr, f0, q, gain_db):
    A = 10.0 ** (float(gain_db) / 40.0)
    w0 = _w0(sr, f0)
    cs = np.cos(w0)
    alpha = np.sin(w0) / 2.0 * np.sqrt((A + 1.0 / A) * (1.0 / q - 1.0) + 2.0)
    sa = 2.0 * np.sqrt(A) * alpha
    b = [A * ((A + 1.0) - (A - 1.0) * cs + sa),
         2.0 * A * ((A - 1.0) - (A + 1.0) * cs),
         A * ((A + 1.0) - (A - 1.0) * cs - sa)]
    a = [(A + 1.0) + (A - 1.0) * cs + sa,
         -2.0 * ((A - 1.0) + (A + 1.0) * cs),
         (A + 1.0) + (A - 1.0) * cs - sa]
    return _normalize(b, a)


def _high_shelf(sr, f0, q, gain_db):
    A = 10.0 ** (float(gain_db) / 40.0)
    w0 = _w0(sr, f0)
    cs = np.cos(w0)
    alpha = np.sin(w0) / 2.0 * np.sqrt((A + 1.0 / A) * (1.0 / q - 1.0) + 2.0)
    sa = 2.0 * np.sqrt(A) * alpha
    b = [A * ((A + 1.0) + (A - 1.0) * cs + sa),
         -2.0 * A * ((A - 1.0) + (A + 1.0) * cs),
         A * ((A + 1.0) + (A - 1.0) * cs - sa)]
    a = [(A + 1.0) - (A - 1.0) * cs + sa,
         2.0 * ((A - 1.0) - (A + 1.0) * cs),
         (A + 1.0) - (A - 1.0) * cs - sa]
    return _normalize(b, a)


def _peaking(sr, f0, q, gain_db):
    A = 10.0 ** (float(gain_db) / 40.0)
    w0 = _w0(sr, f0)
    cs = np.cos(w0)
    alpha = np.sin(w0) / (2.0 * q)
    b = [1.0 + alpha * A, -2.0 * cs, 1.0 - alpha * A]
    a = [1.0 + alpha / A, -2.0 * cs, 1.0 - alpha / A]
    return _normalize(b, a)


def _bandpass(sr, f0, q):
    w0 = _w0(sr, f0)
    cs = np.cos(w0)
    alpha = np.sin(w0) / (2.0 * q)
    return _normalize([alpha, 0.0, -alpha], [1.0 + alpha, -2.0 * cs, 1.0 - alpha])


def _highpass(sr, f0, q):
    w0 = _w0(sr, f0)
    cs = np.cos(w0)
    alpha = np.sin(w0) / (2.0 * q)
    return _normalize([(1.0 + cs) / 2.0, -(1.0 + cs), (1.0 + cs) / 2.0],
                      [1.0 + alpha, -2.0 * cs, 1.0 - alpha])


class RingBuffer:
    """Fixed-capacity float32 FIFO. Overflow drops the oldest samples so latency stays bounded."""

    def __init__(self, capacity):
        self._buf = np.zeros(capacity, dtype=np.float32)
        self._cap = int(capacity)
        self._head = 0
        self._size = 0
        self._lock = threading.Lock()

    @property
    def available(self):
        return self._size

    def clear(self):
        with self._lock:
            self._head = 0
            self._size = 0

    def write(self, data):
        n = len(data)
        if n > self._cap:
            data = data[n - self._cap:]
            n = self._cap
        if n == 0:
            return
        with self._lock:
            overflow = self._size + n - self._cap
            if overflow > 0:
                self._head = (self._head + overflow) % self._cap
                self._size -= overflow
            tail = (self._head + self._size) % self._cap
            first = min(n, self._cap - tail)
            self._buf[tail:tail + first] = data[:first]
            if n > first:
                self._buf[:n - first] = data[first:]
            self._size += n

    def read(self, n):
        out = np.zeros(n, dtype=np.float32)
        self.read_into(out)
        return out

    def read_into(self, out):
        """Fill out with the oldest samples, zero-fill any shortfall, return samples taken."""
        n = len(out)
        with self._lock:
            k = min(n, self._size)
            first = min(k, self._cap - self._head)
            out[:first] = self._buf[self._head:self._head + first]
            if k > first:
                out[first:k] = self._buf[:k - first]
            out[k:] = 0.0
            self._head = (self._head + k) % self._cap
            self._size -= k
        return k


class SpectralSubtractedNoiseSuppression:
    """Spectral subtraction with minimum-statistics noise tracking.

    The noise floor is the running minimum of a time-smoothed power spectrum over about
    1.5 s, scaled by BIAS because the minimum of a noisy periodogram sits below its mean.
    A minimum tracker alone would take a steady tone for noise, so bins that stand well
    above their spectral neighbourhood floor use that floor instead.
    """

    # Steady-state mean/min ratio of the tracked floor on white noise. The minimum of fewer
    # frames sits closer to the mean, so BIAS_CURVE scales it down while the window fills.
    BIAS = 2.75
    BIAS_CURVE_S = (0.0, 0.05, 0.2, 0.5, 1.5)
    BIAS_CURVE = (0.35, 0.53, 0.70, 0.80, 1.0)
    OVER_SUBTRACTION = 1.5
    FLOOR_DB = 20.0
    WINDOW_S = 1.5
    SUBWINDOW_S = 0.25
    WARMUP_S = 0.3
    SETTLE_S = 0.1
    POWER_SMOOTHING = 0.8
    TONAL_RATIO = 10.0
    NEIGHBOUR_HALF_BINS = 12
    TONAL_DILATE_BINS = 2
    GAIN_ATTACK = 0.3   # weight on the previous gain when the gain is falling (fast)
    GAIN_RELEASE = 0.7  # weight on the previous gain when the gain is rising (slow)
    _EPS = 1e-12

    def __init__(self, block_size=480, hop_size=240, sr=48000):
        self.block_size = block_size
        self.hop_size = hop_size
        self.sr = sr

        self.input_buffer = np.zeros(block_size, dtype=np.float32)
        self.output_buffer = np.zeros(block_size, dtype=np.float32)
        # A sine window sums to a constant under 50% overlap-add when used for analysis and
        # synthesis. A Hann window applied twice leaves an amplitude ripple at the hop rate.
        self.window = np.sin(np.pi * (np.arange(block_size) + 0.5) / block_size).astype(np.float32)

        n_bins = block_size // 2 + 1
        self._n_sub = max(1, int(round(self.WINDOW_S / self.SUBWINDOW_S)))
        self._sub_len = max(1, int(round(self.SUBWINDOW_S * sr / hop_size)))
        self._warmup_frames = max(1, int(round(self.WARMUP_S * sr / hop_size)))
        self._settle_frames = max(1, int(round(self.SETTLE_S * sr / hop_size)))
        self._frames = 0
        self._pending_fill = max(1, -(-block_size // hop_size) - 1)
        self._power = np.zeros(n_bins)
        self._sub_min = np.full((self._n_sub, n_bins), np.inf)
        self._cur_min = np.full(n_bins, np.inf)
        self._sub_idx = 0
        self._sub_count = 0
        self._gain = np.ones(n_bins)

    def _update_noise(self, power):
        if self._frames == 0:
            self._power[:] = power
        else:
            self._power *= self.POWER_SMOOTHING
            self._power += (1.0 - self.POWER_SMOOTHING) * power
        if self._frames < self._settle_frames:
            # The smoother is still converging; its early values are noisier, so their minima read low.
            return np.zeros_like(power)

        np.minimum(self._cur_min, self._power, out=self._cur_min)
        self._sub_count += 1
        if self._sub_count >= self._sub_len:
            self._sub_min[self._sub_idx] = self._cur_min
            self._sub_idx = (self._sub_idx + 1) % self._n_sub
            self._cur_min.fill(np.inf)
            self._sub_count = 0
        return np.minimum(self._sub_min.min(axis=0), self._cur_min)

    def _suppress(self, spec, s):
        power = spec.real ** 2 + spec.imag ** 2

        tracked_s = max(0, self._frames - self._settle_frames) * self.hop_size / self.sr
        bias = self.BIAS * float(np.interp(tracked_s, self.BIAS_CURVE_S, self.BIAS_CURVE))
        noise = bias * self._update_noise(power)
        half = self.NEIGHBOUR_HALF_BINS
        floor_nb = ndi.minimum_filter1d(noise, size=2 * half + 1, mode="nearest")
        tonal = self._power > self.TONAL_RATIO * floor_nb
        tonal = ndi.binary_dilation(tonal, structure=np.ones(2 * self.TONAL_DILATE_BINS + 1, dtype=bool))
        noise_eff = np.where(tonal, floor_nb, noise)

        # Power-domain over-subtraction. strength=0 gives gain 1 everywhere, i.e. exact pass-through.
        over = self.OVER_SUBTRACTION * s
        floor_pow = 10.0 ** (-self.FLOOR_DB * s / 10.0)
        gain_pow = 1.0 - over * noise_eff / (power + self._EPS)
        np.clip(gain_pow, floor_pow, 1.0, out=gain_pow)

        smoothed = gain_pow.copy()
        smoothed[1:-1] = 0.25 * gain_pow[:-2] + 0.5 * gain_pow[1:-1] + 0.25 * gain_pow[2:]
        weight = np.where(smoothed < self._gain, self.GAIN_ATTACK, self.GAIN_RELEASE)
        self._gain = weight * self._gain + (1.0 - weight) * smoothed

        # Raised-cosine ramp so suppression fades in while the noise estimate is still settling.
        ramp = 0.5 * (1.0 - math.cos(math.pi * min(self._frames / self._warmup_frames, 1.0)))
        self._frames += 1
        applied = 1.0 - ramp * (1.0 - self._gain)
        return spec * np.sqrt(applied)

    def process(self, chunk, strength=0.8):
        self.input_buffer[:-self.hop_size] = self.input_buffer[self.hop_size:]
        self.input_buffer[-self.hop_size:] = chunk

        win_input = self.input_buffer * self.window

        spec = np.fft.rfft(win_input)

        if self._pending_fill > 0:
            # The window still holds zeros from stream start; a partial window would pull the
            # minimum tracker low for the whole 1.5 s, so this hop passes through untouched.
            self._pending_fill -= 1
            clean_fft = spec
        else:
            clean_fft = self._suppress(spec, min(max(float(strength), 0.0), 1.0))

        clean_win = np.fft.irfft(clean_fft, n=self.block_size).astype(np.float32)

        self.output_buffer += clean_win * self.window

        out_chunk = self.output_buffer[:self.hop_size].copy()

        self.output_buffer[:-self.hop_size] = self.output_buffer[self.hop_size:]
        self.output_buffer[-self.hop_size:] = 0.0

        return out_chunk


class Equalizer3Band:
    def __init__(self, sr=48000):
        self.sr = sr
        self.low_gain = 0.0
        self.mid_gain = 0.0
        self.high_gain = 0.0
        self._design()
        self.reset_state()

    def reset_state(self):
        self.zi_low = np.zeros(2)
        self.zi_mid = np.zeros(2)
        self.zi_high = np.zeros(2)

    def update_gains(self, low, mid, high):
        if low != self.low_gain or mid != self.mid_gain or high != self.high_gain:
            self.low_gain = low
            self.mid_gain = mid
            self.high_gain = high
            self._design()

    def _design(self):
        self.b_low, self.a_low = _low_shelf(self.sr, 200.0, 0.707, self.low_gain)
        self.b_mid, self.a_mid = _peaking(self.sr, 1000.0, 0.707, self.mid_gain)
        self.b_high, self.a_high = _high_shelf(self.sr, 4000.0, 0.707, self.high_gain)

    def process(self, data):
        y, self.zi_low = signal.lfilter(self.b_low, self.a_low, data, zi=self.zi_low)
        y, self.zi_mid = signal.lfilter(self.b_mid, self.a_mid, y, zi=self.zi_mid)
        y, self.zi_high = signal.lfilter(self.b_high, self.a_high, y, zi=self.zi_high)
        return y.astype(np.float32)


class DynamicsCompressor:
    def __init__(self, sr=48000, block_size=480):
        self.sr = sr
        self._frame_ms = 1000.0 * block_size / sr
        self.threshold_db = -18.0
        self.ratio = 3.0
        self.attack_ms = 10.0
        self.release_ms = 100.0
        self.env_db = -60.0
        self.gain = 1.0

    def bypass(self, data):
        """Let audio pass, after one frame that moves the gain back to 1."""
        if self.gain == 1.0:
            return data
        start, self.gain = self.gain, 1.0
        return _ramp(data, start, 1.0)

    def process(self, data):
        rms_db = _rms_db(data)

        if rms_db > self.env_db:
            alpha = math.exp(-self._frame_ms / self.attack_ms)
        else:
            alpha = math.exp(-self._frame_ms / self.release_ms)
        self.env_db = alpha * self.env_db + (1.0 - alpha) * rms_db

        gain_db = 0.0
        if self.env_db > self.threshold_db:
            excess_db = self.env_db - self.threshold_db
            gain_db = excess_db * (1.0 / max(self.ratio, 1.0) - 1.0)

        start, self.gain = self.gain, 10.0 ** (gain_db / 20.0)
        return _ramp(data, start, self.gain)


class NoiseGate:
    ATTACK_MS = 2.0
    HOLD_MS = 20.0
    CLOSED_GAIN = 1e-6  # -120 dB; below it the gain would decay into subnormal numbers

    def __init__(self, sr=48000, block_size=480):
        self._frame_ms = 1000.0 * block_size / sr
        self._attack_alpha = math.exp(-self._frame_ms / self.ATTACK_MS)
        self._attack_samples = int(self.ATTACK_MS * sr / 1000.0)
        self._hold_frames = max(1, int(round(self.HOLD_MS / self._frame_ms)))
        self.gain = 0.0
        self._applied = None  # gain at the end of the last frame that apply() changed
        # How many frames apply()'s audio is behind update()'s. The gate then opens early instead of
        # clipping a word and closes only after the word has come through.
        self.lead_frames = 0
        self._recent = collections.deque(maxlen=8)
        self.is_open = False
        self._hold_left = 0

    def bypass(self):
        self.gain = 1.0
        self.is_open = True
        self._hold_left = 0
        self._recent.append(self.gain)

    def update(self, data, threshold_db, release_ms):
        """Advance the gate by one frame of `data` and return its gain."""
        if _rms_db(data) > threshold_db:
            self._hold_left = self._hold_frames
            target = 1.0
        elif self._hold_left > 0:
            self._hold_left -= 1
            target = 1.0
        else:
            target = 0.0
        self.is_open = target > 0.5

        if target > self.gain:
            alpha = self._attack_alpha
        else:
            alpha = math.exp(-self._frame_ms / max(release_ms, 1e-3))
        self.gain = alpha * self.gain + (1.0 - alpha) * target
        if target == 0.0 and self.gain < self.CLOSED_GAIN:
            self.gain = 0.0
        self._recent.append(self.gain)
        return self.gain

    def apply(self, data):
        """Move to the gain the last update() or bypass() decided.

        Closing takes the whole frame; opening takes at most the attack time, so the start of a word
        is not faded.
        """
        end = max(list(self._recent)[-1 - self.lead_frames:], default=self.gain)
        start = end if self._applied is None else self._applied
        self._applied = end
        return _ramp(data, start, end, self._attack_samples if end > start else None)

    def process(self, data, threshold_db, release_ms):
        self.update(data, threshold_db, release_ms)
        return self.apply(data)


class Limiter:
    """Peak limiter without look-ahead delay.

    The gain is down by the first sample that would pass the threshold and recovers exponentially.
    """

    def __init__(self, sr=48000, block_size=480, release_ms=100.0):
        self._frame_ms = 1000.0 * block_size / sr
        self.release_ms = release_ms
        self.gain = 1.0

    def process(self, data, threshold_lin):
        peak = float(np.max(np.abs(data))) if data.size else 0.0
        target = 1.0 if peak <= threshold_lin else threshold_lin / peak

        start, length = self.gain, None
        if target < self.gain:
            self.gain = target
            # Up to the first sample that is too loud the old gain was fine, so there is room to move.
            too_loud = np.abs(data).astype(np.float64) * start > threshold_lin
            length = int(np.argmax(too_loud)) + 1 if too_loud.any() else None
        else:
            alpha = math.exp(-self._frame_ms / self.release_ms)
            self.gain = alpha * self.gain + (1.0 - alpha) * target
        return _ramp(data, start, self.gain, length)


class VocalExciter:
    def __init__(self, sr=48000):
        self.sr = sr
        self.freq = 3000.0
        self.amount = 0.2
        self.mix = 0.15
        self.b, self.a = _highpass(sr, self.freq, 0.707)
        self.reset_state()

    def reset_state(self):
        self.zi = np.zeros(2)

    def update_params(self, freq, amount, mix):
        if freq != self.freq:
            self.freq = freq
            self.b, self.a = _highpass(self.sr, freq, 0.707)
        self.amount = amount
        self.mix = mix

    def process(self, data):
        hp_data, self.zi = signal.lfilter(self.b, self.a, data, zi=self.zi)
        excited = np.tanh(hp_data * (1.0 + self.amount * 5.0))
        out = data * (1.0 - self.mix) + excited * self.mix
        return out.astype(np.float32)


class VocalDeEsser:
    SHELF_FREQ = 5000.0
    ENV_RELEASE_MS = 15.0
    # Below this the shelf is a no-op, so it is bypassed rather than run as an identity filter.
    BYPASS_DB = 0.05

    def __init__(self, sr=48000, block_size=480):
        self.sr = sr
        self._frame_ms = 1000.0 * block_size / sr
        self.threshold_db = -25.0
        self.amount = 0.5
        self.freq = 6000.0  # Center of the sibilant band
        self.b_bp, self.a_bp = _bandpass(sr, self.freq, 1.0)
        self.reset_state()

    def reset_state(self):
        self.zi_bp = np.zeros(2)
        self.zi_hs = np.zeros(2)
        self.env = 0.0
        self._shelf_engaged = False
        self._shelf_db = 0.0
        self.b_hs = None
        self.a_hs = None

    def update_params(self, threshold_db, amount):
        self.threshold_db = threshold_db
        self.amount = amount

    def process(self, data):
        sib_data, self.zi_bp = signal.lfilter(self.b_bp, self.a_bp, data, zi=self.zi_bp)
        sib_rms = float(np.sqrt(np.mean(sib_data * sib_data) + 1e-12))

        env_alpha = math.exp(-self._frame_ms / self.ENV_RELEASE_MS)
        self.env = env_alpha * self.env + (1.0 - env_alpha) * sib_rms
        env_db = 20.0 * np.log10(self.env + 1e-12)

        gain_reduction_db = 0.0
        if env_db > self.threshold_db:
            excess_db = env_db - self.threshold_db
            gain_reduction_db = max(-15.0, -excess_db * self.amount)

        if abs(gain_reduction_db) < self.BYPASS_DB:
            # The shelf state is not advanced while bypassed; it is re-seeded on re-engage.
            self._shelf_engaged = False
            return np.asarray(data, dtype=np.float32)

        if not self._shelf_engaged:
            # Seed the state from the current input so re-engaging does not click.
            self.b_hs, self.a_hs = _high_shelf(self.sr, self.SHELF_FREQ, 0.707, gain_reduction_db)
            self._shelf_db = gain_reduction_db
            self.zi_hs = signal.lfilter_zi(self.b_hs, self.a_hs) * float(data[0])
            self._shelf_engaged = True
        elif abs(gain_reduction_db - self._shelf_db) >= self.BYPASS_DB:
            self.b_hs, self.a_hs = _high_shelf(self.sr, self.SHELF_FREQ, 0.707, gain_reduction_db)
            self._shelf_db = gain_reduction_db

        out, self.zi_hs = signal.lfilter(self.b_hs, self.a_hs, data, zi=self.zi_hs)
        return out.astype(np.float32)


class AudioProcessor:
    FRAME_SECONDS = 0.01
    FFT_BINS = 64
    CLIP_LEVEL = 0.99
    CLIP_HOLD_S = 1.0
    INPUT_LIMIT = 64.0
    LIMITER_RELEASE_MS = 100.0
    CPU_SMOOTHING = 0.1

    def __init__(self, settings, engine_command=None):
        """`engine_command` starts the native engine, which computes HQ AI. Without it HQ AI is not available."""
        self.settings = settings
        self._lifecycle_lock = threading.RLock()
        self.running = threading.Event()
        self._frame_ready = threading.Event()
        self._session = None
        self.processor_thread = None
        self._stuck_thread = None
        self.input_stream = None
        self.output_stream = None
        self.monitor_stream = None
        self._out_scratch = np.zeros(1, dtype=np.float32)
        self._mon_scratch = np.zeros(1, dtype=np.float32)

        self._vst = _VstSlot()
        self._loaded_vst_path = ""

        self._engine_command = engine_command
        self.deep_filter = None
        self._init_deep_filter()

        self._reset_meters()
        self._dsp_error_logged = False

        self._configure(48000)

    def _configure(self, sr):
        """(Re)build all DSP state and buffers for a sample rate. Only called while stopped."""
        self.sr = int(sr)
        self.block_size = int(self.sr * self.FRAME_SECONDS)
        frame_ms = 1000.0 * self.block_size / self.sr

        # Odd blocks (441 at 44.1 kHz) do not split into two hops, so hops run across frame
        # boundaries through two FIFOs. The silence queued first covers the longest wait for a hop.
        hop = self.block_size // 2
        self.eco_ns = SpectralSubtractedNoiseSuppression(block_size=2 * hop, hop_size=hop, sr=self.sr)
        self._eco_in = np.zeros(0, dtype=np.float32)
        self._eco_out = np.zeros(hop - 1 if self.block_size % 2 else 0, dtype=np.float32)
        self.eq = Equalizer3Band(sr=self.sr)
        self.gate = NoiseGate(sr=self.sr, block_size=self.block_size)
        self.compressor = DynamicsCompressor(sr=self.sr, block_size=self.block_size)
        self.deesser = VocalDeEsser(sr=self.sr, block_size=self.block_size)
        self.exciter = VocalExciter(sr=self.sr)
        self.limiter = Limiter(sr=self.sr, block_size=self.block_size, release_ms=self.LIMITER_RELEASE_MS)

        self._ns_path = None  # "off", "eco" or "high", as used for the last frame
        self._ns_next = None  # what it is changing to
        self._ns_wait = 0
        self._forget_vst_audio()

        self._user_gains = {}  # as applied to the last frame; a new session starts at the set gain

        self._fft_window = np.hanning(self.block_size).astype(np.float32)
        self._fft_scale = 2.0 / float(np.sum(self._fft_window))
        self._clip_hold_frames = max(1, int(round(self.CLIP_HOLD_S * 1000.0 / frame_ms)))

        ring_capacity = max(8 * self.block_size, 4096)
        self._input_ring = RingBuffer(ring_capacity)
        self._output_ring = RingBuffer(ring_capacity)
        self._monitor_ring = RingBuffer(ring_capacity)

    def _reset_meters(self):
        self.input_rms = _SILENCE_DB
        self.output_rms = _SILENCE_DB
        self.gate_state = False
        self.fft_data = [0.0] * self.FFT_BINS
        self._cpu_load = 0.0
        self._clip_hold = 0

    def _init_deep_filter(self):
        if self._engine_command is None:
            logger.info("HQ AI needs the native engine; Eco DSP is used instead.")
            return
        try:
            self.deep_filter = HqAiProcess(self._engine_command)
        except (OSError, ValueError) as e:
            logger.warning("This native engine has no HQ AI; Eco DSP is used instead: %s", e)

    @property
    def vst_plugin(self):
        return self._vst.plugin

    @property
    def vst_failed(self):
        return self._vst.failed

    @property
    def df_available(self):
        return self.deep_filter is not None

    def _snapshot(self):
        # Copy once per frame so a concurrent settings change cannot land mid-frame.
        return {**DEFAULT_SETTINGS, **self.settings}

    def _apply_dsp_params(self, cfg):
        self.eq.update_gains(float(cfg["eq_low_gain_db"]), float(cfg["eq_mid_gain_db"]), float(cfg["eq_high_gain_db"]))
        self.compressor.threshold_db = float(cfg["compressor_threshold_db"])
        self.compressor.ratio = float(cfg["compressor_ratio"])
        self.compressor.attack_ms = max(1.0, float(cfg["compressor_attack_ms"]))
        self.compressor.release_ms = max(10.0, float(cfg["compressor_release_ms"]))
        self.deesser.update_params(float(cfg["deesser_threshold_db"]), float(cfg["deesser_amount"]))
        self.exciter.update_params(float(cfg["exciter_frequency"]), float(cfg["exciter_amount"]), float(cfg["exciter_mix"]))

    def update_settings(self, settings):
        # DSP parameters are applied per frame from a snapshot, so this is safe while running.
        with self._lifecycle_lock:
            self.settings = settings
            self._sync_vst(self._snapshot())

    def _sync_vst(self, cfg):
        vst_enabled = bool(cfg["vst_enabled"])
        vst_path = cfg["vst_path"] or ""

        if not vst_enabled or not vst_path:
            if self.vst_plugin is not None:
                logger.info("Unloading VST3 plugin.")
            self._vst = _VstSlot()
            self._loaded_vst_path = ""
            return

        # Loaded or failed, a path is tried once: settings change many times a second while a slider
        # moves. A failed plugin stays bypassed until its path changes, it is disabled or reloaded.
        if self._loaded_vst_path == vst_path:
            return

        self._loaded_vst_path = vst_path
        self._vst = _VstSlot()
        try:
            resolved = _resolve_vst_path(vst_path)
        except ValueError as e:
            logger.error("Rejected VST3 path %r: %s", vst_path, e)
            self._vst = _VstSlot(failed=True)
            return

        logger.info("Loading VST3 plugin: %s", resolved)
        try:
            if VST3Plugin is None:
                raise ImportError("pedalboard is not installed or VST3Plugin could not be imported.")
            self._vst = _VstSlot(_plugin_thread.run(VST3Plugin, resolved))
            logger.info("Loaded VST3 plugin: %s", self.vst_plugin.name)
        except Exception as e:
            logger.error("Error loading VST3 plugin %s: %s", vst_path, e)
            self._vst = _VstSlot(failed=True)

    def _forget_vst_audio(self):
        """Clear the echo of the last session. Not worth closing the editor or failing the start for."""
        if self.vst_plugin is None or _plugin_thread.editor_open:
            return
        try:
            _plugin_thread.run(self.vst_plugin.reset)
        except Exception as e:
            logger.warning("Could not reset the VST3 plugin: %s", e)

    def reload_vst(self):
        """Try the configured plugin again, even if it failed before."""
        with self._lifecycle_lock:
            self._loaded_vst_path = ""
            self._sync_vst(self._snapshot())

    def show_vst_editor(self):
        plugin = self.vst_plugin
        if plugin is None:
            raise RuntimeError("No VST3 plugin loaded")
        _plugin_thread.show_editor(plugin)

    def get_devices(self):
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        input_devs = []
        output_devs = []

        for idx, dev in enumerate(devices):
            api_name = hostapis[dev["hostapi"]]["name"]
            dev_info = {
                "id": idx,
                "name": f"{dev['name']} [{api_name}]",
                "raw_name": dev["name"],
                "hostapi": api_name,
                "max_input_channels": dev["max_input_channels"],
                "max_output_channels": dev["max_output_channels"],
                "default_samplerate": dev["default_samplerate"]
            }
            if dev["max_input_channels"] > 0:
                input_devs.append(dev_info)
            if dev["max_output_channels"] > 0:
                output_devs.append(dev_info)

        return {"inputs": input_devs, "outputs": output_devs}

    def _input_callback(self, indata, frames, time_info, status):
        if status:
            logger.warning("Input stream status: %s", status)
        self._input_ring.write(indata[:, 0])
        self._frame_ready.set()

    def _output_callback(self, outdata, frames, time_info, status):
        if status:
            logger.warning("Output stream status: %s", status)
        self._out_scratch = self._fill_outdata(outdata, self._output_ring, self._out_scratch)

    def _monitor_callback(self, outdata, frames, time_info, status):
        if status:
            logger.warning("Monitor stream status: %s", status)
        self._mon_scratch = self._fill_outdata(outdata, self._monitor_ring, self._mon_scratch)

    @staticmethod
    def _fill_outdata(outdata, ring, scratch):
        frames = outdata.shape[0]
        if scratch.shape[0] < frames:
            scratch = np.zeros(frames, dtype=np.float32)
        data = scratch[:frames]
        ring.read_into(data)
        outdata[:] = data[:, np.newaxis]
        return scratch

    @staticmethod
    def _stream_blocksize(cfg):
        value = cfg.get("buffer_size", "auto")
        if value == "auto":
            return 0
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def start(self):
        _init_com()
        with self._lifecycle_lock:
            if self.running.is_set():
                return True
            stuck = self._stuck_thread
            if stuck is not None:
                # It still uses this object's filters and buffers, which a new session would replace.
                stuck.join(timeout=1.0)
                if stuck.is_alive():
                    logger.error("Cannot start: the previous processing thread is still busy (VST3 plugin or HQ AI).")
                    return False
                self._stuck_thread = None
            try:
                ok = self._start_locked()
            except Exception:
                logger.exception("Failed to start audio pipeline.")
                ok = False
            if not ok:
                self.stop()
            return ok

    def _start_locked(self):
        cfg = self._snapshot()
        if self.deep_filter is None:
            self._init_deep_filter()  # it failed in the last session
        input_idx = self._find_device_idx(cfg["input_device"], is_input=True)
        output_idx = self._find_device_idx(cfg["output_device"], is_input=False)
        monitor_idx = self._find_monitor_idx(cfg["monitor_device"]) if cfg["monitor_enabled"] else None

        sr = self._negotiate_sample_rate(input_idx, output_idx, monitor_idx, cfg["monitor_enabled"])
        self._configure(sr)
        self._sync_vst(cfg)
        self._dsp_error_logged = False

        self._frame_ready.clear()
        self._session = object()
        self.running.set()
        self.processor_thread = threading.Thread(
            target=self._processing_loop, args=(self._session,), name="hushcore-dsp", daemon=True
        )
        self.processor_thread.start()

        blocksize = self._stream_blocksize(cfg)
        try:
            self.input_stream = sd.InputStream(
                device=input_idx, samplerate=self.sr, channels=1,
                blocksize=blocksize, callback=self._input_callback
            )
            self.input_stream.start()
            logger.info("Started input stream on device %s (blocksize=%s)", input_idx, blocksize)
        except Exception as e:
            logger.error("Failed to start input stream on device %s: %s", input_idx, e)
            return False

        try:
            self.output_stream = sd.OutputStream(
                device=output_idx, samplerate=self.sr, channels=2,
                blocksize=blocksize, callback=self._output_callback
            )
            self.output_stream.start()
            logger.info("Started output stream on device %s", output_idx)
        except Exception as e:
            logger.error("Failed to start output stream on device %s: %s", output_idx, e)
            return False

        if cfg["monitor_enabled"] and monitor_idx is not None:
            self.start_monitoring(cfg["monitor_device"])

        return True

    def start_monitoring(self, device_name):
        _init_com()
        with self._lifecycle_lock:
            self.stop_monitoring()
            if not self.running.is_set():
                return  # start() opens the monitor together with the other streams
            monitor_idx = self._find_monitor_idx(device_name)
            if monitor_idx is None:
                logger.warning("No monitor output available; choose headphones or speakers as the monitor device.")
                return

            blocksize = self._stream_blocksize(self._snapshot())
            self._monitor_ring.clear()
            try:
                stream = sd.OutputStream(
                    device=monitor_idx, samplerate=self.sr, channels=2,
                    blocksize=blocksize, callback=self._monitor_callback
                )
                stream.start()
            except Exception as e:
                logger.error("Failed to start monitoring: %s", e)
                return
            self.monitor_stream = stream
            logger.info("Started monitoring stream on device %s", monitor_idx)

    def stop_monitoring(self):
        with self._lifecycle_lock:
            stream, self.monitor_stream = self.monitor_stream, None
            if stream is not None:
                self._close_stream(stream)
                logger.info("Stopped monitoring stream.")

    @staticmethod
    def _close_stream(stream):
        if stream is None:
            return
        try:
            stream.stop()
        except Exception:
            logger.debug("Stream stop failed", exc_info=True)
        try:
            stream.close()
        except Exception:
            logger.debug("Stream close failed", exc_info=True)

    def stop(self):
        _init_com()
        with self._lifecycle_lock:
            was_running = self.running.is_set()
            self.running.clear()
            self._session = None
            self._frame_ready.set()

            input_stream, self.input_stream = self.input_stream, None
            output_stream, self.output_stream = self.output_stream, None
            self._close_stream(input_stream)
            self._close_stream(output_stream)
            self.stop_monitoring()

            thread, self.processor_thread = self.processor_thread, None
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.0)
                deep_filter = self.deep_filter
                if thread.is_alive() and deep_filter is not None:
                    deep_filter.kill()  # in case the thread waits for it
                    thread.join(timeout=1.0)
                if thread.is_alive():
                    logger.warning("Processing thread did not exit in time.")
                    self._stuck_thread = thread

            # The last levels would otherwise stay on the dashboard as if audio were still flowing.
            self._reset_meters()
            if was_running:
                logger.info("Audio pipeline stopped.")

    def _find_monitor_idx(self, device_name):
        """Monitor output, never HushCore Sink: apps would receive the processed voice twice."""
        devices = sd.query_devices()
        if device_name:
            idx = self._find_device_idx(device_name, is_input=False)
        else:
            idx = _usable_default_idx(devices, is_input=False)
        if idx is None or not 0 <= idx < len(devices) or virtual_device.is_sink(devices[idx]["name"]):
            return None
        return idx

    def _find_device_idx(self, device_name, is_input=True):
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()

        if device_name:
            # 1. Match full name with Host API suffix
            for idx, dev in enumerate(devices):
                api_name = hostapis[dev["hostapi"]]["name"]
                full_name = f"{dev['name']} [{api_name}]"
                if full_name == device_name:
                    if is_input and dev["max_input_channels"] > 0:
                        return idx
                    if not is_input and dev["max_output_channels"] > 0:
                        return idx

            # 2. Substring match
            for idx, dev in enumerate(devices):
                if device_name.lower() in dev["name"].lower():
                    if is_input and dev["max_input_channels"] > 0:
                        return idx
                    if not is_input and dev["max_output_channels"] > 0:
                        return idx
        else:
            idx = _auto_device_idx(devices, is_input)
            if idx is not None:
                return idx

        # 3. Fallback: Find the default WASAPI device
        for idx, dev in enumerate(devices):
            api_name = hostapis[dev["hostapi"]]["name"]
            if "wasapi" in api_name.lower():
                if is_input and dev["max_input_channels"] > 0 and not virtual_device.is_microphone(dev["name"]):
                    return idx
                if not is_input and dev["max_output_channels"] > 0:
                    return idx

        # 4. Final Fallback
        default = sd.default.device[0] if is_input else sd.default.device[1]
        if is_input and default is not None and 0 <= default < len(devices) and virtual_device.is_microphone(devices[default]["name"]):
            raise RuntimeError("No input device other than HushCore Microphone is available")
        return default

    def _negotiate_sample_rate(self, input_idx, output_idx, monitor_idx, monitor_enabled):
        rates_to_try = [48000, 44100]

        devs = sd.query_devices()
        fallback_rates = []
        for idx in [input_idx, output_idx, monitor_idx]:
            if idx is not None and 0 <= idx < len(devs):
                rate = int(devs[idx]["default_samplerate"])
                if rate not in rates_to_try and rate not in fallback_rates:
                    fallback_rates.append(rate)
        rates_to_try.extend(fallback_rates)

        for rate in rates_to_try:
            try:
                # check_*_settings asks PortAudio whether the device accepts this rate
                sd.check_input_settings(device=input_idx, samplerate=rate, channels=1)
                sd.check_output_settings(device=output_idx, samplerate=rate, channels=2)
                if monitor_enabled and monitor_idx is not None:
                    sd.check_output_settings(device=monitor_idx, samplerate=rate, channels=2)

                logger.info("Sample rate negotiated: %d Hz", rate)
                return rate
            except Exception:
                continue

        if input_idx is not None and 0 <= input_idx < len(devs):
            return int(devs[input_idx]["default_samplerate"])
        return 48000

    def _processing_loop(self, session):
        if sys.platform == "win32" and not _enter_pro_audio():
            logger.warning("Windows refused the audio thread its priority; busy programs may cause dropouts.")
        logger.info("Audio processing thread started.")
        block = self.block_size
        in_ring = self._input_ring
        out_ring = self._output_ring
        mon_ring = self._monitor_ring

        while self.running.is_set() and self._session is session:
            self._frame_ready.wait(0.1)
            # Clear before draining: a write that lands after the drain re-sets the event.
            self._frame_ready.clear()

            while in_ring.available >= block and self._session is session:
                frame = in_ring.read(block)
                cfg = self._snapshot()

                start = time.perf_counter()
                try:
                    out = self._process_frame(frame, cfg)
                except Exception:
                    if not self._dsp_error_logged:
                        logger.exception("DSP frame failed; passing audio through with gain only.")
                        self._dsp_error_logged = True
                    out = self._gain_only(frame, cfg)
                self._record_cpu(time.perf_counter() - start)

                out_ring.write(out)
                if cfg["monitor_enabled"] and self.monitor_stream is not None:
                    mon_ring.write(out)

        logger.info("Audio processing thread finished.")

    def _user_gain(self, x, key, cfg):
        gain = float(cfg[key])
        start = self._user_gains.get(key, gain)
        self._user_gains[key] = gain
        return _ramp(x, start, gain)

    @staticmethod
    def _gain_only(frame, cfg):
        # A gain of zero is how a user mutes, so it must hold even when the DSP chain fails.
        gain = float(cfg["input_gain"]) * float(cfg["output_gain"])
        return np.clip(np.nan_to_num(frame * gain), -1.0, 1.0).astype(np.float32)

    def _record_cpu(self, elapsed):
        load = 100.0 * elapsed / (self.block_size / self.sr)
        self._cpu_load += self.CPU_SMOOTHING * (load - self._cpu_load)

    def _process_frame(self, frame, cfg=None):
        if cfg is None:
            cfg = self._snapshot()
        self._apply_dsp_params(cfg)
        # One NaN would stay in the memory of every later stage. The native engine does the same.
        frame = np.where(np.isfinite(frame), np.clip(frame, -self.INPUT_LIMIT, self.INPUT_LIMIT), 0.0).astype(np.float32)
        self.input_rms = _rms_db(frame)

        x = self._user_gain(frame, "input_gain", cfg)
        # The gate measures the level before noise suppression but acts after it. Gated silence would
        # reset the suppressor's noise estimate, leaving it without effect for 1.5 s of every phrase.
        if cfg["gate_enabled"]:
            self.gate.update(x, float(cfg["gate_threshold_db"]), float(cfg["gate_release_ms"]))
        else:
            self.gate.bypass()
        self.gate_state = self.gate.is_open

        x = self._run_noise_suppression(x, cfg)
        self.gate.lead_frames = self.deep_filter.latency_frames if self._ns_path == "high" else 0
        x = self.gate.apply(x)

        # De-esser runs early so sibilance is softened before EQ and compression see it
        if cfg["deesser_enabled"]:
            x = self.deesser.process(x)
        if cfg["eq_enabled"]:
            x = self.eq.process(x)
        if cfg["compressor_enabled"]:
            x = self.compressor.process(x)
        else:
            x = self.compressor.bypass(x)
        # Exciter runs late so its harmonics are not reshaped by the compressor
        if cfg["exciter_enabled"]:
            x = self.exciter.process(x)
        x = self._run_vst(x, cfg)

        lim_threshold = 10.0 ** (float(cfg["limiter_threshold_db"]) / 20.0)
        x = self.limiter.process(x, lim_threshold)
        x = self._user_gain(x, "output_gain", cfg)

        self._update_clip_hold(x)
        x = np.clip(x, -1.0, 1.0).astype(np.float32, copy=False)
        self.output_rms = _rms_db(x)
        self._update_fft(x)
        return x

    def _run_noise_suppression(self, x, cfg):
        # DeepFilterNet is only valid at 48 kHz; other rates use the eco DSP.
        path = cfg["ns_mode"] if cfg["ns_mode"] in ("high", "eco") else "off"
        if path == "high" and not (self.df_available and self.sr == 48000):
            path = "eco"
        if self._ns_path is None:
            self._ns_path = path
            if path == "high":
                self.deep_filter.reset()
        elif path == self._ns_path:
            self._ns_next = None
        elif path != self._ns_next:
            # The new path runs unheard until its first audio comes out, then both are cross-faded.
            self._ns_next = path
            self._ns_wait = {"off": 0, "eco": 1}.get(path)
            if path == "high":
                self.deep_filter.reset()
                self._ns_wait = self.deep_filter.latency_frames

        try:
            y = self._suppress(self._ns_path, x, cfg)
            if self._ns_next is None:
                return y
            new = self._suppress(self._ns_next, x, cfg)
        except Exception:
            # Only HQ AI raises. Dropping it also tells the dashboard that Eco DSP is running.
            logger.exception("HQ AI failed; using Eco DSP until the engine is started again.")
            self.deep_filter = None
            self._ns_path, self._ns_next = "eco", None
            return self._suppress("eco", x, cfg)
        if self._ns_wait > 0:
            self._ns_wait -= 1
            return y
        self._ns_path, self._ns_next = self._ns_next, None
        fade = np.arange(1, x.size + 1, dtype=np.float32) / x.size
        return y + fade * (new - y)

    def _suppress(self, path, x, cfg):
        if path == "off":
            return x
        if path == "eco":
            return self._eco_suppress(x, float(cfg["ns_eco_strength"]))
        return self.deep_filter.process(x, min(max(float(cfg["ns_high_strength"]), 0.0), 1.0))

    def _eco_suppress(self, x, strength):
        hop = self.eco_ns.hop_size
        pending = np.concatenate((self._eco_in, x))
        whole = len(pending) // hop * hop
        clean = [self.eco_ns.process(pending[i:i + hop], strength=strength) for i in range(0, whole, hop)]
        self._eco_in = pending[whole:]
        ready = np.concatenate((self._eco_out, *clean))
        n = x.shape[0]
        self._eco_out = ready[n:]
        return ready[:n]

    def _run_vst(self, x, cfg):
        vst = self._vst
        if not cfg["vst_enabled"] or vst.plugin is None or vst.failed:
            return x
        try:
            try:
                y = self._call_vst(vst, x)
            except ValueError:
                if vst.channels == 2:
                    raise
                vst.channels = 2  # many plugins do not take mono
                y = self._call_vst(vst, x)
            if not np.isfinite(y).all():
                raise ArithmeticError("the plugin returned values that are not numbers")
            # A plugin with latency returns less until it has filled its own buffer.
            return np.concatenate((np.zeros(x.size - y.size, dtype=np.float32), y))
        except Exception:
            # Bypass until the settings change; the audio loop must not die on a plugin fault.
            vst.failed = True
            logger.exception("VST3 plugin failed; bypassing it until settings change.")
            return x

    def _call_vst(self, vst, x):
        # reset=False: by default pedalboard clears the plugin before every call, which cuts off
        # echoes and makes compressors start over each frame.
        y = vst.plugin.process(np.tile(x, (vst.channels, 1)), self.sr, reset=False)
        return np.mean(y, axis=0, dtype=np.float32)

    def _update_clip_hold(self, x):
        peak = float(np.max(np.abs(x))) if x.size else 0.0
        if peak >= self.CLIP_LEVEL:
            self._clip_hold = self._clip_hold_frames
        elif self._clip_hold > 0:
            self._clip_hold -= 1

    def _update_fft(self, x):
        spec = np.abs(np.fft.rfft(x * self._fft_window))[:self.FFT_BINS] * self._fft_scale
        spec_norm = np.clip(20.0 * np.log10(spec + 1e-5) + 60.0, 0.0, 60.0) / 60.0
        self.fft_data = [float(v) for v in spec_norm]

    def _latency_ms(self):
        frame_ms = 1000.0 * self.block_size / self.sr
        stream_s = 0.0
        for stream in (self.input_stream, self.output_stream):
            if stream is None:
                continue
            try:
                lat = stream.latency
            except Exception:
                continue
            if isinstance(lat, (tuple, list)):
                stream_s += sum(float(v) for v in lat)
            else:
                stream_s += float(lat)
        deep_filter = self.deep_filter if self._ns_path == "high" else None
        model_s = 0.0 if deep_filter is None else deep_filter.latency_samples / self.sr
        vst = self._vst
        plugin = None if vst.failed else vst.plugin
        plugin_s = getattr(plugin, "reported_latency_samples", 0) / self.sr
        return frame_ms + 1000.0 * (stream_s + model_s + plugin_s)

    def get_status(self):
        return {
            "input_rms": float(self.input_rms),
            "output_rms": float(self.output_rms),
            "gate_state": bool(self.gate_state),
            "fft_data": [float(v) for v in self.fft_data],
            "is_running": bool(self.running.is_set()),
            "df_available": bool(self.df_available),
            "vst_loaded": bool(self.vst_plugin is not None and not self.vst_failed),
            "vst_failed": bool(self.vst_failed),
            "sample_rate": int(self.sr),
            "latency_ms": float(self._latency_ms()),
            "cpu_load": float(min(max(self._cpu_load, 0.0), 100.0)),
            "clipping": bool(self._clip_hold > 0),
        }
