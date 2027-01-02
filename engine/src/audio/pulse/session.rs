//! A running PulseAudio-protocol session: the record and playback connections, their threads, the
//! monitor, and the status thread. The control thread drives this; audio threads never block on it.

use std::sync::atomic::{AtomicBool, Ordering::{Relaxed, Release}};
use std::sync::mpsc::{channel, Receiver};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use anyhow::{anyhow, bail, Context, Result};
use libpulse_binding::stream::Direction;
use rtrb::Consumer;

use super::connection::{Node, Server, ServerInfo};
use super::devices::{resolve_input, resolve_monitor, resolve_output};
use super::modules;
use super::streams::{self, CaptureJob, RenderJob, CAPTURE_PERIOD_MS, RENDER_PERIOD_MS};
use crate::audio::core::ring::{frames_to_ms, RingBounds};
use crate::audio::core::{
    join_within, make_rings, spawn_status, Controller, Diagnostics, Processor, Progress, SessionLinks, Shared,
    StartRequest, StatusParams, StoppedOnce, FAIL_CAPTURE, FAIL_RENDER,
};
use crate::ipc::Event;

const READY_TIMEOUT: Duration = Duration::from_secs(5);
/// Without a captured packet, or a finished write, for this long the device is treated as lost.
/// `pa_simple_read` does not return when its source is unloaded and `pa_simple_write` does not return when
/// its sink stops draining, so a device loss shows up only as a stall.
const STALL_LIMIT: Duration = Duration::from_millis(500);
/// The write limit during the first seconds. The first writes only fill the server's buffer; a Bluetooth
/// sink that wakes from suspend may take seconds before it drains any of it.
const RENDER_START_LIMIT: Duration = Duration::from_secs(5);
const WATCHDOG_TICK: Duration = Duration::from_millis(50);
/// How often the watchdog asks the server whether the devices are still listed.
const PRESENCE_INTERVAL: Duration = Duration::from_millis(250);
/// How long teardown waits for a thread before leaving it behind, blocked in a call to the server.
const JOIN_LIMIT: Duration = Duration::from_secs(1);
/// Settle time before the first latency read, so the server has started both streams.
const LATENCY_SETTLE: Duration = Duration::from_millis(150);
/// Target fill in render periods. Tuned by the Docker harness; see driver/linux/README.md.
pub const RING_PREFILL_PERIODS: f32 = 1.0;

struct MonitorRun {
    stop: Arc<AtomicBool>,
    thread: JoinHandle<Consumer<f32>>,
}

pub struct Session {
    shared: Arc<Shared>,
    links: SessionLinks,
    stopped: StoppedOnce,
    rate: u32,
    bounds: RingBounds,
    frames: usize,
    /// What the server delivers at once when the session starts, in frames. The output is taken to have the same.
    step: usize,
    capture_thread: Option<JoinHandle<()>>,
    render_thread: Option<JoinHandle<Consumer<f32>>>,
    status_thread: Option<JoinHandle<()>>,
    watchdog_thread: Option<JoinHandle<()>>,
    monitor: Option<MonitorRun>,
    monitor_consumer: Option<Consumer<f32>>,
    /// A stopped monitor whose thread is still blocked in a write. It holds the ring until it returns.
    stuck_monitor: Option<JoinHandle<Consumer<f32>>>,
}

/// Reports a lost device and exits. Two signals: capture or render stalled for its limit, and the
/// server no longer listing the input or the output by name. The second matters because the server
/// moves a stream whose device vanished to the default device, so capture keeps running on silence.
/// The watchdog has its own server connection, so it never touches the audio streams.
fn spawn_watchdog(shared: Arc<Shared>, input: String, output: String) -> Result<JoinHandle<()>> {
    let thread = thread::Builder::new()
        .name("hushcore-watchdog".into())
        .spawn(move || {
            let mut server: Option<Server> = Server::connect().ok();
            let mut captured = Progress::new(shared.proc_frames.load(Relaxed), Instant::now());
            let mut rendered = Progress::new(shared.counts.render_callbacks.load(Relaxed), Instant::now());
            let begun = Instant::now();
            let mut last_presence = begun;
            while !shared.stop.load(Relaxed) {
                thread::sleep(WATCHDOG_TICK);
                let now = Instant::now();
                if captured.stalled(shared.proc_frames.load(Relaxed), now, STALL_LIMIT) {
                    shared.fail(FAIL_CAPTURE);
                    return;
                }
                if rendered.stalled(shared.counts.render_callbacks.load(Relaxed), now, render_limit(now - begun)) {
                    shared.fail(FAIL_RENDER);
                    return;
                }
                if last_presence.elapsed() >= PRESENCE_INTERVAL {
                    last_presence = Instant::now();
                    match server.as_mut().map(|s| presence(s, &input, &output)) {
                        Some(Ok((true, true))) => {}
                        Some(Ok((false, _))) => {
                            shared.fail(FAIL_CAPTURE);
                            return;
                        }
                        Some(Ok((true, false))) => {
                            shared.fail(FAIL_RENDER);
                            return;
                        }
                        _ => {
                            // The server is gone, or the connection to it is; the streams are too.
                            shared.fail(FAIL_CAPTURE);
                            return;
                        }
                    }
                }
            }
        })
        .context("cannot start the watchdog thread")?;
    Ok(thread)
}

/// How long a write may take, `running` after the watchdog started.
fn render_limit(running: Duration) -> Duration {
    if running < RENDER_START_LIMIT { RENDER_START_LIMIT } else { STALL_LIMIT }
}

/// Whether the input source and the output sink are still listed, as (input, output).
fn presence(server: &mut Server, input: &str, output: &str) -> Result<(bool, bool)> {
    let info = server.server_info()?;
    let has_input = server.sources(&info)?.iter().any(|n| n.pulse_name == input);
    let has_output = server.sinks(&info)?.iter().any(|n| n.pulse_name == output);
    Ok((has_input, has_output))
}

/// The server's devices and defaults, read in one pass.
struct Snapshot {
    info: ServerInfo,
    sinks: Vec<Node>,
    sources: Vec<Node>,
}

fn snapshot(server: &mut Server) -> Result<Snapshot> {
    let info = server.server_info()?;
    let sinks = server.sinks(&info)?;
    let sources = server.sources(&info)?;
    Ok(Snapshot { info, sinks, sources })
}

impl Session {
    /// Opens the streams and starts their threads. This backend has no exclusive mode, so an
    /// exclusive request runs shared and `started.mode` says so.
    pub fn start(req: &StartRequest, controller: &Arc<Controller>, links: &SessionLinks) -> Result<Session> {
        let mut server = Server::connect()?;
        let mut snap = snapshot(&mut server)?;
        // An empty output means the HushCore pair: create whichever half is missing (see modules.rs).
        if req.output.trim().is_empty() && modules::ensure_pair(&mut server, &snap.info)? {
            snap = snapshot(&mut server)?;
        }
        let input: Node = resolve_input(&snap.sources, &req.input)?.clone();
        let output: Node = resolve_output(&snap.sinks, &req.output, true)?.clone();
        drop(server);
        if input.rate == 0 {
            bail!("input device \"{}\" reports no sample rate", input.description);
        }
        let rate = input.rate;
        let frames = streams::period_frames(rate, CAPTURE_PERIOD_MS);
        let render_frames = streams::period_frames(rate, RENDER_PERIOD_MS);
        let open_capture = |step| {
            let attr = streams::capture_attr(frames, step);
            streams::open(Direction::Record, &input.pulse_name, "HushCore capture", rate, &attr)
        };
        let (mut capture, step) =
            await_ready(&streams::measure_step(open_capture(frames)?, frames, rate)?).context("capture did not start")?;
        if step > frames {
            capture = open_capture(step)?;
        }
        let step_ms = frames_to_ms(step as f32, rate);
        let playback = streams::open(
            Direction::Playback,
            &output.pulse_name,
            "HushCore output",
            rate,
            &streams::playback_attr(render_frames, step, rate),
        )?;

        let shared = Arc::new(Shared::new(req.mute_output));
        // Capture and playback take their long steps at unrelated moments, on average half a step apart.
        let prefill = RING_PREFILL_PERIODS.max(step_ms / RENDER_PERIOD_MS / 2.0);
        let rings = make_rings(rate, step_ms, RENDER_PERIOD_MS, prefill);
        let bounds = rings.bounds;
        let processor = Processor::new(
            rate,
            frames,
            rings.main_producer,
            rings.monitor_producer,
            shared.clone(),
            controller.clone(),
        );

        let (capture_ready, capture_rx) = channel();
        let (render_ready, render_rx) = channel();
        let capture_thread = streams::spawn_capture(CaptureJob {
            simple: capture,
            processor,
            shared: shared.clone(),
            frames,
            ready: capture_ready,
        })?;
        let render_thread = match streams::spawn_render(RenderJob {
            simple: playback,
            consumer: rings.main_consumer,
            shared: shared.clone(),
            stop: shared.stop.clone(),
            is_main: true,
            muted: shared.mute_output,
            bounds,
            frames: render_frames,
            ready: render_ready,
        }) {
            Ok(thread) => thread,
            Err((e, _)) => {
                // The capture thread already holds the input; release it before failing.
                shared.stop.store(true, Release);
                let _ = join_within(capture_thread, JOIN_LIMIT);
                return Err(e);
            }
        };

        let mut session = Session {
            shared: shared.clone(),
            links: links.clone(),
            stopped: StoppedOnce::default(),
            rate,
            bounds,
            frames,
            step,
            capture_thread: Some(capture_thread),
            render_thread: Some(render_thread),
            status_thread: None,
            watchdog_thread: None,
            monitor: None,
            monitor_consumer: Some(rings.monitor_consumer),
            stuck_monitor: None,
        };

        let input_us = match await_ready(&capture_rx) {
            Ok(us) => us,
            Err(e) => {
                session.abort();
                return Err(e.context("capture did not start"));
            }
        };
        let output_us = match await_ready(&render_rx) {
            Ok(us) => us,
            Err(e) => {
                session.abort();
                return Err(e.context("playback did not start"));
            }
        };
        thread::sleep(LATENCY_SETTLE);

        if let Err(e) = session.supervise(links, &input, &output, input_us + output_us) {
            session.abort();
            return Err(e);
        }
        Ok(session)
    }

    /// Starts the threads that notice a lost device, then announces the session.
    fn supervise(&mut self, links: &SessionLinks, input: &Node, output: &Node, latency_us: u64) -> Result<()> {
        let shared = &self.shared;
        let step_ms = frames_to_ms(self.step as f32, self.rate);
        self.watchdog_thread =
            Some(spawn_watchdog(shared.clone(), input.pulse_name.clone(), output.pulse_name.clone())?);
        let params = StatusParams {
            shared: shared.clone(),
            links: links.clone(),
            rate: self.rate,
            capture_ms: step_ms,
            render_ms: step_ms,
        };
        let started = Event::Started {
            sample_rate: self.rate,
            mode: "shared",
            input_period_ms: step_ms,
            output_period_ms: step_ms,
            latency_ms: latency_us as f32 / 1000.0,
        };
        self.status_thread = Some(spawn_status(params, started)?);
        Ok(())
    }

    /// Starts or stops the monitor stream. Replaces any monitor that is already running.
    pub fn set_monitor(&mut self, enabled: bool, device: &str) -> Result<()> {
        self.stop_monitor();
        if !enabled {
            return Ok(());
        }
        let mut server = Server::connect()?;
        let snap = snapshot(&mut server)?;
        drop(server);
        let output = resolve_monitor(&snap.sinks, device)?.clone();
        let playback = streams::open(
            Direction::Playback,
            &output.pulse_name,
            "HushCore monitor",
            self.rate,
            &streams::playback_attr(self.frames, self.step, self.rate),
        )?;
        if self.stuck_monitor.as_ref().is_some_and(JoinHandle::is_finished) {
            if let Some(thread) = self.stuck_monitor.take() {
                self.reclaim_monitor(thread);
            }
        }
        let consumer = self
            .monitor_consumer
            .take()
            .ok_or_else(|| anyhow!("the previous monitor output is still blocked; try again or restart the session"))?;

        let stop = Arc::new(AtomicBool::new(false));
        let (ready, ready_rx) = channel();
        let spawned = streams::spawn_render(RenderJob {
            simple: playback,
            consumer,
            shared: self.shared.clone(),
            stop: stop.clone(),
            is_main: false,
            muted: false,
            bounds: self.bounds,
            frames: self.frames,
            ready,
        });
        let thread = match spawned {
            Ok(thread) => thread,
            Err((e, consumer)) => {
                self.monitor_consumer = Some(consumer);
                return Err(e);
            }
        };
        match await_ready(&ready_rx) {
            Ok(_) => {
                self.shared.monitor_active.store(true, Release);
                self.monitor = Some(MonitorRun { stop, thread });
                Ok(())
            }
            Err(e) => {
                stop.store(true, Release);
                self.reclaim_monitor(thread);
                Err(e.context("monitor did not start"))
            }
        }
    }

    fn stop_monitor(&mut self) {
        self.shared.monitor_active.store(false, Release);
        if let Some(run) = self.monitor.take() {
            run.stop.store(true, Release);
            self.reclaim_monitor(run.thread);
        }
    }

    /// Takes the ring back from a monitor thread that was told to stop.
    fn reclaim_monitor(&mut self, thread: JoinHandle<Consumer<f32>>) {
        match join_within(thread, JOIN_LIMIT) {
            Ok(consumer) => self.monitor_consumer = consumer,
            Err(blocked) => self.stuck_monitor = Some(blocked),
        }
    }

    pub fn diagnostics(&self) -> Diagnostics {
        self.shared.diagnostics()
    }

    /// Stops threads and emits `stopped` once. Safe to call repeatedly.
    fn shutdown(&mut self) {
        self.shared.stop.store(true, Release);
        self.stop_monitor();
        let service = [self.status_thread.take(), self.watchdog_thread.take(), self.capture_thread.take()];
        for thread in service.into_iter().flatten() {
            let _ = join_within(thread, JOIN_LIMIT);
        }
        if let Some(thread) = self.render_thread.take() {
            let _ = join_within(thread, JOIN_LIMIT);
        }
        self.stopped.emit(&self.links.events);
    }

    /// Tear down after a failed start without announcing `stopped`.
    fn abort(&mut self) {
        self.stopped.suppress();
        self.shutdown();
    }

    pub fn stop(mut self) {
        self.shutdown();
    }

    /// Tears down without announcing `stopped`: the supervisor is about to reopen the devices.
    pub fn abandon(mut self) {
        self.abort();
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn await_ready<T>(rx: &Receiver<Result<T, String>>) -> Result<T> {
    match rx.recv_timeout(READY_TIMEOUT) {
        Ok(Ok(value)) => Ok(value),
        Ok(Err(message)) => Err(anyhow!(message)),
        Err(_) => Err(anyhow!("thread did not report readiness")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// When the watchdog reports a write that began at `from` and never returned.
    fn noticed_after(from: Duration) -> Duration {
        let begun = Instant::now();
        let mut rendered = Progress::new(0, begun);
        let mut at = Duration::ZERO;
        loop {
            at += WATCHDOG_TICK;
            let count = at.min(from).as_millis() as u64;
            if rendered.stalled(count, begun + at, render_limit(at)) {
                return at - from;
            }
        }
    }

    #[test]
    fn an_output_may_wake_up_slowly_but_a_later_stall_is_noticed_quickly() {
        assert!(noticed_after(Duration::ZERO) >= Duration::from_secs(5));
        assert!(noticed_after(Duration::from_secs(60)) <= STALL_LIMIT + WATCHDOG_TICK);
    }
}
