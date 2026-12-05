"""Voice effects for the local voice (2.14): "ultron" turns the Piper voice into a deeper, metallic machine voice.

An original stylisation, not an imitation of any actor:
* deeper: speech is synthesised faster (Piper's length scale) and then stretched back to normal length, which lowers
  pitch and formants without changing the speaking speed;
* metallic: a short comb delay (a hollow, resonant "inside a machine" colour) plus a little ring modulation;
* grit: gentle saturation, then the level is normalised.
numpy only, so nothing new to install, and each sentence is processed in a few milliseconds.
"""
from __future__ import annotations

import numpy as np

EFFECTS = ("ultron", "none")


class VoiceEffect:
    def __init__(self, sample_rate: int, name: str = "ultron", pitch: float = 0.80, metal: float = 0.22):
        self.sr = int(sample_rate)
        self.name = name if name in EFFECTS else "none"
        self.pitch = float(pitch)      # < 1 = deeper (0.80 is about 4 semitones down)
        self.metal = float(metal)      # ring-modulation mix, 0..1
        self._phase = 0.0              # ring-modulator phase, continuous across sentences

    @property
    def active(self) -> bool:
        return self.name == "ultron"

    def length_scale(self, base: float) -> float:
        """Piper length scale to synthesise with, so the stretched result has the normal speed."""
        return base * self.pitch if self.active else base

    def process(self, audio: np.ndarray) -> np.ndarray:
        """int16 mono in, int16 mono out (longer by 1/pitch when the effect is on)."""
        if not self.active or audio.size < 2:
            return audio
        x = audio.astype(np.float32) / 32768.0
        # 1. deeper: stretch by 1/pitch (linear interpolation)
        pos = np.arange(0, x.size - 1, self.pitch, dtype=np.float64)
        y = np.interp(pos, np.arange(x.size), x).astype(np.float32)
        # 2. metallic: comb delays at 9 ms and 17 ms
        out = y.copy()
        for ms, gain in ((9, 0.45), (17, 0.25)):
            d = int(self.sr * ms / 1000)
            if d < y.size:
                out[d:] += gain * y[:-d]
        # ... plus a little ring modulation (a low 48 Hz carrier keeps the words clear)
        t = self._phase + np.arange(out.size, dtype=np.float64) / self.sr
        self._phase = float(t[-1] + 1.0 / self.sr) % 1.0
        out = (1 - self.metal) * out + self.metal * out * np.sin(2 * np.pi * 48.0 * t).astype(np.float32)
        # 3. grit: soft saturation, then normalise the peak
        out = np.tanh(1.6 * out)
        peak = float(np.max(np.abs(out))) or 1.0
        out = out * (0.89 / peak)
        return (out * 32767).astype(np.int16)
