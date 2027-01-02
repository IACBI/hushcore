# Benchmarks

Measured with the commands in [BUILDING.md](BUILDING.md). CI repeats the chain benchmark on every
platform; its numbers are in each `engine` job log.

## DSP chain (all stages enabled)

`cargo run --release --example bench_chain`, Windows 11, x86-64 desktop:

| Block | Time per block | Real-time factor |
| --- | --- | --- |
| 128 samples (2.67 ms) | 9.45 µs | 0.354 % of one core |
| 480 samples (10 ms) | 30.86 µs | 0.309 % of one core |
| 480 samples, HQ AI instead of Eco DSP | 0.36 to 0.63 ms | 4 to 6 % of one core |

## HQ AI (DeepFilterNet 3)

Synthesised speech with white noise at 10 dB, 8 s, without gate and compressor. SI-SDR is the ratio of voice to
everything else; higher is better. Core i5-11400H.

| Processing | SI-SDR | Time per 10 ms frame |
| --- | --- | --- |
| Noisy input | 9.9 dB | |
| Eco DSP | 16.7 dB | 0.03 ms |
| HQ AI in the engine | 19.0 dB | 0.4 ms |
| The same through the `denoise` pipe | 19.0 dB | 0.4 ms (99 %: 0.6 ms) |
| PyTorch 2.16.0, frame by frame (used before) | 19.0 dB | 3.7 to 4.0 ms |
| DeepFilterNet's own Rust program | 19.1 dB | 0.8 ms |

The engine's output differs from PyTorch's by 3.5e-8 RMS at a signal level of 9.7e-2.

### Compared with newer networks

Before keeping DeepFilterNet 3 for the next release, it was compared with [DPDFNet](https://github.com/ceva-ip/DPDFNet) and
[FastEnhancer](https://github.com/aask1357/fastenhancer), the 48 kHz streaming networks with a free licence that were found.
Every network ran frame by frame. *Noisy scenes*: 54 recordings from
[DPDFNet_EvalSet](https://huggingface.co/datasets/Ceva-IP/DPDFNet_EvalSet) (12 languages, 9 places, 0 to 10 dB, 18 s each).
*Milder noise*: 32 recordings from [VoiceBank-DEMAND](https://datashare.ed.ac.uk/handle/10283/2791), scored after the network had
heard the noise for a few seconds. *Mixed*: the voices of the second set with the noise of the first, at 0 and 5 dB.
Higher is better for PESQ (quality) and ESTOI (intelligibility).

| Network | Delay | Noisy scenes: PESQ / ESTOI | Milder noise | Mixed, 0 dB | Mixed, 5 dB | Time per 10 ms |
| --- | --- | --- | --- | --- | --- | --- |
| no suppression | – | 1.26 / 0.63 | 1.93 / 0.81 | 1.08 / 0.35 | 1.14 / 0.48 | – |
| **DeepFilterNet 3** (HushCore) | 30.0 ms | 2.42 / 0.80 | **3.20** / 0.88 | 1.81 / 0.65 | 2.21 / 0.74 | 0.5 ms |
| DPDFNet-2 | 50.0 ms | 2.60 / 0.84 | 3.07 / 0.88 | 1.93 / 0.68 | 2.28 / 0.76 | 3.0 ms |
| DPDFNet-8 | 50.0 ms | **2.68 / 0.85** | 3.05 / 0.88 | **1.96 / 0.70** | **2.30 / 0.77** | 6.6 ms |
| FastEnhancer-B | 10.7 ms | 2.03 / 0.76 | – | – | – | 0.9 ms |
| FastEnhancer-S | 10.7 ms | 2.17 / 0.79 | – | – | – | 1.3 ms |
| FastEnhancer-M | 14.7 ms | 2.26 / 0.82 | 2.88 / 0.88 | 1.58 / 0.65 | 1.93 / 0.74 | 4.3 ms |

The delay is that of the network's output against its input; packets of 10 ms add their own. The times are from one core of
an i5-11400H and not directly comparable: DeepFilterNet 3 runs in HushCore's engine, the others in ONNX Runtime 1.32.

DPDFNet is better in loud noise and worse in milder noise, delays the voice by another 20 ms and needs far more
computing time. FastEnhancer is faster to answer but removes noise less cleanly. Neither is better throughout, so
DeepFilterNet 3 stays.

## End-to-end engine (Windows, real hardware)

`hushcore-engine selftest`, Realtek microphone to default output, shared low-latency mode,
48 kHz, 10 ms periods, output muted:

| Run | Latency avg | CPU avg / max | xruns |
| --- | --- | --- | --- |
| 3 × 15 s | 35.6 ms (247 trim drops) | not recorded | 0 |
| 5 s, before the fill fix | 35.2 ms | 0.7 % / 1.2 % | 0 |
| 15 s while a Docker build finished, before the fill fix | 44.3 ms | 0.5 % / 0.6 % | 3 (cushion grew) |
| 5 × 9 s, Eco DSP | 30.3 ms | 0.4 % / 0.6 % | 0 in four runs, 3 in one |
| 5 × 9 s, HQ AI | 65.0 ms | 5.9 % / 9.1 % | 0 in four runs, 30 in one |
| 8 s exclusive mode (3.33 ms periods), Eco DSP | 15.3 ms | 0.7 % / 0.9 % | 0 |
| 8 s exclusive mode, HQ AI | 50.0 ms | 6.0 % / 8.7 % | 0 |
| 24 × 1.6 s, Eco DSP and HQ AI in turn, 0.1.1 | – | – | 0 |
| 32 × 1.6 s with tracing while other programs were compiling, 0.1.1 | – | – | 0 in 30 runs, 1 in two |
| 3 × 4 s, Eco DSP, 0.1.1 | 30.3 ms | 0.5 % / 0.6 % | 0 |
| 3 × 4 s, HQ AI, 0.1.1 | 64.9 ms in two runs, 71.6 ms in one | 5.5 % / 6.9 % | 0 |
| 3 × 4 s exclusive mode (3 ms periods), Eco DSP, 0.1.1 | 15.3 ms | 0.7 % / 0.9 % | 4 to 5 |
| 3 × 4 s exclusive mode, HQ AI, 0.1.1 | 49.8 ms | 5.8 % / 9.8 % | 2 to 3 |

Runs marked *before the fill fix* reported the ring fill before the render callback's take, which
counted the frames just handed to the device twice; the estimate now uses the time-average queue
depth (the midpoint before and after each callback), about half a render period (5 ms) lower. The
start phase (where the render instant falls between capture packets) decides whether the ring runs dry in the
first seconds, as in the two runs with xruns above, and moves the result by up to
half a capture packet; the smoothed-margin trim keeps that bound, where the old policy allowed a
full packet. Since 0.1.1 the engine lets the device play from its own buffer when a packet is late (see the ring policy
in [ARCHITECTURE.md](ARCHITECTURE.md)). An unlucky start then has a gap in its first 0.2 seconds, as in the two traced runs,
instead of many in the first seconds. Where a start falls still decides its latency, as in the longer HQ AI runs.

The xruns of exclusive mode are short and not new: 12 runs of 4 s each, taken in turn, had 2.8 underruns with 1.5 ms of
silence in total per run, against 3.2 and 1.6 ms for version 0.1.0.

The running estimate is capture period + render period + ring fill + the DSP chain's look-ahead
(255 samples, 5.3 ms at 48 kHz, for the STFT of Eco DSP; 1920 samples, 40 ms, for HQ AI with 10 ms packets); the start-up figure in `started` leaves out the
look-ahead. The virtual device adds its own period on top (about 10 ms on Windows).

## Engine comparison (measured for v0.0.2)

Same Windows PC (Realtek, shared mode limited to 10 ms by the driver), from the v0.0.2 release
notes. These are the engine's own latency estimates at the time, before the ring-fill change
described above:

| Engine / mode | Latency | xruns |
| --- | --- | --- |
| Python engine | 54 ms | - |
| Native, shared | 35 ms | 0 |
| Native, exclusive | 17 ms | 0 |

## End-to-end engine (Linux, Docker)

`bash tools/linux-docker/run.sh`: headless PipeWire with pipewire-pulse (Ubuntu 24.04 packages), a
440 Hz sine source as the microphone, the engine playing into HushCore Sink, and a recording of
HushCore Microphone:

| Check | Result |
| --- | --- |
| Recorded level / frequency | −15.1 dBFS, 439.9 Hz |
| Engine latency (`started`) | 8.6–11 ms |
| `selftest 10 shared` (before the fill fix) | 5 ms periods; start-up estimate 8.4–9.5 ms, running estimate 20.9–22.7 ms; CPU 0.5–0.6 % avg; 2–3 underruns per run (Docker scheduling), 0 in the streaming check's steady state |
| PipeWire steps of 1024 frames (21 ms), as in virtual machines | 65–90 ms latency; 5 of 6 recordings of 13 s without a gap, 0.2 % silence in the other. With 0.1.2, 76 % of the sound was missing |
| Reconnect after the microphone module is unloaded and reloaded | streaming again 0.4 s after reload |

## Ring policy under drift (simulation)

`cargo test --release --test stress_core -- --nocapture`. 10 ms capture and render periods unless
noted, 10 simulated minutes (60 s for the 1 % cases):

| Scenario | Underruns after 2 s | Max latency |
| --- | --- | --- |
| same clock | 0 | 15.0 ms |
| render 100 ppm fast | 2 (cushion growth, last at 150 s) | 20.0 ms |
| render 300 ppm fast | 2 (last at 50 s) | 20.0 ms |
| render 300 ppm slow | 0 | 29.9 ms |
| capture bursts of 2 packets | 0 | 20.0 ms |
| capture 3 ms, render 10 ms | 0 | 13.0 ms |
| render 3 ms, capture 10 ms | 0 | 12.4 ms |
| 2.67 ms both (128 frames) | 0 | 4.0 ms |
| render 1 % fast (broken device) | 58 / min | 15.0 ms |
| render 1 % slow (broken device) | 0 | 56.9 ms |

Before the margin-based policy, 300 ppm fast produced an underrun about every 33 s, and capture
3 ms with render 10 ms underran 19,885 times in 10 minutes. The table is for an output without slack. With the slack of
a shared Windows stream with 10 ms periods there is at most one gap in the first 0.3 seconds and none after that, at any
start phase, with drift up to 300 ppm, jitter up to 6 ms and callbacks up to 5 ms late
(`a_device_with_slack_gaps_only_at_the_start`). A wider sweep of 10 ms with 2.67 or 3 ms periods, 1,200 starts for each pair,
had up to 8 gaps in the first 0.3 seconds and the last one at 0.48 seconds. One-sample slew corrects up to 0.2 % of drift; devices that are 1 % off stay bounded but audibly glitch.
