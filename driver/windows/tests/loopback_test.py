"""Plays two tones into HushCore Sink, records HushCore Microphone and checks what arrives.

Needs Windows with the driver installed, and the packages sounddevice and numpy. It never opens any other device.
Exit status: 0 all checks passed, 1 a check failed, 2 the endpoints are missing. Windows must let programs use the
microphone: when it refuses, it also plays a sound, which would arrive here.

Windows plays and records with about 20 ms of audio in hand. When the machine stands still for longer than that lasts,
which virtual machines do now and then, audio is lost with any driver. This program's own sleep is then late as well. So
a recording that slipped only at such moments says nothing about the driver and is made again, up to ATTEMPTS times. A
slip without a standstill fails at once.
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
BLOCK = RATE // 100
STANDSTILL_MS = 10.0  # the sleep of 2 ms normally takes up to 4, rarely 6
ATTEMPTS = 3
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


class Calls:
    """When something ran, to find the longest wait between two runs."""

    def __init__(self):
        self.times = []

    def add(self):
        self.times.append(time.perf_counter())

    def longest(self, start, end):
        """The longest wait in ms that ended between start and end."""
        times = np.array(self.times)
        waits = np.diff(times)[(times[1:] >= start) & (times[1:] <= end)]
        return waits.max(initial=0) * 1000


class Player:
    """Continuous tones, so that every jump in the recording comes from the way there."""

    def __init__(self, device, extra=None):
        self.frame, self.flags, self.calls = 0, 0, Calls()
        self.stream = sd.OutputStream(device=device, samplerate=RATE, channels=2, dtype="float32",
                                      extra_settings=extra, callback=self.fill)

    def fill(self, out, frames, _time, status):
        self.calls.add()
        self.flags += bool(status)
        t = (self.frame + np.arange(frames)) / RATE
        for channel, tone in enumerate(TONES):
            out[:, channel] = AMPLITUDE * np.sin(2 * np.pi * tone * t)
        self.frame += frames


class Recording:
    def __init__(self, device, seconds, extra=None):
        self.blocks, self.flags, self.calls, self.sleeps = [], 0, Calls(), Calls()
        with sd.InputStream(device=device, samplerate=RATE, channels=2, dtype="float32", extra_settings=extra,
                            callback=self.take):
            self.start = time.perf_counter()
            while time.perf_counter() < self.start + seconds:
                self.sleeps.add()
                time.sleep(0.002)
            self.sleeps.add()
        self.sound = np.concatenate(self.blocks) if self.blocks else np.zeros((0, 2), "float32")

    def take(self, data, _frames, _time, status):
        self.calls.add()
        self.flags += bool(status)
        self.blocks.append(data.copy())

    def arrived(self, frame):
        """Seconds from the start until this frame reached the program."""
        block = np.searchsorted(np.cumsum([len(b) for b in self.blocks]), frame, side="right")
        return self.calls.times[block] - self.start


def phases(signal, tone):
    """Phase against a steady tone, for every block of 10 ms."""
    blocks = signal[: len(signal) // BLOCK * BLOCK].reshape(-1, BLOCK)
    carrier = np.exp(-2j * np.pi * tone * np.arange(blocks.size) / RATE).reshape(blocks.shape)
    return np.angle((blocks * carrier * np.hanning(BLOCK)).sum(axis=1))


def jumps(signal, tone):
    """Which blocks are followed by one with a different phase."""
    step = np.abs(np.angle(np.exp(1j * np.diff(phases(signal, tone)))))
    return np.flatnonzero(step > 0.02)


def slips(heard):
    """First frame and shift in ms of every place where the tones moved. Above 0: audio was added, below 0: it is missing.

    Both tones repeat together every 25 ms, so a shift is only known up to a multiple of that.
    """
    phase = np.array([phases(heard[:, channel].astype(float), tone) for channel, tone in enumerate(TONES)])
    moved = np.unique(np.concatenate([jumps(heard[:, channel].astype(float), tone) for channel, tone in enumerate(TONES)]))
    shifts = np.arange(-RATE // 80, RATE // 80)
    expected = np.exp(-2j * np.pi * np.outer(TONES, shifts) / RATE)
    found = []
    for run in np.split(moved, np.flatnonzero(np.diff(moved) > 1) + 1) if len(moved) else []:
        change = np.exp(1j * (phase[:, run[-1] + 1] - phase[:, run[0]]))
        shift = shifts[np.abs(expected - change[:, None]).sum(axis=0).argmin()]
        found.append(((run[0] + 1) * BLOCK, shift * 1000 / RATE))
    return found


def check_tones(label, sink, microphone, seconds, play=None, listen=None):
    for attempt in range(1, ATTEMPTS + 1):
        results, stood_still = measure(sink, microphone, seconds, play, listen)
        if all(ok for _, ok, _ in results) or not stood_still or attempt == ATTEMPTS:
            break
        print(f"       {label}: attempt {attempt} does not count, because the machine stood still at every slip", flush=True)
    for name, ok, detail in results:
        check(f"{label}{name}", ok, detail)


def measure(sink, microphone, seconds, play, listen):
    """The checks as (name, passed, detail), and whether there were slips and the machine stood still at each."""
    player = Player(sink, play)
    with player.stream:
        time.sleep(1.0)
        recording = Recording(microphone, seconds, listen)
    skipped = RATE // 2  # the start of the recording
    heard = recording.sound[skipped:]
    if not len(heard):
        return [("", False, "no frames arrived")], False
    results = []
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
        results += [
            (f", {side}: {tone:.0f} Hz at the level played", abs(peak - tone) < 1 and abs(level - AMPLITUDE) < 0.01,
             f"{peak:.2f} Hz, amplitude {level:.4f}"),
            (f", {side}: nothing else", noise < -60, f"{noise:.1f} dB below the tone"),
            (f", {side}: no gap", (n := len(jumps(signal, tone))) == 0, f"{n} jumps in {len(signal) / RATE:.1f} s"),
        ]
    print(f"       stream warnings from Windows: playing {player.flags}, recording {recording.flags}", flush=True)

    def waits(start, end):
        start, end = recording.start + start, recording.start + end
        return [calls.longest(start, end) for calls in (player.calls, recording.calls, recording.sleeps)]

    def describe(found):
        return "playing {:.1f} ms, recording {:.1f} ms, sleep of 2 ms {:.1f} ms".format(*found)

    print(f"       longest waits: {describe(waits(0, seconds))}", flush=True)
    found, around = slips(heard), []
    for frame, shift in found:
        at = recording.arrived(skipped + frame)
        # What was played needs time to get here, and after a standstill the sleep may end last.
        around.append(waits(at - 0.2, at + 0.05))
        if len(around) <= 10:
            print(f"       slip at {at:.3f} s: {shift:+.2f} ms, or 25 ms more or less; longest waits around it: "
                  f"{describe(around[-1])}", flush=True)
    if found:
        silent = ~heard.any(axis=1)  # a single one is just both tones passing zero
        print(f"       {len(found)} slips, {int((silent[1:] & silent[:-1]).sum())} frames of silence", flush=True)
    return results, bool(found) and all(sleep > STANDSTILL_MS for _, _, sleep in around)


def main():
    sink, microphone = find("HushCore Sink", "output"), find("HushCore Microphone", "input")
    print(sd.query_devices(), flush=True)
    if sink is None or microphone is None:
        print("HushCore Sink or HushCore Microphone is missing", file=sys.stderr)
        return 2

    quiet = Recording(microphone, 2.0).sound
    check("nothing playing: silence arrives", len(quiet) > RATE and not quiet.any(), f"{len(quiet)} frames, peak {np.abs(quiet).max(initial=0):.6f}")
    check_tones("shared mode", sink, microphone, SECONDS)

    check_tones("played in exclusive mode", sink, microphone, 3.0, play=sd.WasapiSettings(exclusive=True))

    start, silent = time.monotonic(), 0
    for _ in range(REOPENS):
        with Player(sink).stream:
            heard = Recording(microphone, 0.15).sound
        silent += not heard.any()
    check(f"opened and closed {REOPENS} times", silent == 0, f"{time.monotonic() - start:.1f} s, {silent} without sound")
    check_tones("after reopening", sink, microphone, 3.0)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
