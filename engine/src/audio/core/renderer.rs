//! Render-side ring draining shared by every backend: executes `ring::plan_render` (overflow discard,
//! drift slew, underrun padding) and keeps the counters. Used for the main output and the monitor.

use std::sync::atomic::Ordering::Relaxed;
use std::sync::Arc;

use rtrb::Consumer;

use super::ring::{plan_render, smooth, Control, Cushion, RenderPlan, RingBounds, START_FRAMES};
use super::state::Shared;

/// What `RingRenderer::play` is going to do.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Planned {
    plan: RenderPlan,
    queued: usize,
    underrun: bool,
}

impl Planned {
    /// Frames to hand to the device. Without slack this is all that the device wanted.
    pub fn frames(&self) -> usize {
        self.plan.frames()
    }
}

pub struct RingRenderer {
    consumer: Consumer<f32>,
    shared: Arc<Shared>,
    is_main: bool,
    muted: bool,
    bounds: RingBounds,
    cushion: Cushion,
    smoothed_margin: Option<f32>,
    /// Frames rendered since the start or since the ring last ran dry.
    since_gap: usize,
    fill_frames: f32,
}

impl RingRenderer {
    /// `muted` applies to the main output only (selftest); the monitor is never muted.
    pub fn new(consumer: Consumer<f32>, shared: Arc<Shared>, is_main: bool, muted: bool, bounds: RingBounds) -> Self {
        Self { consumer, shared, is_main, muted: muted && is_main, bounds, cushion: Cushion::new(), smoothed_margin: None, since_gap: 0, fill_frames: 0.0 }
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

    /// Produces `wanted` frames for a device without slack. Audio goes out through `write(offset, samples)` in
    /// order, starting at offset 0; the return value is how many frames were written. The caller fills the rest of
    /// the device buffer (frames `written..wanted`) with silence.
    pub fn render(&mut self, wanted: usize, write: impl FnMut(usize, &[f32])) -> usize {
        if wanted == 0 {
            return 0;
        }
        let planned = self.plan(wanted, false);
        self.play(planned, write)
    }

    /// Decides what to do in a callback with room for `wanted` frames. `ran_dry` says that the device had nothing
    /// left to play. Every plan must be passed on to `play`.
    pub fn plan(&mut self, wanted: usize, ran_dry: bool) -> Planned {
        let queued = self.consumer.slots();
        let margin = queued as f32 - wanted as f32;
        let smoothed = match self.smoothed_margin {
            Some(previous) => smooth(previous, margin),
            None => margin,
        };
        self.smoothed_margin = Some(smoothed);
        let mut control = Control { cushion: self.cushion.frames, smoothed_margin: smoothed };
        let mut bounds = self.bounds;
        // A stream that starts together with the capture packets, or that lost some of them, gets its margin from
        // a gap in the ring. With the slack it would win it back with held samples for seconds, and skipping
        // samples would take it away again.
        if self.since_gap < START_FRAMES {
            bounds.slack = 0;
            control.smoothed_margin = smoothed.min(bounds.high(control.cushion) as f32);
        }
        let plan = plan_render(queued, wanted, bounds, control);
        self.since_gap = if plan.underrun() { 0 } else { self.since_gap.saturating_add(plan.frames()) };
        let underrun = plan.underrun() || ran_dry;
        self.cushion.observe(&plan, underrun, self.bounds);
        Planned { plan, queued, underrun }
    }

    /// Carries out a plan: like `render`, but the caller fills only up to `Planned::frames`.
    pub fn play(&mut self, planned: Planned, mut write: impl FnMut(usize, &[f32])) -> usize {
        let Planned { plan, queued, underrun } = planned;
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
            if underrun {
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
        written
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
        (out, written)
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

    /// A renderer with slack after its first second, and the producer of its empty ring.
    fn running_with_slack() -> (rtrb::Producer<f32>, RingRenderer, Arc<Shared>) {
        let (mut p, c) = RingBuffer::new(8192);
        let shared = Arc::new(Shared::new(false));
        let mut r = RingRenderer::new(c, shared.clone(), true, false, RingBounds::new(0, 480).with_slack(546));
        for _ in 0..100 {
            push(&mut p, 480);
            assert_eq!(r.render(480, |_, _| {}), 480);
        }
        (p, r, shared)
    }

    fn push(p: &mut rtrb::Producer<f32>, frames: usize) {
        for _ in 0..frames {
            p.push(0.5).unwrap();
        }
    }

    #[test]
    fn a_device_with_slack_gets_less_instead_of_silence() {
        let (mut p, mut r, shared) = running_with_slack();
        let late = r.plan(480, false);
        assert_eq!(late.frames(), 0);
        assert_eq!(r.play(late, |_, _| panic!("nothing is queued")), 0);
        push(&mut p, 960);
        let next = r.plan(960, false);
        assert_eq!(next.frames(), 960);
        assert_eq!(r.play(next, |_, _| {}), 960);
        assert_eq!(shared.counts.underruns.load(Relaxed), 0);
    }

    #[test]
    fn a_device_that_ran_dry_is_an_underrun() {
        let (mut p, mut r, shared) = running_with_slack();
        push(&mut p, 480);
        let planned = r.plan(480, true);
        assert_eq!(planned.frames(), 480);
        r.play(planned, |_, _| {});
        assert_eq!(shared.counts.underruns.load(Relaxed), 1);
    }

    #[test]
    fn the_slack_is_left_alone_at_the_start() {
        let (mut p, c) = RingBuffer::new(8192);
        let shared = Arc::new(Shared::new(false));
        let mut r = RingRenderer::new(c, shared.clone(), true, false, RingBounds::new(0, 480).with_slack(546));
        push(&mut p, 1);
        let first = r.plan(480, false);
        assert_eq!(first.frames(), 480);
        r.play(first, |_, _| {});
        assert_eq!(shared.counts.underruns.load(Relaxed), 1);
    }

    #[test]
    fn lost_packets_do_not_lead_to_seconds_of_held_samples() {
        let (mut p, mut r, shared) = running_with_slack();
        let mut device = 1056;
        for i in 0..1000 {
            if !(50..52).contains(&i) {
                push(&mut p, 480);
            }
            device -= 480;
            let planned = r.plan(1056 - device, device == 0);
            device += planned.frames();
            r.play(planned, |_, _| {});
        }
        assert_eq!(device, 1056);
        assert!(shared.counts.slew_repeats.load(Relaxed) < 10);
        assert!(shared.counts.underruns.load(Relaxed) <= 2);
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
        assert_eq!(r.render(160, |_, _| panic!("muted output must not write")), 0);
    }
}
