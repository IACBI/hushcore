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
    change: Option<Change>,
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

/// Changing over to the other suppressor.
#[derive(Clone, Copy)]
struct Change {
    /// Samples the new suppressor has had.
    had: usize,
    /// Samples it gets before the fade to it starts.
    unheard: usize,
}

/// Eco DSP needs 0.3 s to learn the noise. HQ AI, and so any change, exists only at 48 kHz.
const ECO_WARM_UP: usize = 14_400;

impl Suppression {
    pub fn new(sr: f64, planner: &mut RealFftPlanner<f32>) -> Self {
        Self {
            eco: NoiseSuppressor::new(sr, planner),
            hq: (sr == SAMPLE_RATE).then(|| HqSuppressor::later(planner)),
            on_hq: None,
            change: None,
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
    /// Returns whether there was any.
    pub fn finish(&mut self) -> bool {
        self.hq.as_mut().is_some_and(HqSuppressor::finish)
    }

    /// Suppresses noise in `data`, then applies the gain that `gate` decided from the same block.
    pub fn process(&mut self, data: &mut [f32], choice: Choice, gate: &mut NoiseGate) {
        let want_hq = choice.hq && self.hq.is_some();
        let on_hq = self.on_hq.get_or_insert(want_hq);
        match self.change {
            // The suppressor that comes in runs unheard until its first audio is through.
            None if want_hq != *on_hq => {
                let unheard = match &mut self.hq {
                    Some(hq) if want_hq => {
                        hq.reset();
                        hq.pad_for(data.len());
                        hq.latency_samples()
                    }
                    _ if choice.eco_strength > 0.0 => ECO_WARM_UP,
                    _ => LATENCY_SAMPLES,
                };
                self.change = Some(Change { had: 0, unheard });
            }
            // Back again before anything was heard. Later than that the fade finishes first.
            Some(change) if want_hq == *on_hq && change.had <= change.unheard => self.change = None,
            _ => {}
        }
        if let Some(hq) = self.hq.as_mut().filter(|_| *on_hq || self.change.is_some()) {
            hq.pad_for(data.len());
        }
        let mut run = |on_hq: bool, data: &mut [f32], gate: &NoiseGate| match &mut self.hq {
            Some(hq) if on_hq => {
                hq.process(data, choice.hq_strength as f32);
                gate.apply_late(data, hq.latency_samples() - LATENCY_SAMPLES);
            }
            _ => {
                self.eco.process(data, choice.eco_strength);
                gate.apply_late(data, 0);
            }
        };

        gate.begin(data.len());
        for data in data.chunks_mut(FRAME) {
            gate.advance(data.len());
            let Some(Change { had, unheard }) = self.change else {
                run(*on_hq, data, gate);
                continue;
            };
            let other = &mut self.other[..data.len()];
            other.copy_from_slice(data);
            run(*on_hq, data, gate);
            run(!*on_hq, other, gate);
            for (i, (out, &new)) in data.iter_mut().zip(other.iter()).enumerate() {
                let into_fade = (had + i + 1).saturating_sub(unheard).min(FRAME);
                *out += into_fade as f32 / FRAME as f32 * (new - *out);
            }
            let had = had + data.len();
            self.change = if had >= unheard + FRAME {
                *on_hq = !*on_hq;
                None
            } else {
                Some(Change { had, unheard })
            };
        }
    }
}
