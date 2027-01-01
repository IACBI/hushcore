# HushCore architecture

HushCore processes a physical microphone in real time and publishes the result as its own
virtual microphone, **HushCore Microphone**, on Windows, macOS and Linux. No third-party virtual
audio software (VB-Cable, Voicemeeter, BlackHole, Loopback, …) is needed or used.

```
 physical mic ──► hushcore-engine (capture → DSP chain → ring) ──► HushCore Sink ─┐
                     ▲ JSON lines (stdin/stdout)                                    │ loopback owned by
                     │                                                              │ HushCore's own
                  backend (FastAPI, 127.0.0.1) ◄── dashboard                        │ platform component
                                                                                    ▼
                                   Discord / OBS / Zoom ◄── HushCore Microphone ◄───┘
```

## One core, three platform backends

| Layer | Shared? | Location |
| --- | --- | --- |
| DSP chain, settings, metrics | shared, unchanged | `engine/src/dsp`, `engine/src/settings.rs` |
| Control protocol | shared | `engine/src/ipc.rs`, `engine/PROTOCOL.md` |
| Engine core: controller, counters, ring policy, capture processor, render planner, status loop, supervisor | shared | `engine/src/audio/core/` |
| Device I/O | per platform | `engine/src/audio/wasapi/` (Windows), `engine/src/audio/coreaudio/` (macOS), `engine/src/audio/pulse/` (Linux) |
| Virtual device | per platform | `driver/windows/` (kernel WaveRT driver), `driver/macos/` (AudioServerPlugIn), `driver/linux/` (PipeWire/PulseAudio config) |
| Backend, dashboard | shared | `backend/`, `frontend/` |

Every platform backend exports the same surface, consumed only by `engine/src/main.rs`:

```rust
pub struct PlatformInit;                 // per-thread runtime init (COM on Windows, no-op elsewhere)
pub fn list_devices() -> Result<DeviceList>;
pub fn virtual_device(devices: &DeviceList) -> VirtualDeviceStatus;
pub fn probe() -> Result<Vec<String>>;
pub struct Session;                      // start / set_monitor / diagnostics / stop
```

Backends feed audio through `core::Processor` (capture side: DSP chain, ring push, metrics) and
drain it through `core::RingRenderer` (render side: overflow discard, drift slew, underrun
padding). Those two types hold the real-time policy, so the drift and xrun behaviour is identical
on every platform and covered by the same unit tests.

## Signal chain

Both engines run the same order: input gain, gate detector, noise suppression, gate gain, de-esser, 3-band
EQ, compressor, exciter, limiter, output gain. The Python engine hosts the VST3 plug-in before the limiter.

The gate measures the microphone before the noise suppressor, so its threshold refers to the level the
input meter shows at unity gain, but it mutes after it. Gated silence in front of the suppressor would reset
its noise estimate and leave the start of every phrase unsuppressed.

Gains that change from block to block (input, output, gate, compressor, limiter) move to their new value
inside the block, because a step at a block edge is audible as a click. The limiter reaches the gain it needs
by the first sample that would pass its ceiling, so it needs no look-ahead delay.

HQ AI (`engine/src/dsp/hq`) is the network of DeepFilterNet 3, implemented in the engine itself. The ready-made
runtimes did not fit: PyTorch needs about ten times as long per frame and a large download, and DeepFilterNet's
own Rust library allocates memory and can panic while it processes audio. The weights are part of the program;
`engine/models/deepfilternet3/export.py` made them from the original model, together with the recording that
the tests compare against.

The network works on 10 ms frames and looks ahead, which makes its output 30 ms late. The engine passes finished
audio on before it runs the network for the next frame, so the time the network takes cannot cause a dropout;
this and packets that are not whole frames add 10 to 20 ms. The gate waits as long as the audio does. When the
suppressor changes, the new one runs unheard until its first sound is through (Eco DSP for 0.3 s, to learn the noise), and then both are cross-faded.

The Python engine has no network of its own. It starts the native engine a second time as
`hushcore-engine denoise` and sends it one frame after the other over a pipe (`backend/hq_ai.py`). If that process
fails, Eco DSP takes over.

VST3 plug-ins keep their state between frames. A plug-in that refuses mono gets the voice on both channels, and
its two outputs are averaged. The plug-in framework ties loading, resetting and editors to the first thread that
used it, so one thread that lives as long as the backend does all three.

## Backend and dashboard

The backend picks the engine. In `auto` it runs the native one, and the Python one while a VST3 plug-in is
on or when no native engine is available. A new engine is created
before the old one is stopped, so a failed switch leaves the working engine in place.

The dashboard sends each setting over the WebSocket and receives an acknowledgement that says whether it was
applied, so a rejected value is reverted on screen. Settings are written to disk at most every 0.5 s while a
slider moves, and on exit. Commands to the native engine go through a writer thread, so an engine that stops
reading cannot block the backend.

Themes are sets of the same colour tokens in `frontend/themes.css`; `npm test` checks that every theme defines
all of them and meets WCAG AA contrast. The visualizer requests no animation frames while the engine is
stopped.

## Virtual device per platform

All three use the same shape: a **render endpoint the engine writes to** (`HushCore Sink`) and a
**capture endpoint apps read from** (`HushCore Microphone`), joined by a loopback owned by
HushCore's own component. The engine therefore uses plain, already-proven output paths on every
OS, and no custom kernel/user-space channel exists to attack.

| | Windows | macOS | Linux |
| --- | --- | --- | --- |
| Mechanism | PortCls **WaveRT** kernel driver, root-enumerated (`ROOT\HushCoreVirtualAudio`) | **AudioServerPlugIn** loaded by `coreaudiod` | PipeWire `libpipewire-module-loopback` drop-in, or PulseAudio `module-null-sink` + `module-remap-source` |
| Official API | WDK PortCls / KS, INF | Core Audio `AudioServerPlugIn.h` | PipeWire / PulseAudio modules |
| Privilege | kernel; admin to install | runs sandboxed in `coreaudiod`; admin to install | none (user session) |
| Format | 48 kHz, stereo, 32-bit PCM, fixed | 44.1 / 48 kHz, stereo, 32-bit float | server-converted; engine writes mono f32 |
| Clock | QPC-driven position; loopback ring absorbs drift | host-clock zero-timestamps, one clock for both devices | graph clock (PipeWire) |
| Install | `scripts/windows/install-driver.ps1` (pnputil + SetupAPI) | `scripts/macos/install-plugin.sh` | `scripts/linux/install-virtual-mic.sh` |
| Signing | attestation (Partner Center) for release; test-signing for dev | Developer ID + notarization | none |

The engine detects the virtual device (`virtual_device` in the `devices` event) and, when the
output request is empty, prefers `HushCore Sink`. On Linux, when the persistent config is not
installed, the engine creates the pair on demand through the server's client API and removes it when it quits;
pairs left behind by a crash are found by name and reused, never duplicated.

## Failure handling

| Event | Behaviour |
| --- | --- |
| Device unplugged, invalidated, sample-rate change, sleep/resume, audio service restart | the backend reports a device failure; the supervisor in `main.rs` tears the session down, emits `reconnecting`, and retries the last `start` with backoff (250 ms doubling to 2 s) until it succeeds or the backend sends `stop` |
| Underrun / overrun / clock drift | handled in `core::RingRenderer`: the device's slack, silence padding, oldest-sample discard, one-sample slew; `xruns` counts the first two, not the slews |
| Permission denied (macOS microphone TCC, Linux portal) | `error` with an actionable message, no retry storm (fatal for that start) |
| Engine crash | backend sees EOF, restarts the engine on the next start; the engine holds no system state except the Linux on-demand modules, which are reused by name |
| Backend crash | stdin EOF → engine stops streams and exits; Linux on-demand modules are unloaded |
| Virtual device missing | engine still runs to any output; dashboard shows install guidance |

Real-time threads never allocate, lock (except `try_lock` on the metrics mailbox) or log. Rings
are bounded (`RingBounds`), sized from the device periods at start.

### Ring policy (`engine/src/audio/core/ring.rs`)

Every decision uses the **margin**: frames queued beyond what the render callback wants now.

- **Late packet:** margin < 0, but the device still holds audio beyond its next period (its *slack*, 11 ms of the
  22 ms buffer of a usual shared WASAPI stream) → hand over what is there and catch up at the next callback. When
  packets stay late because the clocks drift, one sample is held per callback until the slack can take the next one.
  Until the device's buffer is full again, the render thread has about one period less time to answer.
- **Start, lost packets:** the slack is not used in the first 0.2 seconds, nor for 0.2 seconds after an underrun, and
  no sample is skipped then. A stream whose callbacks come together with the capture packets gets the margin it needs
  from a gap at once; winning it back from the slack would take seconds of held samples.
- **Underrun:** margin < 0 and no slack left → play what is there, hold the last sample one frame, pad silence. A
  shared device whose buffer is empty at the callback counts as an underrun too.
- **Slow capture clock:** margin below the adaptive cushion → hold one sample (stretch by one frame).
- **Fast capture clock / unlucky start phase:** *smoothed* margin above `cushion + target + capture/2`
  → skip one sample. With a cushion the bound is `cushion + target + capture`, or the hold and the skip
  would undo each other under jitter; the slack takes its part of that, and with slack for a whole packet the same
  holds without a cushion. Smoothing hides the sawtooth that unequal capture/render periods put on the
  instantaneous margin, so mismatched periods do not trigger corrections.
- **Overflow (stall, burst):** margin above `cushion + target + 4 × capture` → drop the oldest
  frames down to `target`.
- **Adaptive cushion:** two free-running clocks make the render instant cross capture packets; each
  crossing costs one packet of margin. The cushion starts at 0 and grows by half a capture packet
  per underrun after a 2-second warm-up, capped at one packet: at most two glitches after
  those 2 seconds on drifting hardware without slack. During the warm-up it grows from the second gap on: one is a
  stall, more come from an unlucky start. Same-clock hardware gets no added latency unless jitter causes that second gap.

One-sample slew corrects up to 0.2 % of drift. `engine/tests/stress_core.rs` holds the policy to
this over ten simulated minutes (see [BENCHMARKS.md](BENCHMARKS.md)).

## Acceptance criteria

The work is complete when all of these hold. Items marked *(CI)* cannot run on a developer PC
without the platform toolchain and are verified by GitHub Actions; *(manual)* needs real
hardware or a signed build.

**A. No third-party virtual audio**
1. No code path, default, hint or doc requires or recommends VB-Cable, Voicemeeter, BlackHole or
   similar. `grep -ri "vb-audio\|voicemeeter\|blackhole"` over source finds nothing outside the
   changelog/migration note.
2. With the HushCore virtual device installed, the default output is `HushCore Sink` and apps see
   `HushCore Microphone`.

**B. Engine core and backends**
1. `cargo test` passes on Windows *(local + CI)*, Linux *(Docker + CI)*, macOS *(CI)*.
2. `cargo build --release` produces `hushcore-engine` on all three *(CI)*.
3. The Rust DSP matches the Python reference within the tolerance in `engine/tests/golden/manifest.json`. The
   reference files change only when both engines change on purpose, and the changelog says why. (They used to
   be frozen byte for byte. That protected the port from Python, but it also ruled out fixing a flaw the two
   engines shared, such as the gain steps.)
4. `hushcore-engine selftest 10` runs on Windows and Linux (Docker with PipeWire) with
   `xruns` = 0 in steady state after the first second.
5. A device failure triggers `reconnecting` then `started` again without backend involvement
   (unit test with a fake backend + manual unplug test).

**C. Virtual device**
1. Windows driver builds with the WDK (`msbuild`) into `.sys` + `.inf` + `.cat` *(CI)*; INF passes
   `infverif` *(CI)*; installed on the runner under Driver Verifier, tones written to `HushCore Sink` are
   read back from `HushCore Microphone`, and it can be removed and installed again *(CI)*.
2. macOS plug-in builds as a universal bundle *(CI)*; installed on the runner, `HushCore
   Microphone` appears and a tone written to `HushCore Sink` is read back *(CI)*.
3. Linux: in Docker with PipeWire, the engine's tone reaches `HushCore Microphone` (recorded with
   `pw-record`/`parec`, RMS above −30 dBFS, correct frequency) *(local Docker + CI)*.
4. Uninstall leaves no device, file or module behind.

**D. Backend and dashboard**
1. `pytest backend/tests` passes on Python 3.10, 3.12, 3.14 and 3.15.
2. `/api/devices` reports virtual-device status; the dashboard shows "installed / not installed"
   with the platform's install command instead of cable hints.
3. `npm run build` succeeds.

**E. Quality gates**
1. `cargo clippy -- -D warnings` clean on each platform's code *(CI)*.
2. Benchmarks: `cargo run --release --example bench_chain` reports the chain cost; `selftest`
   reports CPU and latency. Results recorded in `docs/BENCHMARKS.md`.
3. Security review of driver, plug-in and engine recorded in `docs/SECURITY.md`.
4. Docs: `docs/BUILDING.md` (dev setup per OS), `docs/VIRTUAL_DEVICE.md` (install, uninstall,
   troubleshooting), `docs/SIGNING.md` (attestation signing, Developer ID, notarization).
