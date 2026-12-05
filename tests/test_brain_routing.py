"""2.14: hard jobs go to the user's stronger model (llm.complex_provider), simple ones keep the normal order; a used-up
monthly budget (or no credits) sends hard jobs back to the free model. No network: availability is faked."""
import pytest

from jarvis.core.events import EventBus
from jarvis.integrations.llm.router import ModelRouter
from tests.test_provider_hub import hub  # noqa: F401


@pytest.fixture
def real_router(jarvis, hub, monkeypatch):  # noqa: F811
    r = ModelRouter(jarvis.services.settings, EventBus(), hub)
    hub.settings = jarvis.services.settings
    monkeypatch.setattr(jarvis.services, "router", r)
    return r


def _router(r, monkeypatch, usable=("gemini", "openai")):
    monkeypatch.setattr(r, "_configured", lambda n: n in ("gemini", "openai"))
    monkeypatch.setattr(r, "_usable", lambda n, st: n in usable)
    monkeypatch.setattr(r, "order", lambda: ["gemini", "openai", "ollama"])
    return r


def test_off_by_default(jarvis, real_router, monkeypatch):
    r = _router(real_router, monkeypatch)
    assert r.complex_provider() is None
    assert r.active_provider("complex") is r.providers["gemini"]


def test_hard_jobs_use_the_stronger_model(jarvis, real_router, monkeypatch):
    jarvis.services.settings.set("llm.complex_provider", "openai", persist=False)
    r = _router(real_router, monkeypatch)
    assert r.active_provider("complex") is r.providers["openai"]
    assert r.active_provider("simple") is r.providers["gemini"] and r.active_provider() is r.providers["gemini"]
    assert "hard jobs: OpenAI" in r.describe()


def test_budget_used_up_or_no_credits_falls_back_to_free(jarvis, real_router, monkeypatch):
    jarvis.services.settings.set("llm.complex_provider", "openai", persist=False)
    r = _router(real_router, monkeypatch, usable=("gemini",))         # the hub's gate says no (budget / cool-down)
    assert r.active_provider("complex") is r.providers["gemini"]


def test_the_budget_gate_uses_the_set_price(hub, monkeypatch):  # noqa: F811
    from jarvis.security import credentials

    monkeypatch.setattr(credentials, "get", lambda n: "sk-test" if n == "OPENAI_API_KEY" else None)
    monkeypatch.setattr(credentials, "has", lambda n: n == "OPENAI_API_KEY")
    s = hub.settings
    s.set("usage.prices", {"openai/gpt-5.5": [5.0, 30.0]}, persist=False)
    s.set("providers.openai.monthly_budget_usd", 10, persist=False)
    hub.usage.record("openai", "llm", "gpt-5.5", input_tokens=1_000_000, output_tokens=200_000)   # $5 + $6
    assert round(hub.usage.cost_since("openai", 0), 2) == 11.0
    ok, why = hub.gate("openai")
    assert not ok and "monthly budget of $10.00 reached" in why


def test_objectives_ask_for_the_hard_job_model(jarvis, real_router, monkeypatch):
    from jarvis.objectives.engine import get_objectives

    jarvis.services.settings.set("llm.complex_provider", "openai", persist=False)
    r = _router(real_router, monkeypatch)
    assert get_objectives(jarvis.services)._provider() is r.providers["openai"]
