"""2.19 responsiveness: a rate-limited Gemini model is skipped at once (no waits), background jobs use the light
model, the router prefers a strong free backup while Gemini's main model cools down, and the orchestrator is sent only
the tool groups a request needs. Fake transports only: no network."""
import copy
import time

import httpx
import pytest

from jarvis.agents import registry
from jarvis.core.config import Settings
from jarvis.core.events import EventBus
from jarvis.integrations import providers as prov
from jarvis.integrations.llm import gemini_provider
from jarvis.integrations.llm.gemini_provider import GeminiProvider
from jarvis.integrations.llm.router import ModelRouter
from jarvis.memory.store import Store

FAKE_GEMINI = "AQ.FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE0123456789"
OK = (200, {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}]}, None)
LIMIT = (429, {"error": {"message": "You exceeded your current quota"}}, {"retry-after": "120"})


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    st = Store(":memory:")
    yield prov.ProviderHub(Settings(tmp_path / "s.json"), st)
    st.close()


def fake_post(responses, sent):
    def post(url, headers=None, json=None, timeout=None):
        sent.append({"url": url, "json": copy.deepcopy(json)})
        status, body, hdrs = responses.pop(0)
        return httpx.Response(status, json=body, headers=hdrs or {}, request=httpx.Request("POST", url))
    return post


def test_rate_limited_model_switches_without_waiting_and_is_then_skipped(hub, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    slept = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    sent = []
    monkeypatch.setattr(httpx, "post", fake_post([LIMIT, OK, OK], sent))
    p = GeminiProvider(hub.settings)
    assert p.session("", []).send("hi").text == "ok"
    assert not slept                                           # no retry sleeps before the fallback
    assert "gemini-3.5-flash:" in sent[0]["url"] and "flash-lite:" in sent[1]["url"]
    assert 100 < p.primary_cooling() <= 120                    # Google's retry-after is honoured
    assert p.session("", []).send("again").text == "ok"
    assert len(sent) == 3 and "flash-lite:" in sent[2]["url"]  # the cooling model isn't even tried


def test_cooling_expires(monkeypatch):
    gemini_provider.cool("m", 30)
    assert gemini_provider.cooling("m") > 0
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 31)
    assert gemini_provider.cooling("m") == 0


def test_light_complexity_uses_the_light_model(hub):
    p = GeminiProvider(hub.settings)
    assert p.model_for("light")[0] == "gemini-3.5-flash-lite"
    assert p.model_for("simple")[0] == "gemini-3.5-flash"


def test_router_prefers_strong_backup_while_gemini_cools(hub, monkeypatch):
    from jarvis.integrations.llm.ollama_provider import OllamaProvider

    monkeypatch.setattr(OllamaProvider, "available", lambda self: (True, "local"))
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "x" * 40)
    r = ModelRouter(hub.settings, EventBus(), hub)
    r.refresh()
    assert r.active_provider().name == "gemini"
    gemini_provider.cool("gemini-3.5-flash", 60)
    assert r.active_provider().name == "groq"
    hub.settings.set("llm.prefer_strong_backup", False, persist=False)
    assert r.active_provider().name == "gemini"                # switch off: Gemini's light model again


def test_orchestrator_gets_focused_tools():
    orch = registry.AGENTS["orchestrator"]
    small = registry.select_tools(orch, "hello")
    assert set(registry.CORE) <= set(small) and len(small) < len(orch.tools) / 3
    mail = registry.select_tools(orch, "check my email")
    assert "list_emails" in mail and "send_email" in mail and "edit_spreadsheet" not in mail
    doc = registry.select_tools(orch, "make a pdf report")
    assert "create_document" in doc
    assert "find_on_screen" in registry.select_tools(orch, "click the OK button")
    assert "brightness" in registry.select_tools(orch, "set brightness to 40")
    eng = registry.AGENTS["engineer"]
    assert registry.select_tools(eng, "hello") == list(eng.tools)    # specialists keep everything


def test_run_agent_narrows_tools_and_uses_light_model_for_background(jarvis):
    from jarvis.agents.base import run_agent
    from jarvis.automation.task_engine import Task
    from jarvis.integrations.llm.base import TurnResult

    seen = {}

    class Sess:
        def send(self, text, image_png=None):
            return TurnResult("done", [])

    class Prov:
        name = "gemini"

        def session(self, system, tools, complexity, history):
            seen["tools"] = [t["name"] for t in tools]
            seen["complexity"] = complexity
            return Sess()

    orch = registry.AGENTS["orchestrator"]
    for source, want in (("chat", orch.complexity), ("schedule", "light")):
        task = Task("t", agent="orchestrator", source=source)
        jarvis.services.tasks.submit(task, lambda h: run_agent(jarvis.services, orch, "what's on my calendar", h,
                                                               provider=Prov()))
        jarvis.services.tasks.wait(task.id, 10)
        assert seen["complexity"] == want
        assert "list_events" in seen["tools"] and "edit_spreadsheet" not in seen["tools"]
        assert "delegate_to_agent" in seen["tools"]
