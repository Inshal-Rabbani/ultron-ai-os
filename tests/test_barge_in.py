"""2.14 barge-in: "stop" / "Ultron stop" cuts the voice mid-sentence; a new "Ultron, ..." request interrupts; JARVIS's
own voice (heard by the microphone) never stops it. Fake wake model, fake TTS, fake transcriber, synthetic frames."""
import pytest

from jarvis.voice.wake_phrase import is_stop
from tests.test_voice_conversation import feed, loud, quiet, voice  # noqa: F401


@pytest.mark.parametrize("text, speaking, ok", [
    ("Ultron, stop.", "", True), ("stop", "The weather today is sunny.", True), ("Shut up!", "", True),
    ("bas karo", "", True), ("Ultron chup", "", True), ("Jarvis stop talking", "", True),
    ("stop", "Don't stop believing.", False),                      # JARVIS's own word, heard through the mic
    ("Ultron stop", "Don't stop believing.", True),                # with the name it's the user
    ("the bus stop is near", "", False), ("what's the weather", "", False),
])
def test_is_stop(text, speaking, ok):
    assert is_stop(text, speaking) is ok


class FakeSTT:
    def __init__(self, text):
        self.text, self.calls = text, 0

    def transcribe(self, audio):
        self.calls += 1
        return self.text


def _speak_and_hear(v, spoken, heard, frames=20):
    v.stt = FakeSTT(heard)
    v._barge_submit = v._barge_check            # synchronous for the test
    v.tts.speaking = True
    v.say(spoken)
    feed(v, [loud()] * frames, t0=5.0)
    return v.stt


def test_saying_stop_cuts_the_voice(voice):
    stt = _speak_and_hear(voice, "Here is a very long answer about the weather.", "Ultron, stop.")
    assert stt.calls >= 1 and voice.tts.speaking is False and voice.handled == []


def test_its_own_voice_does_not_stop_it(voice):
    _speak_and_hear(voice, "Here is a very long answer about the weather.", "a very long answer about the weather")
    assert voice.tts.speaking is True
    _speak_and_hear(voice, "I am Ultron, open your eyes.", "Ultron, open your eyes")
    assert voice.tts.speaking is True and voice.handled == []      # its own name in its own sentence: an echo


def test_a_new_request_interrupts(voice):
    _speak_and_hear(voice, "Here is a very long answer about the weather.", "Ultron, open YouTube")
    assert voice.tts.speaking is False and voice.handled == [("open YouTube", "voice")]


def test_nothing_is_checked_when_silent_or_switched_off(voice):
    voice.s.settings.set("voice.barge_in", False, persist=False)
    stt = _speak_and_hear(voice, "Long answer.", "stop")
    assert stt.calls == 0 and voice.tts.speaking is True


def test_typed_stop_cuts_the_voice_without_asking_the_ai(jarvis):
    from jarvis.core import events

    stopped = []
    jarvis.services.bus.subscribe(events.STOP_SPEAKING, lambda e: stopped.append(1))
    for said in ("stop", "Ultron stop", "shut up", "chup karo"):
        assert jarvis.orchestrator.handle(said, source="chat") is None
    assert len(stopped) == 4
