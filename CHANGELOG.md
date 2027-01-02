# Changelog

All notable changes to HushCore are listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.1.3] - 2027-01-02

### Fixed

- **Broken sound on Linux in virtual machines**, and wherever PipeWire is set to long steps
  (`default.clock.min-quantum` of 1024 or more). Three quarters of the output were gaps, because the buffers were made
  for 5 ms and PipeWire took 21 ms at once. The engine now measures this when it starts, which takes about 0.1 s, and
  makes its buffers fit. That adds latency only where it is needed: 65 to 90 ms in total with steps of 21 ms.
- On ARM64, `install-driver.ps1` took the x64 driver when it was started from an x64 program such as Git Bash, and the
  devices did not appear.

### Changed

- The tray icon no longer needs Pillow and pystray. Pillow has a vulnerability without a fixed release
  (CVE-2026-137940), and more in the version for Python 3.10. HushCore now uses Windows and macOS directly. To remove
  the old packages from an existing installation, delete the `venv` folder; the next start creates it again.
- Linux no longer shows a tray icon. The one before had no menu, unless PyGObject had been added to the `venv` by hand.
  Press Ctrl+C to exit.
- CI also installs the Windows driver on Windows 11 with ARM64 and on Windows Server 2025, and the macOS plug-in on an
  Intel Mac and on macOS 26, and sends audio through them. On Linux it runs the engine with real sound drivers in a
  virtual machine, unplugs the sound card and lets the machine sleep.

## [0.1.2] - 2027-01-01

### Added

- The dashboard says when audio processing needs more than 80 % of its time for three seconds, so that the voice may
  drop out. With HQ AI on, one click changes to Eco DSP. Nothing changes by itself.
- The Python packages are pinned to exact, hash-checked versions in `backend/requirements.lock`, so an installation
  with Python 3.10 to 3.15 gets the versions that were tested. A newer Python gets the newest packages that
  `backend/requirements.txt` allows.
- CI installs the Windows driver, sends audio through it under Driver Verifier and removes it again. It also runs every
  week, to find new vulnerabilities and packages that break HushCore.
- CI tests HQ AI together with a real VST3 reverb.

### Fixed

- **The Windows driver of 0.1.0 and 0.1.1 showed no devices.** It loaded, but HushCore Sink and HushCore Microphone never
  appeared: Windows could not open the driver's filters, because their names were kept in memory that was no longer
  valid, and it does not use an endpoint that offers only float samples. The output would also have been called
  "Speakers". Both devices now appear with their own names.
- The Windows driver archive contained a certificate that had not signed the driver, so trusting it did not help. It now
  contains the right one.
- CI checks the driver's INF file. The check before only printed the tool's help.

## [0.1.1] - 2027-01-01

### Fixed

- **Short dropouts after starting** on Windows in shared mode. Some starts met the microphone's packets at the same
  moment as the output's requests, and for seconds every packet that came slightly late was replaced by silence although
  the sound card still had 12 ms to play. Such a start now has a short gap at its beginning instead, or a few when the
  two devices work with different periods. Its latency can be up to 4 ms higher than before.
- Outputs that hold no spare audio (exclusive mode, macOS, Linux) add latency already after the second dropout in the
  first two seconds, so a bad start no longer keeps dropping out.
- `xruns` also counts when a shared Windows output ran out of audio because the engine answered too late.

## [0.1.0] - 2026-12-31

### Added

- **Redesigned dashboard** with five themes (Midnight, Console, Velvet, Daylight, High contrast) or the
  system's light/dark setting. Meters and spectrum sit in one stage at the top, effects are in tabs that work
  with the keyboard and screen readers, and the layout adapts down to phone width. Text in every theme meets
  WCAG AA contrast, which `npm test` checks. Animations respect the reduced-motion setting.
- The dashboard says when a setting was refused or could not be saved, and shows the value that is really in use.
- **HQ AI is part of the native engine.** The DeepFilterNet 3 network now runs inside the Rust engine, with the same
  quality as the original in about a tenth of the time. PyTorch and DeepFilterNet are no longer installed, any
  supported Python version works, and HQ AI no longer needs the Python engine. With a VST3 plug-in on, the Python
  engine borrows it from the native one. The launchers build a new engine when the existing one has no HQ AI yet.
  To get the disk space of PyTorch back, delete the `venv` folder; the next start creates it again.
- **One package per platform** in each release, with the dashboard, the engine and the virtual device. It needs only
  Python. CI starts every package on its platform before a release. The licences of the included software are part
  of it.
- VST3 plug-ins that only take stereo work, and on Windows the path may be a bundle folder.
- CI compares HQ AI with a recording made by the original network, on every platform.
- CI audits npm, cargo and pip dependencies, tests the drivers' loopback rings, and runs the backend tests
  against the built dashboard.

### Changed

- **Input gain is applied once in the native engine.** It was applied twice, so a gain of 2.0 raised the level
  by 12 dB instead of 6 dB. If you had set another gain, the dashboard asks once whether to raise it to the
  loudness you were used to.
- Input gain, output gain, gate, compressor and limiter change smoothly within a block instead of in steps at
  its edges, which could click. The DSP reference files for the last three changed with it.
- The launchers no longer ask about HQ AI. `--ai` and `--no-ai` are still accepted and do nothing.
- **The noise gate acts after noise suppression** in both engines and still listens to the microphone before it.
  Gated silence used to reset the suppressor's noise estimate, so the first 1.5 s of every phrase stayed noisy.
- Settings are written to disk at most every 0.5 s while a slider moves, instead of once per step.
- The dashboard's visualizer requests no animation frames while the engine is stopped.
- The dashboard loads nothing from other hosts. Its font is part of the build and the content security policy no
  longer allows Google Fonts or inline styles.
- Changing a device while HushCore is stopped no longer starts the engine.
- The Windows driver requires Windows 10 2004 or later, which it already needed to load.
- The launchers build the dashboard again when its source is newer, for example after an update. `run.sh` says why a
  native engine does not run, such as a missing `libpulse0`.
- `--rebuild` renames an engine in `backend/bin`, which would otherwise hide the new build. The launchers create
  `venv` again when its Python was removed.

### Fixed

- **HQ AI did not load** with current PyTorch releases, and HushCore used Eco DSP without saying why. When it did
  load, the network forgot everything after each 10 ms frame and made speech worse. It now matches the quality
  of processing the whole recording.
- **VST3 plug-ins were reset every 10 ms**, which cut off echoes and reverbs and made compressors start over.
  Loading a second plug-in or opening an editor also failed once HushCore had been idle for a while, and a
  plug-in that returned invalid values could silence the voice until a restart.
- **Python engine:** its processing thread now has the Windows audio priority, as in the native engine. Other
  programs could delay it enough to cause dropouts.
- The Windows engine archive has `hushcore-engine.exe` at its top, as documented, and not in `engine\target\release`.
- `run.bat` with an option works again when started from another folder.
- **Python engine:** switching the noise suppression mode no longer clicks, and an invalid sample from the
  microphone no longer silences what follows.
- **Engine:** EQ, de-esser and exciter filters became unstable on microphones that run at 8 to 16 kHz.
- **Engine:** devices with more than two channels, or 24- and 32-bit exclusive formats, are requested in the
  extensible format that Windows requires.
- **Engine:** a stream whose driver stops signalling is noticed and reconnected on Windows and Linux; a server
  that does not answer no longer hangs the engine on Linux. An output that takes seconds to wake up, such as a
  Bluetooth headset, is given that time.
- **Engine:** the monitor never plays into HushCore Sink, which sent the voice to other apps twice. On Linux the
  engine no longer captures its own output.
- **Backend:** an engine that stopped reading its input could block the whole backend; a failed engine switch left
  no engine running; a damaged preset file was overwritten by the next save.
- **Python engine:** Eco DSP distorted the voice at sample rates such as 44.1 kHz, and its filters became unstable
  at low sample rates.
- **Backend:** starting on a port that is in use now ends with a message, and an audio driver that hangs no longer
  keeps HushCore from exiting.
- **Backend:** HushCore starts on Linux without a running sound server instead of crashing, if the native engine is
  installed.
- **Backend:** VST3 hosting works when the Python engine was already running because the native one had failed.
- **Windows driver:** audio from an earlier run could be replayed, frames were lost at pause, and the reported
  position could be ahead of the copied audio.
- **macOS plug-in:** changing the sample rate restarts both devices, and frames that are overwritten while being
  read come back as silence.
- **Installers:** a first Windows install could stop although the package had been added; a device whose driver
  could not be bound is removed again; the Linux uninstaller removes both servers' files, leaves a damaged
  `default.pa` unchanged, and unloads only HushCore's own modules.
- **Launchers:** the native engine is built where the backend looks for it, also when `CARGO_TARGET_DIR` is set.

### Security

- `serde_json` updated past RUSTSEC-2026-0649, RUSTSEC-2026-0650 and RUSTSEC-2026-0659.
- GitHub Actions are pinned to commits. CORS and the development-server origin are gone from the backend.

## [0.0.99] - 2026-10-16

### Added

- **HushCore's own virtual microphone** on Windows, macOS and Linux, replacing VB-Cable. The engine
  writes to **HushCore Sink** and applications record **HushCore Microphone**.
  - Windows: PortCls WaveRT kernel driver for x64 and ARM64, installed with `scripts\windows\install-driver.ps1`.
  - macOS: Core Audio AudioServerPlugIn, installed with `scripts/macos/install-plugin.sh`.
  - Linux: PipeWire or PulseAudio loopback, installed with `scripts/linux/install-virtual-mic.sh` without
    root, or created by the engine while it runs.
- **Cross-platform native engine** (`hushcore-engine`): Core Audio on macOS and PulseAudio/PipeWire on
  Linux, next to WASAPI on Windows. The macOS build is a universal binary.
- **Automatic reconnect.** Unplugging a device, a sample-rate change, sleep and resume, or an audio
  service restart reopens the devices with backoff (250 ms doubling to 2 s). The engine reports
  `reconnecting`, and the dashboard shows RECONNECTING.
- **Virtual-device status** in the `devices` event, `hushcore-engine virtual-device` (exit code 0 only
  when installed) and `GET /api/virtual-device`. The dashboard shows the install command for the current
  platform.
- Engine diagnostics `probe`, `devices` and `selftest <seconds> [shared|exclusive] [output]`.
- **CI for every platform**: engine build, tests and clippy on Windows, macOS and Linux; Windows driver
  build for x64 and ARM64 with InfVerif; macOS plug-in install and loopback test; Linux end-to-end test
  in Docker; backend tests on Python 3.10 and 3.12; dashboard build; a check that no source refers to
  third-party virtual audio software.
- **Release workflow**: engine archives for each platform, the Windows driver and macOS plug-in
  packages, the Linux virtual-microphone files, `SHA256SUMS`, and a draft GitHub release. A manual run
  builds everything without publishing.
- Documentation: architecture, building, virtual device, signing, security, benchmarks, the engine
  control protocol, and a README for each driver.

### Changed

- **Drift-robust ring policy** in the shared engine core. Decisions use the margin of queued frames on a
  smoothed fill. Clock drift is corrected one sample at a time, and the safety cushion grows only after
  underruns, after a 2 s warm-up, up to one capture packet. In the 10-minute simulations, a same-clock
  pair has no underruns, and 300 ppm of drift gives at most two underruns per run (see
  [docs/BENCHMARKS.md](docs/BENCHMARKS.md)).
- The latency estimate uses the time-averaged queue depth instead of the depth before the callback's
  take, which counted the same frames twice.
- Control protocol: the `devices` event carries `virtual_device`, the `started` event reports
  `shared-low-latency` for WASAPI shared mode, and the `reconnecting` event is new. Command lines longer
  than 64 KiB are rejected with a non-fatal `error`.
- The dashboard shows virtual-device status and the platform's install command instead of cable hints.
- Input never captures HushCore Microphone by default, and the default output is HushCore Sink when it is
  installed.

### Fixed

- A monitor failure could hide a failure of the main stream; failures now accumulate.
- A processor overload on macOS disabled monitoring.
- Reconnect backoff restarted after every device loss. It now restarts only after 2 s of stable running.
- Windows uninstall worked only with English system output and left the endpoint name keys behind.

### Security

- Windows driver install checks the SHA-256 manifest and the catalog signature before `pnputil` runs.
  Test-signed packages need `-AllowTestSigned`.
- macOS plug-in install refuses bundles that are writable by others or owned by someone else, stages the
  copy in a root-owned folder, and verifies its signature before it goes live.
- Driver: buffer size capped at 4 MiB, format validated on a local copy, MDL always released, `PnpLockdown=1`.
- Engine: command lines capped at 64 KiB; NaN and infinite settings are replaced by safe values.
- Backend: the per-run API key is compared in constant time for HTTP and WebSocket; Host and Origin
  checks; CSP with a per-response nonce; at most four unauthenticated WebSockets (close code 1013); VST3
  paths must be absolute `.vst3` files; atomic file writes.
- The static review and its open items are in [docs/SECURITY.md](docs/SECURITY.md). The kernel driver and
  the plug-in have not yet run under Driver Verifier.

### Known limitations

- The Windows driver builds and passes InfVerif in CI, but it has not been loaded on a real machine. It is
  test-signed; attestation signing is not done.
- The macOS plug-in is installed and loop-tested only on a CI runner. It is ad-hoc signed and not notarized,
  and it has not been run on a physical Mac.
- Release engine binaries are not signed or notarized.
- Linux: when the input disappears, the blocked capture thread is abandoned after one second. The
  PulseAudio install path and the systemd restart path are not exercised in CI.
- Windows: one render stream and one capture stream at a time per virtual endpoint.
- Clock drift beyond about 0.2 % (a faulty device) stays bounded but is audible.
- HQ AI runs only at 48 kHz.

### Removed

- Use of VB-Cable and other third-party virtual audio software. Nothing in the code, defaults or docs
  requires it any more.

## [0.0.2] - 2026-10-16

### Added

- Native Rust audio engine (`engine/`) with a JSON-lines control protocol ([engine/PROTOCOL.md](engine/PROTOCOL.md)).
  The Python engine stays as a fallback.
- WASAPI exclusive low-latency mode on Windows, with a **Low-latency exclusive mode** switch in the dashboard.
- Engine selector: `HUSHCORE_ENGINE` (`auto`, `native` or `python`) and a choice in the dashboard's Advanced view.

### Changed

- The Python engine is used for VST3 hosting, and whenever the native engine binary is missing.

## [0.0.1] - 2026-10-16

### Added

- Initial release: a Python audio engine (sounddevice), a FastAPI backend and a web dashboard.
- Noise suppression in ECO DSP and HQ AI (DeepFilterNet, optional) modes.
- Studio FX rack: noise gate, 3-band EQ, compressor, de-esser, harmonic vocal exciter and peak limiter.
- VST3 host with a plug-in editor window.
- Built-in and user presets; manual latency buffer; automatic sample-rate negotiation (48 kHz or 44.1 kHz);
  device list refresh.
- Spectrum, pulse and 3D cascade visualizers, a tray launcher, and an API key for the dashboard.
- Packaging, CI and a bilingual README.
