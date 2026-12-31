//! The noise suppression stage: Eco DSP or HQ AI, whichever is chosen, followed by the noise gate.
//!
//! The gate is part of it because the two suppressors delay the audio by different amounts and the gain has to
//! match the audio it was decided from.

use realfft::RealFftPlanner;

use super::gate::NoiseGate;
use super::hq::{HqSuppressor, FRAME, SAMPLE_RATE};
use super::ns::{NoiseSuppressor, LATENCY_SAMPLES};

pub struct Suppression {
    eco: NoiseSuppressor,
    /// `None` at sample rates the network does not know; Eco DSP takes its place there.
    hq: Option<HqSuppressor>,
    /// Whether HQ AI is heard. `None` until the first block.
    on_hq: Option<bool>,
    /// While changing over: how many samples the suppressor that is not heard yet has had.
    warm_up: Option<usize>,
    other: [f32; FRAME],
}

/// What the user chose. Strengths go from 0 to 1.
#[derive(Clone, Copy)]
pub struct Choice {
    pub hq: bool,
    pub hq_strength: f64,
    /// 0 turns suppression off. Also counts where Eco DSP has to stand in for HQ AI.
    pub eco_strength: f64,
}

impl Suppression {
    pub fn new(sr: f64, planner: &mut RealFftPlanner<f32>) -> Self {
        Self {
            eco: NoiseSuppressor::new(sr, planner),
            hq: (sr == SAMPLE_RATE).then(|| HqSuppressor::later(planner)),
            on_hq: None,
            warm_up: None,
            other: [0.0; FRAME],
        }
    }

    /// Delay from input to output, in samples.
    pub fn latency_samples(&self) -> usize {
        match &self.hq {
            Some(hq) if self.on_hq == Some(true) => hq.latency_samples(),
            _ => LATENCY_SAMPLES,
        }
    }

    /// Does the slow part of the work. Call it when the output of `process` has been passed on.
    pub fn finish(&mut self) {
        if let Some(hq) = &mut self.hq {
            hq.finish();
        }
    }

    /// Suppresses noise in `data`, then applies the gain that `gate` decided from the same block.
    pub fn process(&mut self, data: &mut [f32], choice: Choice, gate: &mut NoiseGate) {
        let want_hq = choice.hq && self.hq.is_some();
        let on_hq = self.on_hq.get_or_insert(want_hq);
        match self.warm_up {
            // The suppressor that comes in runs unheard until its first audio is through.
            None if want_hq != *on_hq => {
                if let (true, Some(hq)) = (want_hq, &mut self.hq) {
                    hq.reset();
                }
                self.warm_up = Some(0);
            }
            // Back again before anything was heard. Later than that the fade finishes first.
            Some(0..=LATENCY_SAMPLES) if want_hq == *on_hq => self.warm_up = None,
            _ => {}
        }
        let mut run = |on_hq: bool, data: &mut [f32], gate: &NoiseGate| match &mut self.hq {
            Some(hq) if on_hq => {
                hq.process(data, choice.hq_strength as f32);
                gate.apply_late(data, hq.latency_samples() - LATENCY_SAMPLES);
                hq.latency_samples()
            }
            _ => {
                self.eco.process(data, choice.eco_strength);
                gate.apply_late(data, 0);
                LATENCY_SAMPLES
            }
        };

        gate.begin(data.len());
        for data in data.chunks_mut(FRAME) {
            gate.advance(data.len());
            let Some(had) = self.warm_up else {
                run(*on_hq, data, gate);
                continue;
            };
            let other = &mut self.other[..data.len()];
            other.copy_from_slice(data);
            run(*on_hq, data, gate);
            let delay = run(!*on_hq, other, gate);
            for (i, (out, &new)) in data.iter_mut().zip(other.iter()).enumerate() {
                let into_fade = (had + i + 1).saturating_sub(delay).min(FRAME);
                *out += into_fade as f32 / FRAME as f32 * (new - *out);
            }
            let had = had + data.len();
            self.warm_up = if had >= delay + FRAME {
                *on_hq = !*on_hq;
                None
            } else {
                Some(had)
            };
        }
    }
}
