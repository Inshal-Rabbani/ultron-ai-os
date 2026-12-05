"""Voice service: wake word -> record -> transcribe -> orchestrator -> speak.

Microphone audio is processed locally (openWakeWord + faster-whisper); nothing is sent
anywhere except the final transcript, which goes to the active AI provider like typed text.
"""
from __future__ import annotations

import logging
import queue
import random
import threading
import time
from collections import deque
from typing import TYPE_CHECKING

import numpy as np

from jarvis.core import events
from jarvis.voice.stt import Transcriber
from jarvis.voice.tts import create_tts, piper_voice_path
from jarvis.voice.wake_phrase import is_dismissal, is_empty_command, is_stop, split_wake, wake_at_start

if TYPE_CHECKING:
    from jarvis.core.orchestrator import Orchestrator
    from jarvis.core.services import Services

log = logging.getLogger(__name__)
RATE, FRAME = 16000, 1280  # 80 ms frames, as openWakeWord expects


WAKE_FILES = ("melspectrogram.onnx", "embedding_model.onnx", "hey_jarvis_v0.1.onnx")


def wake_model_dir():
    """Folder holding the three openWakeWord ONNX files: JARVIS's models folder first (works in the
    packaged app), then the library's own resources folder (older installs)."""
    from pathlib import Path

    from jarvis.core.config import MODELS_DIR

    candidates = [MODELS_DIR / "openwakeword"]
    try:
        import openwakeword

        candidates.append(Path(openwakeword.__file__).parent / "resources" / "models")
    except Exception:
        pass
    for d in candidates:
        if all((d / f).exists() for f in WAKE_FILES):
            return d
    return None


def wake_model_available() -> bool:
    return wake_model_dir() is not None


def load_wake_model():
    from openwakeword.model import Model

    d = wake_model_dir()
    return Model(wakeword_models=[str(d / "hey_jarvis_v0.1.onnx")], inference_framework="onnx",
                 melspec_model_path=str(d / "melspectrogram.onnx"), embedding_model_path=str(d / "embedding_model.onnx"))


def capability_report() -> str:
    parts = []
    try:
        import sounddevice as sd
        parts.append(f"mic: {sd.query_devices(kind='input')['name']}")
    except Exception as e:
        parts.append(f"mic: unavailable ({e})")
    parts.append("wake word: ready" if wake_model_available() else "wake word: model missing (run scripts/setup_voice.py)")
    try:
        import faster_whisper  # noqa: F401
        parts.append("speech recognition: faster-whisper installed")
    except ImportError:
        parts.append("speech recognition: faster-whisper not installed")
    parts.append("voice: Piper neural" if piper_voice_path("en_GB-alan-medium") else "voice: Windows SAPI (Piper model missing)")
    return " · ".join(parts)


class VoiceService:
    def __init__(self, services: "Services", orchestrator: "Orchestrator"):
        self.s, self.orch = services, orchestrator
        self.tts = None
        self.stt = Transcriber(services.settings.get("voice.stt_model", "auto"), services.settings.get("voice.stt_device", "auto"))
        self.wake = None
        self.stream = None
        self.listening = False      # continuous wake-word mode
        self.mode = "idle"          # idle | wake | recording | transcribing
        self._frames: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=200)
        self._buf: list[np.ndarray] = []
        self._ptt = False
        self._worker: threading.Thread | None = None
        self._running = False
        self._last_voice_input = 0.0
        self._last_level_pub = 0.0
        # Hands-free conversation state
        self._preroll: "deque[np.ndarray]" = deque(maxlen=int(1.5 * RATE / FRAME))  # audio just before a wake hit
        self._kind = "ptt"              # what started the current recording: wake | maybe | followup | ptt
        self._followup_pending = False  # listen again (no wake word) once JARVIS has finished speaking
        self._quiet_since = 0.0
        self._rec_start = self._last_voice = self._speech_started = 0.0
        self._noise = 0.01
        self._wake_frames = 0           # frames scored since the wake model was (re)started or reset
        # Name spotting (2.14): the offline wake-word model only knows "Jarvis", so each short burst of speech is
        # also transcribed locally and checked for "Ultron" at its start. Audio stays in memory.
        self._spot: list | None = None
        self._spot_start = 0.0
        self._spotting = False
        self._last_speech = -1e9
        # Barge-in (2.14): while JARVIS speaks, the last ~2.4 s of microphone audio is checked about once a second
        # for "stop" / "Ultron stop" / a new "Ultron, ..." request.
        self._barge: "deque[np.ndarray]" = deque(maxlen=int(2.4 * RATE / FRAME))
        self._barge_next = 0.0
        self._speaking_text = ""
        self._unsub_quiet = services.bus.subscribe(events.STOP_SPEAKING, lambda e: self.interrupt())
        self._unsub = services.bus.subscribe(events.CHAT_MESSAGE, self._on_chat)
        self._unsub_stop = services.bus.subscribe(events.EMERGENCY_STOP, lambda e: self.interrupt() if e.data.get("active") else None)

    # -- state/events --------------------------------------------------------
    def _state(self, st: str) -> None:
        self.s.bus.publish(events.VOICE_STATE, state=st)

    def _level(self, lv: float) -> None:
        now = time.time()
        if now - self._last_level_pub > 0.04:
            self._last_level_pub = now
            self.s.bus.publish(events.VOICE_LEVEL, level=lv)

    def status(self) -> str:
        bits = [capability_report()]
        if self.stt.device:
            bits.append(f"STT loaded: {self.stt.model_name} on {self.stt.device}")
        if self.tts:
            bits.append(f"TTS: {self.tts.name}")
        return " · ".join(bits)

    # -- output ---------------------------------------------------------------
    def start_output(self) -> None:
        if self.tts is None:
            self.tts = create_tts(self.s.settings, lambda st: self._state("speaking" if st == "speaking" else
                                                                            ("listening" if self.listening else "idle")), self._level)

    def say(self, text: str) -> None:
        self.start_output()
        self._speaking_text = (self._speaking_text + " " + text)[-1500:] if self._tts_busy() else text
        self.tts.say(text)

    def interrupt(self) -> None:
        if self.tts:
            self.tts.interrupt()

    def _on_chat(self, ev) -> None:
        d = ev.data
        if d.get("role") != "assistant" or not d.get("speak", True):
            return
        if not self.s.settings.get("voice.enabled"):
            return
        # Every reply is spoken unless voice.speak_replies is off; then only answers to voice requests and reminders.
        in_conversation = time.time() - self._last_voice_input < 120
        if self.s.settings.get("voice.speak_replies", True) or in_conversation or d.get("agent") == "assistant":
            self.say(d["text"])
            if in_conversation and self.listening and self.s.settings.get("voice.conversation", True):
                self._followup_pending = True   # keep talking: listen for the next sentence without "Jarvis"
                self._quiet_since = 0.0

    def acknowledge(self) -> None:
        """Short spoken reply to a bare "Jarvis", then listen for the request."""
        addr = (self.s.settings.get("persona.address") or "sir").strip()
        self.say(random.choice([f"Speak, {addr}.", f"I'm listening, {addr}.", f"Yes, {addr}?",
                                f"Go on, {addr}. I'm everywhere."]))
        self._followup_pending = True
        self._quiet_since = 0.0

    # -- input ----------------------------------------------------------------
    def _open_stream(self) -> tuple[bool, str]:
        if self.stream is not None:
            return True, "ok"
        try:
            import sounddevice as sd

            self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME,
                                         device=self.s.settings.get("voice.input_device"), callback=self._callback)
            self.stream.start()
        except Exception as e:
            self.stream = None
            return False, f"Microphone unavailable: {e}"
        if not self._running:
            self._running = True
            self._worker = threading.Thread(target=self._process, name="voice", daemon=True)
            self._worker.start()
        return True, "ok"

    def _close_stream_if_idle(self) -> None:
        if not self.listening and not self._ptt and self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def _callback(self, indata, frames, t, status) -> None:
        try:
            self._frames.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass

    def start_listening(self) -> tuple[bool, str]:
        if not wake_model_available():
            return False, "Wake-word model not installed. Run: .venv\\Scripts\\python scripts\\setup_voice.py (push-to-talk still works)."
        try:
            if self.wake is None:
                self.wake = load_wake_model()
        except Exception as e:
            return False, f"Wake-word engine failed to load: {e}"
        ok, msg = self._open_stream()
        if not ok:
            return False, msg
        self.start_output()
        self.listening = True
        self.mode = "wake"
        self._state("listening")
        threading.Thread(target=self._preload_stt, daemon=True).start()
        return True, "Listening: say 'Jarvis' and talk"

    def _preload_stt(self) -> None:
        try:
            self.stt.load()
        except Exception as e:
            self.s.bus.publish(events.SECURITY_ALERT, level="warning", text=f"Speech recognition unavailable: {e}")

    def stop_listening(self) -> None:
        self.listening = False
        if self.mode == "wake":
            self.mode = "idle"
        self._state("idle")
        self._close_stream_if_idle()

    def ptt_start(self) -> tuple[bool, str]:
        ok, msg = self._open_stream()
        if not ok:
            return False, msg
        self.interrupt()
        self._ptt = True
        self._followup_pending = False
        self._kind = "ptt"
        self._buf = []
        self.mode = "recording"
        self._state("recording")
        threading.Thread(target=self._preload_stt, daemon=True).start()
        return True, "recording"

    def ptt_stop(self) -> None:
        if not self._ptt:
            return
        self._ptt = False
        self._finish_recording()

    def stop(self) -> None:
        self.listening = False
        self._ptt = False
        self._running = False
        self._close_stream_if_idle()
        if self.tts:
            self.tts.close()
            self.tts = None
        self._state("idle")

    # -- processing loop ------------------------------------------------------
    def _process(self) -> None:
        while self._running:
            try:
                frame = self._frames.get(timeout=0.5)
            except queue.Empty:
                self._step(None, time.time())
                continue
            self._step(frame, time.time())

    def _tts_busy(self) -> bool:
        return bool(self.tts and self.tts.busy())

    def _start_recording(self, kind: str, now: float, preroll: bool) -> None:
        self._kind = kind
        self._buf = list(self._preroll) if preroll else []
        self._preroll.clear()
        self._rec_start = self._last_voice = now
        # After a wake word the person has just spoken: a short pause means "Jarvis" alone (answer "Yes, sir?").
        self._speech_started = now if kind in ("wake", "maybe") else 0.0
        self.mode = "recording"
        self._state("recording")

    def _step(self, frame: "np.ndarray | None", now: float) -> None:
        """Handle one 80 ms int16 microphone frame (None = no audio arrived; only timers advance)."""
        s = self.s.settings
        # Conversation: once JARVIS has finished speaking, listen for the next sentence without the wake word.
        if self._followup_pending and self.mode == "wake":
            if self._tts_busy():
                self._quiet_since = 0.0
            elif not self._quiet_since:
                self._quiet_since = now
            elif now - self._quiet_since >= 0.35:   # let the speaker's echo die away first
                self._followup_pending = False
                if self.wake is not None:
                    self.wake.reset()
                    self._wake_frames = 0
                self._start_recording("followup", now, preroll=False)
                return
        if frame is None:
            return
        f32 = frame.astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(f32 ** 2)))
        if self.mode in ("wake", "recording") and not self._tts_busy():
            self._level(min(1.0, rms * 8))
        if self.mode == "wake" and self.wake is not None:
            self._noise = 0.95 * self._noise + 0.05 * rms if rms < self._noise * 3 else self._noise
            self._preroll.append(f32)
            if rms > max(0.012, self._noise * 4):
                self._last_speech = now           # someone is actually talking
            scores = self.wake.predict(frame)
            score = max(scores.values()) if scores else 0.0
            self._wake_frames += 1
            strong = float(s.get("voice.wake_threshold", 0.5))
            # A faint hit ("Jarvis open notepad" said in one breath scores low) is confirmed by the transcript.
            faint = float(s.get("voice.wake_confirm_threshold", 0.002))
            # After a reset the model gives junk scores up to ~0.1 on silence for ~1.3 s while its buffers refill.
            settled = self._wake_frames >= 20
            talking = now - self._last_speech < 1.2   # faint hits on room noise alone are junk
            self._spot_step(f32, now)
            self._barge_step(f32, now)
            if score >= strong or (faint > 0 and score >= faint and settled and talking and not self._tts_busy()):
                kind = "wake" if score >= strong else "maybe"
                self._spot = None
                self.wake.reset()
                self._wake_frames = 0
                self._followup_pending = False
                if kind == "wake":
                    self.interrupt()  # barge-in: "Jarvis" stops JARVIS talking
                    self.s.activity("voice", "wake", f"Wake word detected ({score:.2f})")
                self._start_recording(kind, now, preroll=True)
        elif self.mode == "recording":
            self._buf.append(f32)
            if rms > max(0.015, self._noise * 2.5):
                self._last_voice = now
                self._speech_started = self._speech_started or now
            if self._ptt:
                return
            silence_s = float(s.get("voice.silence_seconds", 0.9))
            max_s = float(s.get("voice.max_utterance_seconds", 15))
            wait_s = float(s.get("voice.followup_seconds", 6)) if self._kind == "followup" else 5.0
            if not self._speech_started and now - self._rec_start > wait_s:
                if self._kind == "followup":     # nothing more was said: back to waiting for "Jarvis"
                    self._buf = []
                    self.mode = "wake" if self.listening else "idle"
                    self._state("listening" if self.listening else "idle")
                    return
                self._finish_recording()
            elif (self._speech_started and now - self._last_voice > silence_s) or now - self._rec_start > max_s:
                self._finish_recording()

    def _spot_step(self, f32: "np.ndarray", now: float) -> None:
        """Collect a burst of speech (from its first loud frame until 1 s of quiet, at most 8 s) and have it checked
        for the name. Skipped while JARVIS speaks (its own voice) and while a check is still running."""
        if not self.s.settings.get("voice.name_spotting", True) or self._tts_busy():
            self._spot = None
            return
        if self._spot is None:
            if self._last_speech == now:
                self._spot, self._spot_start = list(self._preroll)[-6:], now
            return
        self._spot.append(f32)
        if now - self._last_speech >= 1.0 or now - self._spot_start >= 8.0:
            audio, dur = np.concatenate(self._spot), now - self._spot_start
            self._spot = None
            if 0.3 <= dur < 8.0 and not self._spotting:
                self._spotting = True
                self._spot_submit(audio)

    def _barge_step(self, f32: "np.ndarray", now: float) -> None:
        """While JARVIS is speaking: keep a rolling window of microphone audio and check it about once a second."""
        if not self._tts_busy() or not self.s.settings.get("voice.barge_in", True):
            self._barge.clear()
            return
        self._barge.append(f32)
        if now < self._barge_next or self._spotting or len(self._barge) < 8:
            return
        self._barge_next = now + 1.0
        self._spotting = True
        self._barge_submit(np.concatenate(list(self._barge)))

    def _barge_submit(self, audio: "np.ndarray") -> None:
        threading.Thread(target=self._barge_check, args=(audio,), daemon=True).start()

    def _barge_check(self, audio: "np.ndarray") -> str:
        try:
            text = self.stt.transcribe(audio)
        except Exception:  # noqa: BLE001
            log.exception("barge-in: transcription failed")
            return "ignored"
        finally:
            self._spotting = False
        if not text or not self._tts_busy():
            return "ignored"
        if is_stop(text, self._speaking_text):
            self.interrupt()
            self._barge.clear()
            self._followup_pending = False
            self.s.activity("voice", "wake", "Stopped talking: you said " + repr(text[:40]))
            return "stopped"
        has, rest = split_wake(text)
        if wake_at_start(text) and rest and rest.lower()[:20] not in self._speaking_text.lower():
            if split_wake(self._speaking_text)[0]:
                return "ignored"              # JARVIS is saying its own name: that's an echo, not the user
            self.interrupt()
            self._barge.clear()
            self.s.activity("voice", "wake", "Interrupted for: " + text[:60])
            return self.handle_transcript(text, "maybe")
        return "ignored"

    def _spot_submit(self, audio: "np.ndarray") -> None:
        threading.Thread(target=self._spot_check, args=(audio,), daemon=True).start()

    def _spot_check(self, audio: "np.ndarray") -> str:
        try:
            text = self.stt.transcribe(audio)
        except Exception:  # noqa: BLE001
            log.exception("name spotting: transcription failed")
            return "ignored"
        finally:
            self._spotting = False
        if self.mode != "wake" or not wake_at_start(text):
            return "ignored"                  # not addressed to us (or something else already started)
        self.s.activity("voice", "wake", "Name heard: " + text[:60])
        return self.handle_transcript(text, "maybe")

    def _finish_recording(self) -> None:
        audio = np.concatenate(self._buf) if self._buf else np.zeros(0, np.float32)
        self._buf = []
        self.mode = "transcribing"
        self._state("thinking")
        threading.Thread(target=self._transcribe, args=(audio, self._kind), daemon=True).start()

    def _transcribe(self, audio: np.ndarray, kind: str = "ptt") -> None:
        text = ""
        try:
            if len(audio) > RATE * 0.3:
                text = self.stt.transcribe(audio)
        except Exception as e:
            log.exception("transcription failed")
            self.s.bus.publish(events.SECURITY_ALERT, level="warning", text=f"Speech recognition error: {e}")
        self.mode = "wake" if self.listening else "idle"
        self._state("listening" if self.listening else "idle")
        self._close_stream_if_idle()
        self.handle_transcript(text, kind)

    def handle_transcript(self, text: str, kind: str) -> str:
        """Decide what a transcript means. Returns what happened (for logs and tests):
        ignored | acknowledged | dismissed | handled."""
        text = (text or "").strip()
        has_wake, rest = split_wake(text)
        if kind == "maybe" and not has_wake:
            log.debug("faint wake-word hit not confirmed by transcript: %r", text)
            return "ignored"
        command = rest if has_wake else text
        if kind == "maybe":
            self.interrupt()
            self.s.activity("voice", "wake", "Wake word detected")
        if is_empty_command(command):
            if kind in ("wake", "maybe"):
                self.s.activity("voice", "wake", "Wake word: waiting for your request")
                self.acknowledge()
                return "acknowledged"
            return "ignored"
        cleaned = command.strip().strip(".").strip().lower()
        if len(cleaned) < 2 or cleaned in ("you", "thanks for watching", "bye", "so"):
            return "ignored"  # Whisper hallucinations on silence
        if kind != "ptt" and is_dismissal(command):
            self._last_voice_input = 0.0       # conversation over: wait for "Jarvis" again
            addr = (self.s.settings.get("persona.address") or "sir").strip()
            self.say(random.choice([f"Very good, {addr}.", f"Anytime, {addr}.", f"Of course, {addr}."]))
            return "dismissed"
        self.s.bus.publish(events.VOICE_TRANSCRIPT, text=command)
        self._last_voice_input = time.time()
        task = self.orch.handle(command, "voice")
        if task is not None and task.agent not in ("assistant",):
            self.say("On it.")
        return "handled"
