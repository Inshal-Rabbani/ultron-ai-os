"""Opening apps and websites the way the user says it (typos, mis-heard speech, Hinglish), without approval prompts
for ordinary launches, with honest verification, and no claimed actions that never happened.
Nothing real is launched: os.startfile, the window list and focusing are replaced with fakes."""
from __future__ import annotations

import ctypes
import time
from pathlib import Path

import pytest

from jarvis.agents.base import claims_unperformed_action
from jarvis.computer import windows as W
from jarvis.core.tools import execute_tool
from jarvis.integrations.llm.base import ToolCall, TurnResult
from jarvis.security.permissions import Risk

ENTRIES = {"google chrome": Path(r"C:\Start\Google Chrome.lnk"), "notepad": Path(r"C:\Start\Notepad.lnk"),
           "obs studio": Path(r"C:\Start\OBS Studio.lnk")}


@pytest.fixture
def start_menu(monkeypatch):
    monkeypatch.setattr(W, "start_menu_entries", lambda: dict(ENTRIES))


@pytest.mark.parametrize("said, target", [
    ("YouTube", "https://www.youtube.com"), ("you tube", "https://www.youtube.com"),
    ("youtub", "https://www.youtube.com"), ("Chat GPT", "https://chatgpt.com"), ("chatgbt", "https://chatgpt.com"),
    ("chat gpt website", "https://chatgpt.com"), ("jimail", "https://mail.google.com"),
    ("youtube.com", "https://youtube.com"), ("instgram", "https://www.instagram.com"),
    ("google crome", str(ENTRIES["google chrome"])), ("notpad", str(ENTRIES["notepad"])),
    ("Notepad", str(ENTRIES["notepad"])), ("calculator", "calc.exe"),
])
def test_names_are_understood_despite_typos_and_speech(start_menu, said, target):
    assert W.resolve_app(said)[0] == target


def test_an_installed_app_wins_over_the_website(monkeypatch):
    monkeypatch.setattr(W, "start_menu_entries", lambda: {"spotify": Path(r"C:\Start\Spotify.lnk")})
    assert W.resolve_app("spotify")[0].endswith("Spotify.lnk")
    monkeypatch.setattr(W, "start_menu_entries", lambda: {})
    assert W.resolve_app("spotify")[0] == "https://open.spotify.com"
    assert W.resolve_app("Card Attack") == ("Card Attack", "as given")      # unknown names aren't guessed wildly


def test_opening_websites_and_apps_needs_no_approval_but_scripts_still_do(jarvis):
    risk = jarvis.services.tools.get("open_application").risk_for
    for name in ["https://chatgpt.com", "https://www.youtube.com/results?search_query=x", "youtube.com", "chatgpt.com",
                 "YouTube", "notepad", "spotify.exe", "mailto:a@b.c"]:
        assert risk({"name": name}) == Risk.WRITE, name                   # allowed by default: no prompt
    for name in [r"C:\Users\me\evil.com", r"..\run.bat", r"C:\tmp\setup.exe", "script.ps1", r".\x.com"]:
        assert risk({"name": name}) == Risk.EXECUTE, name                 # runs code: still asks


class FakeDesktop:
    """Stands in for Windows: records launches and returns scripted window lists."""

    def __init__(self, monkeypatch, after):
        self.launched, self.closed, self.focused = [], [], []
        self.calls = 0
        self.after = after
        monkeypatch.setattr(W.os, "startfile", lambda t: self.launched.append(t))
        monkeypatch.setattr(W.subprocess, "Popen", lambda args, **k: self.launched.append(args[-1]))
        monkeypatch.setattr(W, "list_top_windows", self.windows)
        monkeypatch.setattr(W, "bring_to_front", lambda h: self.focused.append(h) or True)
        monkeypatch.setattr(W.time, "sleep", lambda s: None)
        monkeypatch.setattr(ctypes.windll.user32, "AllowSetForegroundWindow", lambda x: 1, raising=False)
        if W.win32gui is not None:
            monkeypatch.setattr(W.win32gui, "PostMessage", lambda h, *a: self.closed.append(h))

    def windows(self):
        self.calls += 1
        return [] if self.calls == 1 else list(self.after)


def test_open_youtube_opens_the_site_in_the_browser_and_brings_it_to_front(jarvis, monkeypatch, start_menu):
    d = FakeDesktop(monkeypatch, [{"hwnd": 7, "title": "YouTube - Microsoft Edge", "process": "msedge.exe",
                                   "cls": "Chrome_WidgetWin_1"}])
    r = execute_tool(jarvis.services, "open_application", {"name": "you tube"}, "computer", None)
    assert r.ok and r.verified and d.launched == ["https://www.youtube.com"] and d.focused == [7]
    assert jarvis.approvals["seen"] == []                                 # no approval prompt


def test_a_command_prompt_or_error_dialog_is_not_success(jarvis, monkeypatch, start_menu):
    d = FakeDesktop(monkeypatch, [{"hwnd": 9, "title": "Card Attack", "process": "cmd.exe", "cls": "#32770"}])
    r = execute_tool(jarvis.services, "open_application", {"name": "Card Attack"}, "computer", None)
    assert not r.ok and "couldn't find an app called 'Card Attack'" in r.output
    assert d.closed == [9]                                                # the error dialog we caused is closed


def test_an_app_window_is_verified_and_brought_to_front(jarvis, monkeypatch, start_menu):
    d = FakeDesktop(monkeypatch, [{"hwnd": 3, "title": "Untitled - Notepad", "process": "Notepad.exe", "cls": "Notepad"}])
    r = execute_tool(jarvis.services, "open_application", {"name": "oepn notpad".split()[1]}, "computer", None)
    assert r.ok and r.verified and d.launched == [str(ENTRIES["notepad"])] and d.focused == [3]


@pytest.mark.parametrize("said, url", [
    ("open youtube and search lofi music", "https://www.youtube.com/results?search_query=lofi+music"),
    ("play arijit singh songs on youtube", "https://www.youtube.com/results?search_query=arijit+singh+songs"),
    ("search youtube for card attack gameplay", "https://www.youtube.com/results?search_query=card+attack+gameplay"),
    ("google best gaming chair", "https://www.google.com/search?q=best+gaming+chair"),
    ("opne youtub", "youtub"), ("youtube kholo", "youtube"), ("chrome chalao please", "chrome"),
    ("Jarvis, open chat GPT", "chat GPT"), ("go to github.com", "github.com"), ("open google chrome", "google chrome"),
])
def test_commands_understand_typos_hinglish_and_searches(jarvis, said, url):
    from jarvis.core import commands

    r = commands.safe_match(jarvis.orchestrator, said)
    assert r and r.task and r.task.steps[0].tool == "open_application" and r.task.steps[0].args["name"] == url


@pytest.mark.parametrize("said", ["open it", "Open YouTube. Do this.", "open the downloads folder"])
def test_vague_or_multi_part_requests_go_to_the_ai(jarvis, said):
    from jarvis.core import commands

    assert commands.safe_match(jarvis.orchestrator, said) is None


def test_claim_detector():
    assert claims_unperformed_action("Open YouTube. Do this.", "I've already launched YouTube for you, sir.", False)
    assert claims_unperformed_action("Just open the chat GPT.", "Opening the chat with GPT, sir, right away.", False)
    assert not claims_unperformed_action("Open YouTube.", "I've opened YouTube.", True)       # a tool ran
    assert not claims_unperformed_action("What's the capital of France?", "Paris, sir.", False)


class ClaimingModel:
    """First says it already did it (as the real model did); after the nudge either acts or keeps claiming."""
    name = "fake"

    def __init__(self, acts: bool):
        self.acts, self.sent = acts, []

    def session(self, system, tools, complexity="complex", history=None):
        model = self

        class S:
            def send(self, text, image_png=None):
                model.sent.append(text)
                if text.startswith("You haven't used any tool") and model.acts:
                    return TurnResult("", [ToolCall("c1", "open_application", {"name": "https://www.youtube.com"})])
                return TurnResult("I've already launched YouTube for you, sir.")

            def submit_tool_outputs(self, outputs):
                return TurnResult("YouTube is open in your browser.")
        return S()

    def available(self):
        return True, "fake"


def _run(jarvis, model, monkeypatch):
    from tests.test_business import with_provider

    FakeDesktop(monkeypatch, [{"hwnd": 7, "title": "YouTube - Edge", "process": "msedge.exe", "cls": "x"}])
    with_provider(jarvis, model)
    task = jarvis.orchestrator.handle("Open YouTube. Do this. If you forget, here's the window.")
    jarvis.services.tasks.wait(task.id, timeout=30)
    return jarvis.services.tasks.tasks[task.id]


def test_a_false_claim_is_turned_into_the_real_action(jarvis, monkeypatch):
    model = ClaimingModel(acts=True)
    t = _run(jarvis, model, monkeypatch)
    assert any(s.tool == "open_application" and s.verified for s in t.steps)
    assert "Correction" not in t.result and any(m.startswith("You haven't used any tool") for m in model.sent)


def test_a_claim_that_stays_false_is_corrected_in_the_reply(jarvis, monkeypatch):
    t = _run(jarvis, ClaimingModel(acts=False), monkeypatch)
    assert not t.steps and "nothing was actually done" in t.result
