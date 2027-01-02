#!/usr/bin/env python3
"""Real ALSA drivers, unplugging and sleep. Runs inside the virtual machine of run.sh.

The tone is written to one end of the kernel's loopback card, and PipeWire opens the other end as a
microphone. The output is an emulated USB sound card.
"""
import argparse
import os
import subprocess
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "linux-docker", "container"))
import e2e  # noqa: E402
from e2e import check  # noqa: E402


def named(names, part, timeout=15):
    """The first device whose name contains `part`, once it is there."""
    end = time.monotonic() + timeout
    while True:
        found = [name for name in names() if part in name and "monitor" not in name]
        if found:
            return found[0]
        if time.monotonic() > end:
            raise e2e.Fail(f"no device with {part} in its name: {names()}")
        time.sleep(0.2)


def ask_host(what):
    if os.path.exists("host-done"):
        os.remove("host-done")
    print(f"HOST:{what}", flush=True)
    end = time.monotonic() + 20
    while not os.path.exists("host-done"):
        if time.monotonic() > end:
            raise e2e.Fail(f"the host did not {what}")
        time.sleep(0.05)


def play_tone():
    """The kernel stops the microphone end unless both ends use the same format and access. These are PipeWire's:
    32-bit, stereo, and the channels apart (-I, which takes one file for each)."""
    t = np.arange(e2e.RATE) / e2e.RATE  # a second holds whole periods of the tone
    second = (e2e.TONE_AMPLITUDE * np.sin(2 * np.pi * e2e.TONE_HZ * t) * (2**31 - 1)).astype("<i4").tobytes()
    with open("tone.raw", "wb") as file:
        file.write(second * 300)
    return subprocess.Popen(["aplay", "-q", "-D", "hw:CARD=Loopback,DEV=1", "-t", "raw", "-f", "S32_LE", "-r", str(e2e.RATE),
                             "-c", "2", "-B", "100000", "-I", "tone.raw", "tone.raw"])


class Engine(e2e.Engine):
    """Also prints what the engine says, except for the many status events."""

    def _read(self):
        class Tee:
            def __init__(self, lines):
                self.lines = lines

            def __iter__(self):
                for line in self.lines:
                    if '"status"' not in line:
                        print("engine:", line.strip()[:1000], flush=True)
                    yield line

        self.proc.stdout = Tee(self.proc.stdout)
        super()._read()


def stream(engine, command, label):
    engine.drain()
    engine.send(command)
    print(label, flush=True)
    engine.wait("started", 20)


def expect_sound(seconds, label, device="hushcore_mic"):
    samples = e2e.record_hushcore_mic(seconds, device)
    e2e.expect_tone(samples, label)
    e2e.expect_few_gaps(samples, label)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", required=True)
    args = parser.parse_args([a for a in sys.argv[1:] if a != "--repo" and a != "repo"])
    microphone = named(e2e.source_names, "aloop")
    card = named(e2e.sink_names, "usb")
    print("microphone:", microphone, "\noutput:", card, flush=True)
    # The card lowers what is played into it, and WirePlumber starts with 40 %, which is 24 dB less.
    subprocess.run(["amixer", "-q", "-c", "Loopback", "set", "PCM", "100%"], check=True)
    player, engine, code = play_tone(), Engine(args.engine, None), 0
    # The dashboard picks devices by this name. The one in `card` contains the USB port and changes with it.
    shown = [d["name"] for d in e2e.devices_event(engine)["outputs"] if "USB" in d["name"]][0]
    to_mic = {"cmd": "start", "input": microphone, "output": "", "mode": "shared", "monitor_enabled": False}
    try:
        stream(engine, to_mic, "into HushCore Sink")
        expect_sound(5.0, "ALSA microphone")

        before = time.time()
        subprocess.run(["sudo", "rtcwake", "-m", "mem", "-s", "5"], check=True, stdout=subprocess.DEVNULL)
        check(time.time() - before >= 4, "sleep: the machine slept", f"{time.time() - before:.1f} s")
        time.sleep(3)
        expect_sound(3.0, "after sleep")
        engine.send({"cmd": "stop"})

        stream(engine, {**to_mic, "output": shown}, "into the USB card")
        expect_sound(5.0, "USB card", f"{card}.monitor")
        engine.drain()
        ask_host("unplug")
        engine.wait("reconnecting", 10)
        check(card not in e2e.sink_names(), "unplugged: the card is gone and the engine says reconnecting")
        ask_host("plug")
        engine.wait("started", 20)
        expect_sound(3.0, "plugged in again", named(e2e.sink_names, "usb") + ".monitor")
        check(engine.quit() == 0, "the engine ends without an error")
    except e2e.Fail as exc:
        print(f"FAILED: {exc}", flush=True)
        code = 1
    finally:
        engine.kill()
        player.kill()
    return code


if __name__ == "__main__":
    sys.exit(main())
