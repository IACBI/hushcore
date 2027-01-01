"""Plays two tones into HushCore Sink, records HushCore Microphone and checks what arrives.

Needs Windows with the driver installed, and the packages sounddevice and numpy. It never opens any other device.
Exit status: 0 all checks passed, 1 a check failed, 2 the endpoints are missing. Windows must let programs use the
microphone: when it refuses, it also plays a sound, which would arrive here.
"""
import sys
import time

import numpy as np
import sounddevice as sd

RATE = 48_000
TONES = (440.0, 1000.0)  # left, right: swapped or mixed channels show up
AMPLITUDE = 0.25
SECONDS = 10.0
REOPENS = 40
failures = []


def check(name, ok, detail):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)
    if not ok:
        failures.append(name)


def find(name, kind):
    wasapi = next(i for i, api in enumerate(sd.query_hostapis()) if "WASAPI" in api["name"])
    for index, device in enumerate(sd.query_devices()):
        if device["hostapi"] == wasapi and device[f"max_{kind}_channels"] > 0 and name in device["name"]:
            return index
    return None


class Player:
    """Continuous tones, so that every jump in the recording comes from the way there."""

    def __init__(self, device, extra=None):
        self.frame, self.flags = 0, 0
        self.stream = sd.OutputStream(device=device, samplerate=RATE, channels=2, dtype="float32",
                                      extra_settings=extra, callback=self.fill)

    def fill(self, out, frames, _time, status):
        self.flags += bool(status)
        t = (self.frame + np.arange(frames)) / RATE
        for channel, tone in enumerate(TONES):
            out[:, channel] = AMPLITUDE * np.sin(2 * np.pi * tone * t)
        self.frame += frames


def record(device, seconds, extra=None):
    blocks, flags = [], []
    with sd.InputStream(device=device, samplerate=RATE, channels=2, dtype="float32", extra_settings=extra,
                        callback=lambda data, _n, _t, status: (blocks.append(data.copy()), status and flags.append(status))):
        time.sleep(seconds)
    return (np.concatenate(blocks) if blocks else np.zeros((0, 2), "float32")), len(flags)


def jumps(signal, tone):
    """Blocks of 10 ms whose phase against a steady tone differs from the block before."""
    size = RATE // 100
    blocks = signal[: len(signal) // size * size].reshape(-1, size)
    carrier = np.exp(-2j * np.pi * tone * np.arange(blocks.size) / RATE).reshape(blocks.shape)
    phase = np.angle((blocks * carrier * np.hanning(size)).sum(axis=1))
    step = np.abs(np.angle(np.exp(1j * np.diff(phase))))
    return int((step > 0.02).sum())


def check_tones(label, sink, microphone, seconds, play=None, listen=None):
    player = Player(sink, play)
    with player.stream:
        time.sleep(1.0)
        heard, flags = record(microphone, seconds, listen)
    heard = heard[RATE // 2:]  # the start of the recording
    if not len(heard):
        check(label, False, "no frames arrived")
        return
    for channel, tone in enumerate(TONES):
        signal = heard[:, channel].astype(float)
        spectrum = np.abs(np.fft.rfft(signal * np.hanning(len(signal))))
        peak = np.fft.rfftfreq(len(signal), 1 / RATE)[spectrum.argmax()]
        t = np.arange(len(signal)) / RATE
        basis = np.column_stack([np.sin(2 * np.pi * tone * t), np.cos(2 * np.pi * tone * t)])
        fit = np.linalg.lstsq(basis, signal, rcond=None)[0]
        rest = np.sqrt(np.mean((signal - basis @ fit) ** 2)) + 1e-12
        level, noise = np.hypot(*fit), 20 * np.log10(rest / (AMPLITUDE / np.sqrt(2)))
        side = ("left", "right")[channel]
        check(f"{label}, {side}: {tone:.0f} Hz at the level played", abs(peak - tone) < 1 and abs(level - AMPLITUDE) < 0.01,
              f"{peak:.2f} Hz, amplitude {level:.4f}")
        check(f"{label}, {side}: nothing else", noise < -60, f"{noise:.1f} dB below the tone")
        check(f"{label}, {side}: no gap", (n := jumps(signal, tone)) == 0, f"{n} jumps in {len(signal) / RATE:.1f} s")
    print(f"       stream warnings from Windows: playing {player.flags}, recording {flags}", flush=True)


def main():
    sink, microphone = find("HushCore Sink", "output"), find("HushCore Microphone", "input")
    print(sd.query_devices(), flush=True)
    if sink is None or microphone is None:
        print("HushCore Sink or HushCore Microphone is missing", file=sys.stderr)
        return 2

    quiet, _ = record(microphone, 2.0)
    check("nothing playing: silence arrives", len(quiet) > RATE and not quiet.any(), f"{len(quiet)} frames, peak {np.abs(quiet).max(initial=0):.6f}")
    check_tones("shared mode", sink, microphone, SECONDS)

    check_tones("played in exclusive mode", sink, microphone, 3.0, play=sd.WasapiSettings(exclusive=True))

    start, silent = time.monotonic(), 0
    for _ in range(REOPENS):
        with Player(sink).stream:
            heard, _ = record(microphone, 0.15)
        silent += not heard.any()
    check(f"opened and closed {REOPENS} times", silent == 0, f"{time.monotonic() - start:.1f} s, {silent} without sound")
    check_tones("after reopening", sink, microphone, 3.0)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
