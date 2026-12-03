"""Text-to-speech: Piper (neural, local) with Windows SAPI fallback. Both are interruptible."""
from __future__ import annotations

import logging
import queue
import re
import threading
import time
from pathlib import Path
from typing import Callable

import numpy as np

from jarvis.core.config import MODELS_DIR

log = logging.getLogger(__name__)
PIPER_DIR = MODELS_DIR / "piper"


def clean_for_speech(text: str, limit: int = 700) -> str:
    t = re.sub(r"```.*?```", " (code omitted) ", text, flags=re.S)
    t = re.sub(r"<untrusted_content.*?</untrusted_content>", " ", t, flags=re.S)
    t = re.sub(r"https?://\S+", "a link", t)
    t = re.sub(r"[*_#`>|]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > limit:
        cut = t[:limit].rsplit(". ", 1)[0]
        t = cut + ". The full answer is on screen."
    return t


def piper_voice_path(name: str) -> Path | None:
    p = PIPER_DIR / f"{name}.onnx"
    return p if p.exists() and (PIPER_DIR / f"{name}.onnx.json").exists() else None


class BaseTTS:
    name = "base"

    def __init__(self, on_state: Callable[[str], None], on_level: Callable[[float], None]):
        self.on_state, self.on_level = on_state, on_level
        self._q: "queue.Queue[str | None]" = queue.Queue()
        self._interrupt = threading.Event()
        self.speaking = False
        self._thread = threading.Thread(target=self._loop, name=f"tts-{self.name}", daemon=True)
        self._thread.start()

    def say(self, text: str) -> None:
        text = clean_for_speech(text)
        if text:
            self._q.put(text)

    def busy(self) -> bool:
        """Speaking now or has more queued."""
        return self.speaking or not self._q.empty()

    def interrupt(self) -> None:
        """Stop current speech and drop anything queued (barge-in / emergency stop)."""
        self._interrupt.set()
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

    def close(self) -> None:
        self.interrupt()
        self._q.put(None)

    def _loop(self) -> None:
        self._init_thread()
        while True:
            text = self._q.get()
            if text is None:
                break
            self._interrupt.clear()
            self.speaking = True
            self.on_state("speaking")
            try:
                self._speak(text)
            except Exception:
                log.exception("TTS failed")
            self.speaking = False
            self.on_level(0.0)
            if self._q.empty():
                self.on_state("idle")

    def _init_thread(self) -> None:
        pass

    def _speak(self, text: str) -> None:
        raise NotImplementedError


class PiperTTS(BaseTTS):
    name = "piper"

    def __init__(self, model_path: Path, on_state, on_level, rate: int = 0):
        from piper import PiperVoice

        self.voice = PiperVoice.load(str(model_path))
        self.sample_rate = self.voice.config.sample_rate
        self.rate = rate
        super().__init__(on_state, on_level)

    def _speak(self, text: str) -> None:
        import sounddevice as sd
        from piper.config import SynthesisConfig

        cfg = SynthesisConfig(length_scale=max(0.6, 1.0 - 0.08 * self.rate))
        with sd.OutputStream(samplerate=self.sample_rate, channels=1, dtype="int16") as out:
            for chunk in self.voice.synthesize(text, syn_config=cfg):
                audio = chunk.audio_int16_array
                block = self.sample_rate // 20  # 50 ms blocks so interruption is immediate
                for i in range(0, len(audio), block):
                    if self._interrupt.is_set():
                        return
                    piece = audio[i:i + block]
                    self.on_level(min(1.0, float(np.sqrt(np.mean((piece.astype(np.float32) / 32768) ** 2))) * 6))
                    out.write(piece.reshape(-1, 1))


class SapiTTS(BaseTTS):
    name = "sapi"

    def __init__(self, on_state, on_level, voice_name: str = "", rate: int = 0):
        self.voice_name, self.rate = voice_name, rate
        super().__init__(on_state, on_level)

    def _init_thread(self) -> None:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        self.sp = win32com.client.Dispatch("SAPI.SpVoice")
        self.sp.Rate = int(self.rate)
        if self.voice_name:
            for v in self.sp.GetVoices():
                if self.voice_name.lower() in v.GetDescription().lower():
                    self.sp.Voice = v
                    break

    def _speak(self, text: str) -> None:
        SVSF_ASYNC, SVSF_PURGE = 1, 2
        self.sp.Speak(text, SVSF_ASYNC)
        t0 = time.time()
        while not self.sp.WaitUntilDone(50):
            if self._interrupt.is_set():
                self.sp.Speak("", SVSF_ASYNC | SVSF_PURGE)
                return
            # SAPI exposes no audio stream; animate with a speech-like envelope.
            self.on_level(0.35 + 0.25 * abs(np.sin((time.time() - t0) * 9)))

    @staticmethod
    def voices() -> list[str]:
        import win32com.client

        return [v.GetDescription() for v in win32com.client.Dispatch("SAPI.SpVoice").GetVoices()]


def create_tts(settings, on_state, on_level) -> BaseTTS:
    engine = settings.get("voice.tts_engine", "auto")
    rate = int(settings.get("voice.speech_rate", 0))
    if engine in ("auto", "piper"):
        path = piper_voice_path(settings.get("voice.piper_voice", "en_GB-alan-medium"))
        if path:
            try:
                return PiperTTS(path, on_state, on_level, rate)
            except Exception:
                log.exception("Piper unavailable, falling back to SAPI")
        elif engine == "piper":
            log.warning("Piper voice model missing; run scripts/setup_voice.py. Using SAPI.")
    return SapiTTS(on_state, on_level, settings.get("voice.sapi_voice", ""), rate)
