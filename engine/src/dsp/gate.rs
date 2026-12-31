//! Noise gate with a 2 ms attack, a hold time and a configurable release.

use super::{detect_len, ramp, SquareWindow};

pub const ATTACK_MS: f64 = 2.0;
pub const HOLD_MS: f64 = 20.0;
/// -120 dB. A closing gate snaps to zero below this: the exponential would otherwise decay for ever, into
/// subnormal numbers that are very slow to multiply.
const CLOSED_GAIN: f64 = 1e-6;

pub struct NoiseGate {
    sr: f64,
    gain: f64,
    /// Gain at the end of the last block that `apply` changed; `None` before the first one.
    applied: Option<f64>,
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

    /// Moves to the gain the last `update` or `bypass` decided. Closing takes the whole block; opening
    /// takes at most the attack time, so the start of a word is not faded.
    pub fn apply(&mut self, data: &mut [f32]) {
        let from = self.applied.replace(self.gain).unwrap_or(self.gain);
        let len = if self.gain > from { (ATTACK_MS * self.sr / 1000.0) as usize } else { data.len() };
        ramp(data, from, self.gain, len);
    }
}
