//! HQ AI noise suppression: DeepFilterNet 3 as a stream.
//!
//! The network works on 10 ms frames at 48 kHz and looks two frames ahead. Together with the overlap of the
//! Fourier transform its output is `DELAY` samples late. Blocks that are not whole frames add the wait for
//! the rest of a frame, and `later` adds one block; see `latency_samples`.
//!
//! Matches the original PyTorch implementation to about 1e-6 (`tests/hq_ai.rs`).

use std::f64::consts::FRAC_PI_2;
use std::sync::Arc;

use realfft::num_complex::Complex;
use realfft::{ComplexToReal, RealFftPlanner, RealToComplex};

mod kernels;
mod net;

use net::{Net, BANDS, BINS, TAPS};

/// The only sample rate the network was trained for.
pub const SAMPLE_RATE: f64 = 48_000.0;
/// 10 ms.
pub const FRAME: usize = 480;
/// Delay from input to output if every block is a whole number of frames.
pub const DELAY: usize = 3 * FRAME;

const WINDOW: usize = 2 * FRAME;
const SPECTRUM: usize = WINDOW / 2 + 1;
const LOOKAHEAD: usize = 2;
/// Bins in each band: about equal steps on the ERB scale of human hearing, but at least two bins.
const BAND_BINS: [usize; BANDS] = [
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 5, 5, 7, 7, 8, 10, 12, 13, 15, 18, 20, 24, 28, 31, 37, 42, 50, 56, 67,
];
/// Weight of the past in the running averages that normalise the features (time constant 1 s).
const SMOOTHING: f32 = 0.99;

type Spectrum = [Complex<f32>; SPECTRUM];
const SILENCE: Spectrum = [Complex { re: 0.0, im: 0.0 }; SPECTRUM];

pub struct HqSuppressor {
    net: Net,
    fwd: Arc<dyn RealToComplex<f32>>,
    inv: Arc<dyn ComplexToReal<f32>>,
    fwd_scratch: Vec<Complex<f32>>,
    inv_scratch: Vec<Complex<f32>>,
    window: Vec<f32>,
    work: Vec<f32>,
    /// The frame before the current one, which the window also covers.
    previous: [f32; FRAME],
    overlap: [f32; FRAME],
    /// Spectra of the last frames, oldest first.
    spectra: Vec<Spectrum>,
    clean: Vec<Complex<f32>>,
    band_mean: [f32; BANDS],
    bin_mean: [f32; BINS],
    frames: usize,
    strength: Option<f32>,

    /// Whether the network runs in `finish`, after the caller has passed the output on.
    later: bool,
    /// The newest whole frame of input, and the strength for it if the network has not processed it yet.
    frame: [f32; FRAME],
    waiting: Option<f32>,
    /// Input that does not fill a frame yet.
    pending: [f32; FRAME],
    pending_len: usize,
    /// The input, held back until the network's output for it is there.
    dry: [f32; DELAY],
    dry_at: usize,
    /// Finished output, in a ring.
    ready: Vec<f32>,
    ready_at: usize,
    ready_len: usize,
    /// Greatest common divisor of a frame and all block lengths: how finely blocks cut the frames.
    grid: usize,
    longest: usize,
    /// The last sample handed out.
    last: f32,
    /// Samples put before the output so that no block ever has to wait for the rest of a frame.
    padding: usize,
}

impl HqSuppressor {
    pub fn new(planner: &mut RealFftPlanner<f32>) -> Self {
        Self::build(planner, false)
    }

    /// For a caller that hands on the output of `process` before it calls `finish`. The time the network takes
    /// then does not make the output late, at the cost of one more block of delay.
    pub fn later(planner: &mut RealFftPlanner<f32>) -> Self {
        Self::build(planner, true)
    }

    fn build(planner: &mut RealFftPlanner<f32>, later: bool) -> Self {
        let fwd = planner.plan_fft_forward(WINDOW);
        let inv = planner.plan_fft_inverse(WINDOW);
        // The window of the Vorbis codec: applied twice, overlapping halves add up to one.
        let window = (0..WINDOW)
            .map(|i| {
                let s = (FRAC_PI_2 * (i as f64 + 0.5) / FRAME as f64).sin();
                (FRAC_PI_2 * s * s).sin() as f32
            })
            .collect();
        let mut new = Self {
            net: Net::new(),
            fwd_scratch: fwd.make_scratch_vec(),
            inv_scratch: inv.make_scratch_vec(),
            fwd,
            inv,
            window,
            work: vec![0.0; WINDOW],
            previous: [0.0; FRAME],
            overlap: [0.0; FRAME],
            spectra: vec![SILENCE; TAPS],
            clean: SILENCE.to_vec(),
            band_mean: [0.0; BANDS],
            bin_mean: [0.0; BINS],
            frames: 0,
            strength: None,
            later,
            frame: [0.0; FRAME],
            waiting: None,
            pending: [0.0; FRAME],
            pending_len: 0,
            dry: [0.0; DELAY],
            dry_at: 0,
            ready: vec![0.0; 3 * FRAME],
            ready_at: 0,
            ready_len: 0,
            grid: FRAME,
            longest: 0,
            last: 0.0,
            padding: 0,
        };
        new.reset();
        new
    }

    /// Forgets the audio so far, but not the block lengths: the same ones are likely to come again.
    pub fn reset(&mut self) {
        self.net.reset();
        self.previous.fill(0.0);
        self.overlap.fill(0.0);
        self.spectra.fill(SILENCE);
        // Where the network's training started its running averages.
        for (i, m) in self.band_mean.iter_mut().enumerate() {
            *m = -60.0 - 30.0 * i as f32 / (BANDS - 1) as f32;
        }
        for (i, m) in self.bin_mean.iter_mut().enumerate() {
            *m = 1e-3 - 9e-4 * i as f32 / (BINS - 1) as f32;
        }
        self.frames = 0;
        self.strength = None;
        self.waiting = None;
        self.pending_len = 0;
        self.dry.fill(0.0);
        self.dry_at = 0;
        self.ready_len = 0;
        self.last = 0.0;
        self.padding = 0;
    }

    /// Delay from input to output with the block lengths seen so far: less than one frame more
    /// than `DELAY`, or less than two frames with `later`.
    pub fn latency_samples(&self) -> usize {
        DELAY + self.padding
    }

    /// Suppresses noise in place. `strength` 0 only delays the input, 1 is the full effect.
    pub fn process(&mut self, data: &mut [f32], strength: f32) {
        let strength = if strength.is_finite() { strength.clamp(0.0, 1.0) } else { 0.0 };
        self.pad_for(data.len());
        for block in data.chunks_mut(FRAME) {
            self.finish();
            // At most one frame gets finished here, because a block is at most one frame long.
            let first = block.len().min(FRAME - self.pending_len);
            self.pending[self.pending_len..][..first].copy_from_slice(&block[..first]);
            self.pending_len += first;
            if self.pending_len == FRAME {
                // Subnormal numbers would slow the network down almost tenfold.
                self.frame = self.pending.map(|x| if x.abs() < 1e-15 { 0.0 } else { x });
                self.waiting = Some(strength);
                if !self.later {
                    self.finish();
                }
                let rest = block.len() - first;
                self.pending[..rest].copy_from_slice(&block[first..]);
                self.pending_len = rest;
            }

            for out in block {
                *out = self.ready[self.ready_at];
                self.ready_at = (self.ready_at + 1) % self.ready.len();
                self.ready_len -= 1;
                self.last = *out;
            }
        }
    }

    /// Runs the network if a whole frame waits for it. With `later`, call it after passing the output on;
    /// otherwise the next `process` catches up. Returns whether there was anything to do.
    pub fn finish(&mut self) -> bool {
        let strength = self.waiting.take();
        if let Some(strength) = strength {
            self.run_frame(strength);
        }
        strength.is_some()
    }

    /// Makes the output late enough for blocks of `len` samples. Up to `FRAME - grid` samples can be left over
    /// in `pending` after a block, and with `later` the block itself is not processed yet. All of that is added at once: with a constant block length it falls into
    /// the silence at the start. A new, odder length later on stretches the sound at one place by a straight line.
    ///
    /// `process` does this itself. A caller that splits its blocks announces the whole length with it.
    pub fn pad_for(&mut self, len: usize) {
        self.grid = gcd(self.grid, len);
        if self.later {
            self.longest = self.longest.max(len.min(FRAME));
        }
        let missing = (FRAME - self.grid + self.longest).saturating_sub(self.padding);
        if missing == 0 {
            return;
        }
        self.finish();
        let next = if self.ready_len > 0 { self.ready[self.ready_at] } else { 0.0 };
        for i in 1..=missing {
            self.ready_at = (self.ready_at + self.ready.len() - 1) % self.ready.len();
            self.ready[self.ready_at] = next + (self.last - next) * i as f32 / (missing + 1) as f32;
        }
        self.ready_len += missing;
        self.padding += missing;
    }

    fn run_frame(&mut self, strength: f32) {
        self.analyse();
        self.frames += 1;
        if self.frames > LOOKAHEAD {
            self.net.step();
            self.filter();
        } else {
            // The network describes the frame two back, which does not exist yet.
            self.clean.copy_from_slice(&SILENCE);
        }
        // Fails only for buffers of the wrong length. Bins 0 and 480 of a real signal have no imaginary part,
        // which the inverse transform insists on.
        self.clean[0].im = 0.0;
        self.clean[SPECTRUM - 1].im = 0.0;
        let _ = self.inv.process_with_scratch(&mut self.clean, &mut self.work, &mut self.inv_scratch);

        let from = self.strength.replace(strength).unwrap_or(strength);
        let step = (strength - from) / FRAME as f32;
        let (now, next) = self.work.split_at(FRAME);
        let (rise, fall) = self.window.split_at(FRAME);
        for i in 0..FRAME {
            let wet = now[i] * rise[i] + self.overlap[i];
            self.overlap[i] = next[i] * fall[i];
            let dry = std::mem::replace(&mut self.dry[self.dry_at + i], self.frame[i]);
            let blend = from + step * (i + 1) as f32;
            let at = (self.ready_at + self.ready_len) % self.ready.len();
            self.ready[at] = dry + blend * (wet - dry);
            self.ready_len += 1;
        }
        self.dry_at = (self.dry_at + FRAME) % DELAY;
    }

    /// Spectrum of the newest frame and the features that the network reads.
    fn analyse(&mut self) {
        let (first, second) = self.work.split_at_mut(FRAME);
        let (rise, fall) = self.window.split_at(FRAME);
        for i in 0..FRAME {
            first[i] = self.previous[i] * rise[i];
            second[i] = self.frame[i] * fall[i];
        }
        self.previous = self.frame;
        self.spectra.rotate_left(1);
        let spectrum = &mut self.spectra[TAPS - 1];
        let _ = self.fwd.process_with_scratch(&mut self.work, spectrum, &mut self.fwd_scratch);
        for bin in spectrum.iter_mut() {
            *bin /= WINDOW as f32;
        }

        let mut bands = [0.0; BANDS];
        let mut at = 0;
        for ((band, mean), &n) in bands.iter_mut().zip(&mut self.band_mean).zip(&BAND_BINS) {
            let power = spectrum[at..at + n].iter().map(|bin| bin.norm_sqr()).sum::<f32>() / n as f32;
            at += n;
            let level = (power + 1e-10).log10() * 10.0;
            *mean = level * (1.0 - SMOOTHING) + *mean * SMOOTHING;
            *band = (level - *mean) / 40.0;
        }
        let mut bins = [[0.0; 2]; BINS];
        for ((out, mean), bin) in bins.iter_mut().zip(&mut self.bin_mean).zip(spectrum.iter()) {
            *mean = bin.norm() * (1.0 - SMOOTHING) + *mean * SMOOTHING;
            // On a thread that flushes subnormal numbers the mean reaches zero in digital silence, and 0 / 0 would
            // never leave the network again.
            let scale = 1.0 / mean.max(1e-20).sqrt();
            *out = [bin.re * scale, bin.im * scale];
        }
        // In training the network never saw what lies before its first look-ahead, and its memory carries a
        // different start on for many seconds.
        if self.frames >= LOOKAHEAD {
            self.net.push(&bands, &bins);
        }
    }

    /// Applies the network's result to the frame it describes.
    fn filter(&mut self) {
        let noisy = &self.spectra[TAPS - 1 - LOOKAHEAD];
        let mut at = 0;
        for (&gain, &n) in self.net.mask().iter().zip(&BAND_BINS) {
            for (clean, noisy) in self.clean[at..at + n].iter_mut().zip(&noisy[at..at + n]) {
                *clean = noisy * gain;
            }
            at += n;
        }
        for (bin, (clean, taps)) in self.clean.iter_mut().zip(self.net.filters()).enumerate() {
            let (taps, _) = taps.as_chunks::<2>();
            *clean = taps.iter().zip(&self.spectra).map(|(c, x)| Complex::new(c[0], c[1]) * x[bin]).sum();
        }
    }
}

fn gcd(a: usize, b: usize) -> usize {
    if b == 0 {
        a
    } else {
        gcd(b, a % b)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn noise(n: usize) -> Vec<f32> {
        let mut seed = 1u32;
        (0..n)
            .map(|_| {
                seed = seed.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                (seed >> 16) as f32 / 65_536.0 - 0.5
            })
            .collect()
    }

    fn run(hq: &mut HqSuppressor, input: &[f32], block: usize, strength: f32) -> Vec<f32> {
        let mut out = input.to_vec();
        for b in out.chunks_mut(block) {
            hq.process(b, strength);
        }
        out
    }

    #[test]
    fn bands_cover_the_spectrum() {
        assert_eq!(BAND_BINS.iter().sum::<usize>(), SPECTRUM);
    }

    #[test]
    fn strength_zero_only_delays_for_any_block_size() {
        let input = noise(FRAME * 12);
        for block in [1, 7, 64, 128, 441, 480, 512, 960, 1000, 5000] {
            let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
            let out = run(&mut hq, &input, block, 0.0);
            let delay = hq.latency_samples();
            assert!((DELAY..DELAY + FRAME).contains(&delay), "block {block}: {delay}");
            assert!(out[..delay].iter().all(|&s| s == 0.0));
            assert_eq!(out[delay..], input[..input.len() - delay], "block {block}");
            if block % FRAME == 0 {
                assert_eq!(delay, DELAY);
            }
        }
    }

    #[test]
    fn changing_block_sizes_never_run_out_of_output() {
        let input = noise(FRAME * 40);
        let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
        let mut out = input.clone();
        let mut rest = &mut out[..];
        for len in [480, 96, 1, 479, 960, 0, 37, 700, 128, 5].into_iter().cycle() {
            let (block, tail) = rest.split_at_mut(len.min(rest.len()));
            hq.process(block, 0.0);
            rest = tail;
            if rest.is_empty() {
                break;
            }
        }
        // The first odd lengths fall into the initial silence, so the delay is constant from then on.
        let delay = hq.latency_samples();
        assert_eq!(delay, DELAY + FRAME - 1);
        assert_eq!(out[delay..], input[..input.len() - delay]);
    }

    #[test]
    fn running_the_network_later_changes_nothing_but_the_delay() {
        let input = noise(FRAME * 30);
        let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
        let expected = run(&mut hq, &input, FRAME, 1.0);
        for block in [1, 128, 160, 441, 480, 960, 1000] {
            for finish in [true, false] {
                let mut hq = HqSuppressor::later(&mut RealFftPlanner::new());
                let mut out = input.clone();
                for b in out.chunks_mut(block) {
                    hq.process(b, 1.0);
                    if finish {
                        hq.finish();
                    }
                }
                let extra = hq.latency_samples() - DELAY;
                assert_eq!(extra, FRAME - gcd(FRAME, block) + block.min(FRAME), "block {block}");
                assert_eq!(out[extra..], expected[..expected.len() - extra], "block {block}");
            }
        }
    }

    #[test]
    fn one_odd_block_does_not_click() {
        let input: Vec<f32> = (0..FRAME * 20).map(|i| 0.3 * (i as f32 * 0.03).sin()).collect();
        let mut hq = HqSuppressor::later(&mut RealFftPlanner::new());
        let mut out = input.clone();
        let (before, rest) = out.split_at_mut(FRAME * 10);
        let (odd, after) = rest.split_at_mut(241);
        for block in before.chunks_mut(FRAME).chain([odd]).chain(after.chunks_mut(FRAME)) {
            hq.process(block, 0.0);
            hq.finish();
        }
        assert_eq!(hq.latency_samples(), DELAY + 2 * FRAME - 1);
        let step = out.windows(2).map(|w| (w[1] - w[0]).abs()).fold(0.0, f32::max);
        assert!(step < 0.3 * 0.03 * 1.1, "step {step}");
    }

    #[test]
    fn tiny_input_becomes_silence() {
        let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
        let input: Vec<f32> = noise(FRAME * 8).iter().map(|x| x * 1e-38).collect();
        assert!(run(&mut hq, &input, FRAME, 0.5).iter().all(|&s| s == 0.0));
    }

    #[test]
    fn strength_blends_with_the_delayed_input() {
        let input = noise(FRAME * 20);
        let [dry, half, wet] = [0.0, 0.5, 1.0].map(|k| run(&mut HqSuppressor::new(&mut RealFftPlanner::new()), &input, FRAME, k));
        assert_ne!(dry, wet);
        for ((dry, half), wet) in dry.iter().zip(&half).zip(&wet) {
            assert!((half - (dry + wet) / 2.0).abs() < 1e-6);
        }
    }

    #[test]
    fn block_size_changes_nothing_but_the_delay() {
        let input = noise(FRAME * 30);
        let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
        let whole = run(&mut hq, &input, FRAME, 1.0);
        hq.reset();
        let split = run(&mut hq, &input, 128, 1.0);
        let extra = hq.latency_samples() - DELAY;
        assert_eq!(split[extra..], whole[..whole.len() - extra]);
    }

    #[cfg(target_arch = "x86_64")]
    #[test]
    fn processors_without_avx2_get_the_same_result() {
        let input = noise(FRAME * 30);
        let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
        let fast = run(&mut hq, &input, FRAME, 1.0);
        hq.net = Net::without_avx2();
        hq.reset();
        let slow = run(&mut hq, &input, FRAME, 1.0);
        for (a, b) in fast.iter().zip(&slow) {
            assert!((a - b).abs() < 1e-5, "{a} {b}");
        }
    }

    #[test]
    fn extreme_input_leaves_no_trace_after_a_reset_and_stays_finite() {
        let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
        let tone: Vec<f32> = (0..FRAME * 20).map(|i| (i as f32 * 0.03).sin() * 0.3).collect();
        let first = run(&mut hq, &tone, FRAME, 1.0);
        for level in [1e4, 0.0, 1e-30, 256.0] {
            let loud: Vec<f32> = noise(FRAME * 40).iter().map(|x| x * level).collect();
            assert!(run(&mut hq, &loud, FRAME, 1.0).iter().all(|s| s.is_finite()), "level {level}");
        }
        hq.reset();
        assert_eq!(run(&mut hq, &tone, FRAME, 1.0), first);
    }
}
