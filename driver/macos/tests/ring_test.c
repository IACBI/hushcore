/*
 * Portable test of the loopback ring (src/Ring.h). Needs only a C11 compiler and pthreads:
 *
 *   make -C driver/macos ring-test
 *
 * Exit status is 0 on success and 1 on any failure.
 */

#include <pthread.h>
#include <stdio.h>

#include "../src/Ring.h"

#define BLOCK 512u

static int gFailures = 0;

static void Check(bool ok, const char *what)
{
    printf("%s  %s\n", ok ? "ok  " : "FAIL", what);
    if (!ok) {
        gFailures++;
    }
}

static void WriteValue(int64_t start, float value)
{
    float block[BLOCK * HC_CHANNELS];
    for (uint32_t i = 0; i < BLOCK * HC_CHANNELS; i++) {
        block[i] = value;
    }
    RingWrite(start, block, BLOCK);
}

static bool ReadsAs(int64_t start, float value)
{
    float block[BLOCK * HC_CHANNELS];
    RingRead(start, block, BLOCK);
    for (uint32_t i = 0; i < BLOCK * HC_CHANNELS; i++) {
        if (block[i] != value) {
            return false;
        }
    }
    return true;
}

static void TestBounds(void)
{
    RingReset();
    WriteValue(0, 1.0f);
    Check(ReadsAs(0, 1.0f), "a written block is read back");
    Check(ReadsAs(BLOCK, 0.0f), "frames not written yet are silent");
    Check(ReadsAs(-(int64_t)BLOCK, 0.0f), "negative frames are silent");
    for (int64_t f = BLOCK; f <= HC_RING_FRAMES; f += BLOCK) {
        WriteValue(f, 2.0f);
    }
    Check(ReadsAs(0, 0.0f), "frames a full ring behind are silent");
    Check(ReadsAs(BLOCK, 2.0f), "the oldest frames still in the ring are kept");
}

static void TestGap(void)
{
    RingReset();
    int64_t f = 0;
    for (; f < 100352; f += BLOCK) {
        WriteValue(f, 1.0f);
    }
    WriteValue(f + 2 * BLOCK, 2.0f); /* one skipped cycle pair */
    Check(ReadsAs(f, 0.0f) && ReadsAs(f + BLOCK, 0.0f), "a short gap is silent");
    Check(ReadsAs(f - BLOCK, 1.0f), "audio before a short gap is kept");

    const int64_t later = 200192; /* the sink stopped and came back seconds later */
    WriteValue(later, 3.0f);
    bool silent = true;
    for (int64_t g = later - HC_RING_FRAMES + BLOCK; g < later; g += BLOCK) {
        silent = silent && ReadsAs(g, 0.0f);
    }
    Check(silent, "a gap longer than the ring is silent");
    Check(ReadsAs(later, 3.0f), "audio after the gap is read back");
}

static void TestRestart(void)
{
    RingReset();
    for (int64_t f = 0; f < 40 * (int64_t)BLOCK; f += BLOCK) {
        WriteValue(f, 1.0f);
    }
    RingReset();
    Check(ReadsAs(39 * BLOCK, 0.0f), "a reset silences the old timeline");
    WriteValue(10000384, 1.0f); /* late block from the old timeline */
    WriteValue(3 * BLOCK, 2.0f);
    Check(ReadsAs(3 * BLOCK, 2.0f), "a late block does not mute the new timeline");
    Check(ReadsAs(0, 0.0f) && ReadsAs(BLOCK, 0.0f) && ReadsAs(2 * BLOCK, 0.0f),
          "nothing of the old timeline is replayed");

    RingReset();
    WriteValue(8 * BLOCK, 1.0f);
    WriteValue(0, 2.0f);
    WriteValue(HC_RING_FRAMES - BLOCK, 3.0f);
    Check(ReadsAs(8 * BLOCK, 0.0f), "stepping back within one ring leaves no old frames");
}

/*
 * Every sample holds its own frame number, so any mix-up is visible: a read must return the
 * frame that was asked for, or silence.
 */
#define STRESS_BLOCKS 200000
#define STRESS_FRAMES 8000000 /* float counts exactly up to 2^24 */

static atomic_bool gDone = false;

static void *Writer(void *unused)
{
    (void)unused;
    float block[BLOCK * HC_CHANNELS];
    int64_t start = 0;
    for (int n = 0; n < STRESS_BLOCKS; n++) {
        if (start + BLOCK > STRESS_FRAMES) {
            start = 0;
        }
        for (uint32_t i = 0; i < BLOCK; i++) {
            block[i * HC_CHANNELS] = (float)(start + i);
            block[i * HC_CHANNELS + 1] = -(float)(start + i);
        }
        RingWrite(start, block, BLOCK);
        start += (n % 97 == 0) ? 5 * BLOCK : BLOCK;
    }
    atomic_store(&gDone, true);
    return NULL;
}

static void TestConcurrent(void)
{
    RingReset();
    pthread_t writer;
    if (pthread_create(&writer, NULL, Writer, NULL) != 0) {
        Check(false, "could not start the writer thread");
        return;
    }
    float block[BLOCK * HC_CHANNELS];
    uint64_t wrong = 0;
    uint64_t delivered = 0;
    uint64_t n = 0;
    while (!atomic_load(&gDone)) {
        /* Alternate between the newest frames and the ones about to be overwritten. */
        const int64_t end = atomic_load_explicit(&gWrittenEnd, memory_order_relaxed);
        const int64_t start = (n++ & 1) ? end - (int64_t)BLOCK : end - (int64_t)HC_RING_FRAMES;
        RingRead(start, block, BLOCK);
        for (uint32_t i = 0; i < BLOCK; i++) {
            const float left = block[i * HC_CHANNELS];
            const float right = block[i * HC_CHANNELS + 1];
            if (left == 0.0f && right == 0.0f) {
                continue;
            }
            delivered++;
            if (left != (float)(start + (int64_t)i) || right != -left) {
                wrong++;
            }
        }
    }
    pthread_join(writer, NULL);
    printf("      concurrent: %llu frames delivered, %llu wrong\n", (unsigned long long)delivered,
           (unsigned long long)wrong);
    Check(delivered > 0 && wrong == 0, "a concurrent read returns the right frame or silence");
}

int main(void)
{
    TestBounds();
    TestGap();
    TestRestart();
    TestConcurrent();
    printf(gFailures == 0 ? "PASS\n" : "FAILED\n");
    return gFailures == 0 ? 0 : 1;
}
