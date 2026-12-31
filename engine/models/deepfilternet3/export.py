"""Writes weights.f32 and the reference recording that engine/tests/hq_ai.rs checks the network against.

Only needed to move to another DeepFilterNet release; the engine itself uses nothing but weights.f32.
Python 3.11 with torch, torchaudio and deepfilternet==0.5.6, from the repository root:

    python engine/models/deepfilternet3/export.py

weights.f32 holds little-endian floats without a header, in the order in which Weights::parse in
engine/src/dsp/hq/net.rs reads them. Batch normalisation is folded into the convolution before it.
"""
import sys
import types
from pathlib import Path

import numpy as np
import torch

HERE = Path(__file__).resolve().parent
GOLDEN = HERE.parents[1] / "tests" / "golden"

# DeepFilterNet 0.5.6 imports a type from a module that later torchaudio releases dropped.
common = types.ModuleType("torchaudio.backend.common")
common.AudioMetaData = object
sys.modules.setdefault("torchaudio.backend", types.ModuleType("torchaudio.backend"))
sys.modules.setdefault("torchaudio.backend.common", common)

from df.enhance import enhance, init_df  # noqa: E402


def norm(layers):
    """Scale and offset per channel that the batch normalisation in `layers` amounts to."""
    bn = next(m for m in layers if isinstance(m, torch.nn.BatchNorm2d))
    scale = bn.weight / torch.sqrt(bn.running_var + bn.eps)
    return scale, bn.bias - bn.running_mean * scale


def convs(layers):
    return [m for m in layers if isinstance(m, (torch.nn.Conv2d, torch.nn.ConvTranspose2d))]


def full(layers):
    """[out, in, time, freq] -> [time, freq, in * out], normalised."""
    (conv,), (scale, bias) = convs(layers), norm(layers)
    return [(conv.weight * scale[:, None, None, None]).permute(2, 3, 1, 0), bias]


def separable(layers):
    """One filter per output channel as [time, freq, channel], then a matrix [in, out], normalised."""
    (conv, mix), (scale, bias) = convs(layers), norm(layers)
    return [conv.weight[:, 0].permute(1, 2, 0), (mix.weight[:, :, 0, 0] * scale[:, None]).T, bias]


def gain(layers):
    (conv,), (scale, bias) = convs(layers), norm(layers)
    return [conv.weight.reshape(-1) * scale, bias]


def gru(module, layer):
    """Matrices as [in, 3 * hidden] with the reset, update and candidate parts side by side."""
    get = lambda name: getattr(module, f"{name}_l{layer}")
    return [get("weight_ih").T, get("weight_hh").T, get("bias_ih"), get("bias_hh")]


def tensors(model):
    enc, erb, df = model.enc, model.erb_dec, model.df_dec
    yield from full(enc.erb_conv0)
    for layers in (enc.erb_conv1, enc.erb_conv2, enc.erb_conv3, enc.df_conv0, enc.df_conv1):
        yield from separable(layers)
    yield enc.df_fc_emb[0].weight
    yield enc.emb_gru.linear_in[0].weight
    yield from gru(enc.emb_gru.gru, 0)
    yield enc.emb_gru.linear_out[0].weight

    yield erb.emb_gru.linear_in[0].weight
    yield from gru(erb.emb_gru.gru, 0)
    yield from gru(erb.emb_gru.gru, 1)
    yield erb.emb_gru.linear_out[0].weight
    for skip, up in ((erb.conv3p, erb.convt3), (erb.conv2p, erb.convt2), (erb.conv1p, erb.convt1)):
        yield from gain(skip)
        yield from separable(up)
    yield from gain(erb.conv0p)
    yield from full(erb.conv0_out)

    (conv, mix), (scale, bias) = convs(df.df_convp), norm(df.df_convp)
    yield conv.weight[:, :, :, 0].permute(2, 0, 1)  # [time, out, in of the group]
    yield (mix.weight[:, :, 0, 0] * scale[:, None]).T
    yield bias
    yield df.df_gru.linear_in[0].weight
    yield from gru(df.df_gru.gru, 0)
    yield from gru(df.df_gru.gru, 1)
    yield df.df_skip.weight
    yield df.df_out[0].weight


def voice_and_noise(seconds=1.5, sr=48000):
    """A buzz with moving formants, in syllables, with white noise 10 dB below it."""
    rng = np.random.default_rng(3)
    t = np.arange(int(seconds * sr)) / sr
    pitch = 2 * np.pi * np.cumsum(120 + 15 * np.sin(2 * np.pi * 0.7 * t)) / sr
    formant = 600 + 300 * np.sin(2 * np.pi * 1.1 * t)
    voice = sum(np.exp(-((k * 120 - formant) / 250) ** 2) * np.sin(k * pitch) for k in range(1, 25))
    voice *= np.clip(np.sin(2 * np.pi * 2.0 * t) * 3, 0, 1)
    voice *= 0.1 / np.sqrt(np.mean(voice ** 2))
    noise = rng.standard_normal(t.size)
    noise *= 0.1 * 10 ** (-10 / 20) / np.sqrt(np.mean(noise ** 2))
    return (voice + noise).astype("<f4")


def main():
    model, state, _ = init_df(log_level="ERROR", log_file=None)
    model = model.to("cpu").eval()
    with torch.no_grad():
        flat = np.concatenate([t.contiguous().numpy().reshape(-1) for t in tensors(model)]).astype("<f4")
        (HERE / "weights.f32").write_bytes(flat.tobytes())
        x = voice_and_noise()
        y = enhance(model, state, torch.from_numpy(x)[None])[0].numpy().astype("<f4")
    (GOLDEN / "hq_ai.input.f32").write_bytes(x.tobytes())
    (GOLDEN / "hq_ai.expected.f32").write_bytes(y.tobytes())
    print(f"{flat.size} weights, {x.size} samples of reference audio")


if __name__ == "__main__":
    main()
