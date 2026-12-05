"""2.14 Ultron voice effect: deeper (stretched after faster synthesis), metallic, normalised; 'none' is untouched."""
import numpy as np

from jarvis.voice.effects import VoiceEffect
from jarvis.voice.tts import voice_effect

SR = 22050


def tone(hz, seconds=1.0):
    t = np.arange(int(SR * seconds)) / SR
    return (np.sin(2 * np.pi * hz * t) * 12000).astype(np.int16)


def pitch(a):
    spec = np.abs(np.fft.rfft(a.astype(np.float32) * np.hanning(a.size)))
    return np.fft.rfftfreq(a.size, 1 / SR)[np.argmax(spec)]


def test_ultron_is_deeper_and_keeps_the_speed():
    fx = VoiceEffect(SR, "ultron")
    assert fx.length_scale(1.0) == fx.pitch                       # synthesised faster ...
    out = fx.process(tone(200))
    assert abs(out.size - SR / fx.pitch) < 5                       # ... then stretched back to normal length
    assert out.dtype == np.int16 and np.abs(out).max() <= 32767 * 0.9
    assert 150 < pitch(out) < 170                                  # 200 Hz * 0.80 = 160 Hz: lower pitch


def test_none_leaves_the_voice_alone():
    a = tone(200)
    fx = VoiceEffect(SR, "none")
    assert fx.length_scale(1.0) == 1.0 and fx.process(a) is a
    assert VoiceEffect(SR, "unknown").process(a) is a


def test_effect_comes_from_settings(jarvis):
    assert voice_effect(jarvis.services.settings, SR).active        # default: ultron
    jarvis.services.settings.set("voice.effect", "none", persist=False)
    assert not voice_effect(jarvis.services.settings, SR).active
    assert not voice_effect(None, SR).active
