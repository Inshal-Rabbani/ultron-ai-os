"""2.14: desktop shortcuts (games) open without approval; winget app manager; weather. Nothing is installed or
launched and no network is used: winget, Open-Meteo and the desktop folders are faked."""
from pathlib import Path

import pytest

from jarvis.computer import apps_weather as A
from jarvis.computer import windows as W
from jarvis.core.tools import execute_tool
from jarvis.security.permissions import Risk


@pytest.fixture
def desktops(tmp_path, monkeypatch):
    pub, start = tmp_path / "Public" / "Desktop", tmp_path / "Start"
    pub.mkdir(parents=True)
    start.mkdir()
    (pub / "Call of Duty - Modern Warfare 4.lnk").write_bytes(b"x")
    (pub / "Resident Evil Requiem.url").write_bytes(b"x")
    (start / "Notepad.lnk").write_bytes(b"x")
    (tmp_path / "evil.lnk").write_bytes(b"x")
    monkeypatch.setattr(W, "START_MENU_DIRS", [start])
    monkeypatch.setattr(W, "DESKTOP_DIRS", [pub])
    return tmp_path


def test_desktop_game_shortcuts_are_found_and_open_without_approval(jarvis, desktops):
    assert W.resolve_app("call of duty")[0].endswith("Call of Duty - Modern Warfare 4.lnk")
    assert W.resolve_app("resident evil")[0].endswith("Resident Evil Requiem.url")
    risk = jarvis.services.tools.get("open_application").risk_for
    assert risk({"name": str(desktops / "Public" / "Desktop" / "Call of Duty - Modern Warfare 4.lnk")}) == Risk.WRITE
    assert risk({"name": str(desktops / "evil.lnk")}) == Risk.EXECUTE                  # a shortcut elsewhere still asks
    assert risk({"name": str(desktops / "Public" / "Desktop" / "missing.lnk")}) == Risk.EXECUTE


TABLE = """\r   - \r\x08Name             Id                 Version    Match
-----------------------------------------------------------
VLC media player VideoLAN.VLC       3.0.24     Moniker: vlc
pympress         Cimbali.pympress   1.8.6      Tag: vlc
<additional entries truncated due to result limit>
"""


def test_winget_table_parsing():
    rows = A.parse_table(TABLE)
    assert rows[0] == {"name": "VLC media player", "id": "VideoLAN.VLC", "version": "3.0.24", "match": "Moniker: vlc"}
    assert len(rows) == 2


class FakeWinget:
    def __init__(self, monkeypatch):
        self.calls, self.installed = [], set()
        monkeypatch.setattr(A, "_winget", self.run)

    def run(self, args, timeout=120):
        self.calls.append(args)
        if args[0] == "search":
            return 0, TABLE
        if args[0] == "install":
            self.installed.add(args[2])
            return 0, "Successfully installed"
        if args[0] == "list":
            ids = [i for i in self.installed if args[-1].lower() in (i.lower(), "vlc")]
            body = "".join(f"VLC media player {i}       3.0.24\n" for i in ids)
            return 0, "Name             Id                 Version\n-------------------------------------------\n" + body
        if args[0] == "uninstall":
            self.installed.discard(args[2])
            return 0, "Successfully uninstalled"
        return 0, ""


def test_install_app_verifies_and_asks_unless_obey(jarvis, monkeypatch):
    w = FakeWinget(monkeypatch)
    assert jarvis.services.tools.get("install_app").risk_for({"name": "vlc"}) == Risk.EXECUTE
    r = execute_tool(jarvis.services, "install_app", {"name": "vlc"}, "computer", None)
    assert r.ok and r.verified and "VideoLAN.VLC" in r.output and len(jarvis.approvals["seen"]) == 1
    assert ["install", "--id", "VideoLAN.VLC", "--exact", "--source", "winget"] == w.calls[1][:6]
    r = execute_tool(jarvis.services, "uninstall_app", {"name": "vlc"}, "computer", None)
    assert r.ok and r.verified and not w.installed


def test_weather_uses_the_saved_city(jarvis, monkeypatch):
    seen = []
    monkeypatch.setattr(A, "weather", lambda c: seen.append(c) or {
        "place": "Mumbai, Maharashtra, India",
        "current": {"temperature_2m": 31.2, "apparent_temperature": 35.0, "relative_humidity_2m": 70,
                    "wind_speed_10m": 12, "weather_code": 2},
        "daily": {"time": ["d1", "d2", "d3"], "temperature_2m_min": [26, 26, 25], "temperature_2m_max": [32, 33, 31],
                  "precipitation_probability_max": [10, 60, 80], "weather_code": [2, 63, 65]}})
    r = execute_tool(jarvis.services, "weather", {}, "assistant", None)
    assert not r.ok and "my city is" in r.output
    jarvis.orchestrator.handle("my city is mumbai", source="chat")
    r = execute_tool(jarvis.services, "weather", {}, "assistant", None)
    assert r.ok and seen == ["Mumbai"] and "31°C" in r.output and "Tomorrow: 26-33°C, rain, rain chance 60%" in r.output


@pytest.mark.parametrize("said, tool, args", [
    ("weather", "weather", {}), ("what's the weather in delhi", "weather", {"city": "delhi"}),
    ("will it rain tomorrow", "weather", {}), ("install vlc", "install_app", {"name": "vlc"}),
    ("install google chrome please", "install_app", {"name": "google chrome"}),
    ("update all my apps", "update_apps", {"action": "all"}), ("check for updates", "update_apps", {"action": "list"}),
    ("open call of duty", "open_application", {"name": "call of duty"}),
])
def test_quick_commands(jarvis, said, tool, args):
    from jarvis.core import commands

    r = commands.safe_match(jarvis.orchestrator, said)
    assert r and r.task.steps[0].tool == tool and r.task.steps[0].args == args
