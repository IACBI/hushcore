// User-mode test of the driver's loopback ring (src/Ring.cpp) against the stub headers in host/.
// It covers the ring's policy only; the WaveRT stream needs a real Windows installation.
//
//   c++ -std=c++17 -Wno-multichar -Idriver/windows/tests/host \
//       driver/windows/tests/ring_test.cpp driver/windows/src/Ring.cpp -o ring_test && ./ring_test
#include "../src/Common.h"

#include <stdio.h>
#include <vector>

namespace {

constexpr ULONG Tick = 48; // 1 ms
int g_Failures = 0;

void Check(bool ok, const char* what)
{
    printf("%s  %s\n", ok ? "ok  " : "FAIL", what);
    if (!ok) {
        g_Failures++;
    }
}

void Write(HushRing& ring, ULONG frames, float value)
{
    std::vector<float> data(frames * HushChannels, value);
    ring.Write(reinterpret_cast<const UCHAR*>(data.data()), frames);
}

std::vector<float> Read(HushRing& ring, ULONG frames)
{
    std::vector<float> data(frames * HushChannels, -1.0f);
    ring.Read(reinterpret_cast<UCHAR*>(data.data()), frames);
    return data;
}

bool AllEqual(const std::vector<float>& data, float value)
{
    for (float x : data) {
        if (x != value) {
            return false;
        }
    }
    return true;
}

void StoppedRenderIsNotReplayed()
{
    HushRing ring;
    ring.Initialize();
    Write(ring, 9600, 1.0f);
    ring.Drain();
    ring.PositionReader(HushMinLagFrames);
    Check(AllEqual(Read(ring, HushMinLagFrames), 0.0f), "capture started after render stop hears silence");

    Write(ring, 480, 2.0f);
    ring.PositionReader(HushRingFrames); // clamped to half a ring, still past the drain point
    Write(ring, HushRingFrames / 2, 2.0f);
    Check(AllEqual(Read(ring, 480), 2.0f), "a new render run starts at its own first frame");
    ring.Destroy();
}

// Render ticks late once (nothing, then two blocks). With a lag in place that must stay inaudible,
// whichever stream started first.
void LateTickIsInaudible(bool captureFirst)
{
    HushRing ring;
    ring.Initialize();
    if (captureFirst) {
        ring.PositionReader(HushMinLagFrames);
        for (int i = 0; i < 100; i++) {
            Read(ring, Tick);
        }
    }

    bool started = false;
    bool gap = false;
    for (int i = 0; i < 400; i++) {
        if (i != 200) {
            Write(ring, (i == 201) ? 2 * Tick : Tick, 1.0f);
        }
        if (!captureFirst && i == 50) {
            ring.PositionReader(HushMinLagFrames);
        }
        if (captureFirst || i >= 50) {
            const std::vector<float> data = Read(ring, Tick);
            if (AllEqual(data, 1.0f)) {
                started = true;
            } else if (started) {
                gap = true;
            }
        }
    }
    Check(started && !gap, captureFirst ? "late tick is inaudible, capture started first"
                                        : "late tick is inaudible, render started first");
    ULONG overruns = 0;
    ULONG underruns = 0;
    ring.GetCounters(&overruns, &underruns);
    Check(overruns == 0 && underruns == 0, "no overrun or underrun counted");
    ring.Destroy();
}

void EmptyRingRebuildsTheLag()
{
    HushRing ring;
    ring.Initialize();
    ring.PositionReader(HushMinLagFrames);
    Write(ring, HushMinLagFrames, 1.0f);
    const std::vector<float> partial = Read(ring, HushMinLagFrames + Tick);
    Check(partial.front() == 1.0f && partial.back() == 0.0f, "a partial read is padded with silence");
    ULONG overruns = 0;
    ULONG underruns = 0;
    ring.GetCounters(&overruns, &underruns);
    Check(underruns == 1, "a partial read counts one underrun");

    Write(ring, HushMinLagFrames - 1, 2.0f);
    Check(AllEqual(Read(ring, Tick), 0.0f), "silence until the lag is rebuilt");
    Write(ring, 1, 2.0f);
    Check(AllEqual(Read(ring, HushMinLagFrames), 2.0f), "then every written frame is delivered");
    ring.Destroy();
}

void OverrunKeepsTheNewestFrames()
{
    HushRing ring;
    ring.Initialize();
    ring.PositionReader(HushMinLagFrames);
    Write(ring, HushRingFrames, 1.0f);
    Write(ring, 100, 2.0f);
    const std::vector<float> data = Read(ring, HushRingFrames);
    Check(data.front() == 1.0f && data[(HushRingFrames - 100) * HushChannels] == 2.0f && data.back() == 2.0f,
          "an overrun drops only the oldest frames");
    ring.Destroy();
}

} // namespace

int main()
{
    StoppedRenderIsNotReplayed();
    LateTickIsInaudible(false);
    LateTickIsInaudible(true);
    EmptyRingRebuildsTheLag();
    OverrunKeepsTheNewestFrames();
    printf(g_Failures == 0 ? "PASS\n" : "FAILED\n");
    return g_Failures == 0 ? 0 : 1;
}
