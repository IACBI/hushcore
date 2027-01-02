# HushCore Virtual Audio (Windows driver)

A PortCls WaveRT audio driver that gives HushCore its own virtual microphone, so no third-party
virtual audio software is needed. The engine writes to **HushCore Sink** (render) and applications read from
**HushCore Microphone** (capture). The driver copies frames between the two.

Status: the driver builds in CI for **x64 and ARM64** (Release, test-signed), and `infverif` passes on
both packages. CI also **installs it on Windows 11 (ARM64), Windows Server 2025 and Windows Server 2022 (x64)**, sends
audio through it under Driver Verifier and removes it again (`windows-driver` and `windows-driver-elsewhere` jobs in
`.github/workflows/ci.yml`). What that leaves
open is listed under "Not verified" below.

## Files

| File | Purpose |
| --- | --- |
| `src/Adapter.cpp` | `DriverEntry`, `AddDevice`, `StartDevice`; creates the shared adapter, the four subdevices and the two physical connections |
| `src/Common.h` | Constants (fixed format, ring size, buffer cap), pool helpers, `HushRing` and `HushAdapter` declarations |
| `src/Ring.cpp` | Loopback ring (non-paged, spin-locked) and the shared adapter's `IUnknown` |
| `src/Endpoints.h` | Declarations for `HushStream`, `HushWaveMiniport`, `HushTopologyMiniport` |
| `src/Stream.cpp` | WaveRT stream: position, high-resolution timer, buffer and notification handling |
| `src/Miniport.cpp` | Pin, filter and data-range descriptors; format check; the two miniport classes |
| `HushCoreAudio.inf` | Driver package: KS and WDMAUDIO registration, interfaces, MediaCategories names, service |
| `HushCoreAudio.vcxproj`, `HushCoreAudio.sln` | WDK project (x64 and ARM64, Debug and Release) |

Install, uninstall and build scripts are in `scripts/windows/`.

## Architecture

```
 engine ──WaveRender stream──► ring (16384 frames, non-paged) ──WaveCapture stream──► apps
          TopologyRender "HushCore Sink"                        TopologyCapture "HushCore Microphone"
```

- **Subdevices.** `WaveRender`, `TopologyRender`, `WaveCapture`, `TopologyCapture`, registered in
  `StartDevice`. Each filter has two pins, and the pins are joined through bridge pins.
  Render: wave host IN (0) and bridge OUT (1) connect to topology bridge IN (0) and line OUT (1).
  Capture is the mirror image. The physical connections join the bridge pins: wave 1 → topology 0 for
  render, topology 1 ↔ wave 1 for capture. PortCls keeps the pointers to the subdevice names, so the names
  are static.
- **Endpoint names.** The outermost topology pin carries a `Name` GUID: the line OUT pin on render,
  the microphone IN pin on capture. The INF maps those GUIDs under
  `HKLM\SYSTEM\CurrentControlSet\Control\MediaCategories` to "HushCore Sink" and
  "HushCore Microphone". The render category is `KSNODETYPE_LINE_CONNECTOR`, because Windows calls every
  `KSNODETYPE_SPEAKER` pin "Speakers" whatever its name; the capture category is `KSNODETYPE_MICROPHONE`.
- **Format.** Pins and `DataRangeIntersection` accept only 48 kHz, 2 channels, 32-bit PCM,
  `WAVEFORMATEXTENSIBLE`, `KSAUDIO_SPEAKER_STEREO`. `NewStream` rejects any other format. There is
  no conversion in the driver: in shared mode Windows converts from and to the formats of the applications.
  It has to be PCM, because Windows leaves an endpoint whose pin offers only float "not present".
- **Minimum Windows.** The INF targets Windows 10 2004 (build 19041) and later: `ExAllocatePool2` and
  `pnputil /remove-device` do not exist before it.
- **Loopback ring.** 16384 frames (8 bytes each, 128 KiB), allocated with `ExAllocatePool2`
  (`POOL_FLAG_NON_PAGED`, tag `eroH`) and guarded by a `KSPIN_LOCK`. 16384 frames is 341 ms, which
  covers the 200 ms requirement. Policy:
  - The writer (render) never overruns unread data by more than the ring size. If it would, the
    reader is moved forward and an overrun is counted.
  - The reader (capture) never passes the writer. Missing data is replaced with silence and a
    partial read is counted as an underrun.
  - Capture start positions the reader 20 ms behind the writer (or two notification periods,
    whichever is larger). After the ring runs empty, capture stays silent until that lag is rebuilt,
    so the start order of the two streams does not matter.
  - Render stop or pause drains the ring, so capture hears silence when no render stream runs.
    Audio from before a drain is never replayed.
  - `tests/ring_test.cpp` checks this policy in user mode, with stub headers from `tests/host/`. The
    compile command is at the top of the file.
- **Timing.** Position is `base + elapsed_QPC * 48000 / QPC_frequency`, computed with
  integer arithmetic only. It is recorded from `KSSTATE_RUN`; PAUSE preserves the accumulated base.
  A 1 ms high-resolution timer (`ExAllocateTimer` with `EX_TIMER_HIGH_RESOLUTION`) copies the frames
  that have elapsed since the last tick. `GetPosition` also advances the stream, so polling readers
  see current data. It reports the frames already copied, as `PlayOffset` and `WriteOffset` byte
  offsets inside the cyclic buffer (wrapped by its size). A buffer with notifications is rounded
  down to a whole number of periods. The timer is allocated on RUN and deleted, waiting for callbacks, on
  PAUSE, STOP and buffer free.
- **Limits.** One render stream and one capture stream at a time (`MaxGlobal`/`MaxFilter` pin
  instance counts = 1). The ring has a single reader position, so a second capture reader would
  steal frames. Multi-reader support is a later change. Cyclic buffers are capped at 4 MiB.
- **IRQL.** Only the ring and the stream's `m_Lock` are touched at DISPATCH_LEVEL. Initialization
  code (`DriverEntry`, `HushAddDevice`, `HushStartDevice`) is in the INIT/PAGE sections; everything
  the timer touches is non-paged. Pool allocation is zeroed. Every failure path releases what it has
  acquired.
- **No IOCTLs, no device interfaces, no user buffers.** The only interfaces are the KS categories
  `KSCATEGORY_AUDIO`, `_RENDER`, `_CAPTURE`, `_REALTIME` and `_TOPOLOGY`. There are no KS property
  handlers; no volume or mute nodes.
- **Driver settings.** `PnpLockdown=1` in the INF. The project builds with `/kernel`, `SDLCheck`,
  `WarningLevel Level4` and `TreatWarningAsError`.

## Build

Requirements: Visual Studio 2022 with the Windows Driver Kit extension (WDK 10.0.26100).

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\build-driver.ps1 -Configuration Release -Platform x64
```

`-Platform` accepts `x64` (default) and `ARM64`. The script runs MSBuild on the project; the raw
command is:

```bat
msbuild driver\windows\HushCoreAudio.vcxproj /p:Configuration=Release /p:Platform=x64
```

Outputs:
- MSBuild writes the WDK package to `build\driver\windows\<Platform>\<Configuration>\HushCoreAudio\`.
- `build-driver.ps1` copies `HushCoreAudio.sys`, `.inf` and `.cat` to `dist\driver\windows\<Platform>\`,
  prints their SHA-256 hashes, and writes the manifest `HushCoreAudio.sha256` beside them. The manifest
  has one line per file, in the form `<SHA256>  <file name>`.

Project settings that matter for packaging:
- `SkipPackageVerification=true`. The WDK's build-time package verifier cannot load `InfVerif.dll` on
  hosted runners, so CI runs `infverif.exe` on the staged `.inf` for both platforms instead, with `/h` (signature
  requirements) and `/u` (universal driver). The stricter `/w` (driver isolation) objects to the two
  `MediaCategories` keys that hold the endpoint names.
- inf2cat target OS list: `10_X64` for x64, `10_RS3_ARM64` for ARM64 (Windows 10 on ARM64 starts at 1709).
- `ApiValidator` is disabled for ARM64 only: its analyzer is an x86 tool that cannot load ARM64
  binaries on x64 build hosts. The x64 build validates the same source.
- `FilesToPackage` includes the built `.sys`; the WDK assembles the `.inf` and `.cat`.

`build\` and `dist\` are git-ignored by the root `.gitignore`.

## Test-signing workflow (developer VM)

Only run these yourself, from an elevated shell. The scripts never change boot settings.

1. `bcdedit /set testsigning on`, then reboot.
2. Trust the package's test certificate first, or Windows asks whether to install a driver from an unknown
   publisher. Do this on a test machine only, and delete the certificate from both stores afterwards:
   `Import-Certificate -FilePath dist\driver\windows\hushcore-test.cer -CertStoreLocation Cert:\LocalMachine\Root`,
   and the same with `Cert:\LocalMachine\TrustedPublisher`. `build-driver.ps1` writes the file: it is the
   public half of the certificate that the WDK made and signed the package with. For packages from CI and
   releases, the private key was in the certificate store of the CI runner, which is discarded.
3. Build (above) if you have no package, then from an elevated PowerShell:
   `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\install-driver.ps1 -AllowTestSigned`
   The installer checks the package first (see "Package integrity" below), warns if test signing is
   off, and prints the command above. Exit codes are listed in the script header.
4. Verify (see below).
5. Uninstall: `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\uninstall-driver.ps1`
   from an elevated shell. It is idempotent.
6. Optional, to restore: `bcdedit /set testsigning off`, then reboot.

Packages from `build-driver.ps1` and from the release archive are test-signed, so `-AllowTestSigned` is
required until attestation signing is done (see [docs/SIGNING.md](../../docs/SIGNING.md)).

### Package integrity

`install-driver.ps1` refuses to call pnputil unless the package passes both checks:

- **Hash manifest.** Every file in the folder (`HushCoreAudio.inf`, `.sys`, `.cat`) must match its
  SHA-256 entry in `HushCoreAudio.sha256`. A missing manifest, a malformed or duplicate line, a
  missing entry, or a mismatch exits 7 with the file name.
- **Catalog signature.** `Get-AuthenticodeSignature` runs on `HushCoreAudio.cat`. A status of
  `NotSigned`, `HashMismatch` or `Incompatible` exits 7. A catalog that is not `Valid`, or whose
  signer subject contains "test", counts as test-signed or untrusted. The installer prints the status
  and signer, then exits 7 unless `-AllowTestSigned` is given. With the switch it continues and says
  so. A `Valid` catalog from a non-test signer is accepted without the switch.

The manifest detects copy errors and changes made after the build. The catalog signature is the
trust anchor. The installer itself does not compare the `.inf` and `.sys` with the catalog: Windows
does that when `pnputil /add-driver` stages the package, and refuses files that do not match.

## Verify

1. Open **Settings → System → Sound**. "HushCore Sink" should appear under output devices and
   "HushCore Microphone" under input devices.
2. Start HushCore with your microphone as input and HushCore Sink as output, not muted, and speak.
   The input meter for **HushCore Microphone** in Sound settings or a recorder app should move.
   `hushcore-engine selftest 10` plays silence, so it does not move the meter; it should report
   `xruns` = 0 after the first second.
3. `hushcore-engine virtual-device` should report the device as installed.
4. Uninstall, then check that no "HushCore" endpoint, device (`Get-PnpDevice` with the hardware ID
   `ROOT\HushCoreVirtualAudio`), driver package (`Get-WindowsDriver -Online -All`, entries whose
   `OriginalFileName` ends with `HushCoreAudio.inf`), or endpoint name key remains:
   `HKLM\SYSTEM\CurrentControlSet\Control\MediaCategories\{802BEB5D-5857-4C68-8C96-268A90F9998C}` and
   `{9A2675BE-EFCE-4CEC-BC09-93CDBC806495}`.

## Known limitations

- Single render stream, single capture stream (see Limits).
- A program that answers late loses audio, as with a sound card. In exclusive mode Windows keeps two packets of 10 ms,
  and the driver plays what they hold: in tests, a program 18 ms late lost nothing and one 20 ms late did. The same
  happens when the whole machine stands still, in one of two tests already for 15 ms. CI once measured such a slip
  without knowing the cause. It did not come back in 351 further recordings, 144 of them under load. A program 60 ms late
  and a machine that stood still for 15 to 50 ms left similar marks, so a late call is the likely cause, but not proven.
- Position is a byte offset wrapped to the cyclic buffer size, reported as `PlayOffset` and
  `WriteOffset`.
- Latency is roughly the ring fill, 20 ms in steady state, plus the engine's own buffering.
  `GetHWLatency` reports zero because there is no hardware FIFO.
- `DriverVer` in the INF is `01/02/2027,0.1.3.0`. The WDK's StampInf step replaces it with the
  date and time of the build, so a later build counts as newer.
- The uninstaller finds driver packages through `Get-WindowsDriver`, which does not depend on the
  display language. The installer and uninstaller print `pnputil` output as-is and do not parse it.
- Endpoint names are fixed at build time. Changing them needs a new INF and a reinstall.

## Not verified

- **Windows 10, and Windows 11 on x64.** GitHub has no such machines. CI runs the x64 package on Windows Server 2022
  and 2025, and the ARM64 package on Windows 11 Enterprise. Server 2025 has the same build number as Windows 11 24H2
  (26100), but is no client edition. All of them are virtual machines.
- **Long use and real applications.** The loopback test sends about half a minute of audio through the driver.
  Sleep and resume, and the voice chat programs, have not been tried.
- **Kernel tooling.** Driver Verifier runs without DDI compliance checking and without I/O verification: with the
  latter, Microsoft's own sample driver brings the CI machine down as well. Static Driver Verifier and the WDK audio tests have not been run
  (see [docs/SECURITY.md](../../docs/SECURITY.md)).
- **Signing.** Test-signed only. Attestation signing is not done.

## CI steps

The `windows-driver` job in `.github/workflows/ci.yml` does, in order:

1. Runs `scripts\windows\build-driver.ps1 -Platform x64`, then `-Platform ARM64`.
2. Runs `infverif.exe /h` and `/u` on both packages.
3. Checks that `hushcore-test.cer` signed both packages.
4. Uploads `dist\driver\windows\` as the `hushcore-driver-windows-testsigned` artifact.
5. Trusts the certificate, turns Driver Verifier on for the driver (`/volatile /flags 0x9ab`) and installs the x64 package.
   Windows 11 24H2 and Server 2025 do not take these flags without a restart. There the same checks are turned on with
   `/dif 1 2 4 6 8 9 12 /now` once the driver is loaded, so they cover the tones and the first uninstall, but not the
   loading.
6. Runs `tests\loopback_test.py`: a tone per channel goes into HushCore Sink in shared and exclusive mode, and the
   recording of HushCore Microphone must hold these tones at the same level, without a gap and with nothing else.
   The streams are also opened and closed 40 times. It also prints how late Windows called it and, for a slip, how far
   the audio moved. If this program's own sleep of 2 ms took more than 10 ms at every slip, the machine stood still and
   the recording is made again, up to three attempts in all. Every other slip fails at once. A driver that itself
   stops the machine now and then would look the same, so the log names every attempt that did not count.
7. Uninstalls the driver, installs it again and uninstalls it, and checks that no device is left.

Steps 5 to 7 are `.github/actions/test-windows-driver`. The `windows-driver-elsewhere` job repeats them with the uploaded
package on `windows-11-arm` and `windows-2025`.

The `driver-rings` job compiles and runs `tests/ring_test.cpp` on Linux.

The release workflow runs the same builds, then zips `scripts\windows\install-driver.ps1`,
`scripts\windows\uninstall-driver.ps1` and `dist\driver\windows` into
`hushcore-driver-<tag>-windows-testsigned.zip`, keeping the repository layout that the scripts expect.
