//! Peak limiter: the gain is down by the first sample that would pass the ceiling and recovers
//! exponentially afterwards. No sample ever passes the ceiling, and there is no look-ahead delay.

use super::ramp;

pub struct Limiter {
    sr: f64,
    release_ms: f64,
    gain: f64,
}

impl Limiter {
    pub fn new(sr: f64, release_ms: f64) -> Self {
        Self { sr, release_ms: release_ms.max(1e-3), gain: 1.0 }
    }

    /// `threshold_lin` is the linear ceiling and must be positive.
    pub fn process(&mut self, data: &mut [f32], threshold_lin: f64) {
        if data.is_empty() {
            return;
        }
        let dt_ms = 1000.0 * data.len() as f64 / self.sr;
        let peak = data.iter().fold(0.0f64, |m, &v| m.max(f64::from(v.abs())));
        let target = if peak <= threshold_lin { 1.0 } else { threshold_lin / peak };

        let from = self.gain;
        let mut len = data.len();
        if target < self.gain {
            self.gain = target;
            // Up to the first sample that is too loud the old gain was fine, so there is room to move.
            len = data.iter().position(|v| f64::from(v.abs()) * from > threshold_lin).map_or(len, |i| i + 1);
        } else {
            let alpha = (-dt_ms / self.release_ms).exp();
            self.gain = alpha * self.gain + (1.0 - alpha) * target;
        }

        ramp(data, from, self.gain, len);
    }
}
