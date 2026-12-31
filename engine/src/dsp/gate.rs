//! Noise gate with a 2 ms attack, a hold time and a configurable release.

use super::{detect_len, SquareWindow};

pub const ATTACK_MS: f64 = 2.0;
pub const HOLD_MS: f64 = 20.0;
/// -120 dB. A closing gate snaps to zero below this: the exponential would otherwise decay for ever, into
/// subnormal numbers that are very slow to multiply.
const CLOSED_GAIN: f64 = 1e-6;
/// Gains that are remembered: enough for the latest `apply_late` at its longest delay.
const HISTORY: usize = 8192;
/// Largest number of samples per `advance` and largest delay in `apply_late`.
const MAX_STEP: usize = HISTORY / 2;

pub struct NoiseGate {
    sr: f64,
    gain: f64,
    /// Gain at the end of the last block that `apply` changed; `None` before the first one.
    applied: Option<f64>,
    ramp: Ramp,
    /// The gain of every recent sample. `at` is where the next one goes.
    history: Vec<f64>,
    at: usize,
    is_open: bool,
    hold_left: usize,
    hold_samples: usize,
    level: SquareWindow,
}

impl NoiseGate {
    pub fn new(sr: f64) -> Self {
        Self {
            sr,
            gain: 0.0,
            applied: None,
            ramp: Ramp { to: 0.0, step: 0.0, left: 0 },
            history: vec![0.0; HISTORY],
            at: 0,
            is_open: false,
            hold_left: 0,
            hold_samples: (HOLD_MS * sr / 1000.0).round() as usize,
            level: SquareWindow::new(detect_len(sr)),
        }
    }

    /// Lets audio pass from the next `apply` on. Reports the gate as open, as the Python `bypass` does.
    pub fn bypass(&mut self) {
        self.gain = 1.0;
        self.is_open = true;
        self.hold_left = 0;
    }

    pub fn is_open(&self) -> bool {
        self.is_open
    }

    /// Measures `data` and gates it in place.
    pub fn process(&mut self, data: &mut [f32], threshold_db: f64, release_ms: f64) {
        self.update(data, threshold_db, release_ms);
        self.apply(data);
    }

    /// Advances the gate by one block, deciding from the level of `data`, which is not changed.
    pub fn update(&mut self, data: &[f32], threshold_db: f64, release_ms: f64) {
        if data.is_empty() {
            return;
        }
        let n = data.len();
        let dt_ms = 1000.0 * n as f64 / self.sr;

        for &s in data {
            self.level.push(f64::from(s));
        }
        let target = if self.level.level_db() > threshold_db {
            self.hold_left = self.hold_samples;
            1.0
        } else if self.hold_left > 0 {
            self.hold_left = self.hold_left.saturating_sub(n);
            1.0
        } else {
            0.0
        };
        self.is_open = target > 0.5;

        let alpha = if target > self.gain {
            (-dt_ms / ATTACK_MS).exp()
        } else {
            (-dt_ms / release_ms.max(1e-3)).exp()
        };
        self.gain = alpha * self.gain + (1.0 - alpha) * target;
        if target == 0.0 && self.gain < CLOSED_GAIN {
            self.gain = 0.0;
        }
    }

    /// Moves `data` to the gain that the last `update` or `bypass` decided.
    pub fn apply(&mut self, data: &mut [f32]) {
        self.begin(data.len());
        for data in data.chunks_mut(MAX_STEP) {
            self.advance(data.len());
            self.apply_late(data, 0);
        }
    }

    /// Starts a block of `len` samples, over which the gain moves to what the last `update` or `bypass` decided.
    /// Closing takes the whole block; opening takes at most the attack time, so the start of a word is not faded.
    pub fn begin(&mut self, len: usize) {
        let from = self.applied.replace(self.gain).unwrap_or(self.gain);
        let time = if self.gain > from { ((ATTACK_MS * self.sr / 1000.0) as usize).min(len) } else { len };
        let time = time.max(1);
        self.ramp = Ramp { to: self.gain, step: (self.gain - from) / time as f64, left: time };
    }

    /// Works out the gain of the next `n` samples of the block, at most `MAX_STEP`.
    pub fn advance(&mut self, n: usize) {
        for _ in 0..n {
            self.history[self.at] = self.ramp.next();
            self.at = (self.at + 1) % HISTORY;
        }
    }

    /// Applies the gain to `data`: the samples of the last `advance`, which arrive `delay` samples late.
    pub fn apply_late(&self, data: &mut [f32], delay: usize) {
        debug_assert!(data.len() <= MAX_STEP && delay <= MAX_STEP);
        let from = self.at + 2 * HISTORY - data.len() - delay;
        for (i, s) in data.iter_mut().enumerate() {
            *s = (f64::from(*s) * self.history[(from + i) % HISTORY]) as f32;
        }
    }
}

/// A gain on its way to `to`, which it reaches in `left` steps.
struct Ramp {
    to: f64,
    step: f64,
    left: usize,
}

impl Ramp {
    fn next(&mut self) -> f64 {
        self.left = self.left.saturating_sub(1);
        self.to - self.step * self.left as f64
    }
}
