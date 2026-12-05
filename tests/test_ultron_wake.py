"""2.14: "Ultron" wakes the assistant too. Speech bursts are transcribed locally and checked for the name at the start;
no microphone or speech model here (fake wake model, fake transcriber, synthetic frames)."""
import pytest

from jarvis.voice.wake_phrase import split_wake, wake_at_start
from tests.test_voice_conversation import feed, loud, quiet, voice  # noqa: F401


@pytest.mark.parametrize("text, ok", [
    ("Ultron, open YouTube.", True), ("Hey Ultron.", True), ("Altron what time is it", True),
    ("Ok Ultron open chat GPT", True), ("I watched the Ultron movie yesterday", False), ("open youtube", False),
])
def test_name_must_open_the_sentence(text, ok):
    assert wake_at_start(text) is ok


def test_split_wake_handles_ultron():
    assert split_wake("Ultron, open YouTube") == (True, "open YouTube")


class FakeSTT:
    def __init__(self, text):
        self.text, self.calls = text, 0

    def transcribe(self, audio):
        self.calls += 1
        return self.text


def _say(v, text, burst_frames=15):
    v.stt = FakeSTT(text)
    v._spot_submit = v._spot_check          # synchronous for the test
    feed(v, [quiet()] * 25)                  # settle the noise estimate
    feed(v, [loud()] * burst_frames, t0=2.0)
    feed(v, [quiet()] * 15, t0=2.0 + burst_frames * 0.08)
    return v.stt


def test_saying_ultron_with_a_command_runs_it(voice):
    stt = _say(voice, "Ultron, open YouTube.")
    assert stt.calls == 1 and voice.handled == [("open YouTube.", "voice")]


def test_saying_ultron_alone_is_acknowledged(voice):
    _say(voice, "Ultron.")
    assert voice.handled == [] and len(voice.tts.said) == 1


def test_speech_without_the_name_is_ignored(voice):
    _say(voice, "I watched the Ultron movie yesterday")
    _say(voice, "what's for dinner")
    assert voice.handled == [] and voice.tts.said == []


def test_no_spotting_while_ultron_speaks_or_when_switched_off(voice):
    voice.s.settings.set("voice.barge_in", False, persist=False)   # barge-in has its own tests (test_barge_in.py)
    voice.tts.speaking = True
    assert _say(voice, "Ultron, open YouTube.").calls == 0
    voice.tts.speaking = False
    voice.s.settings.set("voice.name_spotting", False, persist=False)
    assert _say(voice, "Ultron, open YouTube.").calls == 0 and voice.handled == []
