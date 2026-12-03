"""Double-clap detection (synthetic audio) and reply-language detection."""
import numpy as np
import pytest

from jarvis.core.language import detect, reply_hint
from jarvis.core.orchestrator import strip_filler
from jarvis.voice.clap import FRAME, RATE, ClapDetector, synth_clap


def room(seconds, level=0.003, seed=1):
    return (np.random.default_rng(seed).normal(0, level, int(seconds * RATE))).astype(np.float32)


def place(audio, at_s, sound):
    i = int(at_s * RATE)
    audio[i:i + len(sound)] += sound
    return audio


def run(detector, audio):
    hits = []
    for k in range(0, len(audio) - FRAME + 1, FRAME):
        t = k / RATE
        if detector.process(audio[k:k + FRAME], t):
            hits.append(round(t, 2))
    return hits


def test_double_clap_triggers_once():
    a = room(4.0)
    place(a, 2.0, synth_clap(seed=2))
    place(a, 2.35, synth_clap(seed=3))
    hits = run(ClapDetector(), a)
    # fires once the room has stayed quiet for quiet_after (0.4 s) after the second clap
    assert len(hits) == 1 and 2.6 < hits[0] < 2.9


def test_single_clap_does_not_trigger():
    a = place(room(4.0), 2.0, synth_clap())
    assert run(ClapDetector(), a) == []


def test_claps_too_far_apart_do_not_trigger():
    a = room(5.0)
    place(a, 2.0, synth_clap(seed=2))
    place(a, 3.5, synth_clap(seed=3))
    assert run(ClapDetector(), a) == []


def test_speech_like_sound_does_not_trigger():
    t = np.arange(int(0.4 * RATE)) / RATE
    vowel = (0.6 * np.sin(2 * np.pi * 180 * t) + 0.3 * np.sin(2 * np.pi * 360 * t)).astype(np.float32)
    a = room(4.0)
    place(a, 1.5, vowel)
    place(a, 2.2, vowel)
    assert run(ClapDetector(sensitivity=1.0), a) == []


def test_long_noise_burst_does_not_trigger():
    burst = (np.random.default_rng(5).uniform(-0.7, 0.7, int(0.5 * RATE))).astype(np.float32)
    a = room(4.0)
    place(a, 1.5, burst)
    place(a, 2.2, burst)
    assert run(ClapDetector(sensitivity=1.0), a) == []


def test_cooldown_prevents_double_trigger():
    a = room(5.0)
    for at in (2.0, 2.3, 2.8, 3.1):
        place(a, at, synth_clap(seed=int(at * 10)))
    assert len(run(ClapDetector(), a)) == 1


def test_quiet_claps_need_higher_sensitivity():
    a = room(4.0)
    place(a, 2.0, synth_clap(amp=0.2, seed=2))
    place(a, 2.3, synth_clap(amp=0.2, seed=3))
    assert run(ClapDetector(sensitivity=0.0), a) == []
    assert len(run(ClapDetector(sensitivity=1.0), a)) == 1


def test_claps_right_after_the_mic_opens_are_ignored():
    a = room(3.0)
    place(a, 0.2, synth_clap(seed=2))
    place(a, 0.5, synth_clap(seed=3))
    assert run(ClapDetector(), a) == []


def test_typing_does_not_trigger():
    # keyboard clicks next to a laptop mic are sharp and bright like claps, but come in a continuous run
    a = room(6.0)
    rng = np.random.default_rng(7)
    at = 1.5
    while at < 5.0:
        place(a, at, synth_clap(amp=0.6, seed=int(at * 100)))
        at += float(rng.uniform(0.15, 0.35))
    assert run(ClapDetector(sensitivity=1.0), a) == []


def test_sound_right_after_second_clap_cancels():
    a = room(4.0)
    place(a, 2.0, synth_clap(seed=2))
    place(a, 2.35, synth_clap(seed=3))
    place(a, 2.6, synth_clap(seed=4))
    assert run(ClapDetector(), a) == []


def test_sound_just_before_first_clap_cancels():
    t = np.arange(int(0.2 * RATE)) / RATE
    vowel = (0.6 * np.sin(2 * np.pi * 180 * t)).astype(np.float32)
    a = room(4.0)
    place(a, 1.65, vowel)
    place(a, 2.0, synth_clap(seed=2))
    place(a, 2.35, synth_clap(seed=3))
    assert run(ClapDetector(), a) == []


@pytest.mark.parametrize("text,lang", [
    ("how are you", "english"), ("open notepad and write a note", "english"),
    ("kaise ho jarvis", "hinglish"), ("kya kar rahe ho?", "hinglish"), ("notepad khol do bhai", "hinglish"),
    ("तुम कौन हो?", "devanagari"), ("آپ کیسے ہیں", "urdu"),
])
def test_language_detection(text, lang):
    assert detect(text) == lang


def test_reply_hint():
    assert reply_hint("how are you") == ""
    assert "Roman" in reply_hint("kaise ho")


def test_filler_is_stripped():
    assert strip_filler("All systems nominal, sir. How can I assist you today?") == "All systems nominal, sir."
    assert strip_filler("Done. Is there anything else I can help you with?") == "Done."
    assert strip_filler("How can I help you?") == "How can I help you?"  # nothing else to keep


def test_settings_file_with_bom_is_read(tmp_path):
    from jarvis.core.config import Settings

    p = tmp_path / "settings.json"
    p.write_bytes(b"\xef\xbb\xbf" + b'{"voice": {"clap_to_open": false}}')
    assert Settings(p).get("voice.clap_to_open") is False


def test_broken_settings_file_is_kept(tmp_path):
    from jarvis.core.config import Settings

    p = tmp_path / "settings.json"
    p.write_text('{"voice": {', encoding="utf-8")
    st = Settings(p)
    assert st.get("voice.clap_to_open") is True          # defaults
    assert (tmp_path / "settings.broken.json").read_text(encoding="utf-8") == '{"voice": {'
