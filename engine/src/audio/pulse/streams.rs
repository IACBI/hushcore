//! The capture and render threads. Each owns one `Simple` connection: `read` and `write` block, and
//! the server's clock paces them, so no thread waits on a timer. Nothing here allocates per period.

use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use anyhow::Result;
use libpulse_binding::def::BufferAttr;
use libpulse_binding::sample::{Format, Spec};
use libpulse_binding::stream::Direction;
use libpulse_simple_binding::Simple;
use rtrb::Consumer;

use crate::audio::core::ring::RingBounds;
use crate::audio::core::{spawn_with, Processor, RingRenderer, Shared, FAIL_CAPTURE, FAIL_MONITOR, FAIL_RENDER};

/// Capture and render period. Chosen by measurement in the Docker harness (docs/ and driver/linux/README).
pub const CAPTURE_PERIOD_MS: f32 = 5.0;
pub const RENDER_PERIOD_MS: f32 = 5.0;
/// Server-side playback buffer target: about two periods, so the server never starves between writes.
pub const PLAYBACK_TARGET_MS: f32 = 10.0;
/// The longest step of the server (see `measure_step`) that these buffers cover.
const COVERED_STEP_MS: f32 = 12.0;
/// How long `measure_step` listens at least and at most, from the first packet on.
const MEASURE: Duration = Duration::from_millis(100);
const MEASURE_LIMIT: Duration = Duration::from_secs(1);
/// The longest step that the buffers are made for: 8192 frames at 48 kHz, the most that PipeWire allows by default.
const MAX_STEP_MS: f32 = 171.0;
/// How long the render thread waits for the first captured packet before it starts anyway.
const FIRST_PACKET_DEADLINE: Duration = Duration::from_secs(2);

/// Ready signal per thread: the stream's latency in microseconds, or why it failed.
pub type Ready = Sender<Result<u64, String>>;

pub struct CaptureJob {
    pub simple: Simple,
    pub processor: Processor,
    pub shared: Arc<Shared>,
    pub frames: usize,
    pub ready: Ready,
}

pub struct RenderJob {
    pub simple: Simple,
    pub consumer: Consumer<f32>,
    pub shared: Arc<Shared>,
    pub stop: Arc<AtomicBool>,
    pub is_main: bool,
    pub muted: bool,
    pub bounds: RingBounds,
    pub frames: usize,
    pub ready: Ready,
}

/// Mono float32 native-endian frames per period.
pub fn period_frames(rate: u32, period_ms: f32) -> usize {
    crate::audio::core::ms_to_frames(period_ms, rate).max(1)
}

/// Bytes of one mono float32 frame count, as the server buffer attributes expect.
fn bytes(frames: usize) -> u32 {
    (frames * std::mem::size_of::<f32>()) as u32
}

pub fn float_spec(rate: u32) -> Spec {
    Spec { format: Format::FLOAT32NE, channels: 1, rate }
}

/// Recording: one period per read, with the fragment size set so each read returns exactly one period. The server
/// keeps two of its steps of `step` frames, and at least four periods.
pub fn capture_attr(frames: usize, step: usize) -> BufferAttr {
    BufferAttr {
        maxlength: bytes(frames * 4).max(bytes(step * 2)),
        tlength: u32::MAX,
        prebuf: u32::MAX,
        minreq: u32::MAX,
        fragsize: bytes(frames),
    }
}

/// Playback: a small server-side target and a small prebuffer, so latency stays near two periods. A server that
/// takes more than a period at once needs to find all of it, so a longer `step` comes on top.
pub fn playback_attr(frames: usize, step: usize, rate: u32) -> BufferAttr {
    let target = period_frames(rate, PLAYBACK_TARGET_MS) + if step > frames { step } else { 0 };
    BufferAttr {
        maxlength: u32::MAX,
        tlength: bytes(target),
        prebuf: bytes(frames),
        minreq: bytes(frames),
        fragsize: u32::MAX,
    }
}

/// The server moves audio in steps, and a program only learns their length by watching. PipeWire takes the shortest
/// one that a program asks for, but not below `default.clock.min-quantum`. That is 21 ms in virtual machines.
/// With buffers for 5 ms the output then runs dry in every step.
///
/// Reads from a fresh recording stream on a thread of its own, because a read may block for good. Sends the stream
/// back with the step in frames: `frames`, or more if these buffers do not cover it. The thread also ends, and lets go
/// of the microphone, when nobody waits for the result any more.
pub fn measure_step(simple: Simple, frames: usize, rate: u32) -> Result<Receiver<Result<(Simple, usize), String>>> {
    let (done, result) = channel();
    thread::Builder::new().name("hushcore-measure".into()).spawn(move || {
        let mut bytes = vec![0u8; frames * std::mem::size_of::<f32>()];
        let mut waits = Waits::new(Duration::from_secs_f64(frames as f64 / f64::from(rate) / 4.0));
        loop {
            let before = Instant::now();
            if let Err(e) = simple.read(&mut bytes) {
                let _ = done.send(Err(format!("capture read failed: {e}")));
                return;
            }
            if let Some(step) = waits.read(before, Instant::now()) {
                let _ = done.send(Ok((simple, step_frames(step, frames, rate))));
                return;
            }
        }
    })?;
    Ok(result)
}

/// Finds the time between the steps of the server: reads inside a step return at once, and the first one after it waits.
struct Waits {
    /// Reads that take less than this did not wait.
    shortest: Duration,
    /// When the first read returned, and when the last one that waited did.
    begun: Option<Instant>,
    last: Option<Instant>,
    between: Vec<Duration>,
}

impl Waits {
    fn new(shortest: Duration) -> Self {
        Self { shortest, begun: None, last: None, between: Vec::new() }
    }

    /// Takes the start and the end of a read. Returns the step once it has seen enough. That is the median, because
    /// a machine that stands still for a moment makes one step look long.
    fn read(&mut self, start: Instant, end: Instant) -> Option<Duration> {
        let begun = *self.begun.get_or_insert(end);
        if end - start >= self.shortest {
            if let Some(last) = self.last.replace(end) {
                self.between.push(end - last);
            }
        }
        let listened = end - begun;
        if (self.between.len() < 5 || listened < MEASURE) && listened < MEASURE_LIMIT {
            return None;
        }
        self.between.sort_unstable();
        // Without any wait the source delivers as fast as it is read, so there are no steps.
        Some(self.between.get(self.between.len().saturating_sub(1) / 2).copied().unwrap_or_default())
    }
}

/// A step that the normal buffers cover counts as one period. A longer one is rounded up to whole periods.
fn step_frames(step: Duration, frames: usize, rate: u32) -> usize {
    let ms = step.as_secs_f32() * 1000.0;
    if ms <= COVERED_STEP_MS {
        return frames;
    }
    ((ms.min(MAX_STEP_MS) * rate as f32 / 1000.0).ceil() as usize).next_multiple_of(frames)
}

pub fn spawn_capture(job: CaptureJob) -> Result<JoinHandle<()>> {
    Ok(thread::Builder::new().name("hushcore-capture".into()).spawn(move || capture_loop(job))?)
}

/// The thread hands the ring consumer back when it exits; one that cannot be created hands it back at once.
pub fn spawn_render(job: RenderJob) -> Result<JoinHandle<Consumer<f32>>, (anyhow::Error, Consumer<f32>)> {
    let name = if job.is_main { "hushcore-render" } else { "hushcore-monitor" };
    spawn_with(thread::Builder::new().name(name.into()), job, render_loop).map_err(|(e, job)| (e, job.consumer))
}

fn latency_us(simple: &Simple) -> u64 {
    simple.get_latency().map_or(0, |m| m.0)
}

fn capture_loop(job: CaptureJob) {
    let CaptureJob { simple, mut processor, shared, frames, ready } = job;
    let mut bytes = vec![0u8; frames * std::mem::size_of::<f32>()];
    let mut announced = false;
    while !shared.stop.load(Relaxed) {
        if let Err(e) = simple.read(&mut bytes) {
            if !announced {
                let _ = ready.send(Err(format!("capture read failed: {e}")));
            } else if !shared.stop.load(Relaxed) {
                shared.fail(FAIL_CAPTURE);
            }
            return;
        }
        if !announced {
            announced = true;
            let _ = ready.send(Ok(latency_us(&simple)));
        }
        processor.packet(frames, |offset, dst| decode(&bytes, offset, dst));
    }
}

/// Copies `dst.len()` frames starting at frame `offset` of `bytes` into `dst`.
fn decode(bytes: &[u8], offset: usize, dst: &mut [f32]) {
    let start = offset * 4;
    for (sample, raw) in dst.iter_mut().zip(bytes[start..].as_chunks::<4>().0) {
        *sample = f32::from_ne_bytes(*raw);
    }
}

fn encode(bytes: &mut [u8], offset: usize, samples: &[f32]) {
    for (i, sample) in samples.iter().enumerate() {
        let at = (offset + i) * 4;
        bytes[at..at + 4].copy_from_slice(&sample.to_ne_bytes());
    }
}

fn render_loop(job: RenderJob) -> Consumer<f32> {
    let RenderJob { simple, consumer, shared, stop, is_main, muted, bounds, frames, ready } = job;
    let mut ring = RingRenderer::new(consumer, shared.clone(), is_main, muted, bounds);
    if !is_main {
        // Audio queued before the monitor was enabled is stale.
        ring.drop_stale();
    } else {
        // Start only once capture has delivered audio, so the first writes do not find an empty ring.
        let deadline = Instant::now() + FIRST_PACKET_DEADLINE;
        while shared.proc_frames.load(Relaxed) == 0 && !stop.load(Relaxed) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(1));
        }
    }
    let mut bytes = vec![0u8; frames * std::mem::size_of::<f32>()];
    let mut announced = false;
    while !stop.load(Relaxed) {
        let written = ring.render(frames, |offset, samples| encode(&mut bytes, offset, samples));
        bytes[written * 4..].fill(0);
        if let Err(e) = simple.write(&bytes) {
            if !announced {
                let _ = ready.send(Err(format!("playback write failed: {e}")));
            } else if !stop.load(Relaxed) {
                if is_main {
                    shared.fail(FAIL_RENDER);
                } else {
                    shared.monitor_active.store(false, Relaxed);
                    shared.fail(FAIL_MONITOR);
                }
            }
            break;
        }
        if !announced {
            announced = true;
            let _ = ready.send(Ok(latency_us(&simple)));
        }
    }
    ring.into_consumer()
}

/// Opens one connection for a stream on the control thread, so a refused device is reported
/// synchronously from `Session::start`.
pub fn open(direction: Direction, device: &str, label: &str, rate: u32, attr: &BufferAttr) -> Result<Simple> {
    let spec = float_spec(rate);
    Simple::new(None, "HushCore", direction, Some(device), label, &spec, None, Some(attr))
        .map_err(|e| anyhow::anyhow!("cannot open {label} on \"{device}\": {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The step found when the server delivers audio every `step` ms, it is read in periods of 5 ms, and every seventh
    /// read returns `late` ms too late.
    fn measured(step: f64, late: f64) -> usize {
        measured_with_stall(step, late, f64::INFINITY, 0.0)
    }

    /// The same, and the machine stands still for `stall` ms at the time `from`.
    fn measured_with_stall(step: f64, late: f64, from: f64, stall: f64) -> usize {
        let begun = Instant::now();
        let at = |ms: f64| begun + Duration::from_secs_f64(ms / 1000.0);
        let mut waits = Waits::new(Duration::from_micros(1250));
        let mut now = 3.0_f64;
        for n in 1.. {
            let there = (f64::from(n) * 5.0 / step).ceil() * step;
            let mut end = now.max(there) + 0.05 + if n % 7 == 0 { late } else { 0.0 };
            if now <= from && end > from {
                end = end.max(from + stall);
            }
            if let Some(found) = waits.read(at(now), at(end)) {
                return step_frames(found, 240, 48_000);
            }
            now = end;
        }
        unreachable!()
    }

    #[test]
    fn a_short_step_changes_nothing() {
        for step in [1.0, 64.0 / 48.0, 5.0, 256.0 / 48.0, 512.0 / 48.0] {
            assert_eq!(measured(step, 0.0), 240, "{step} ms");
        }
        assert_eq!(measured(5.0, 4.0), 240);
        let (attr, rate) = (playback_attr(240, 240, 48_000), 48_000);
        assert_eq!(attr.tlength, bytes(period_frames(rate, PLAYBACK_TARGET_MS)));
        assert_eq!(capture_attr(240, 240).maxlength, bytes(960));
    }

    #[test]
    fn a_stall_does_not_look_like_a_long_step() {
        for stall in (1..=300).map(f64::from) {
            for from in 0..150 {
                for step in [256.0 / 48.0, 512.0 / 48.0] {
                    let found = measured_with_stall(step, 0.0, f64::from(from), stall);
                    assert_eq!(found, 240, "{step} ms, {stall} ms at {from}");
                }
                let found = measured_with_stall(1024.0 / 48.0, 0.0, f64::from(from), stall);
                assert!((1024..=1440).contains(&found), "{found}: {stall} ms at {from}");
            }
        }
    }

    #[test]
    fn a_source_without_steps_ends_the_measurement() {
        let begun = Instant::now();
        let mut waits = Waits::new(Duration::from_millis(1));
        let found = (0..).find_map(|n| {
            let at = begun + Duration::from_micros(n * 10);
            waits.read(at, at)
        });
        assert_eq!(step_frames(found.unwrap(), 240, 48_000), 240);
        assert_eq!(step_frames(Duration::from_secs(1), 240, 48_000), 8400);
    }

    #[test]
    fn a_long_step_is_found_and_fits_into_the_buffers() {
        for quantum in [1024, 2048, 4096, 8192] {
            let step = measured(f64::from(quantum) / 48.0, 0.0);
            assert!((quantum as usize..=quantum as usize + 480).contains(&step), "{quantum}: {step}");
            assert!(playback_attr(240, step, 48_000).tlength >= bytes(quantum as usize + 480));
            assert!(capture_attr(240, step).maxlength >= bytes(2 * quantum as usize));
        }
    }
}
