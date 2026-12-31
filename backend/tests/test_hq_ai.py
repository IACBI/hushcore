"""HQ AI for the Python engine. The network itself is tested in engine/tests/hq_ai.rs."""
import os
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from hq_ai import FRAME, HqAiProcess  # noqa: E402

ENGINE_DIR = Path(__file__).resolve().parents[2] / "engine"
ENGINE = ENGINE_DIR / "target" / "release" / ("hushcore-engine.exe" if sys.platform == "win32" else "hushcore-engine")

# Halves the samples, or answers a request to start over with ones. Ends after three frames.
FAKE_ENGINE = """
import sys
import numpy as np
for _ in range(3):
    request = np.frombuffer(sys.stdin.buffer.read(4 * 482), "<f4")
    reply = np.ones(480, "<f4") if request[0] else request[2:] * request[1]
    sys.stdout.buffer.write(reply.astype("<f4").tobytes())
    sys.stdout.buffer.flush()
"""


def _fake(tmp_path, code):
    script = tmp_path / "engine.py"
    script.write_text(code)
    return [sys.executable, str(script)]


def test_frames_strength_and_reset_reach_the_process(tmp_path):
    hq = HqAiProcess(_fake(tmp_path, FAKE_ENGINE))
    frame = np.linspace(-1, 1, FRAME, dtype=np.float32)
    np.testing.assert_array_equal(hq.process(frame, 0.5), np.ones(FRAME))
    y = hq.process(frame, 0.5)
    assert y.dtype == np.float32
    np.testing.assert_array_equal(y, frame / 2)
    with pytest.raises(OSError):
        hq.process(frame, 0.5)
    assert hq._process.poll() is not None


def test_an_engine_without_hq_ai_is_refused(tmp_path):
    with pytest.raises(OSError):
        HqAiProcess(_fake(tmp_path, "import sys; sys.exit('unknown subcommand')"))


def test_an_engine_that_never_answers_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr("hq_ai._FIRST_REPLY_TIMEOUT_S", 0.5)
    with pytest.raises(OSError):
        HqAiProcess(_fake(tmp_path, "import time; time.sleep(60)"))


@pytest.mark.skipif(not ENGINE.is_file(), reason="the native engine is not built")
def test_the_real_engine_matches_the_original_network():
    golden = ENGINE_DIR / "tests" / "golden"
    x = np.fromfile(golden / "hq_ai.input.f32", "<f4")
    expected = np.fromfile(golden / "hq_ai.expected.f32", "<f4")
    hq = HqAiProcess([str(ENGINE)])
    try:
        for _ in range(2):
            y = np.concatenate([hq.process(frame, 1.0) for frame in x.reshape(-1, FRAME)])
            late = hq.latency_samples
            np.testing.assert_allclose(y[late:], expected[:-late], atol=1e-5)
            hq.reset()
    finally:
        hq.close()


@pytest.mark.skipif(not ENGINE.is_file(), reason="the native engine is not built")
def test_the_python_engine_uses_it():
    from audio_processor import AudioProcessor
    from config import DEFAULT_SETTINGS

    processor = AudioProcessor(dict(DEFAULT_SETTINGS), [str(ENGINE)])
    try:
        assert processor.df_available
        cfg = {**DEFAULT_SETTINGS, "ns_mode": "high", "ns_high_strength": 1.0}
        rng = np.random.default_rng(1)
        frames = (0.05 * rng.standard_normal((150, FRAME))).astype(np.float32)
        out = np.concatenate([processor._run_noise_suppression(f, cfg) for f in frames])
        assert processor._ns_path == "high"
        assert np.sqrt(np.mean(out[-9600:] ** 2)) < 0.0025, "steady noise must fall by more than 26 dB"
    finally:
        processor.deep_filter.close()
