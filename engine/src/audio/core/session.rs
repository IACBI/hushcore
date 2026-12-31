//! Pieces of a running session that do not depend on the OS: ring construction, the status thread,
//! and the hand-off of device failures to the supervisor in `main.rs`.

use std::sync::atomic::{AtomicBool, Ordering::{AcqRel, Relaxed, Release}};
use std::sync::mpsc::{channel, Sender};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use rtrb::{Consumer, Producer, RingBuffer};

use super::ring::{frames_to_ms, RingBounds};
use super::state::{Shared, FAIL_CAPTURE, FAIL_MONITOR, FAIL_NONE, FAIL_RENDER};
use crate::ipc::{Event, Inbound, Status};

const STATUS_INTERVAL: Duration = Duration::from_millis(33);

/// Where a session reports. `control` receives `Inbound::DeviceLost` so the supervisor can restart;
/// diagnostics callers that do not supervise pass a sender whose receiver they ignore.
#[derive(Clone)]
pub struct SessionLinks {
    pub events: Sender<Event>,
    pub control: Sender<Inbound>,
    /// Tags `DeviceLost`, so a failure from a session that was already replaced is ignored.
    pub session_id: u64,
}

pub fn ms_to_frames(ms: f32, rate: u32) -> usize {
    (ms * rate as f32 / 1000.0).round() as usize
}

pub struct Rings {
    pub main_producer: Producer<f32>,
    pub main_consumer: Consumer<f32>,
    pub monitor_producer: Producer<f32>,
    pub monitor_consumer: Consumer<f32>,
    pub bounds: RingBounds,
}

/// Builds the capture-to-render rings for the negotiated periods. The main ring is pre-filled with
/// `prefill_periods` render periods of silence (see `ring::RingBounds`). Sized for a render
/// callback that asks for up to two periods; see `make_rings_for_buffer` when the device buffer is known.
pub fn make_rings(rate: u32, capture_ms: f32, render_ms: f32, prefill_periods: f32) -> Rings {
    make_rings_for_buffer(rate, capture_ms, render_ms, prefill_periods, 2 * ms_to_frames(render_ms, rate))
}

/// Like `make_rings`, for a render callback that can ask for up to `render_buffer_frames` at once
/// (WASAPI shared mode asks for the whole free buffer, which may exceed two periods).
pub fn make_rings_for_buffer(
    rate: u32,
    capture_ms: f32,
    render_ms: f32,
    prefill_periods: f32,
    render_buffer_frames: usize,
) -> Rings {
    let prefill = (ms_to_frames(render_ms, rate) as f32 * prefill_periods).round() as usize;
    let bounds = RingBounds::new(prefill, ms_to_frames(capture_ms, rate).max(1));
    let capacity = bounds.capacity(render_buffer_frames.max(2 * ms_to_frames(render_ms, rate)));
    let (mut main_producer, main_consumer) = RingBuffer::<f32>::new(capacity);
    let (monitor_producer, monitor_consumer) = RingBuffer::<f32>::new(capacity);
    for _ in 0..bounds.target {
        let _ = main_producer.push(0.0);
    }
    Rings { main_producer, main_consumer, monitor_producer, monitor_consumer, bounds }
}

pub struct StatusParams {
    pub shared: Arc<Shared>,
    pub links: SessionLinks,
    pub rate: u32,
    pub capture_ms: f32,
    pub render_ms: f32,
}

/// Starts the status thread and then announces the session with `started`. Without this thread nothing would
/// report a lost device, so a session that cannot have one must not be announced: on `Err` nothing was sent
/// and the caller tears the session down. No `status` event is sent before `started`.
pub fn spawn_status(params: StatusParams, started: Event) -> Result<JoinHandle<()>> {
    let events = params.links.events.clone();
    let (announced, wait) = channel::<()>();
    let handle = thread::Builder::new()
        .name("hushcore-status".into())
        .spawn(move || {
            if wait.recv().is_ok() {
                status_loop(params);
            }
        })
        .context("cannot start the status thread")?;
    let _ = events.send(started);
    let _ = announced.send(());
    Ok(handle)
}

/// Runs `run(payload)` on a new thread. When the thread cannot be created the payload comes back with the
/// error, so what it holds (the monitor's ring, which exists only once per session) is not lost.
pub fn spawn_with<T, R, F>(builder: thread::Builder, payload: T, run: F) -> Result<JoinHandle<R>, (anyhow::Error, T)>
where
    T: Send + 'static,
    R: Send + 'static,
    F: FnOnce(T) -> R + Send + 'static,
{
    let slot = Arc::new(Mutex::new(Some(payload)));
    let taken = slot.clone();
    let take = |slot: &Mutex<Option<T>>| slot.lock().unwrap_or_else(PoisonError::into_inner).take();
    match builder.spawn(move || run(take(&taken).expect("only this thread takes the payload"))) {
        Ok(handle) => Ok(handle),
        Err(e) => {
            let payload = take(&slot).expect("the thread never ran");
            Err((anyhow::Error::new(e).context("cannot start an audio thread"), payload))
        }
    }
}

/// Waits up to `limit` for a thread to end. `Err` returns the handle of one that is still running: a thread
/// blocked in an OS call on a dead device must not hang the control thread.
pub fn join_within<T>(handle: JoinHandle<T>, limit: Duration) -> std::result::Result<Option<T>, JoinHandle<T>> {
    let deadline = Instant::now() + limit;
    while !handle.is_finished() {
        if Instant::now() >= deadline {
            return Err(handle);
        }
        thread::sleep(Duration::from_millis(5));
    }
    Ok(handle.join().ok())
}

/// Notices a stream that stopped moving, from a counter it advances.
pub struct Progress {
    last: u64,
    since: Instant,
}

impl Progress {
    pub fn new(count: u64, now: Instant) -> Self {
        Self { last: count, since: now }
    }

    /// Records the counter; true when it has not changed for `limit`.
    pub fn stalled(&mut self, count: u64, now: Instant, limit: Duration) -> bool {
        if count != self.last {
            self.last = count;
            self.since = now;
        }
        now.saturating_duration_since(self.since) >= limit
    }
}

/// Emits `stopped` exactly once per session, from whichever path gets there first.
#[derive(Clone, Default)]
pub struct StoppedOnce(Arc<AtomicBool>);

impl StoppedOnce {
    pub fn emit(&self, events: &Sender<Event>) {
        if !self.0.swap(true, AcqRel) {
            let _ = events.send(Event::Stopped);
        }
    }

    /// Marks the session as already announced, so teardown stays silent (failed start, restart).
    pub fn suppress(&self) {
        self.0.store(true, Release);
    }
}

fn finite_or(value: f32, fallback: f32) -> f32 {
    if value.is_finite() {
        value
    } else {
        fallback
    }
}

fn status_loop(p: StatusParams) {
    let mut last_ns = 0u64;
    let mut last_frames = 0u64;
    let mut cpu = 0.0f32;
    let mut have_cpu = false;

    while !p.shared.stop.load(Relaxed) {
        thread::sleep(STATUS_INTERVAL);
        if p.shared.stop.load(Relaxed) {
            break;
        }

        let failed = p.shared.failed.swap(FAIL_NONE, Relaxed);
        if failed & FAIL_MONITOR != 0 {
            let _ = p.links.events.send(Event::Error { message: "monitor output device lost".into(), fatal: false });
        }
        if failed & (FAIL_CAPTURE | FAIL_RENDER) != 0 {
            let which = match (failed & FAIL_CAPTURE != 0, failed & FAIL_RENDER != 0) {
                (true, true) => "input and output devices",
                (true, false) => "input device",
                _ => "output device",
            };
            // The streams are unusable; stop them and let the supervisor reopen the devices.
            p.shared.stop.store(true, Release);
            let _ = p.links.control.send(Inbound::DeviceLost {
                session: p.links.session_id,
                reason: format!("{which} lost"),
            });
            break;
        }

        let ns = p.shared.proc_ns.load(Relaxed);
        let frames = p.shared.proc_frames.load(Relaxed);
        let (delta_ns, delta_frames) = (ns - last_ns, frames - last_frames);
        last_ns = ns;
        last_frames = frames;
        if delta_frames > 0 {
            let block_ns = delta_frames as f64 / p.rate as f64 * 1e9;
            let instant = (delta_ns as f64 / block_ns * 100.0) as f32;
            cpu = if have_cpu { cpu * 0.7 + instant * 0.3 } else { instant };
            have_cpu = true;
        }

        let metrics = p.shared.mailbox.lock().map(|m| m.clone()).unwrap_or_default();
        let fill_frames = f32::from_bits(p.shared.render_fill_bits.load(Relaxed));
        let chain_samples = p.shared.chain_latency_samples.load(Relaxed) as f32;
        let latency_ms =
            p.capture_ms + p.render_ms + frames_to_ms(fill_frames, p.rate) + frames_to_ms(chain_samples, p.rate);

        let status = Status {
            input_rms: finite_or(metrics.input_rms_db, -120.0),
            output_rms: finite_or(metrics.output_rms_db, -120.0),
            gate_state: metrics.gate_open,
            fft_data: metrics.fft.iter().map(|v| finite_or(*v, 0.0)).collect(),
            clipping: metrics.clipping,
            cpu_load: finite_or(cpu, 0.0).clamp(0.0, 100.0),
            latency_ms: finite_or(latency_ms, 0.0),
            sample_rate: p.rate,
            xruns: p.shared.diagnostics().xruns(),
        };
        if p.links.events.send(Event::Status(status)).is_err() {
            break;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn started() -> Event {
        Event::Started { sample_rate: 48_000, mode: "shared", input_period_ms: 10.0, output_period_ms: 10.0, latency_ms: 30.0 }
    }

    #[test]
    fn started_is_announced_before_the_first_status() {
        let (etx, erx) = channel();
        let (ctx, _crx) = channel();
        let shared = Arc::new(Shared::new(false));
        let handle = spawn_status(
            StatusParams {
                shared: shared.clone(),
                links: SessionLinks { events: etx, control: ctx, session_id: 1 },
                rate: 48_000,
                capture_ms: 10.0,
                render_ms: 10.0,
            },
            started(),
        )
        .unwrap();
        assert!(matches!(erx.recv_timeout(Duration::from_secs(5)), Ok(Event::Started { .. })));
        assert!(matches!(erx.recv_timeout(Duration::from_secs(5)), Ok(Event::Status(_))));
        shared.stop.store(true, Release);
        handle.join().unwrap();
    }

    #[test]
    fn a_thread_that_cannot_start_gives_its_payload_back() {
        // No system can reserve an exabyte of stack.
        let impossible = thread::Builder::new().stack_size(1 << 60);
        let (_, payload) = spawn_with(impossible, String::from("ring"), |s| s.len()).expect_err("must not start");
        assert_eq!(payload, "ring");
        assert_eq!(spawn_with(thread::Builder::new(), payload, |s| s.len()).unwrap().join().unwrap(), 4);
    }

    #[test]
    fn joining_a_blocked_thread_gives_up_and_returns_the_handle() {
        let (release, blocked) = channel::<()>();
        let handle = thread::spawn(move || {
            let _ = blocked.recv();
            7
        });
        let handle = join_within(handle, Duration::from_millis(20)).expect_err("still blocked");
        drop(release);
        assert_eq!(join_within(handle, Duration::from_secs(5)).unwrap(), Some(7));
    }

    #[test]
    fn progress_reports_a_stall_only_after_the_limit() {
        let t = Instant::now();
        let limit = Duration::from_millis(500);
        let mut progress = Progress::new(0, t);
        assert!(!progress.stalled(1, t + limit, limit));
        assert!(!progress.stalled(1, t + limit * 2 - Duration::from_millis(1), limit));
        assert!(progress.stalled(1, t + limit * 2, limit));
        assert!(!progress.stalled(2, t + limit * 3, limit));
    }

    #[test]
    fn rings_are_prefilled_to_target() {
        let rings = make_rings(48_000, 10.0, 10.0, 0.5);
        assert_eq!(rings.bounds.target, 240);
        assert_eq!(rings.main_consumer.slots(), 240);
        assert_eq!(rings.monitor_consumer.slots(), 0);
    }

    #[test]
    fn device_failure_goes_to_the_supervisor_not_as_stopped() {
        let (etx, erx) = channel();
        let (ctx, crx) = channel();
        let shared = Arc::new(Shared::new(false));
        shared.fail(FAIL_RENDER);
        let handle = spawn_status(StatusParams {
            shared: shared.clone(),
            links: SessionLinks { events: etx, control: ctx, session_id: 7 },
            rate: 48_000,
            capture_ms: 10.0,
            render_ms: 10.0,
        }, started())
        .unwrap();
        handle.join().unwrap();
        assert!(shared.stop.load(Relaxed));
        match crx.try_recv() {
            Ok(Inbound::DeviceLost { session, reason }) => {
                assert_eq!(session, 7);
                assert_eq!(reason, "output device lost");
            }
            other => panic!("expected DeviceLost, got {other:?}"),
        }
        assert!(erx.try_iter().all(|e| !matches!(e, Event::Stopped)));
    }

    #[test]
    fn monitor_failure_does_not_hide_a_main_failure() {
        let (etx, erx) = channel();
        let (ctx, crx) = channel();
        let shared = Arc::new(Shared::new(false));
        shared.fail(FAIL_MONITOR);
        shared.fail(FAIL_CAPTURE);
        let handle = spawn_status(StatusParams {
            shared,
            links: SessionLinks { events: etx, control: ctx, session_id: 3 },
            rate: 48_000,
            capture_ms: 10.0,
            render_ms: 10.0,
        }, started())
        .unwrap();
        handle.join().unwrap();
        assert!(matches!(crx.try_recv(), Ok(Inbound::DeviceLost { reason, .. }) if reason == "input device lost"));
        assert!(erx.try_iter().any(|e| matches!(e, Event::Error { message, .. } if message == "monitor output device lost")));
    }

    #[test]
    fn stopped_is_emitted_once() {
        let (tx, rx) = channel();
        let once = StoppedOnce::default();
        once.emit(&tx);
        once.emit(&tx);
        assert_eq!(rx.try_iter().count(), 1);
        let silent = StoppedOnce::default();
        silent.suppress();
        silent.emit(&tx);
        assert_eq!(rx.try_iter().count(), 0);
    }
}
