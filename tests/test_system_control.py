"""2.14 system controls. Nothing real changes: Core Audio, WMI, shutdown, the clipboard and windows are faked."""
import pytest

from jarvis.computer import system_control as S
from jarvis.core.tools import execute_tool
from jarvis.security.permissions import Risk


class FakePC:
    def __init__(self, monkeypatch):
        self.vol, self.muted, self.bright, self.clip, self.sent, self.power = 40, False, 70, "", [], []
        monkeypatch.setattr(S, "get_volume", lambda: (self.vol, self.muted))
        monkeypatch.setattr(S, "set_volume", self.set_volume)
        monkeypatch.setattr(S, "get_brightness", lambda: self.bright)
        monkeypatch.setattr(S, "set_brightness", self.set_brightness)
        monkeypatch.setattr(S, "send_app_command", lambda c: self.sent.append(c) or True)
        monkeypatch.setattr(S, "do_power", lambda a: self.power.append(a) or f"did {a}")
        monkeypatch.setattr(S, "clipboard_get", lambda: self.clip)
        monkeypatch.setattr(S, "clipboard_set", lambda t: setattr(self, "clip", t))

    def set_volume(self, level=None, mute=None):
        if level is not None:
            self.vol = level
        if mute is not None:
            self.muted = mute
        return self.vol, self.muted

    def set_brightness(self, level):
        self.bright = level
        return level


@pytest.fixture
def pc(monkeypatch):
    return FakePC(monkeypatch)


def run(jarvis, tool, **args):
    return execute_tool(jarvis.services, tool, args, "computer", None)


def test_volume(jarvis, pc):
    assert run(jarvis, "volume", action="set", level=75).verified and pc.vol == 75
    run(jarvis, "volume", action="down")
    assert pc.vol == 65
    run(jarvis, "volume", action="up", level=50)
    assert pc.vol == 100                                              # clamped
    run(jarvis, "volume", action="mute")
    assert pc.muted and "muted" in run(jarvis, "volume", action="get").output
    run(jarvis, "volume", action="set", level=30)
    assert not pc.muted                                               # setting a level unmutes
    assert jarvis.approvals["seen"] == []


def test_media_brightness_clipboard_windows(jarvis, pc, monkeypatch):
    assert run(jarvis, "media_control", action="next").ok and pc.sent == [S.MEDIA["next"]]
    assert run(jarvis, "brightness", action="set", level=40).verified and pc.bright == 40
    run(jarvis, "brightness", action="up")
    assert pc.bright == 55
    assert run(jarvis, "clipboard", action="set", text="hello").verified and pc.clip == "hello"
    pc.clip = "my key is sk-ant-api03-" + "x" * 40
    assert "sk-ant-api03" not in run(jarvis, "clipboard", action="get").output   # secrets never reach the AI
    monkeypatch.setattr(S, "window_state", lambda t, a: (True, f"{a} {t}"))
    assert run(jarvis, "window_state", action="minimize", title="Notepad").ok


def test_power_risk_and_actions(jarvis, pc):
    risk = jarvis.services.tools.get("power").risk_for
    assert risk({"action": "lock"}) == Risk.WRITE and risk({"action": "cancel"}) == Risk.WRITE
    for a in ("sleep", "shutdown", "restart"):
        assert risk({"action": a}) == Risk.DESTRUCTIVE                # asks first (unless obey mode)
    jarvis.approvals["answer"] = False
    assert not run(jarvis, "power", action="shutdown").ok and pc.power == []
    assert run(jarvis, "power", action="lock").ok and pc.power == ["lock"]


@pytest.mark.parametrize("said, tool, args", [
    ("volume 50", "volume", {"action": "set", "level": 50}), ("set volume to 30%", "volume", {"action": "set", "level": 30}),
    ("volume up", "volume", {"action": "up"}), ("turn the volume down", "volume", {"action": "down"}),
    ("awaz badhao", "volume", {"action": "up"}), ("awaz kam karo", "volume", {"action": "down"}),
    ("mute", "volume", {"action": "mute"}), ("unmute the sound", "volume", {"action": "unmute"}),
    ("pause the music", "media_control", {"action": "play_pause"}), ("next song", "media_control", {"action": "next"}),
    ("agla gaana", "media_control", {"action": "next"}), ("previous track", "media_control", {"action": "previous"}),
    ("brightness 60", "brightness", {"action": "set", "level": 60}), ("brightness up", "brightness", {"action": "up"}),
    ("lock the computer", "power", {"action": "lock"}), ("cancel shutdown", "power", {"action": "cancel"}),
    ("minimize all windows", "window_state", {"action": "minimize_all"}),
    ("show desktop", "window_state", {"action": "minimize_all"}),
])
def test_quick_commands(jarvis, said, tool, args):
    from jarvis.core import commands

    r = commands.safe_match(jarvis.orchestrator, said)
    assert r and r.task.steps[0].tool == tool and r.task.steps[0].args == args


@pytest.mark.parametrize("said", ["stop", "play", "play arijit singh songs on youtube", "pause"])
def test_vague_or_other_requests_are_not_media_commands(jarvis, said):
    from jarvis.core import commands

    r = commands.safe_match(jarvis.orchestrator, said)
    assert r is None or r.task is None or r.task.steps[0].tool != "media_control" or said == "pause"
