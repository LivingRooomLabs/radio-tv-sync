"""Offset estimation between the TV audio and the radio audio.

The two feeds have different announcers, but both carry the same arena
sound (horns, buzzers, PA music, crowd). GCC-PHAT cross-correlation whitens
the spectrum so those shared transients produce a sharp peak at the true lag
even when each feed's commentary is much louder than the shared part.
"""
from dataclasses import dataclass

import numpy as np
from scipy import signal

ANALYSIS_SR = 8000


class Decimator:
    """Streaming 48 kHz (any channels) -> 8 kHz mono, preserving sample alignment.

    Output sample k corresponds to input sample k*factor, so indices map
    exactly between the full-rate and analysis-rate buffers.
    """

    def __init__(self, in_sr: int = 48000, out_sr: int = ANALYSIS_SR):
        assert in_sr % out_sr == 0
        self.factor = in_sr // out_sr
        self.taps = signal.firwin(121, 0.9 * out_sr / 2, fs=in_sr).astype(np.float64)
        self.zi = np.zeros(len(self.taps) - 1)
        self.phase = 0  # index within the next chunk of the next kept sample

    def reset(self):
        self.zi[:] = 0
        self.phase = 0

    def process(self, x: np.ndarray) -> np.ndarray:
        mono = x.mean(axis=1) if x.ndim == 2 else x
        y, self.zi = signal.lfilter(self.taps, 1.0, mono.astype(np.float64), zi=self.zi)
        out = y[self.phase::self.factor]
        n = len(mono)
        # next kept index relative to the start of the following chunk
        self.phase = (self.phase - n) % self.factor
        return out.astype(np.float32)


@dataclass
class Match:
    lag: int            # index in `haystack` where `needle` aligns best
    score: float        # peak height in noise standard deviations
    ratio: float        # peak / best peak elsewhere (> 0.5 s away)


def _bandpass(x: np.ndarray, sr: int) -> np.ndarray:
    sos = signal.butter(4, [150, 3600], btype="band", fs=sr, output="sos")
    return signal.sosfiltfilt(sos, x)


def find_offset(needle: np.ndarray, haystack: np.ndarray, sr: int = ANALYSIS_SR,
                beta: float = 0.85) -> Match | None:
    """Find where `needle` occurs inside `haystack` using (beta-)GCC-PHAT.

    Returns None if the inputs are too short or silent.
    """
    return find_offsets([needle], haystack, sr, beta)[0]


def find_offsets(needles, haystack: np.ndarray, sr: int = ANALYSIS_SR,
                 beta: float = 0.85) -> list:
    """find_offset for several same-length needles, sharing the haystack FFT."""
    m = len(haystack)
    n = len(needles[0])
    if n < sr * 2 or m < n:
        return [None] * len(needles)
    b = _bandpass(haystack.astype(np.float64), sr)
    if np.std(b) < 1e-6:
        return [None] * len(needles)
    nfft = 1 << int(np.ceil(np.log2(n + m)))
    B = np.fft.rfft(b, nfft)
    win = np.hanning(n)
    out = []
    for needle in needles:
        a = _bandpass(needle.astype(np.float64), sr)
        if np.std(a) < 1e-6:
            out.append(None)
            continue
        A = np.fft.rfft(a * win, nfft)
        G = B * np.conj(A)
        G /= np.abs(G) ** beta + 1e-12
        r = np.abs(np.fft.irfft(G, nfft)[: m - n + 1])
        out.append(_score(r, sr))
    return out


def _score(r: np.ndarray, sr: int) -> Match | None:

    k = int(np.argmax(r))
    peak = r[k]
    guard = int(0.02 * sr)
    mask = np.ones(len(r), bool)
    mask[max(0, k - guard): k + guard + 1] = False
    rest = r[mask]
    if len(rest) < 10:
        return None
    noise = np.std(rest) + 1e-12
    score = float((peak - np.mean(rest)) / noise)

    far = np.ones(len(r), bool)
    fg = int(0.5 * sr)
    far[max(0, k - fg): k + fg + 1] = False
    second = r[far].max() if far.any() else 0.0
    ratio = float(peak / (second + 1e-12))
    return Match(lag=k, score=score, ratio=ratio)
