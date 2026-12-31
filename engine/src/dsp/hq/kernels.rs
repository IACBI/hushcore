//! The arithmetic of the network, written so that the compiler vectorises it.
//!
//! Everything is `inline(always)`: the code takes on the instruction set of the function it ends up in, and
//! `Net::step` has one version for AVX2. `FMA` says whether that version has a fused multiply-add; without
//! one, `mul_add` would be a slow library call.

const LANES: usize = 16;

#[inline(always)]
fn madd<const FMA: bool>(a: f32, b: f32, c: f32) -> f32 {
    if FMA {
        a.mul_add(b, c)
    } else {
        a * b + c
    }
}

/// `y += x * w`, element by element.
#[inline(always)]
pub fn add_product<const FMA: bool>(x: &[f32], w: &[f32], y: &mut [f32]) {
    for ((y, &x), &w) in y.iter_mut().zip(x).zip(w) {
        *y = madd::<FMA>(x, w, *y);
    }
}

/// `y += x * w` for one number `x`.
#[inline(always)]
pub fn add_scaled<const FMA: bool>(x: f32, w: &[f32], y: &mut [f32]) {
    for (y, &w) in y.iter_mut().zip(w) {
        *y = madd::<FMA>(x, w, *y);
    }
}

/// `y += x W`, where `w` holds one row of `y.len()` numbers for every element of `x`.
#[inline(always)]
pub fn add_matmul<const FMA: bool>(x: &[f32], w: &[f32], y: &mut [f32]) {
    let n = y.len();
    let (fours, rest) = x.as_chunks::<4>();
    let (w4, w1) = w.split_at((fours.len() * 4 * n).min(w.len()));
    // Four rows at a time, so that `y` is loaded and stored a quarter as often.
    for (x, w) in fours.iter().zip(w4.chunks_exact(4 * n)) {
        let (a, w) = w.split_at(n);
        let (b, w) = w.split_at(n);
        let (c, d) = w.split_at(n);
        for ((((y, &a), &b), &c), &d) in y.iter_mut().zip(a).zip(b).zip(c).zip(d) {
            *y = madd::<FMA>(x[3], d, madd::<FMA>(x[2], c, madd::<FMA>(x[1], b, madd::<FMA>(x[0], a, *y))));
        }
    }
    for (&x, w) in rest.iter().zip(w1.chunks_exact(n)) {
        add_scaled::<FMA>(x, w, y);
    }
}

/// `y = x W` with `groups` separate matrices, each connecting its own part of `x` to its own part of `y`.
#[inline(always)]
pub fn grouped<const FMA: bool>(x: &[f32], w: &[f32], groups: usize, y: &mut [f32]) {
    y.fill(0.0);
    let (nx, ny) = (x.len() / groups, y.len() / groups);
    for ((x, w), y) in x.chunks_exact(nx).zip(w.chunks_exact(nx * ny)).zip(y.chunks_exact_mut(ny)) {
        add_matmul::<FMA>(x, w, y);
    }
}

#[inline(always)]
pub fn dot<const FMA: bool>(a: &[f32], b: &[f32]) -> f32 {
    let mut sums = [0.0f32; LANES];
    let ((a, ra), (b, rb)) = (a.as_chunks::<LANES>(), b.as_chunks::<LANES>());
    for (a, b) in a.iter().zip(b) {
        for ((s, &a), &b) in sums.iter_mut().zip(a).zip(b) {
            *s = madd::<FMA>(a, b, *s);
        }
    }
    let rest: f32 = ra.iter().zip(rb).map(|(a, b)| a * b).sum();
    sums.iter().sum::<f32>() + rest
}

#[inline(always)]
pub fn relu(y: &mut [f32]) {
    for y in y {
        *y = y.max(0.0);
    }
}

/// `e^x` to about 1e-7 relative, for |x| up to 87 (the method of the Cephes library). Unlike `f32::exp` it
/// can be vectorised.
#[inline(always)]
fn exp<const FMA: bool>(x: f32) -> f32 {
    // Adding this pushes the fraction out of the mantissa, which leaves the nearest integer in its low bits.
    const ROUND: f32 = 12_582_912.0;
    let x = x.clamp(-87.0, 87.0);
    let shifted = madd::<FMA>(x, std::f32::consts::LOG2_E, ROUND);
    let k = shifted - ROUND;
    let r = madd::<FMA>(k, 2.121_944_4e-4, madd::<FMA>(k, -0.693_359_4, x));
    let p = madd::<FMA>(1.987_569_1e-4, r, 1.398_199_9e-3);
    let p = madd::<FMA>(p, r, 8.333_452e-3);
    let p = madd::<FMA>(p, r, 4.166_579_6e-2);
    let p = madd::<FMA>(p, r, 1.666_666_5e-1);
    let p = madd::<FMA>(p, r, 0.5);
    let p = madd::<FMA>(p * r, r, r) + 1.0;
    let power = shifted.to_bits().wrapping_sub(ROUND.to_bits()).wrapping_add(127) << 23;
    p * f32::from_bits(power)
}

#[inline(always)]
pub fn sigmoid<const FMA: bool>(x: f32) -> f32 {
    1.0 / (1.0 + exp::<FMA>(-x))
}

#[inline(always)]
pub fn tanh<const FMA: bool>(x: f32) -> f32 {
    1.0 - 2.0 / (1.0 + exp::<FMA>(2.0 * x))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn activations_match_the_standard_library() {
        for i in -20_000..=20_000 {
            let x = i as f32 * 0.01;
            let exact = f64::from(x);
            assert!((f64::from(sigmoid::<false>(x)) - 1.0 / (1.0 + (-exact).exp())).abs() < 2e-7, "sigmoid({x})");
            assert!((f64::from(tanh::<false>(x)) - exact.tanh()).abs() < 3e-7, "tanh({x})");
        }
        assert!(sigmoid::<false>(f32::INFINITY).is_finite() && tanh::<false>(f32::NEG_INFINITY).is_finite());
    }

    #[test]
    fn products_match_the_definition() {
        let x: Vec<f32> = (0..7).map(|i| i as f32 - 2.5).collect();
        let w: Vec<f32> = (0..7 * 37).map(|i| (i as f32 * 0.7).sin()).collect();
        let mut y = vec![1.0; 37];
        add_matmul::<false>(&x, &w, &mut y);
        for (j, y) in y.iter().enumerate() {
            let exact: f32 = (0..7).map(|i| x[i] * w[i * 37 + j]).sum::<f32>() + 1.0;
            assert!((y - exact).abs() < 1e-5);
        }
        let exact: f32 = w[..37].iter().zip(&w[37..74]).map(|(a, b)| a * b).sum();
        assert!((dot::<false>(&w[..37], &w[37..74]) - exact).abs() < 1e-5);
    }
}
