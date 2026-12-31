/*
 * Loopback ring shared by the HushCore Sink (writer) and the HushCore Microphone (reader).
 * Plain C11 without Core Audio, so tests/ring_test.c runs on any platform.
 *
 * Frame f lives in slot f & HC_RING_MASK. The writer publishes gWrittenEnd, one past the newest
 * frame. Every slot of the HC_RING_FRAMES frames before it holds either that frame or silence:
 * when the sink skips time, or the timeline restarts, the writer clears the slots in between.
 *
 * The two IO threads never wait for each other, so a write can overtake a read. The writer
 * therefore announces its end in gWriteTarget before it touches any slot, and the reader checks
 * that after copying: frames that may have been overwritten in the meantime become silence.
 *
 * One writer and any number of readers. No allocation, no locks, bounded work.
 */
#ifndef HUSHCORE_RING_H
#define HUSHCORE_RING_H

#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define HC_RING_FRAMES 16384u
#define HC_RING_MASK (HC_RING_FRAMES - 1u)
#define HC_CHANNELS 2u

/* One stereo float frame per slot, so a frame is always read whole. */
static _Atomic uint64_t gRing[HC_RING_FRAMES];
static _Atomic int64_t gWrittenEnd = 0;
static _Atomic int64_t gWriteTarget = 0;

_Static_assert(sizeof(uint64_t) == HC_CHANNELS * sizeof(float), "a slot holds one stereo frame");
_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2, "ring slots must be lock-free on the IO thread");

static inline void RingStore(int64_t frame, uint64_t value)
{
    atomic_store_explicit(&gRing[(uint64_t)frame & HC_RING_MASK], value, memory_order_relaxed);
}

static inline void RingClear(int64_t from, int64_t count)
{
    for (int64_t i = 0; i < count; i++) {
        RingStore(from + i, 0);
    }
}

/* Everything written so far becomes silence. Safe while the writer runs. */
static void RingReset(void)
{
    atomic_store_explicit(&gWrittenEnd, 0, memory_order_release);
}

static void RingWrite(int64_t start, const float *src, uint32_t frames)
{
    if (start < 0 || frames == 0) {
        return;
    }
    if (frames > HC_RING_FRAMES) {
        uint32_t skip = frames - HC_RING_FRAMES;
        start += skip;
        src += (size_t)skip * HC_CHANNELS;
        frames = HC_RING_FRAMES;
    }
    const int64_t end = start + (int64_t)frames;
    int64_t previous = atomic_load_explicit(&gWrittenEnd, memory_order_relaxed);

    atomic_store_explicit(&gWriteTarget, end, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);

    const int64_t others = (int64_t)HC_RING_FRAMES - (int64_t)frames;
    if (start > previous) {
        /* The sink skipped [previous, start). */
        const int64_t gap = start - previous;
        const int64_t count = gap < others ? gap : others;
        RingClear(start - count, count);
    } else if (end < previous) {
        /* Time went back: the slots of [end, previous) hold frames that no longer exist. */
        const int64_t stale = previous - end;
        RingClear(end, stale < others ? stale : others);
    }
    for (uint32_t i = 0; i < frames; i++) {
        uint64_t value;
        memcpy(&value, &src[i * HC_CHANNELS], sizeof(value));
        RingStore(start + (int64_t)i, value);
    }

    /* Not only when it grows: after a restart a late write from the old timeline would otherwise
       hold the end far ahead and mute the microphone until the new timeline caught up. The
       exchange fails only if RingReset ran since the load; this block is then obsolete. */
    (void)atomic_compare_exchange_strong_explicit(&gWrittenEnd, &previous, end, memory_order_release,
                                                  memory_order_relaxed);
}

static void RingRead(int64_t start, float *dst, uint32_t frames)
{
    const int64_t end = atomic_load_explicit(&gWrittenEnd, memory_order_acquire);
    const int64_t oldest = end - (int64_t)HC_RING_FRAMES;
    for (uint32_t i = 0; i < frames; i++) {
        const int64_t f = start + (int64_t)i;
        uint64_t value = 0;
        if (f >= 0 && f < end && f >= oldest) {
            value = atomic_load_explicit(&gRing[(uint64_t)f & HC_RING_MASK], memory_order_relaxed);
        }
        memcpy(&dst[i * HC_CHANNELS], &value, sizeof(value));
    }

    /* Pairs with the fence in RingWrite: whoever saw a new slot value also sees its target. */
    atomic_thread_fence(memory_order_acquire);
    const int64_t target = atomic_load_explicit(&gWriteTarget, memory_order_relaxed);
    if (target < end) {
        memset(dst, 0, (size_t)frames * HC_CHANNELS * sizeof(float));
        return;
    }
    for (uint32_t i = 0; i < frames && start + (int64_t)i < target - (int64_t)HC_RING_FRAMES; i++) {
        memset(&dst[i * HC_CHANNELS], 0, HC_CHANNELS * sizeof(float));
    }
}

#endif
