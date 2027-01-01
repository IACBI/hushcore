//! Long-run simulation of the capture-to-render ring under clock drift, jitter and period mismatch.
//! It drives `core::make_rings` and `core::RingRenderer` exactly as a backend does, on a simulated
//! clock, so drift policy regressions show up without audio hardware.

use std::sync::atomic::Ordering::Relaxed;
use std::sync::Arc;

use hushcore_engine::audio::core::{make_rings, RingRenderer, Shared};

const RATE: u32 = 48_000;

struct Scenario {
    name: &'static str,
    capture_ms: f32,
    render_ms: f32,
    prefill_periods: f32,
    /// Render clock speed relative to capture (1.001 = render 1000 ppm fast).
    render_speed: f64,
    /// Capture delivers this many packets at once (1 = no jitter).
    burst: u32,
    /// Each packet arrives up to this much later than its nominal time (scheduling jitter).
    jitter_ms: f64,
    /// Time from a packet's nominal arrival to the first render callback, in render periods.
    render_phase: f64,
    /// Frames the device can hold beyond one render period (0 = every callback fills a whole buffer). It asks for
    /// all of its free space and plays one period between two callbacks, as a shared WASAPI stream does.
    extra_buffer: usize,
    /// The render thread wakes up to this much later than the device's event.
    render_late_ms: f64,
    seconds: f64,
}

#[derive(Debug, Default)]
struct Outcome {
    underruns_after_warmup: u64,
    /// Underruns in the first 0.3 s, and after that.
    start_gaps: u64,
    gaps: u64,
    /// Periods in which the device had too little to play.
    starved: u64,
    /// Samples held or skipped in the first ten seconds.
    early_slews: u64,
    discards: u64,
    max_fill: usize,
    max_latency_ms: f64,
    requested: u64,
    delivered: u64,
    /// Simulated time of the last underrun, in seconds.
    last_underrun_s: f64,
    /// Corrections per second after `SETTLE_S`, once the cushion has grown to what the jitter needs.
    drops_per_s: f64,
    repeats_per_s: f64,
}

const SETTLE_S: f64 = 60.0;

/// Uniform 0..1, deterministic (xorshift64).
fn uniform(seed: &mut u64) -> f64 {
    *seed ^= *seed << 13;
    *seed ^= *seed >> 7;
    *seed ^= *seed << 17;
    (*seed >> 11) as f64 / (1u64 << 53) as f64
}

fn run(s: &Scenario) -> Outcome {
    let render_frames = (s.render_ms as f64 * RATE as f64 / 1000.0).round() as usize;
    let rings = make_rings(RATE, s.capture_ms, s.render_ms, s.prefill_periods);
    let slack = s.extra_buffer.saturating_sub(render_frames / 16);
    let bounds = rings.bounds.with_slack(slack);
    let mut producer = rings.main_producer;
    let shared = Arc::new(Shared::new(false));
    let mut renderer = RingRenderer::new(rings.main_consumer, shared.clone(), true, false, bounds);

    let capture_frames = (s.capture_ms as f64 * RATE as f64 / 1000.0).round() as usize;
    let capture_period = s.capture_ms as f64 / 1000.0;
    let render_period = s.render_ms as f64 / 1000.0 / s.render_speed;
    let packet = vec![0.25f32; capture_frames];

    let mut seed = 0x9E37_79B9_7F4A_7C15u64;
    let (mut nominal_capture, mut next_capture) = (0.0f64, 0.0f64);
    // The device takes one period at each event; the render thread answers the event a little later.
    let mut next_event = render_period * s.render_phase;
    let mut next_render = f64::INFINITY;
    let mut captures = 0u64;
    let mut out = Outcome::default();
    let warmup = 2.0;
    let mut underruns_at_warmup = None;
    let mut slews_at_settle = None;
    let (mut start_gaps, mut early_slews) = (None, None);
    let mut device = render_frames + s.extra_buffer;

    while next_capture.min(next_event).min(next_render) < s.seconds {
        if next_event <= next_capture && next_event <= next_render {
            out.starved += u64::from(device < render_frames);
            device = device.saturating_sub(render_frames);
            // An event that comes before the last one was answered is not seen.
            next_render = next_render.min(next_event + uniform(&mut seed) * s.render_late_ms / 1000.0);
            next_event += render_period;
        } else if next_capture <= next_render {
            captures += 1;
            if captures.is_multiple_of(s.burst as u64) {
                for _ in 0..s.burst {
                    for &v in &packet {
                        let _ = producer.push(v);
                    }
                }
            }
            nominal_capture += capture_period;
            next_capture = nominal_capture + uniform(&mut seed) * s.jitter_ms / 1000.0;
        } else {
            if underruns_at_warmup.is_none() && next_render >= warmup {
                underruns_at_warmup = Some(shared.counts.underruns.load(Relaxed));
            }
            if slews_at_settle.is_none() && next_render >= SETTLE_S {
                slews_at_settle = Some(slews(&shared));
            }
            if start_gaps.is_none() && next_render >= 0.3 {
                start_gaps = Some(shared.counts.underruns.load(Relaxed));
            }
            if early_slews.is_none() && next_render >= 10.0 {
                early_slews = Some(slews(&shared));
            }
            let fill = renderer_fill(&producer, bounds.capacity(2 * render_frames));
            out.max_fill = out.max_fill.max(fill);
            out.max_latency_ms = out.max_latency_ms.max(fill as f64 * 1000.0 / RATE as f64);
            let before = shared.counts.underruns.load(Relaxed);
            let wanted = render_frames + s.extra_buffer - device;
            let planned = renderer.plan(wanted, slack > 0 && device == 0);
            device += planned.frames();
            let written = renderer.play(planned, |_, samples| assert!(samples.iter().all(|&v| v == 0.25 || v == 0.0)));
            if shared.counts.underruns.load(Relaxed) != before {
                out.last_underrun_s = next_render;
            }
            out.requested += render_frames as u64;
            out.delivered += written as u64;
            next_render = f64::INFINITY;
        }
    }
    out.underruns_after_warmup = shared.counts.underruns.load(Relaxed) - underruns_at_warmup.unwrap_or(0);
    out.start_gaps = start_gaps.unwrap_or(0);
    out.gaps = shared.counts.underruns.load(Relaxed) - out.start_gaps;
    out.early_slews = early_slews.map_or(0, |(drops, repeats)| drops + repeats);
    out.discards = shared.counts.render_discards.load(Relaxed);
    if let Some((drops, repeats)) = slews_at_settle {
        let (all_drops, all_repeats) = slews(&shared);
        out.drops_per_s = (all_drops - drops) as f64 / (s.seconds - SETTLE_S);
        out.repeats_per_s = (all_repeats - repeats) as f64 / (s.seconds - SETTLE_S);
    }
    out
}

fn slews(shared: &Shared) -> (u64, u64) {
    (shared.counts.slew_drops.load(Relaxed), shared.counts.slew_repeats.load(Relaxed))
}

fn renderer_fill(producer: &rtrb::Producer<f32>, capacity: usize) -> usize {
    capacity - producer.slots()
}

fn report(s: &Scenario, o: &Outcome) {
    eprintln!(
        "{:<34} underruns(after 2 s)={:<4} last at {:>6.1} s discards={:<3} max_fill={:<5} max_latency={:.1} ms delivered={:.4} \
         drops/s={:.2} repeats/s={:.2}",
        s.name,
        o.underruns_after_warmup,
        o.last_underrun_s,
        o.discards,
        o.max_fill,
        o.max_latency_ms,
        o.delivered as f64 / o.requested as f64,
        o.drops_per_s,
        o.repeats_per_s
    );
}

fn base(name: &'static str) -> Scenario {
    Scenario { name, capture_ms: 10.0, render_ms: 10.0, prefill_periods: 0.5, render_speed: 1.0, burst: 1, jitter_ms: 0.0, render_phase: 0.5, extra_buffer: 0, render_late_ms: 0.0, seconds: 600.0 }
}

#[test]
fn drift_within_crystal_tolerance_converges_then_stays_glitch_free() {
    // Two independent crystals are typically within ±100 ppm; allow ±300 ppm. A fast render clock
    // costs at most one underrun per cushion step (2) while the cushion grows to one packet; after
    // that the rest of the ten minutes must pass without a glitch and without latency growth.
    for (name, speed, max_underruns) in
        [("render 300 ppm fast", 1.0003, 2), ("render 100 ppm fast", 1.0001, 2), ("render 300 ppm slow", 0.9997, 0), ("same clock", 1.0, 0)]
    {
        let s = Scenario { render_speed: speed, ..base(name) };
        let o = run(&s);
        report(&s, &o);
        assert!(o.underruns_after_warmup <= max_underruns, "{name}: {o:?}");
        if o.underruns_after_warmup > 0 {
            assert!(o.last_underrun_s < 300.0, "{name}: still glitching at {:.0} s", o.last_underrun_s);
        }
        assert_eq!(o.discards, 0, "{name}: {o:?}");
        assert!(o.max_latency_ms < 35.0, "{name}: latency grew to {:.1} ms", o.max_latency_ms);
    }
}

#[test]
fn large_drift_stays_bounded() {
    // A misbehaving device (1% off) cannot be fully corrected by one-sample slew, but latency
    // must stay bounded and the ring must keep delivering audio.
    for (name, speed) in [("render 1% fast", 1.01), ("render 1% slow", 0.99)] {
        let s = Scenario { render_speed: speed, seconds: 60.0, ..base(name) };
        let o = run(&s);
        report(&s, &o);
        assert!(o.max_latency_ms < 60.0, "{name}: latency grew to {:.1} ms", o.max_latency_ms);
        assert!(o.delivered as f64 / o.requested as f64 > 0.97, "{name}: {o:?}");
    }
}

#[test]
fn bursty_capture_and_mismatched_periods_stay_glitch_free() {
    let cases = [
        Scenario { burst: 2, ..base("capture bursts of 2 packets") },
        Scenario { render_ms: 3.0, ..base("render 3 ms, capture 10 ms") },
        Scenario { capture_ms: 3.0, render_ms: 10.0, ..base("capture 3 ms, render 10 ms") },
        Scenario { capture_ms: 2.67, render_ms: 2.67, ..base("2.67 ms both (128 frames)") },
    ];
    for s in &cases {
        let o = run(s);
        report(s, &o);
        assert_eq!(o.underruns_after_warmup, 0, "{}: {o:?}", s.name);
        assert!(o.max_latency_ms < 45.0, "{}: latency {:.1} ms", s.name, o.max_latency_ms);
    }
}

#[test]
fn jitter_does_not_make_the_drop_and_the_hold_fight() {
    // Same clock on both sides, no pre-fill (the WASAPI shared default), and capture jitter that sometimes
    // carries a packet past the render instant, so the cushion grows. The margin then moves by one packet
    // between callbacks. Skipping a sample at the top of that range and holding one at the bottom would undo
    // each other for ever, and each of them is an audible click.
    //
    // With different periods the packet sawtooth adds to the jitter, so the margin can move by more than the
    // one packet the policy allows for. Those pairs are held to jitter of 0.3 packets (3 ms on a 10 ms
    // packet); at 0.9 packets a few corrections per second remain.
    let equal: &[(f64, f64)] = &[(0.3, 0.1), (0.3, 0.25), (0.6, 0.1), (0.6, 0.5), (0.9, 0.5), (0.9, 0.8)];
    let mixed: &[(f64, f64)] = &[(0.3, 0.1), (0.3, 0.25)];
    for (capture_ms, render_ms, name, cases, limit_per_s) in [
        (10.0f32, 10.0f32, "480/480", equal, 0.0),
        (3.0, 3.0, "144/144", equal, 0.0),
        (2.666_666_7, 2.666_666_7, "128/128", equal, 0.0),
        (10.0, 2.666_666_7, "480/128", mixed, 0.1),
        (2.666_666_7, 10.0, "128/480", mixed, 0.1),
    ] {
        for &(jitter, phase) in cases {
            let s = Scenario {
                capture_ms,
                render_ms,
                prefill_periods: 0.0,
                jitter_ms: jitter * f64::from(capture_ms),
                render_phase: phase,
                seconds: 240.0,
                ..base("jitter")
            };
            let o = run(&s);
            eprint!("{name} jitter {jitter} phase {phase}: ");
            report(&s, &o);
            assert!(
                o.drops_per_s + o.repeats_per_s <= limit_per_s,
                "{name}, jitter {jitter}, phase {phase}: {:.2} drops/s against {:.2} repeats/s",
                o.drops_per_s,
                o.repeats_per_s
            );
            assert_eq!(o.discards, 0, "{name}: {o:?}");
            assert!(o.last_underrun_s < SETTLE_S, "{name}: still glitching at {:.0} s", o.last_underrun_s);
        }
    }
}

/// One run for each of ten evenly spread start phases.
fn over_all_phases(s: impl Fn(f64) -> Scenario) -> Vec<Outcome> {
    (0..10).map(|p| run(&s(f64::from(p) / 10.0))).collect()
}

#[test]
fn a_device_with_slack_gaps_only_at_the_start() {
    // A shared WASAPI stream: 10 ms periods and a 22 ms buffer. The worst start is one whose callbacks come
    // together with the capture packets, so that jitter puts a packet now before and now after its callback.
    for speed in [1.0, 1.0001, 1.0003, 0.9997] {
        for (jitter_ms, render_late_ms) in [(0.5, 0.0), (3.0, 0.0), (6.0, 0.0), (0.5, 5.0), (6.0, 5.0)] {
            let case = format!("speed {speed}, packets {jitter_ms} ms and callbacks {render_late_ms} ms late");
            for o in over_all_phases(|render_phase| Scenario {
                prefill_periods: 0.0,
                extra_buffer: 576,
                render_speed: speed,
                jitter_ms,
                render_phase,
                render_late_ms,
                seconds: 120.0,
                ..base("slack")
            }) {
                assert_eq!((o.gaps, o.starved), (0, 0), "{case}: {o:?}");
                assert!(o.start_gaps <= 1, "{case}: {o:?}");
                assert!(o.max_latency_ms < 31.0, "{case}: {o:?}");
                // Only drift needs samples held or skipped all the time, and only in its own direction.
                assert!(o.drops_per_s.min(o.repeats_per_s) < 0.2, "{case}: {o:?}");
                if speed == 1.0 {
                    assert!(o.drops_per_s + o.repeats_per_s < 0.2, "{case}: {o:?}");
                    assert!(o.early_slews < 100, "{case}: {o:?}");
                }
            }
        }
    }
    for (capture_ms, render_ms, extra_buffer) in [(10.0, 3.0, 576), (3.0, 10.0, 576), (3.0, 3.0, 288)] {
        for o in over_all_phases(|render_phase| Scenario {
            capture_ms,
            render_ms,
            prefill_periods: 0.0,
            extra_buffer,
            jitter_ms: 0.3 * f64::from(capture_ms),
            render_phase,
            seconds: 60.0,
            ..base("slack")
        }) {
            assert_eq!((o.gaps, o.starved), (0, 0), "{capture_ms} ms in, {render_ms} ms out: {o:?}");
        }
    }
}

#[test]
fn a_device_that_runs_dry_is_counted() {
    // Callbacks more than a period late, together with late packets, use up more than the device holds.
    let runs = over_all_phases(|render_phase| Scenario {
        prefill_periods: 0.0,
        extra_buffer: 576,
        jitter_ms: 6.0,
        render_phase,
        render_late_ms: 12.0,
        seconds: 120.0,
        ..base("late thread")
    });
    assert!(runs.iter().any(|o| o.starved > 0));
    for o in runs {
        assert!(o.start_gaps + o.gaps >= o.starved, "{o:?}");
    }
}

#[test]
fn an_unlucky_start_without_slack_recovers() {
    for prefill_periods in [0.0, 0.5] {
        for jitter_ms in [0.5, 3.0, 6.0, 12.0] {
            for o in over_all_phases(|render_phase| Scenario {
                prefill_periods,
                jitter_ms,
                render_phase,
                seconds: 60.0,
                ..base("no slack")
            }) {
                assert!(o.start_gaps + o.gaps <= 5, "prefill {prefill_periods}, jitter {jitter_ms} ms: {o:?}");
            }
        }
    }
}
