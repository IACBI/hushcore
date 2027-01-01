"""HQ AI for the Python engine. The network itself is tested in engine/tests/hq_ai.rs."""
import importlib.util
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from config import DEFAULT_SETTINGS  # noqa: E402
from hq_ai import FRAME, HqAiProcess  # noqa: E402

# Loaded under its own name: test_api.py replaces sys.modules["audio_processor"] with a stub.
_spec = importlib.util.spec_from_file_location(
    "hq_ai_audio_processor", Path(__file__).resolve().parents[1] / "audio_processor.py")
ap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ap)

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
    # The python.exe of a venv only starts another process, which would survive it.
    env_site = "import sys; sys.path[:0] = " + repr([p for p in sys.path if "site-packages" in p]) + "\n"
    script.write_text(env_site + code)
    return [getattr(sys, "_base_executable", sys.executable), str(script)]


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


def test_the_python_engine_works_with_an_engine_without_hq_ai(tmp_path):
    processor = ap.AudioProcessor(dict(DEFAULT_SETTINGS), _fake(tmp_path, "import sys; sys.exit(1)"))
    assert processor.df_available is False


def test_a_new_start_brings_hq_ai_back(tmp_path, monkeypatch):
    processor = ap.AudioProcessor(dict(DEFAULT_SETTINGS), _fake(tmp_path, FAKE_ENGINE))
    processor.deep_filter.kill()
    processor._process_frame(np.zeros(FRAME, dtype=np.float32), {**DEFAULT_SETTINGS, "ns_mode": "high"})
    assert processor.df_available is False
    monkeypatch.setattr(processor, "_find_device_idx", lambda *a, **k: 1 / 0)  # no devices in this test
    assert processor.start() is False
    assert processor.df_available is True
    processor.deep_filter.close()


def test_stop_ends_a_hung_process(tmp_path):
    hangs = FAKE_ENGINE.replace("range(3)", "range(1)") + "import time\ntime.sleep(60)\n"
    processor = ap.AudioProcessor(dict(DEFAULT_SETTINGS), _fake(tmp_path, hangs))
    frame = np.zeros(FRAME, dtype=np.float32)
    processor.processor_thread = threading.Thread(
        target=processor._process_frame, args=(frame, {**DEFAULT_SETTINGS, "ns_mode": "high"}), daemon=True)
    processor.processor_thread.start()
    processor.stop()
    assert processor._stuck_thread is None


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
    processor = ap.AudioProcessor(dict(DEFAULT_SETTINGS), [str(ENGINE)])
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


VST3 = os.environ.get("HUSHCORE_TEST_VST3")


@pytest.mark.skipif(not VST3, reason="HUSHCORE_TEST_VST3 does not name a VST3 reverb")
def test_hq_ai_together_with_a_real_vst3_plugin():
    processor = ap.AudioProcessor({**DEFAULT_SETTINGS, "vst_enabled": True, "vst_path": VST3}, [str(ENGINE)])
    try:
        processor._sync_vst(processor._snapshot())
        assert processor.df_available and processor.vst_plugin is not None
        cfg = {**DEFAULT_SETTINGS, "ns_mode": "high", "gate_enabled": False, "vst_enabled": True, "vst_path": VST3}
        silence = np.zeros(FRAME, dtype=np.float32)

        rng = np.random.default_rng(1)
        out, seconds = [], []
        for frame in (0.05 * rng.standard_normal((400, FRAME))).astype(np.float32):
            began = time.perf_counter()
            out.append(processor._process_frame(frame, cfg))
            seconds.append(time.perf_counter() - began)
        assert np.sqrt(np.mean(np.square(out[200:]))) < 0.005, "steady noise must fall by more than 20 dB"
        assert np.median(seconds) < 0.5 * FRAME / 48000, "half of the time of a frame must stay free"

        # HQ AI would remove a click, so it is off here. The echo shows that the plugin keeps its memory.
        cfg["ns_mode"] = "off"
        for _ in range(300):
            processor._process_frame(silence, cfg)
        processor._process_frame(np.full(FRAME, 0.5, dtype=np.float32), cfg)
        echo = [np.abs(processor._process_frame(silence, cfg)).max() for _ in range(30)]
        assert max(echo[10:]) > 1e-4
        assert not processor._vst.failed and processor.df_available
    finally:
        processor.deep_filter.close()
