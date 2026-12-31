//! The network of DeepFilterNet 3, one 10 ms frame at a time.
//!
//! Hendrik Schröter et al., "DeepFilterNet: Perceptually Motivated Real-Time Speech Enhancement" (2023),
//! <https://github.com/Rikorose/DeepFilterNet>. The weights are theirs (MIT or Apache-2.0, see
//! `models/deepfilternet3/LICENSE-DeepFilterNet`); this is a new implementation that neither allocates nor panics, so it
//! can run on the audio thread. An encoder feeds two decoders: one gives a gain per frequency band, the other
//! a short filter per bin for the lower part of the spectrum, where voices have their harmonics.
//!
//! Activations are stored as `[frequency][channel]`.

use std::sync::OnceLock;

use super::kernels::{add_matmul, add_product, add_scaled, dot, grouped, relu, sigmoid, tanh};

/// Frequency bands of the first decoder.
pub const BANDS: usize = 32;
/// Lowest bins of the spectrum, which the second decoder filters.
pub const BINS: usize = 96;
/// Frames that each of those filters spans.
pub const TAPS: usize = 5;

const CH: usize = 64;
const HIDDEN: usize = 256;
const EMB: usize = CH * BANDS / 4;
/// Frames that the input layers see.
const INPUT_FRAMES: usize = 3;
/// Frames of the encoder's first layer that the second decoder sees.
const PATH_FRAMES: usize = 5;
const FILTER: usize = 2 * TAPS;

static WEIGHT_BYTES: &[u8] = include_bytes!("../../../models/deepfilternet3/weights.f32");

type Slice = &'static [f32];

struct Separable {
    filter: Slice,
    mix: Slice,
    bias: Slice,
}

struct Gain {
    scale: Slice,
    bias: Slice,
}

struct Gru {
    input: Slice,
    hidden: Slice,
    input_bias: Slice,
    hidden_bias: Slice,
}

struct Weights {
    erb0: (Slice, Slice),
    erb1: Separable,
    erb2: Separable,
    erb3: Separable,
    df0: Separable,
    df1: Separable,
    df_emb: Slice,
    enc_in: Slice,
    enc_gru: Gru,
    enc_out: Slice,

    erb_in: Slice,
    erb_gru: [Gru; 2],
    erb_out: Slice,
    skip3: Gain,
    up3: Separable,
    skip2: Gain,
    up2: Separable,
    skip1: Gain,
    up1: Separable,
    skip0: Gain,
    mask: (Slice, Slice),

    path: Separable,
    df_in: Slice,
    df_gru: [Gru; 2],
    df_skip: Slice,
    df_out: Slice,
}

impl Weights {
    /// The weights that are part of the program. The first call takes a few milliseconds.
    fn get() -> &'static Self {
        static FLOATS: OnceLock<Vec<f32>> = OnceLock::new();
        static WEIGHTS: OnceLock<Weights> = OnceLock::new();
        WEIGHTS.get_or_init(|| {
            let floats = FLOATS.get_or_init(|| {
                WEIGHT_BYTES.as_chunks::<4>().0.iter().map(|b| f32::from_le_bytes(*b)).collect()
            });
            let (weights, rest) = Self::parse(floats);
            assert!(rest.is_empty(), "weights.f32 does not belong to this version of the network");
            weights
        })
    }

    /// Takes the parts in the order in which `models/deepfilternet3/export.py` writes them.
    fn parse(all: Slice) -> (Self, Slice) {
        let mut rest = all;
        let mut take = |n: usize| {
            let (part, tail) = rest.split_at(n);
            rest = tail;
            part
        };
        fn separable(take: &mut impl FnMut(usize) -> Slice, frames: usize) -> Separable {
            Separable { filter: take(frames * 3 * CH), mix: take(CH * CH), bias: take(CH) }
        }
        fn gain(take: &mut impl FnMut(usize) -> Slice) -> Gain {
            Gain { scale: take(CH), bias: take(CH) }
        }
        fn gru(take: &mut impl FnMut(usize) -> Slice) -> Gru {
            Gru {
                input: take(3 * HIDDEN * HIDDEN),
                hidden: take(3 * HIDDEN * HIDDEN),
                input_bias: take(3 * HIDDEN),
                hidden_bias: take(3 * HIDDEN),
            }
        }
        // Fields of a struct expression are evaluated in the order they are written.
        let weights = Self {
            erb0: (take(INPUT_FRAMES * 3 * CH), take(CH)),
            erb1: separable(&mut take, 1),
            erb2: separable(&mut take, 1),
            erb3: separable(&mut take, 1),
            df0: separable(&mut take, INPUT_FRAMES),
            df1: separable(&mut take, 1),
            df_emb: take(BINS / 2 * CH * EMB / 32),
            enc_in: take(EMB * HIDDEN / 16),
            enc_gru: gru(&mut take),
            enc_out: take(HIDDEN * EMB / 16),

            erb_in: take(EMB * HIDDEN / 16),
            erb_gru: [gru(&mut take), gru(&mut take)],
            erb_out: take(HIDDEN * EMB / 16),
            skip3: gain(&mut take),
            up3: separable(&mut take, 1),
            skip2: gain(&mut take),
            up2: separable(&mut take, 1),
            skip1: gain(&mut take),
            up1: separable(&mut take, 1),
            skip0: gain(&mut take),
            mask: (take(3 * CH), take(1)),

            path: Separable {
                filter: take(PATH_FRAMES * FILTER * CH / 2),
                mix: take(FILTER * FILTER),
                bias: take(FILTER),
            },
            df_in: take(EMB * HIDDEN / 8),
            df_gru: [gru(&mut take), gru(&mut take)],
            df_skip: take(EMB * HIDDEN / 16),
            df_out: take(HIDDEN * BINS * FILTER / 16),
        };
        (weights, rest)
    }
}

/// Input and memory of the network, and what it worked out for the newest frame.
struct State {
    /// The last frames of the features, oldest first.
    erb: [[f32; BANDS]; INPUT_FRAMES],
    spec: [[[f32; 2]; BINS]; INPUT_FRAMES],
    /// The last frames of `c0`; `path_at` is the oldest.
    path: Vec<f32>,
    path_at: usize,
    hidden: [[f32; HIDDEN]; 5],
    mask: [f32; BANDS],
    filters: Vec<f32>,
}

/// Intermediate results, allocated once.
struct Scratch {
    e0: Vec<f32>,
    e1: Vec<f32>,
    e2: Vec<f32>,
    e3: Vec<f32>,
    c0: Vec<f32>,
    c1: Vec<f32>,
    emb: Vec<f32>,
    dec: Vec<f32>,
    up: Vec<f32>,
    filtered: Vec<f32>,
}

pub struct Net {
    weights: &'static Weights,
    state: State,
    scratch: Scratch,
    #[cfg(target_arch = "x86_64")]
    avx2: bool,
}

impl Net {
    pub fn new() -> Self {
        Self {
            weights: Weights::get(),
            state: State {
                erb: [[0.0; BANDS]; INPUT_FRAMES],
                spec: [[[0.0; 2]; BINS]; INPUT_FRAMES],
                path: vec![0.0; PATH_FRAMES * BINS * CH],
                path_at: 0,
                hidden: [[0.0; HIDDEN]; 5],
                mask: [0.0; BANDS],
                filters: vec![0.0; BINS * FILTER],
            },
            scratch: Scratch {
                e0: vec![0.0; BANDS * CH],
                e1: vec![0.0; BANDS / 2 * CH],
                e2: vec![0.0; EMB],
                e3: vec![0.0; EMB],
                c0: vec![0.0; BINS * CH],
                c1: vec![0.0; BINS / 2 * CH],
                emb: vec![0.0; EMB],
                dec: vec![0.0; BANDS * CH],
                up: vec![0.0; BANDS * CH],
                filtered: vec![0.0; BINS * CH],
            },
            #[cfg(target_arch = "x86_64")]
            avx2: is_x86_feature_detected!("avx2") && is_x86_feature_detected!("fma"),
        }
    }

    /// Forgets the audio so far.
    pub fn reset(&mut self) {
        let s = &mut self.state;
        s.erb = [[0.0; BANDS]; INPUT_FRAMES];
        s.spec = [[[0.0; 2]; BINS]; INPUT_FRAMES];
        s.path.fill(0.0);
        s.hidden = [[0.0; HIDDEN]; 5];
    }

    /// Gain for every band.
    pub fn mask(&self) -> &[f32; BANDS] {
        &self.state.mask
    }

    /// For every bin the real and imaginary part of `TAPS` coefficients, the one for the oldest frame first.
    pub fn filters(&self) -> &[[f32; FILTER]] {
        self.state.filters.as_chunks().0
    }

    /// Appends one frame of features without working out a result.
    pub fn push(&mut self, erb: &[f32; BANDS], spec: &[[f32; 2]; BINS]) {
        let s = &mut self.state;
        s.erb.rotate_left(1);
        s.erb[INPUT_FRAMES - 1] = *erb;
        s.spec.rotate_left(1);
        s.spec[INPUT_FRAMES - 1] = *spec;
    }

    /// Advances the network by the frame pushed last.
    pub fn step(&mut self) {
        #[cfg(target_arch = "x86_64")]
        {
            if self.avx2 {
                // SAFETY: `new` checked that this processor has AVX2 and FMA.
                unsafe { step_avx2(self.weights, &mut self.state, &mut self.scratch) }
            } else {
                step::<false>(self.weights, &mut self.state, &mut self.scratch);
            }
        }
        #[cfg(not(target_arch = "x86_64"))]
        step::<{ cfg!(target_arch = "aarch64") }>(self.weights, &mut self.state, &mut self.scratch);
    }

    #[cfg(all(test, target_arch = "x86_64"))]
    pub fn without_avx2() -> Self {
        Self { avx2: false, ..Self::new() }
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn step_avx2(w: &Weights, s: &mut State, t: &mut Scratch) {
    step::<true>(w, s, t);
}

#[inline(always)]
fn step<const FMA: bool>(w: &Weights, s: &mut State, t: &mut Scratch) {
    // Encoder
    first_erb::<FMA>(&s.erb, w.erb0, &mut t.e0);
    down::<FMA>(&t.e0, &w.erb1, 2, &mut t.filtered, &mut t.e1);
    down::<FMA>(&t.e1, &w.erb2, 2, &mut t.filtered, &mut t.e2);
    down::<FMA>(&t.e2, &w.erb3, 1, &mut t.filtered, &mut t.e3);
    first_spec::<FMA>(&s.spec, &w.df0, &mut t.filtered, &mut t.c0);
    down::<FMA>(&t.c0, &w.df1, 2, &mut t.filtered, &mut t.c1);

    grouped::<FMA>(&t.c1, w.df_emb, 32, &mut t.emb);
    relu(&mut t.emb);
    for (e, &e3) in t.emb.iter_mut().zip(&t.e3) {
        *e += e3;
    }
    let [enc, erb0, erb1, df0, df1] = &mut s.hidden;
    let mut x = [0.0f32; HIDDEN];
    grouped::<FMA>(&t.emb, w.enc_in, 16, &mut x);
    relu(&mut x);
    gru::<FMA>(&x, &w.enc_gru, enc);
    grouped::<FMA>(enc, w.enc_out, 16, &mut t.emb);
    relu(&mut t.emb);

    // Gains per band
    grouped::<FMA>(&t.emb, w.erb_in, 16, &mut x);
    relu(&mut x);
    gru::<FMA>(&x, &w.erb_gru[0], erb0);
    gru::<FMA>(erb0, &w.erb_gru[1], erb1);
    let quarter = &mut t.dec[..EMB];
    grouped::<FMA>(erb1, w.erb_out, 16, quarter);
    relu(quarter);
    add_skip(&t.e3, &w.skip3, quarter);
    down::<FMA>(quarter, &w.up3, 1, &mut t.filtered, &mut t.up[..EMB]);
    add_skip(&t.e2, &w.skip2, &mut t.up[..EMB]);
    up::<FMA>(&t.up[..EMB], &w.up2, &mut t.filtered, &mut t.dec[..2 * EMB]);
    add_skip(&t.e1, &w.skip1, &mut t.dec[..2 * EMB]);
    up::<FMA>(&t.dec[..2 * EMB], &w.up1, &mut t.filtered, &mut t.up);
    add_skip(&t.e0, &w.skip0, &mut t.up);
    for (f, m) in s.mask.iter_mut().enumerate() {
        let mut sum = w.mask.1[0];
        for (k, filter) in w.mask.0.as_chunks::<CH>().0.iter().enumerate() {
            if let Some(x) = neighbour(&t.up, f + k) {
                sum += dot::<FMA>(x, filter);
            }
        }
        *m = sigmoid::<FMA>(sum);
    }

    // Filters per bin
    let frame = BINS * CH;
    s.path[s.path_at * frame..][..frame].copy_from_slice(&t.c0);
    s.path_at = (s.path_at + 1) % PATH_FRAMES;
    grouped::<FMA>(&t.emb, w.df_in, 8, &mut x);
    relu(&mut x);
    gru::<FMA>(&x, &w.df_gru[0], df0);
    gru::<FMA>(df0, &w.df_gru[1], df1);
    grouped::<FMA>(&t.emb, w.df_skip, 16, &mut x);
    for (x, &h) in x.iter_mut().zip(df1.iter()) {
        *x += h;
    }
    grouped::<FMA>(&x, w.df_out, 16, &mut s.filters);
    for (f, out) in s.filters.as_chunks_mut::<FILTER>().0.iter_mut().enumerate() {
        let mut sums = [0.0f32; FILTER];
        for (i, filter) in w.path.filter.as_chunks::<{ FILTER * CH / 2 }>().0.iter().enumerate() {
            let x = &s.path[(s.path_at + i) % PATH_FRAMES * frame + f * CH..][..CH];
            for (o, (sum, filter)) in sums.iter_mut().zip(filter.as_chunks::<{ CH / 2 }>().0.iter()).enumerate() {
                // Half of the outputs see half of the channels, the others the other half.
                *sum += dot::<FMA>(&x[o / TAPS * (CH / 2)..][..CH / 2], filter);
            }
        }
        let mut path = [0.0f32; FILTER];
        path.copy_from_slice(w.path.bias);
        add_matmul::<FMA>(&sums, w.path.mix, &mut path);
        relu(&mut path);
        for (o, &p) in out.iter_mut().zip(&path) {
            *o = tanh::<FMA>(*o) + p;
        }
    }
}

/// The channels at frequency `f1 - 1`, or nothing beyond either end.
#[inline(always)]
fn neighbour(x: &[f32], f1: usize) -> Option<&[f32]> {
    x.get(f1.checked_sub(1)? * CH..f1 * CH)
}

/// Mixes the channels of every frequency: the second half of a separable convolution.
#[inline(always)]
fn mix<const FMA: bool>(x: &[f32], w: &Separable, y: &mut [f32]) {
    for (x, y) in x.as_chunks::<CH>().0.iter().zip(y.as_chunks_mut::<CH>().0) {
        y.copy_from_slice(w.bias);
        add_matmul::<FMA>(x, w.mix, y);
        relu(y);
    }
}

/// Convolution over three frequencies that keeps every `stride`-th.
#[inline(always)]
fn down<const FMA: bool>(x: &[f32], w: &Separable, stride: usize, filtered: &mut [f32], y: &mut [f32]) {
    let filtered = &mut filtered[..y.len()];
    filtered.fill(0.0);
    for (f, out) in filtered.as_chunks_mut::<CH>().0.iter_mut().enumerate() {
        for (k, filter) in w.filter.as_chunks::<CH>().0.iter().enumerate() {
            if let Some(x) = neighbour(x, f * stride + k) {
                add_product::<FMA>(x, filter, out);
            }
        }
    }
    mix::<FMA>(filtered, w, y);
}

/// Transposed convolution over three frequencies that doubles their number.
#[inline(always)]
fn up<const FMA: bool>(x: &[f32], w: &Separable, filtered: &mut [f32], y: &mut [f32]) {
    let filtered = &mut filtered[..y.len()];
    filtered.fill(0.0);
    for (f, x) in x.as_chunks::<CH>().0.iter().enumerate() {
        for (k, filter) in w.filter.as_chunks::<CH>().0.iter().enumerate() {
            if let Some(out) = (2 * f + k).checked_sub(1).and_then(|to| filtered.get_mut(to * CH..(to + 1) * CH)) {
                add_product::<FMA>(x, filter, out);
            }
        }
    }
    mix::<FMA>(filtered, w, y);
}

#[inline(always)]
fn first_erb<const FMA: bool>(x: &[[f32; BANDS]; INPUT_FRAMES], w: (Slice, Slice), y: &mut [f32]) {
    for (f, y) in y.as_chunks_mut::<CH>().0.iter_mut().enumerate() {
        y.copy_from_slice(w.1);
        for (x, w) in x.iter().zip(w.0.as_chunks::<{ 3 * CH }>().0.iter()) {
            for (k, w) in w.as_chunks::<CH>().0.iter().enumerate() {
                if let Some(&x) = (f + k).checked_sub(1).and_then(|f| x.get(f)) {
                    add_scaled::<FMA>(x, w, y);
                }
            }
        }
        relu(y);
    }
}

/// Half of the channels look at the real parts, the other half at the imaginary parts.
#[inline(always)]
fn first_spec<const FMA: bool>(
    x: &[[[f32; 2]; BINS]; INPUT_FRAMES],
    w: &Separable,
    filtered: &mut [f32],
    y: &mut [f32],
) {
    filtered.fill(0.0);
    for (f, y) in filtered.as_chunks_mut::<CH>().0.iter_mut().enumerate() {
        let (re, im) = y.split_at_mut(CH / 2);
        for (x, w) in x.iter().zip(w.filter.as_chunks::<{ 3 * CH }>().0.iter()) {
            for (k, w) in w.as_chunks::<CH>().0.iter().enumerate() {
                if let Some(x) = (f + k).checked_sub(1).and_then(|f| x.get(f)) {
                    add_scaled::<FMA>(x[0], &w[..CH / 2], re);
                    add_scaled::<FMA>(x[1], &w[CH / 2..], im);
                }
            }
        }
    }
    mix::<FMA>(filtered, w, y);
}

/// Adds `relu(x * scale + bias)`: how a decoder layer looks at the encoder layer of the same size.
#[inline(always)]
fn add_skip(x: &[f32], w: &Gain, y: &mut [f32]) {
    for (x, y) in x.as_chunks::<CH>().0.iter().zip(y.as_chunks_mut::<CH>().0) {
        for (((y, &x), &scale), &bias) in y.iter_mut().zip(x).zip(w.scale).zip(w.bias) {
            *y += (x * scale + bias).max(0.0);
        }
    }
}

/// One step of a gated recurrent unit; `h` is its memory and its output.
#[inline(always)]
fn gru<const FMA: bool>(x: &[f32; HIDDEN], w: &Gru, h: &mut [f32; HIDDEN]) {
    let mut a = [0.0f32; 3 * HIDDEN];
    let mut b = [0.0f32; 3 * HIDDEN];
    a.copy_from_slice(w.input_bias);
    b.copy_from_slice(w.hidden_bias);
    add_matmul::<FMA>(x, w.input, &mut a);
    add_matmul::<FMA>(h, w.hidden, &mut b);
    let ((ar, a), (br, b)) = (a.split_at(HIDDEN), b.split_at(HIDDEN));
    let ((az, an), (bz, bn)) = (a.split_at(HIDDEN), b.split_at(HIDDEN));
    for ((((((h, &ar), &br), &az), &bz), &an), &bn) in h.iter_mut().zip(ar).zip(br).zip(az).zip(bz).zip(an).zip(bn) {
        let reset = sigmoid::<FMA>(ar + br);
        let update = sigmoid::<FMA>(az + bz);
        let new = tanh::<FMA>(an + reset * bn);
        *h = new + update * (*h - new);
    }
}
