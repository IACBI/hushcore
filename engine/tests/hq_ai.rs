//! Compares HQ AI with the original DeepFilterNet 3, which processed the whole recording at once in PyTorch
//! (models/deepfilternet3/export.py).

use std::alloc::{GlobalAlloc, Layout, System};
use std::cell::Cell;
use std::path::PathBuf;

use hushcore_engine::dsp::hq::{HqSuppressor, DELAY, FRAME};
use hushcore_engine::{Chain, Settings};
use realfft::RealFftPlanner;

fn read_f32(name: &str) -> Vec<f32> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/golden").join(name);
    let bytes = std::fs::read(&path).unwrap_or_else(|e| panic!("reading {}: {e}", path.display()));
    bytes.as_chunks::<4>().0.iter().map(|c| f32::from_le_bytes(*c)).collect()
}

fn rms(x: impl ExactSizeIterator<Item = f32>) -> f64 {
    let n = x.len() as f64;
    (x.map(|x| f64::from(x).powi(2)).sum::<f64>() / n).sqrt()
}

#[test]
fn matches_the_original_network() {
    let input = read_f32("hq_ai.input.f32");
    let expected = read_f32("hq_ai.expected.f32");
    let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
    let mut out = input.clone();
    for block in out.chunks_mut(FRAME) {
        hq.process(block, 1.0);
    }
    let out = &out[DELAY..];
    let error = rms(out.iter().zip(&expected).map(|(a, b)| a - b));
    let level = rms(expected.iter().copied());
    println!("error {error:.2e}, level {level:.2e}");
    assert!(level > 0.01, "the reference is silent");
    assert!(error < 1e-5 * level, "error {error} at level {level}");
}

/// Counts the allocations of the thread it runs on.
struct Counting;

thread_local! {
    static ALLOCATIONS: Cell<usize> = const { Cell::new(0) };
}

// SAFETY: every call goes to the system allocator unchanged.
unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        ALLOCATIONS.set(ALLOCATIONS.get() + 1);
        unsafe { System.alloc(layout) }
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        ALLOCATIONS.set(ALLOCATIONS.get() + 1);
        unsafe { System.dealloc(ptr, layout) }
    }
}

#[global_allocator]
static ALLOCATOR: Counting = Counting;

/// A chain in which only noise suppression and the gate change the sound.
fn settings(mode: &str) -> Settings {
    Settings {
        ns_mode: mode.into(),
        eq_enabled: false,
        compressor_enabled: false,
        limiter_threshold_db: 0.0,
        ..Settings::default()
    }
}

fn run(chain: &mut Chain, input: &[f32], block: usize) -> Vec<f32> {
    let mut out = vec![0.0; input.len()];
    for (x, y) in input.chunks(block).zip(out.chunks_mut(block)) {
        chain.process(x, y);
    }
    out
}

/// Two seconds of a tone in half-second bursts.
fn bursts() -> Vec<f32> {
    (0..96_000).map(|i| if i / 24_000 % 2 == 1 { 0.3 * (i as f32 * 0.03).sin() } else { 0.0 }).collect()
}

#[test]
fn the_audio_thread_never_allocates_or_frees() {
    let input = read_f32("hq_ai.input.f32");
    let choices = ["high", "eco", "high", "off", "high"].map(settings);
    let mut chain = Chain::new(48_000);
    let mut out = vec![0.0; 1000];
    let before = ALLOCATIONS.get();
    for (settings, input) in choices.iter().zip(input.chunks(14_400)) {
        chain.apply(settings);
        for (i, x) in input.chunks(1000).enumerate() {
            let x = &x[..x.len().min(if i % 2 == 0 { 1000 } else { 333 })];
            chain.process(x, &mut out);
            if i % 3 == 0 {
                chain.finish();
            }
        }
    }
    assert_eq!(ALLOCATIONS.get() - before, 0);
}

#[test]
fn the_gate_follows_the_longer_delay() {
    let input = bursts();
    for block in [128, 480, 441, 3000] {
        let [eco, hq] = ["eco", "high"].map(|mode| {
            let mut chain = Chain::new(48_000);
            chain.apply(&Settings { ns_eco_strength: 0.0, ns_high_strength: 0.0, ..settings(mode) });
            let out = run(&mut chain, &input, block);
            out[chain.latency_samples() as usize..].to_vec()
        });
        assert!(rms(hq.iter().copied()) > 0.1);
        for (i, (a, b)) in eco.iter().zip(&hq).enumerate() {
            assert!((a - b).abs() < 1e-5, "block {block}, sample {i}: {a} {b}");
        }
    }
}

#[test]
fn changing_the_suppressor_does_not_click() {
    let input: Vec<f32> = (0..600_000).map(|i| 0.3 * (i as f32 * 0.01).sin()).collect();
    for block in [128, 480, 3000] {
        let mut chain = Chain::new(48_000);
        let mut out = Vec::new();
        let mut latencies = Vec::new();
        // The short visits end during the warm-up (2 blocks) and during the fade, 1920 to 2496 samples after the start.
        let mid_fade = 2300 / block;
        for (mode, blocks) in [("eco", 40), ("high", 40), ("off", 30), ("high", 2), ("eco", 20), ("high", mid_fade), ("eco", 60)] {
            chain.apply(&Settings { ns_eco_strength: 0.0, ns_high_strength: 0.0, gate_enabled: false, ..settings(mode) });
            for _ in 0..blocks {
                let at = out.len();
                out.resize(at + block, 0.0);
                chain.process(&input[at..at + block], &mut out[at..]);
            }
            latencies.push(chain.latency_samples());
        }
        // Over 10 ms the fade changes one sample by up to 0.6 / 480 on top of the tone itself.
        let step = out[2000..].windows(2).map(|w| (w[1] - w[0]).abs()).fold(0.0, f32::max);
        assert!(step < 0.3 * 0.01 + 0.6 / 480.0 + 1e-4, "block {block}: step {step}");
        assert_eq!(latencies[0], 255);
        assert_eq!(latencies[1], match block { 480 => 1440 + 480, 128 => 1440 + 448 + 128, _ => 1440 + 360 + 480 });
        assert_eq!(latencies[2], 255);
        assert_eq!(latencies[6], 255);
    }
}

#[test]
fn hq_ai_has_its_own_strength() {
    let input = read_f32("hq_ai.input.f32");
    let out = |eco, hq| {
        let mut chain = Chain::new(48_000);
        chain.apply(&Settings { ns_eco_strength: eco, ns_high_strength: hq, ..settings("high") });
        run(&mut chain, &input, 480)
    };
    assert_eq!(out(0.0, 1.0), out(1.0, 1.0));
    assert_ne!(out(1.0, 0.5), out(1.0, 1.0));
}

#[test]
fn eco_dsp_knows_the_noise_before_it_is_heard() {
    let mut state = 1u32;
    let noise: Vec<f32> = (0..144_000)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 17;
            state ^= state << 5;
            (state as f32 / u32::MAX as f32 - 0.5) * 0.05
        })
        .collect();
    let mut chain = Chain::new(48_000);
    let settings = |mode| Settings { gate_enabled: false, ns_eco_strength: 1.0, ..settings(mode) };
    chain.apply(&settings("high"));
    run(&mut chain, &noise[..48_000], 480);
    chain.apply(&settings("eco"));
    let out = run(&mut chain, &noise, 480);
    let settled = rms(out[96_000..].iter().copied());
    for (i, part) in out.chunks(2400).enumerate() {
        let level = rms(part.iter().copied());
        assert!(level < 1.5 * settled, "{} ms after the change: {level}, later {settled}", i * 50);
    }
}

#[test]
fn other_sample_rates_use_eco_dsp() {
    let input = read_f32("hq_ai.input.f32");
    let [eco, high] = ["eco", "high"].map(|mode| {
        let mut chain = Chain::new(44_100);
        chain.apply(&settings(mode));
        run(&mut chain, &input, 441)
    });
    assert_eq!(eco, high);
}
