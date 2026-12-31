"""HQ AI for the Python engine, computed by the native engine.

The network (DeepFilterNet 3) lives in the native engine. The Python engine runs only when a VST3 plugin is
on or the native engine cannot start, and then borrows the network from a second process,
`hushcore-engine denoise`. engine/src/denoise.rs describes the messages.
"""
import subprocess
import threading

import numpy as np

FRAME = 480
_FIRST_REPLY_TIMEOUT_S = 10.0


class HqAiProcess:
    """Suppresses noise in 10 ms frames at 48 kHz. Raises OSError when the process is gone."""

    latency_frames = 3
    latency_samples = latency_frames * FRAME

    def __init__(self, command):
        self._request = np.zeros(2 + FRAME, dtype="<f4")
        self._reply = np.zeros(FRAME, dtype="<f4")
        self._forget = False
        self._process = subprocess.Popen(
            [*command, "denoise"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            # Ctrl+C in the terminal is for the backend. This process ends when the pipe closes.
            start_new_session=True)
        # An engine from before HQ AI exits at once. The timer is for one that does something else.
        watchdog = threading.Timer(_FIRST_REPLY_TIMEOUT_S, self._process.kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            self.process(np.zeros(FRAME, dtype=np.float32), 0.0)
        finally:
            watchdog.cancel()
        self.reset()

    def reset(self):
        """Forget the audio so far."""
        self._forget = True

    def process(self, frame, strength):
        """Return `frame` without noise, `latency_samples` late. Strength 0 changes nothing, 1 is the full effect."""
        self._request[0] = self._forget
        self._request[1] = strength
        self._request[2:] = frame
        self._forget = False
        try:
            left = memoryview(self._request).cast("B")
            while left:
                left = left[self._process.stdin.write(left):]
            left = memoryview(self._reply).cast("B")
            while left:
                size = self._process.stdout.readinto(left)
                if not size:
                    raise BrokenPipeError("the HQ AI process ended")
                left = left[size:]
        except (OSError, ValueError):
            self.close()
            raise
        return self._reply.astype(np.float32)

    def kill(self):
        """End the process from any thread. A `process` that waits for it raises."""
        self._process.kill()

    def close(self):
        self._process.kill()
        self._process.wait()
        self._process.stdin.close()
        self._process.stdout.close()
