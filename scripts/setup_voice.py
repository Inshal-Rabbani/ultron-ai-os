"""Download local voice models (one-time, ~250 MB total):

* openWakeWord feature models + "hey_jarvis" wake word      (GitHub releases, ~10 MB)
* Piper voice en_GB-alan-medium                              (Hugging Face rhasspy/piper-voices, ~63 MB)
* faster-whisper speech model (small.en on GPU / base.en CPU) (Hugging Face Systran, 150-480 MB)

Run:  .venv\\Scripts\\python scripts\\setup_voice.py [--voice en_US-ryan-medium] [--skip-whisper]
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from jarvis.core.config import MODELS_DIR  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="en_GB-alan-medium")
    ap.add_argument("--skip-whisper", action="store_true")
    args = ap.parse_args()

    print("[1/3] openWakeWord models...")
    import openwakeword.utils

    wake_dir = MODELS_DIR / "openwakeword"
    wake_dir.mkdir(parents=True, exist_ok=True)
    openwakeword.utils.download_models(["hey_jarvis"], target_directory=str(wake_dir))
    for extra in wake_dir.glob("*.tflite"):  # only the ONNX runtime is used
        extra.unlink()
    print("      ok:", sorted(p.name for p in wake_dir.glob("*.onnx")))

    print(f"[2/3] Piper voice {args.voice}...")
    piper_dir = MODELS_DIR / "piper"
    piper_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "piper.download_voices", args.voice, "--data-dir", str(piper_dir)], check=True)
    print("      ok:", sorted(p.name for p in piper_dir.glob("*.onnx")))

    if not args.skip_whisper:
        print("[3/3] faster-whisper model (GPU if available)...")
        from jarvis.voice.stt import Transcriber

        print("      loaded:", Transcriber().load())
    return 0


if __name__ == "__main__":
    sys.exit(main())
