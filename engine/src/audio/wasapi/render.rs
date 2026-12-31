//! Render thread: pops mono frames from the ring in its event callback and writes them to the endpoint.
//! Used for the main output and, with `is_main == false`, for the monitor stream.

use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::sync::mpsc::Sender;
use std::sync::Arc;
use std::thread::{self, JoinHandle};

use rtrb::Consumer;
use windows::Win32::Media::Audio::{IAudioClient, IAudioRenderClient};

use super::clients::{InitKind, Opened};
use super::com::{buffer_slice, is_alive, ComInit, EventStall, MmcssGuard, MtaPayload, Wait, EVENT_WAIT_MS};
use super::format::{write_mono, StreamFormat};
use super::clients::SILENT_FLAG;
use crate::audio::core::ring::RingBounds;
use crate::audio::core::{ms_to_frames, spawn_with, RingRenderer, Shared, FAIL_MONITOR, FAIL_RENDER};

pub struct RenderJob {
    pub opened: Opened,
    pub consumer: Consumer<f32>,
    pub shared: Arc<Shared>,
    pub stop: Arc<AtomicBool>,
    pub is_main: bool,
    pub muted: bool,
    pub bounds: RingBounds,
    pub ready: Sender<Result<(), String>>,
}

/// The thread hands the ring consumer back when it exits, so the monitor can be restarted later. A thread that
/// cannot be created hands it back at once.
pub fn spawn(job: RenderJob) -> Result<JoinHandle<Consumer<f32>>, (anyhow::Error, Consumer<f32>)> {
    let name = if job.is_main { "hushcore-render" } else { "hushcore-monitor" };
    let builder = thread::Builder::new().name(name.into());
    spawn_with(builder, MtaPayload(job), |payload| run(payload.0)).map_err(|(e, payload)| (e, payload.0.consumer))
}

fn run(job: RenderJob) -> Consumer<f32> {
    let _com = match ComInit::new() {
        Ok(c) => c,
        Err(e) => {
            let _ = job.ready.send(Err(format!("{e:#}")));
            return job.consumer;
        }
    };
    let _mmcss = MmcssGuard::enter_pro_audio();
    // Moved into locals declared after `_com`, so the COM objects are released before CoUninitialize.
    let RenderJob { opened, consumer, shared, stop, is_main, muted, bounds, ready } = job;
    let service = match opened.render_service() {
        Ok(service) => service,
        Err(e) => {
            let _ = ready.send(Err(format!("{e:#}")));
            return consumer;
        }
    };

    let exclusive = opened.init == InitKind::Exclusive;
    let period = ms_to_frames(opened.period_ms, opened.format.sample_rate);
    let slack = if exclusive { 0 } else { slack(opened.buffer_frames as usize, period) };
    let mut ring = RingRenderer::new(consumer, shared.clone(), is_main, muted, bounds.with_slack(slack));
    if !is_main {
        // Audio queued before the monitor was enabled is stale; drop it before playing anything.
        ring.drop_stale();
    }

    let mut renderer = Renderer {
        client: opened.client,
        service,
        ring,
        format: opened.format,
        buffer_frames: opened.buffer_frames,
        exclusive,
        has_slack: slack > 0,
    };

    // Event-driven render streams must hold data before Start; one full buffer of silence does that.
    if let Err(e) = renderer.prefill_silence() {
        let _ = ready.send(Err(format!("render prefill failed: {e}")));
        return renderer.into_consumer();
    }
    // Start only once capture has delivered audio, so the first callbacks do not find an empty ring.
    if is_main {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        // proc_frames moves only after a whole packet is in the ring, unlike capture_packets.
        while shared.proc_frames.load(Relaxed) == 0
            && !stop.load(Relaxed)
            && std::time::Instant::now() < deadline
        {
            std::thread::sleep(std::time::Duration::from_millis(1));
        }
    }
    // SAFETY: the client is initialised on the control thread and started exactly once here.
    if let Err(e) = unsafe { renderer.client.Start() } {
        let _ = ready.send(Err(format!("render start failed: {e}")));
        return renderer.into_consumer();
    }
    let _ = ready.send(Ok(()));

    let mut stall = EventStall::default();
    let mut failed = false;
    while !stop.load(Relaxed) {
        let alive = match opened.event.wait(EVENT_WAIT_MS) {
            Wait::Signaled => {
                stall.signalled();
                stop.load(Relaxed) || renderer.tick().is_ok()
            }
            Wait::TimedOut => !stall.timed_out() && is_alive(&renderer.client),
            Wait::Failed => false,
        };
        if !alive {
            failed = true;
            break;
        }
    }
    if failed {
        if is_main {
            shared.fail(FAIL_RENDER);
        } else {
            shared.monitor_active.store(false, Relaxed);
            shared.fail(FAIL_MONITOR);
        }
    }
    // SAFETY: stopping a started client is always valid; errors on the way out have no recovery.
    let _ = unsafe { renderer.client.Stop() };
    renderer.into_consumer()
}

/// A shared stream plays one period between two events, and its buffer is longer than that. The rest is slack,
/// less a small reserve for a rate conversion that takes a few frames more and for a thread that wakes up late.
fn slack(buffer_frames: usize, period: usize) -> usize {
    buffer_frames.saturating_sub(period + period / 16)
}

struct Renderer {
    client: IAudioClient,
    service: IAudioRenderClient,
    ring: RingRenderer,
    format: StreamFormat,
    buffer_frames: u32,
    exclusive: bool,
    /// On time, a stream with slack always has something left to play.
    has_slack: bool,
}

impl Renderer {
    fn into_consumer(self) -> Consumer<f32> {
        self.ring.into_consumer()
    }

    fn prefill_silence(&mut self) -> std::result::Result<(), String> {
        let frames = self.buffer_frames;
        // SAFETY: GetBuffer for the full buffer size is valid before Start; the slice is used only until release.
        let ptr = unsafe { self.service.GetBuffer(frames) }.map_err(|e| e.to_string())?;
        let bytes = frames as usize * self.format.frame_bytes();
        // SAFETY: GetBuffer returned `frames` frames, i.e. `bytes` bytes, valid until ReleaseBuffer.
        match unsafe { buffer_slice(ptr, bytes) } {
            Some(dst) => dst.fill(0),
            None => return Err("null render buffer".into()),
        }
        // SAFETY: releases the exact count obtained from GetBuffer.
        unsafe { self.service.ReleaseBuffer(frames, SILENT_FLAG) }.map_err(|e| e.to_string())
    }

    /// One event callback: fill the free part of the device buffer, or as much of it as there is audio while the
    /// slack lasts. `Err` means the device is gone.
    fn tick(&mut self) -> std::result::Result<(), ()> {
        // Exclusive streams are event-driven on whole buffers: each event frees one full period, and
        // GetCurrentPadding reports the occupied buffer, not free space, so it is only used in shared mode.
        let padding = if self.exclusive {
            0
        } else {
            // SAFETY: plain query on the started render client.
            unsafe { self.client.GetCurrentPadding() }.map_err(|_| ())?
        };
        let wanted = self.buffer_frames.saturating_sub(padding) as usize;
        if wanted == 0 {
            return Ok(());
        }

        let planned = self.ring.plan(wanted, self.has_slack && padding == 0);
        let frames = planned.frames();
        if frames == 0 {
            self.ring.play(planned, |_, _| {});
            return Ok(());
        }
        let format = self.format;
        let frame_bytes = format.frame_bytes();
        // SAFETY: the padding query says `wanted` frames are free, and a plan never has more than that; the slice
        // ends at ReleaseBuffer below.
        let ptr = unsafe { self.service.GetBuffer(frames as u32) }.map_err(|_| ())?;
        let dst = unsafe { buffer_slice(ptr, frames * frame_bytes) }.ok_or(())?;
        let written = self.ring.play(planned, |offset, samples| {
            write_mono(&mut dst[offset * frame_bytes..(offset + samples.len()) * frame_bytes], samples, &format);
        });
        dst[written * frame_bytes..].fill(0);

        let flags = if written == 0 { SILENT_FLAG } else { 0 };
        // SAFETY: releases exactly the frames obtained from GetBuffer above.
        unsafe { self.service.ReleaseBuffer(frames as u32, flags) }.map_err(|_| ())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slack_leaves_a_period_and_a_reserve_in_the_buffer() {
        assert_eq!(slack(1056, 480), 546);
        assert_eq!(slack(480, 480), 0);
    }
}
