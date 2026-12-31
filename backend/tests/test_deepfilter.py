"""HQ AI with the real network. Skipped unless backend/requirements-ai.txt is installed."""
import os
import sys

import numpy as np
import pytest

pytest.importorskip("torch")
pytest.importorskip("libdf")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from deepfilter import SAMPLE_RATE, DeepFilterStream  # noqa: E402


@pytest.fixture(scope="module")
def stream():
    return DeepFilterStream()


def _voice_and_noise(seconds=3.0):
    """A buzz with moving formants, in syllables, and white noise 10 dB below it."""
    rng = np.random.default_rng(3)
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    pitch = 2 * np.pi * np.cumsum(120 + 15 * np.sin(2 * np.pi * 0.7 * t)) / SAMPLE_RATE
    formant = 600 + 300 * np.sin(2 * np.pi * 1.1 * t)
    voice = sum(np.exp(-((k * 120 - formant) / 250) ** 2) * np.sin(k * pitch) for k in range(1, 25))
    voice *= np.clip(np.sin(2 * np.pi * 2.0 * t) * 3, 0, 1)
    voice *= 0.1 / np.sqrt(np.mean(voice ** 2))
    noise = rng.standard_normal(t.size)
    noise *= 0.1 * 10 ** (-10 / 20) / np.sqrt(np.mean(noise ** 2))
    return voice.astype(np.float32), noise.astype(np.float32)


def _run(stream, x, strength=1.0):
    stream.reset()
    n = stream.frame_size
    return np.concatenate([stream.process(x[i:i + n], strength) for i in range(0, len(x) - n + 1, n)])


def test_streaming_matches_the_whole_recording(stream):
    # A second model: DeepFilterStream changes its own to run frame by frame.
    import torch
    from df.enhance import enhance, init_df

    x = np.sum(_voice_and_noise(), axis=0)
    model, state, _ = init_df(log_level="ERROR", log_file=None)
    whole = enhance(model, state, torch.from_numpy(x)[None])[0].numpy()
    delay = stream.latency_samples
    late = _run(stream, x)[delay:]
    error = late - whole[:late.size]
    assert np.sqrt(np.mean(error ** 2)) < 1e-4 * np.sqrt(np.mean(whole ** 2))


def test_noise_in_pauses_is_removed(stream):
    voice, noise = _voice_and_noise()
    y = _run(stream, voice + noise)[stream.latency_samples:]
    pause = np.abs(voice[:y.size]) == 0.0
    pause[:SAMPLE_RATE] = False
    before, after = (np.sqrt(np.mean(v[:y.size][pause] ** 2)) for v in (noise, y))
    assert after < 0.1 * before


def test_zero_strength_is_the_delayed_input(stream):
    x = np.sum(_voice_and_noise(0.5), axis=0)
    y = _run(stream, x, strength=0.0)
    np.testing.assert_array_equal(y[stream.latency_samples:], x[:y.size - stream.latency_samples])


def test_changing_the_strength_does_not_click(stream):
    tone = 0.3 * np.sin(2 * np.pi * 230 * np.arange(480 * 40) / SAMPLE_RATE).astype(np.float32)
    stream.reset()
    out = np.concatenate([stream.process(tone[i * 480:(i + 1) * 480], float(i >= 20)) for i in range(40)])
    assert np.max(np.abs(np.diff(out[480 * 15:480 * 25]))) < 0.015


def test_audio_engine_loads_and_uses_it():
    pytest.importorskip("sounddevice")
    from audio_processor import AudioProcessor
    from config import DEFAULT_SETTINGS

    if not hasattr(AudioProcessor, "_process_frame"):
        pytest.skip("another test module has replaced audio_processor")
    processor = AudioProcessor({**DEFAULT_SETTINGS, "ns_mode": "high"})
    assert processor.df_available
    processor._process_frame(np.zeros(480, dtype=np.float32))
    assert processor.df_available and processor._ns_path == "high"
