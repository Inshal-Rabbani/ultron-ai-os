"""Speech-to-text with faster-whisper. Uses the RTX GPU when CUDA libraries load, else CPU int8."""
from __future__ import annotations

import logging
import os
import site
import threading
from pathlib import Path

import numpy as np

from jarvis.core.config import MODELS_DIR

log = logging.getLogger(__name__)


def _add_cuda_dll_dirs() -> None:
    """pip-installed nvidia-cublas/cudnn wheels keep DLLs in site-packages/nvidia/*/bin."""
    for sp in site.getsitepackages():
        base = Path(sp) / "nvidia"
        if base.is_dir():
            for b in base.glob("*/bin"):
                try:
                    os.add_dll_directory(str(b))
                    os.environ["PATH"] = str(b) + os.pathsep + os.environ.get("PATH", "")
                except OSError:
                    pass


def cuda_libs_present() -> bool:
    """faster-whisper on the GPU needs cuBLAS 12 and cuDNN 9 DLLs. Without them CTranslate2 can stall
    while loading, so only try CUDA when both are findable."""
    _add_cuda_dll_dirs()
    dirs = [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    has = lambda pattern: any(any(d.glob(pattern)) for d in dirs if d.is_dir())  # noqa: E731
    try:
        return has("cublas64_12.dll") and has("cudnn*64_9.dll")
    except OSError:
        return False



PROMPT = ("Hey Ultron. Ultron, open YouTube. Hey JARVIS. Open YouTube. Open ChatGPT. Open Gmail, Google Chrome, Notepad, Spotify, WhatsApp, Instagram. "
          "Search YouTube for Card Attack gameplay. YouTube kholo. Remind me in ten minutes.")

class Transcriber:
    def __init__(self, model: str = "auto", device: str = "auto"):
        self.requested_model, self.requested_device = model, device
        self._model = None
        self._lock = threading.Lock()
        self.device = None
        self.model_name = None

    def load(self) -> str:
        with self._lock:
            if self._model is not None:
                return f"{self.model_name} on {self.device}"
            from faster_whisper import WhisperModel

            attempts = []
            if self.requested_device == "cuda" or (self.requested_device == "auto" and cuda_libs_present()):
                attempts.append(("cuda", "float16", "small.en" if self.requested_model == "auto" else self.requested_model))
            if self.requested_device in ("auto", "cpu"):
                attempts.append(("cpu", "int8", "base.en" if self.requested_model == "auto" else self.requested_model))
            if attempts and attempts[0][0] == "cuda" and self.requested_model == "auto":
                attempts.insert(1, ("cuda", "float16", "base.en"))  # GPU with the smaller, bundled model
            last = None
            root = str(MODELS_DIR / "whisper")
            # Pass 1: models already on disk only (offline, no surprise downloads).
            # Pass 2: allow downloading, in the same order of preference.
            for local_only in (True, False):
                for device, compute, name in attempts:
                    try:
                        m = WhisperModel(name, device=device, compute_type=compute, download_root=root,
                                         local_files_only=local_only)
                        # Run a tiny inference: CUDA DLL problems only show up here.
                        list(m.transcribe(np.zeros(16000, dtype=np.float32), language="en")[0])
                        self._model, self.device, self.model_name = m, device, name
                        log.info("Whisper %s loaded on %s (%s)", name, device, compute)
                        return f"{name} on {device}"
                    except Exception as e:
                        last = e
                        log.warning("Whisper %s on %s (%s) failed: %s", name, device,
                                    "local" if local_only else "download", e)
            raise RuntimeError(f"Speech recognition could not load: {last}")

    # Words the user says often. Whisper is far more likely to hear "YouTube" or "ChatGPT" correctly (instead of
    # "you two" or "chat GBT") when they appear in its prompt.
    def transcribe(self, audio: np.ndarray) -> str:
        """audio: float32 mono 16 kHz in [-1, 1]."""
        self.load()
        segments, _ = self._model.transcribe(audio, language="en", beam_size=1, vad_filter=True,
                                             condition_on_previous_text=False,
                                             initial_prompt=PROMPT)
        return " ".join(s.text.strip() for s in segments).strip()
