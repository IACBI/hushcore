//! `hushcore-engine denoise`: HQ AI for another program, over pipes.
//!
//! The Python engine uses it when a VST3 plugin and HQ AI are on at the same time. All numbers are
//! little-endian 32-bit floats. A request is 1 (forget the audio so far) or 0, the strength, and `FRAME`
//! samples at 48 kHz; the reply is `FRAME` samples, `DELAY` samples late.

use std::io::{ErrorKind, Read, Result, Write};

use realfft::RealFftPlanner;

use crate::dsp::hq::{HqSuppressor, FRAME};

const REQUEST: usize = 2 + FRAME;

/// Answers requests until `input` ends.
pub fn serve(mut input: impl Read, mut output: impl Write) -> Result<()> {
    let mut hq = HqSuppressor::new(&mut RealFftPlanner::new());
    let mut bytes = [0u8; 4 * REQUEST];
    let mut samples = [0f32; FRAME];
    loop {
        match input.read_exact(&mut bytes) {
            Err(e) if e.kind() == ErrorKind::UnexpectedEof => return Ok(()),
            result => result?,
        }
        let (floats, _) = bytes.as_chunks::<4>();
        let mut floats = floats.iter().map(|b| f32::from_le_bytes(*b));
        if floats.next() == Some(1.0) {
            hq.reset();
        }
        let strength = floats.next().unwrap_or(0.0);
        for (s, x) in samples.iter_mut().zip(floats) {
            *s = if x.is_finite() { x.clamp(-64.0, 64.0) } else { 0.0 };
        }
        hq.process(&mut samples, strength);
        let (reply, _) = bytes.as_chunks_mut::<4>();
        for (b, s) in reply.iter_mut().zip(samples) {
            *b = s.to_le_bytes();
        }
        output.write_all(&bytes[..4 * FRAME])?;
        output.flush()?;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn answers_every_frame_and_starts_over_when_asked() {
        let tone: Vec<f32> = (0..20 * FRAME).map(|i| 0.3 * (i as f32 * 0.03).sin()).collect();
        let mut requests = Vec::new();
        for _ in 0..2 {
            for (i, frame) in tone.chunks(FRAME).enumerate() {
                requests.extend((if i == 0 { 1.0f32 } else { 0.0 }).to_le_bytes());
                requests.extend(1.0f32.to_le_bytes());
                requests.extend(frame.iter().flat_map(|s| s.to_le_bytes()));
            }
        }
        requests.extend([0; 7]); // the other side died in the middle of a request
        let mut replies = Vec::new();
        serve(&requests[..], &mut replies).unwrap();
        let mut expected = tone;
        HqSuppressor::new(&mut RealFftPlanner::new()).process(&mut expected, 1.0);
        let expected: Vec<u8> = expected.iter().flat_map(|s| s.to_le_bytes()).collect();
        assert_eq!(replies, [&expected[..], &expected[..]].concat());
    }
}
