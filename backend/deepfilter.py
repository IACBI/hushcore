"""Real-time DeepFilterNet 3 for the HQ AI mode.

DeepFilterNet's own `enhance()` is made for whole recordings: every call starts with an empty memory
and pads the audio with silence. Called once per 10 ms frame it makes speech worse than no
suppression at all. `DeepFilterStream` runs the same network frame by frame and keeps its memory, so
the result matches `enhance()` on the whole recording, delayed by `latency_samples`.
"""
import sys
import types

import numpy as np

SAMPLE_RATE = 48000

# Time spans of the two convolutions that look back: the input layers and the filter pathway.
_INPUT_FRAMES = 3
_PATHWAY_FRAMES = 5


def _provide_removed_torchaudio_module():
    """DeepFilterNet 0.5.6 imports a class for a type annotation from a module that torchaudio dropped."""
    try:
        import torchaudio.backend.common  # noqa: F401
    except ModuleNotFoundError:
        backend = types.ModuleType("torchaudio.backend")
        common = types.ModuleType("torchaudio.backend.common")
        common.AudioMetaData = object
        backend.common = common
        sys.modules["torchaudio.backend"] = backend
        sys.modules["torchaudio.backend.common"] = common


def _use_fast_convolutions(torch, model):
    """Send the per-channel convolutions to oneDNN, which takes about a third off the time per frame.

    PyTorch picks its generic kernel for inputs this small and runs it once per channel.
    """
    if not torch.backends.mkldnn.is_available():
        return

    def convolve(layer):
        return lambda x: torch.mkldnn_convolution(
            x, layer.weight, layer.bias, layer.padding, layer.stride, layer.dilation, layer.groups)

    def convolve_transposed(layer):
        # The same result as an ordinary convolution over the input with zeros between its samples.
        kernel = layer.weight.flip(-1)
        stride = layer.stride[1]
        start = kernel.shape[-1] - 1 - layer.padding[1]

        def forward(x):
            spread = (x.shape[-1] - 1) * stride + 1
            padded = x.new_zeros((*x.shape[:-1], start + spread + start + layer.output_padding[1]))
            padded[..., start:start + spread:stride] = x
            return torch.mkldnn_convolution(padded, kernel, layer.bias, (0, 0), (1, 1), (1, 1), layer.groups)
        return forward

    for layer in model.modules():
        if type(layer) is torch.nn.Conv2d and layer.groups > 1:
            layer.forward = convolve(layer)
        elif type(layer) is torch.nn.ConvTranspose2d and layer.groups == layer.in_channels == layer.out_channels:
            layer.forward = convolve_transposed(layer)


class _StreamingGRU:
    """Stands in for `nn.GRU.forward`: advances by the newest frame only and keeps the hidden state."""

    def __init__(self, gru):
        self._forward = gru.forward
        self.hidden = None

    def __call__(self, frames, hidden=None):
        newest, self.hidden = self._forward(frames[:, -1:], self.hidden)
        return newest.expand(-1, frames.shape[1], -1), self.hidden


class DeepFilterStream:
    """Loads the model (downloaded once by the package) and suppresses noise one frame at a time."""

    def __init__(self):
        _provide_removed_torchaudio_module()
        import libdf
        import torch
        from df.enhance import init_df
        from df.utils import get_norm_alpha

        self._torch = torch
        self._erb = libdf.erb
        self._model, self._stft, _ = init_df(log_level="ERROR", log_file=None)
        # init_df() prefers a GPU, but a frame this small spends longer travelling there than here.
        self._model = self._model.to("cpu").eval()
        # Handing work this small to other threads costs more than it saves.
        torch.set_num_threads(1)
        _use_fast_convolutions(torch, self._model)
        self._grus = []
        for module in self._model.modules():
            if isinstance(module, torch.nn.GRU):
                module.forward = _StreamingGRU(module)
                self._grus.append(module.forward)

        self._alpha = get_norm_alpha(False)
        self._erb_widths = self._stft.erb_widths()
        self._unit_norm_start = libdf.unit_norm_init(self._model.nb_df).reshape(-1)
        self._lookahead = self._model.df_lookahead
        self.frame_size = self._stft.hop_size()
        self.latency_frames = self._stft.fft_size() // self.frame_size - 1 + self._lookahead
        self.latency_samples = self.latency_frames * self.frame_size
        self.reset()

    def reset(self):
        """Forget the audio so far."""
        bands, bins, order = self._model.erb_bins, self._model.nb_df, self._model.df_order
        self._stft.reset()
        for gru in self._grus:
            gru.hidden = None
        self._erb_mean = np.linspace(-60.0, -90.0, bands, dtype=np.float32)
        self._unit_norm = self._unit_norm_start.copy()
        self._erb_features = np.zeros((1, 1, _INPUT_FRAMES, bands), dtype=np.float32)
        self._spec_features = np.zeros((1, 2, _INPUT_FRAMES, bins), dtype=np.float32)
        self._spectra = np.zeros((order, self._stft.fft_size() // 2 + 1), dtype=np.complex64)
        self._pathway = None
        self._strength = None
        self._dry = np.zeros(self.latency_samples, dtype=np.float32)
        self._seen = 0

    def process(self, frame, strength=1.0):
        """Return the next `frame_size` samples; `strength` 0 is the delayed input, 1 the full effect."""
        frame = np.ascontiguousarray(frame, dtype=np.float32)
        spectrum = self._stft.analysis(frame[None], reset=False)[0, 0]
        self._seen += 1
        self._push_features(spectrum)
        # The network describes the frame `_lookahead` steps back, so it starts once that one exists.
        clean = self._enhanced_spectrum() if self._seen > self._lookahead else np.zeros_like(spectrum)
        wet = self._stft.synthesis(clean[None, None], reset=False)[0]

        pending = np.concatenate((self._dry, frame))
        dry, self._dry = pending[:self.frame_size], pending[self.frame_size:]
        start = strength if self._strength is None else self._strength
        self._strength = strength
        blend = strength if start == strength else np.linspace(start, strength, self.frame_size + 1)[1:]
        return (dry + blend * (wet - dry)).astype(np.float32)

    def _push_features(self, spectrum):
        a = self._alpha
        erb = np.asarray(self._erb(spectrum[None, None], self._erb_widths)).reshape(-1)
        self._erb_mean = erb * (1 - a) + self._erb_mean * a
        low = spectrum[:self._model.nb_df]
        self._unit_norm = np.abs(low) * (1 - a) + self._unit_norm * a
        low = low / np.sqrt(self._unit_norm)

        for history, newest in (
            (self._erb_features, ((erb - self._erb_mean) / 40.0)[None]),
            (self._spec_features, np.stack((low.real, low.imag))),
        ):
            history[:, :, :-1] = history[:, :, 1:]
            # In training the network never saw what lies before its first look-ahead, and its memory
            # carries a different start on for many seconds.
            history[0, :, -1] = newest if self._seen > self._lookahead else 0.0
        self._spectra[:-1] = self._spectra[1:]
        self._spectra[-1] = spectrum

    def _enhanced_spectrum(self):
        torch, model = self._torch, self._model
        with torch.inference_mode():
            e0, e1, e2, e3, emb, c0, _ = model.enc(
                torch.from_numpy(self._erb_features), torch.from_numpy(self._spec_features))
            emb = emb[:, -1:]
            mask = model.erb_dec(emb, *(e[:, :, -1:] for e in (e3, e2, e1, e0)))
            gains = mask.matmul(model.erb_inv_fb).reshape(-1).numpy()
            if self._pathway is None:
                self._pathway = c0.new_zeros((*c0.shape[:2], _PATHWAY_FRAMES, c0.shape[3]))
            self._pathway = torch.cat((self._pathway[:, :, 1:], c0[:, :, -1:]), dim=2)
            coefs = model.df_dec(emb.expand(-1, _PATHWAY_FRAMES, -1), self._pathway)
            coefs = model.df_out_transform(coefs)[0, :, -1].numpy()  # [order, bins, 2]
        clean = self._spectra[-1 - self._lookahead] * gains
        bins = model.nb_df
        clean[:bins] = np.sum(self._spectra[:, :bins] * (coefs[..., 0] + 1j * coefs[..., 1]), axis=0)
        return clean
