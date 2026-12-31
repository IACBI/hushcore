//! Render-side ring draining shared by every backend: executes `ring::plan_render` (overflow discard,
//! drift slew, underrun padding) and keeps the counters. Used for the main output and the monitor.

use std::sync::atomic::Ordering::Relaxed;
use std::sync::Arc;

use rtrb::Consumer;

use super::ring::{plan_render, smooth, Control, Cushion, RingBounds};
use super::state::Shared;

/// What `RingRenderer::render` did with the device's buffer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Rendered {
    /// Frames of audio written, from offset 0.
    pub audio: usize,
    /// Frames to hand to the device; the caller fills `audio..frames` with silence. Without slack this is all
    /// that the device wanted.
    pub frames: usize,
}

pub struct RingRenderer {
    consumer: Consumer<f32>,
    shared: Arc<Shared>,
    is_main: bool,
    muted: bool,
    bounds: RingBounds,
    cushion: Cushion,
    smoothed_margin: Option<f32>,
    fill_frames: f32,
}

impl RingRenderer {
    /// `muted` applies to the main output only (selftest); the monitor is never muted.
    pub fn new(consumer: Consumer<f32>, shared: Arc<Shared>, is_main: bool, muted: bool, bounds: RingBounds) -> Self {
        Self { consumer, shared, is_main, muted: muted && is_main, bounds, cushion: Cushion::new(), smoothed_margin: None, fill_frames: 0.0 }
    }

    /// Drops everything queued. The monitor calls this before it starts: older audio is stale.
    pub fn drop_stale(&mut self) {
        let stale = self.consumer.slots();
        if stale > 0 {
            if let Ok(chunk) = self.consumer.read_chunk(stale) {
                chunk.commit_all();
            }
        }
    }

    pub fn into_consumer(self) -> Consumer<f32> {
        self.consumer
    }

    /// Produces up to `wanted` frames. Audio goes out through `write(offset, samples)` in order, starting at
    /// offset 0.
    pub fn render(&mut self, wanted: usize, mut write: impl FnMut(usize, &[f32])) -> Rendered {
        if wanted == 0 {
            return Rendered { audio: 0, frames: 0 };
        }
        let queued = self.consumer.slots();
        let margin = queued as f32 - wanted as f32;
        let smoothed = match self.smoothed_margin {
            Some(previous) => smooth(previous, margin),
            None => margin,
        };
        self.smoothed_margin = Some(smoothed);
        let control = Control { cushion: self.cushion.frames, smoothed_margin: smoothed };
        let plan = plan_render(queued, wanted, self.bounds, control);
        self.cushion.observe(&plan, self.bounds);
        let counts = &self.shared.counts;
        if self.is_main {
            counts.render_callbacks.fetch_add(1, Relaxed);
        }
        if plan.discard > 0 {
            if let Ok(chunk) = self.consumer.read_chunk(plan.discard) {
                chunk.commit_all();
            }
            if self.is_main {
                counts.render_discards.fetch_add(1, Relaxed);
                counts.discarded_frames.fetch_add(plan.discard as u64, Relaxed);
            }
        }
        if plan.slew_drop > 0 {
            let _ = self.consumer.pop();
            if self.is_main {
                counts.slew_drops.fetch_add(1, Relaxed);
            }
        }
        if self.is_main {
            if plan.repeat > 0 {
                counts.slew_repeats.fetch_add(1, Relaxed);
            }
            if plan.underrun() {
                counts.underruns.fetch_add(1, Relaxed);
            }
            counts.rendered_frames.fetch_add(plan.take as u64, Relaxed);
            counts.silence_frames.fetch_add(plan.silence as u64, Relaxed);
        }

        // Muting only replaces the audio with silence; the ring is always consumed so latency stays bounded.
        let mut written = 0;
        if plan.take > 0 {
            if let Ok(chunk) = self.consumer.read_chunk(plan.take) {
                if !self.muted {
                    let (first, second) = chunk.as_slices();
                    write(0, first);
                    if !second.is_empty() {
                        write(first.len(), second);
                    }
                    written = plan.take;
                    if plan.repeat > 0 {
                        let last = second.last().or(first.last()).copied().unwrap_or(0.0);
                        write(written, &[last]);
                        written += 1;
                    }
                }
                chunk.commit_all();
            }
        }

        if self.is_main {
            // Time-average queue depth (Little's law): the midpoint of the depth before and after
            // this callback. The frames taken now wait in the device buffer, counted by its period.
            let before = queued - plan.discard;
            let after = before - plan.slew_drop - plan.take;
            let fill = (before + after) as f32 / 2.0;
            self.fill_frames = smooth(self.fill_frames, fill);
            self.shared.render_fill_bits.store(self.fill_frames.to_bits(), Relaxed);
        }
        Rendered { audio: written, frames: wanted - plan.short }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rtrb::RingBuffer;

    fn setup(queued: usize) -> (RingRenderer, Arc<Shared>) {
        let (mut p, c) = RingBuffer::new(8192);
        for i in 0..queued {
            p.push(i as f32).unwrap();
        }
        let shared = Arc::new(Shared::new(false));
        let bounds = RingBounds::new(240, 480);
        (RingRenderer::new(c, shared.clone(), true, false, bounds), shared)
    }

    fn collect(r: &mut RingRenderer, wanted: usize) -> (Vec<f32>, usize) {
        let mut out = vec![f32::NAN; wanted];
        let written = r.render(wanted, |offset, samples| out[offset..offset + samples.len()].copy_from_slice(samples));
        (out, written.audio)
    }

    #[test]
    fn steady_state_plays_in_order() {
        let (mut r, shared) = setup(480);
        let (out, written) = collect(&mut r, 480);
        assert_eq!(written, 480);
        assert_eq!(out[0], 0.0);
        assert_eq!(out[479], 479.0);
        assert_eq!(shared.counts.underruns.load(Relaxed), 0);
    }

    #[test]
    fn reported_fill_is_the_midpoint_of_before_and_after() {
        // 480 queued, 480 taken: the queue averages 240 frames over the callback.
        let (mut r, shared) = setup(480);
        collect(&mut r, 480);
        let reported = f32::from_bits(shared.render_fill_bits.load(Relaxed));
        assert_eq!(reported, smooth(0.0, 240.0));
    }

    #[test]
    fn short_ring_holds_one_sample_then_reports_an_underrun() {
        let (mut r, shared) = setup(200);
        let (out, written) = collect(&mut r, 480);
        // 200 played plus one held repeat; the caller pads the rest.
        assert_eq!(written, 201);
        assert_eq!(out[200], 199.0);
        assert_eq!(shared.counts.underruns.load(Relaxed), 1);
        assert_eq!(shared.counts.slew_repeats.load(Relaxed), 1);
    }

    #[test]
    fn a_device_with_slack_gets_less_instead_of_silence() {
        let (mut p, c) = RingBuffer::new(8192);
        let shared = Arc::new(Shared::new(false));
        let mut r = RingRenderer::new(c, shared.clone(), true, false, RingBounds::new(0, 480).with_slack(546));
        assert_eq!(r.render(480, |_, _| panic!("nothing is queued")), Rendered { audio: 0, frames: 0 });
        for _ in 0..960 {
            p.push(0.5).unwrap();
        }
        assert_eq!(r.render(960, |_, _| {}), Rendered { audio: 960, frames: 960 });
        assert_eq!(shared.counts.underruns.load(Relaxed), 0);
    }

    #[test]
    fn overflow_discards_the_oldest() {
        let (mut r, shared) = setup(3000);
        let (out, written) = collect(&mut r, 480);
        assert_eq!(written, 480);
        // Dropped down to wanted + target = 720 queued.
        assert_eq!(out[0], 2280.0);
        assert_eq!(shared.counts.render_discards.load(Relaxed), 1);
    }

    #[test]
    fn muted_consumes_but_writes_nothing() {
        let (p, c) = RingBuffer::new(1024);
        drop(p);
        let shared = Arc::new(Shared::new(true));
        let mut r = RingRenderer::new(c, shared, true, true, RingBounds::new(1, 160));
        assert_eq!(r.render(160, |_, _| panic!("muted output must not write")), Rendered { audio: 0, frames: 160 });
    }
}
