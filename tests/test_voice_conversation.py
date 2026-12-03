"""Hands-free voice: wake word handling, "Yes, sir?" acknowledgement, follow-up listening, spoken replies.

No microphone, speakers or speech models: a fake wake-word model, fake TTS and synthetic frames drive the
VoiceService state machine directly.
"""
import numpy as np
import pytest

from jarvis.core import events
from jarvis.voice.service import FRAME, VoiceService
from jarvis.voice.wake_phrase import is_dismissal, split_wake


@pytest.mark.parametrize("text,has,rest", [
    ("Jarvis.", True, ""),
    ("Hey Jarvis, what time is it?", True, "what time is it?"),
    ("Okay Jarvis open notepad", True, "open notepad"),
    ("Jarvis kaise ho", True, "kaise ho"),
    ("Jervis, remind me in ten minutes", True, "remind me in ten minutes"),
    ("The jar is on the shelf", False, "The jar is on the shelf"),
    ("what's the weather", False, "what's the weather"),
])
def test_split_wake(text, has, rest):
    assert split_wake(text) == (has, rest)


def test_dismissals():
    assert is_dismissal("Thank you.") and is_dismissal("that's all") and is_dismissal("never mind")
    assert not is_dismissal("thank you, now open notepad")


class FakeWake:
    def __init__(self):
        self.next = 0.0

    def predict(self, frame):
        s, self.next = self.next, 0.0
        return {"hey_jarvis": s}

    def reset(self):
        pass


class FakeTTS:
    def __init__(self):
        self.said = []
        self.speaking = False

    def say(self, text):
        self.said.append(text)

    def busy(self):
        return self.speaking

    def interrupt(self):
        self.speaking = False


@pytest.fixture
def voice(jarvis):
    jarvis.settings.set("voice.enabled", True, persist=False)
    v = VoiceService(jarvis.services, jarvis.orchestrator)
    v.tts = FakeTTS()
    v.wake = FakeWake()
    v.listening, v.mode = True, "wake"
    handled = []
    v.orch = type("O", (), {"handle": lambda self, text, source: handled.append((text, source))})()
    v.handled = handled
    v.transcripts = []
    v._finish_recording = lambda: v.transcripts.append(v._kind) or setattr(v, "mode", "transcribing")
    yield v
    v._unsub()
    v._unsub_stop()


def quiet():
    return np.zeros(FRAME, np.int16)


def loud():
    return (np.random.default_rng(0).normal(0, 3000, FRAME)).astype(np.int16)


def feed(v, frames, t0=0.0):
    t = t0
    for f in frames:
        v._step(f, t)
        t += 0.08
    return t


def test_bare_wake_word_is_acknowledged_then_followup_listens(voice):
    assert voice.handle_transcript("Jarvis.", "wake") == "acknowledged"
    assert len(voice.tts.said) == 1 and "sir" in voice.tts.said[0] and voice.handled == []
    # while JARVIS is speaking, it must not start recording (it would hear itself)
    voice.tts.speaking = True
    feed(voice, [quiet()] * 10)
    assert voice.mode == "wake"
    voice.tts.speaking = False
    feed(voice, [quiet()] * 6, t0=1.0)
    assert voice.mode == "recording" and voice._kind == "followup"


def test_wake_word_with_command_goes_straight_to_the_ai(voice):
    assert voice.handle_transcript("Hey Jarvis, what time is it?", "wake") == "handled"
    assert voice.handled == [("what time is it?", "voice")]
    assert voice.tts.said == []


def test_faint_hit_needs_the_name_in_the_transcript(voice):
    assert voice.handle_transcript("The jar is on the shelf", "maybe") == "ignored"
    assert voice.handle_transcript("Jarvis open notepad", "maybe") == "handled"
    assert voice.handled == [("open notepad", "voice")]


def test_followup_without_wake_word_is_handled(voice):
    assert voice.handle_transcript("and tomorrow?", "followup") == "handled"
    assert voice.handled[-1] == ("and tomorrow?", "voice")


def test_thank_you_ends_the_conversation(voice):
    assert voice.handle_transcript("Thank you.", "followup") == "dismissed"
    assert voice.handled == [] and voice._last_voice_input == 0.0


def test_silence_after_followup_returns_to_wake_mode(voice):
    voice._start_recording("followup", 0.0, preroll=False)
    feed(voice, [quiet()] * 90, t0=0.0)  # 7.2 s of silence
    assert voice.mode == "wake" and voice.transcripts == []


def test_strong_wake_records_with_preroll_and_ends_on_silence(voice):
    t = feed(voice, [loud()] * 5)                 # "Jarvis" going into the pre-roll buffer
    voice.wake.next = 0.97
    t = feed(voice, [quiet()], t0=t)
    assert voice.mode == "recording" and voice._kind == "wake" and len(voice._buf) >= 5
    feed(voice, [quiet()] * 15, t0=t)             # 1.2 s pause: "Jarvis" alone
    assert voice.transcripts == ["wake"]


def test_faint_hit_starts_a_transcript_check(voice):
    voice.wake.next = 0.03
    feed(voice, [quiet()])
    assert voice.mode == "wake"                   # model just (re)started: its first scores are junk
    t = feed(voice, [quiet()] * 20, t0=0.08)
    voice.wake.next = 0.03
    t = feed(voice, [quiet()], t0=t)
    assert voice.mode == "wake"                   # faint score on room noise alone: ignored
    voice.wake.next = 0.03
    feed(voice, [loud()], t0=t)                   # faint score while someone is talking: check the transcript
    assert voice.mode == "recording" and voice._kind == "maybe"


def test_faint_hits_ignored_while_jarvis_speaks(voice):
    t = feed(voice, [quiet()] * 21)
    voice.tts.speaking = True
    voice.wake.next = 0.03
    feed(voice, [loud()], t0=t)
    assert voice.mode == "wake"


def test_replies_are_spoken_and_start_a_followup(voice):
    import time

    voice._last_voice_input = time.time()
    voice.s.bus.publish(events.CHAT_MESSAGE, role="assistant", text="It is ten past nine, sir.", agent="jarvis")
    assert voice.tts.said[-1] == "It is ten past nine, sir."
    assert voice._followup_pending


def test_typed_replies_are_spoken_too(voice):
    voice.s.bus.publish(events.CHAT_MESSAGE, role="assistant", text="Done.", agent="jarvis")
    assert voice.tts.said[-1] == "Done." and not voice._followup_pending
    voice.s.settings.set("voice.speak_replies", False, persist=False)
    voice.s.bus.publish(events.CHAT_MESSAGE, role="assistant", text="Quiet.", agent="jarvis")
    assert voice.tts.said[-1] == "Done."


def test_voice_requests_ask_for_short_spoken_answers(jarvis):
    from jarvis.core.orchestrator import VOICE_HINT, strip_internal_tags

    assert "one or two short sentences" in VOICE_HINT
    assert strip_internal_tags("Hello" + VOICE_HINT) == "Hello"
