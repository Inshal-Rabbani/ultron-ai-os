"""Double-clap detection: clap twice and JARVIS opens.

A clap is a short, loud, broadband burst: it rises sharply above the room's noise floor, carries much more
high-frequency energy than speech, and dies away within about 150 ms. Two of them 0.12-0.8 s apart count as a
double clap. Everything is processed in memory, frame by frame; no audio is stored or sent anywhere.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

import numpy as np

log = logging.getLogger(__name__)

RATE = 16000
FRAME = 320  # 20 ms


class ClapDetector:
    """Pure signal processing; feed it 20 ms float32 frames in [-1, 1]. Returns True on a double clap.

    To avoid false triggers (keyboard clicks next to a laptop mic, speech, a door), the gesture must be isolated:
    no other sound onset in the ``quiet_before`` seconds before the first clap, none between the two claps,
    and none in the ``quiet_after`` seconds after the second (so the trigger fires that long after the clap).
    The first ``warmup`` seconds after the microphone opens only learn the room's noise floor.
    """

    def __init__(self, sensitivity: float = 0.5, rate: int = RATE, min_gap: float = 0.12, max_gap: float = 0.8,
                 cooldown: float = 2.5, warmup: float = 1.0, quiet_before: float = 0.5, quiet_after: float = 0.4):
        s = min(max(float(sensitivity), 0.0), 1.0)
        # Higher sensitivity: quieter claps count (peak and how far above the noise floor they must be).
        self.min_peak = 0.35 - 0.25 * s          # 0.35 .. 0.10 of full scale
        self.min_ratio = 14.0 - 8.0 * s          # 14x .. 6x the background RMS
        self.min_hf = 0.30                        # share of energy above 1.5 kHz (speech is mostly below)
        self.max_len = 0.15                       # a clap is over within 150 ms
        self.rate, self.min_gap, self.max_gap, self.cooldown = rate, min_gap, max_gap, cooldown
        self.warmup, self.quiet_before, self.quiet_after = warmup, quiet_before, quiet_after
        self.noise = 0.01
        self._start: float | None = None
        self._pending: tuple[float, float] | None = None  # (onset time, peak rms) of a burst being checked
        self._prev_loud = False
        self._last_onset = -1e9                   # onset time of the most recent loud sound of any kind
        self._prev_onset = -1e9                   # the onset before that one
        self._claps: list[float] = []
        self._candidate: float | None = None      # second clap heard; waiting for quiet_after of silence
        self._last_trigger = -1e9

    def _hf_ratio(self, frame: np.ndarray) -> float:
        spec = np.abs(np.fft.rfft(frame * np.hanning(len(frame)))) ** 2
        total = spec.sum() + 1e-12
        cut = int(1500 * len(frame) / self.rate)
        return float(spec[cut:].sum() / total)

    def process(self, frame: np.ndarray, t: float) -> bool:
        frame = np.asarray(frame, dtype=np.float32)
        rms = float(np.sqrt(np.mean(frame ** 2)) + 1e-9)
        peak = float(np.max(np.abs(frame)))
        if self._start is None:
            self._start = t
        if t - self._start < self.warmup:        # mic just opened: learn the noise floor, ignore transients
            self.noise = 0.85 * self.noise + 0.15 * min(rms, 0.05)
            self._prev_loud = rms >= self.noise * 4
            return False

        if self._candidate is not None and t - self._candidate >= self.quiet_after:
            self._candidate = None
            self._claps.clear()
            self._last_trigger = t
            return True

        if self._pending is not None:
            onset, top = self._pending
            if rms < top * 0.3:                  # decayed quickly: it was a clap
                self._pending = None
                self._register(onset)
            elif t - onset > self.max_len:       # still loud: speech, music, a bang that rings on
                self._pending = None
                self._claps.clear()
                self._candidate = None
            else:
                self._pending = (onset, max(top, rms))
            return False

        loud = peak >= self.min_peak and rms >= self.noise * self.min_ratio
        rising = not self._prev_loud             # a clap starts from quiet; the tail of a long sound doesn't
        self._prev_loud = loud or rms >= self.noise * 4
        if loud and rising:
            self._prev_onset, self._last_onset = self._last_onset, t
            self._candidate = None               # anything after the second clap cancels it
            if self._hf_ratio(frame) >= self.min_hf:
                self._pending = (t, rms)
            else:
                self._claps.clear()              # a non-clap sound breaks the sequence
            return False
        if not loud:                             # track the room's noise floor on quiet frames only
            self.noise = 0.98 * self.noise + 0.02 * min(rms, 0.05)
        return False

    def _register(self, t: float) -> None:
        if t - self._last_trigger < self.cooldown:
            return
        if self._claps and (t - self._claps[-1] > self.max_gap or self._prev_onset != self._claps[-1]):
            self._claps.clear()                  # too long ago, or something else happened in between
        if not self._claps:
            if t - self._prev_onset >= self.quiet_before:
                self._claps = [t]                # an isolated first clap
            return
        gap = t - self._claps[-1]
        if len(self._claps) == 1 and gap >= self.min_gap:
            self._claps.append(t)
            self._candidate = t                  # confirm once it stays quiet for quiet_after
        else:
            self._claps.clear()                  # three quick claps, or too close together: not our gesture
            self._candidate = None


class ClapListener:
    """Opens its own microphone stream (Windows shares the mic with the wake-word listener)."""

    def __init__(self, on_double_clap: Callable[[], None], sensitivity: float = 0.5, device=None):
        self.on_double_clap, self.device = on_double_clap, device
        self.detector = ClapDetector(sensitivity)
        self.stream = None
        self._t = 0.0

    @property
    def running(self) -> bool:
        return self.stream is not None

    def start(self) -> tuple[bool, str]:
        if self.stream is not None:
            return True, "already listening for claps"
        try:
            import sounddevice as sd

            self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=FRAME,
                                         device=self.device, callback=self._callback)
            self.stream.start()
            return True, "Listening for a double clap"
        except Exception as e:
            self.stream = None
            log.warning("Clap listener could not open the microphone: %s", e)
            return False, f"Microphone unavailable: {e}"

    def _callback(self, indata, frames, time_info, status) -> None:
        self._t += frames / RATE
        if self.detector.process(indata[:, 0], self._t):
            log.info("Double clap detected")
            threading.Thread(target=self.on_double_clap, name="clap", daemon=True).start()

    def stop(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None


def synth_clap(rate: int = RATE, amp: float = 0.8, seed: int = 0) -> np.ndarray:
    """A synthetic hand clap (sharp attack, ~40 ms exponential decay, broadband noise). Used by tests."""
    rng = np.random.default_rng(seed)
    n = int(0.06 * rate)
    env = np.exp(-np.arange(n) / (0.008 * rate))
    return (amp * rng.uniform(-1, 1, n) * env).astype(np.float32)


__all__ = ["ClapDetector", "ClapListener", "synth_clap", "time"]
