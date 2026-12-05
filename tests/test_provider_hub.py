"""V2.12 provider architecture: credentials, usage/cost, cool-downs, selection and the paid rule, the Gemini / OpenAI /
Groq adapters, Tavily search, connection tests. Fake transports only: no network, no spend, no real credential store."""
import copy
import logging
import time

import httpx
import pytest

from jarvis.core.config import Settings
from jarvis.core.events import EventBus
from jarvis.integrations import providers as prov
from jarvis.integrations.llm import http as llm_http
from jarvis.integrations.llm.base import LLMError, ToolOutput
from jarvis.integrations.llm.gemini_provider import GeminiProvider
from jarvis.integrations.llm.openai_compat import GroqProvider, OpenAICompatProvider
from jarvis.integrations.llm.router import ModelRouter
from jarvis.memory.store import Store
from jarvis.security import credentials

TOOLS = [{"name": "list_todos", "description": "d", "input_schema": {"type": "object", "properties": {}}}]
FAKE_GEMINI = "AQ.FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE0123456789"


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "TAVILY_API_KEY",
              "ELEVENLABS_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    st = Store(":memory:")
    h = prov.ProviderHub(Settings(tmp_path / "s.json"), st)
    yield h
    st.close()


def router_for(hub, monkeypatch, ollama=True):
    from jarvis.integrations.llm.ollama_provider import OllamaProvider

    monkeypatch.setattr(OllamaProvider, "available", lambda self: (True, "local") if ollama else (False, "off"))
    r = ModelRouter(hub.settings, EventBus(), hub)
    r.refresh()
    return r


# -- credentials and redaction ----------------------------------------------------------------------------
def test_credential_store_is_off_in_tests_and_env_is_read(monkeypatch):
    assert not credentials.store_enabled() and credentials.names() == []
    with pytest.raises(RuntimeError):
        credentials.set("GEMINI_API_KEY", "x" * 20)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "a" * 40)
    assert credentials.has("GROQ_API_KEY") and credentials.source("GROQ_API_KEY") == "environment"
    with pytest.raises(ValueError):
        credentials.get("not a name")


def test_keys_never_reach_the_log(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "custom-secret-value-123456")
    credentials.get("TAVILY_API_KEY")                     # handed out once -> known to the filter
    f = credentials.RedactFilter()
    for msg in ("calling with custom-secret-value-123456 now", f"bad key {FAKE_GEMINI}",
                "tvly-AbCdEfGhIjKlMnOpQrStUv123", "sk_" + "0123456789abcdef" * 3, "gsk_" + "Z" * 40):
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "%s", (msg,), None)
        f.filter(rec)
        out = rec.getMessage()
        assert "[REDACTED]" in out and "custom-secret" not in out and "AQ.FAKE" not in out, out


def test_migrate_env_needs_the_store(tmp_path):
    env = tmp_path / ".env"
    env.write_text("GEMINI_API_KEY=abc123456789\nOTHER=1\n", encoding="utf-8")
    with pytest.raises(RuntimeError):            # store off in tests: nothing is moved or lost
        credentials.migrate_env(env, ["GEMINI_API_KEY"])
    assert "GEMINI_API_KEY=abc123456789" in env.read_text(encoding="utf-8")


# -- usage, cost and cool-downs ---------------------------------------------------------------------------
def test_usage_cost_only_with_a_price(hub):
    hub.record("gemini", "llm", model="gemini-3.5-flash", input_tokens=1_000_000, output_tokens=500_000)
    hub.settings.set("usage.prices", {"gemini/gemini-3.5-flash": [0.5, 2.0]}, persist=False)
    hub.record("gemini", "llm", model="gemini-3.5-flash", input_tokens=1_000_000, output_tokens=500_000)
    hub.record("ollama", "llm", model="qwen", input_tokens=10, output_tokens=10)
    hub.record("tavily", "search", units=1, unit_name="credits")
    m = hub.usage.summary(0)
    assert m["gemini"]["calls"] == 2 and m["gemini"]["unpriced"] == 1 and m["gemini"]["cost"] == pytest.approx(1.5)
    assert m["ollama"]["cost"] == 0 and m["tavily"]["units"] == 1
    rep = hub.report()
    assert "~$1.5000" in rep and "Tavily [Free tier (limits)] ON, key: not set" in rep
    assert "cost not tracked (no price set)" in rep


def test_cooldowns(hub, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    assert hub.gate("gemini") == (True, "ready")
    hub.record("gemini", "llm", ok=False, error_kind="rate_limit", error="429", retry_after=30)
    ok, why = hub.gate("gemini")
    assert not ok and "paused for" in why
    hub.health.reset("gemini")
    for _ in range(2):
        hub.record("gemini", "llm", ok=False, error_kind="server", error="500")
    assert hub.gate("gemini")[0]                       # two failures: still usable
    hub.record("gemini", "llm", ok=False, error_kind="bad_request", error="our bad")
    assert hub.gate("gemini")[0]                       # a malformed request isn't the provider's fault
    hub.record("gemini", "llm", ok=False, error_kind="server", error="500")
    assert not hub.gate("gemini")[0]                   # third real failure: 5 minute pause
    hub.record("gemini", "llm", ok=True)
    assert hub.gate("gemini")[0]


def test_gate_respects_switches_and_limits(hub, monkeypatch):
    assert hub.gate("tavily") == (False, "no TAVILY_API_KEY (add it on the Providers page)")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-" + "x" * 30)
    hub.settings.set("providers.tavily.enabled", False, persist=False)
    assert hub.gate("tavily") == (False, "turned off")
    hub.settings.set("providers.tavily.enabled", True, persist=False)
    hub.settings.set("providers.tavily.daily_limit", 2, persist=False)
    hub.record("tavily", "search", units=1)
    hub.record("tavily", "test")                       # tests don't count against the limit
    assert hub.gate("tavily")[0]
    hub.record("tavily", "search", units=1)
    assert "daily limit of 2" in hub.gate("tavily")[1]
    hub.settings.set("providers.gemini.monthly_budget_usd", 1.0, persist=False)
    hub.settings.set("usage.prices", {"gemini": [1.0, 1.0]}, persist=False)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    hub.record("gemini", "llm", model="m", input_tokens=600_000, output_tokens=600_000)
    assert "monthly budget of $1.00" in hub.gate("gemini")[1]


# -- selection and the paid rule ----------------------------------------------------------------------------
def test_order_and_never_silently_paid(hub, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-" + "x" * 30)
    r = router_for(hub, monkeypatch)
    assert r.preferred() == "gemini" and r.active_provider().name == "gemini"     # no Anthropic key: Gemini first
    hub.record("gemini", "llm", ok=False, error_kind="rate_limit", error="quota", retry_after=600)
    assert r.active_provider().name == "ollama"                 # OpenAI is paid: skipped, not silently used
    assert r.skipped_paid() == ["openai"]
    assert [p.name for p in r.fallbacks(r.providers["gemini"])] == ["ollama"]
    hub.settings.set("llm.allow_paid_fallback", True, persist=False)
    assert r.active_provider().name == "openai"                 # the user allowed it
    hub.settings.set("llm.allow_paid_fallback", False, persist=False)
    hub.settings.set("llm.provider", "openai", persist=False)
    assert r.active_provider().name == "openai"                 # chosen first by the user: allowed
    hub.settings.set("llm.provider", "auto", persist=False)
    hub.settings.set("providers.ollama.enabled", False, persist=False)
    assert r.active_provider() is None and "offline" in r.describe()


def test_anthropic_key_makes_claude_primary(hub, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "x" * 30)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    r = router_for(hub, monkeypatch)
    assert r.active_provider().name == "anthropic" and r.describe().startswith("Claude")
    hub.record("anthropic", "llm", ok=False, error_kind="credits", error="no credits")
    assert r.active_provider().name == "gemini"                 # free tier fallback after "no credits"
    hub.settings.set("llm.order", ["gemini", "anthropic", "ollama"], persist=False)
    hub.health.reset("anthropic")
    assert r.active_provider().name == "gemini" and r.preferred() == "gemini"


def test_orchestrator_failover_uses_router_rules(jarvis, monkeypatch):
    from jarvis.agents.registry import AGENTS
    from jarvis.automation.task_engine import Task
    from jarvis.integrations.llm.base import LLMProvider, TurnResult

    class P(LLMProvider):
        def __init__(self, name, result):
            self.name, self.result = name, result

        def available(self):
            return True, ""

        def session(self, *a, **k):
            outer = self

            class S:
                def send(self, *a, **k):
                    if isinstance(outer.result, Exception):
                        raise outer.result
                    return outer.result

                def submit_tool_outputs(self, *a):
                    return outer.result
            return S()

    bad = P("gemini", LLMError("quota", kind="rate_limit"))
    also_bad = P("groq", LLMError("down", retryable=False, kind="server"))
    good = P("ollama", TurnResult("Done locally.", []))

    class R:
        providers = {"gemini": bad, "groq": also_bad, "ollama": good}

        def active_provider(self):
            return bad

        def fallbacks(self, current):
            return [also_bad, good]

        def refresh(self):
            return {}

        def describe(self):
            return "r"

    jarvis.services.router = R()
    t = Task("hi", agent="assistant")
    jarvis.services.tasks.submit(t, lambda h: jarvis.orchestrator._run_with_failover(
        AGENTS["assistant"], "hi", h, [], None))
    jarvis.services.tasks.wait(t.id, 10)
    acts = [a["text"] for a in jarvis.services.store.recent_activity(20) if a["kind"] == "failover"]
    assert t.result == "Done locally." or "Done locally." in (t.result or ""), (t.status, t.error)
    assert any("gemini failed" in a and "groq" in a for a in acts) and any("groq failed" in a for a in acts)


# -- HTTP error handling ----------------------------------------------------------------------------------
def fake_post(responses, sent):
    def post(url, headers=None, json=None, timeout=None):
        sent.append({"url": url, "headers": headers, "json": copy.deepcopy(json)})   # as sent at that moment
        status, body, hdrs = responses.pop(0)
        return httpx.Response(status, json=body, headers=hdrs or {}, request=httpx.Request("POST", url))
    return post


def test_post_json_maps_errors_and_retries(monkeypatch):
    sent = []
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(httpx, "post", fake_post([(429, {"error": {"message": "slow down"}}, {"retry-after": "1"}),
                                                  (200, {"ok": 1}, None)], sent))
    assert llm_http.post_json("X", "https://x/y", {}, {}, 5) == {"ok": 1} and len(sent) == 2
    cases = [
        (429, {"error": {"message": "You exceeded your current quota", "details": [{"retryDelay": "37s"}]}},
         "rate_limit", False),
        (401, {"error": {"message": f"bad key {FAKE_GEMINI}"}}, "auth", False),
        (402, {"error": {"message": "pay"}}, "credits", False),
        (400, {"error": {"message": "Your credit balance is too low"}}, "credits", False),
        (503, {"error": {"message": "busy"}}, "server", True),
        (400, {"error": {"message": "bad schema"}}, "bad_request", False),
    ]
    for status, body, kind, retryable in cases:
        monkeypatch.setattr(httpx, "post", fake_post([(status, body, None)] * 3, []))
        with pytest.raises(LLMError) as ei:
            llm_http.post_json("X", "https://x/y", {}, {}, 5, retries=0)
        assert ei.value.kind == kind and ei.value.retryable == retryable, (status, ei.value)
        assert "AQ.FAKE" not in str(ei.value)
    monkeypatch.setattr(httpx, "post", fake_post([(429, {"error": {"message": "quota exceeded"}, "x": [
        {"retryDelay": "37s"}]}, None)], []))
    with pytest.raises(LLMError) as ei:
        llm_http.post_json("X", "https://x/y", {}, {}, 5, retries=0)
    assert ei.value.retry_after == 37.0


# -- adapters ------------------------------------------------------------------------------------------------
def test_gemini_roundtrip_keeps_signatures_and_records_usage(hub, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    model_turn = {"role": "model", "parts": [{"functionCall": {"name": "list_todos", "args": {}, "id": "fc1"},
                                              "thoughtSignature": "SIG"}]}
    sent = []
    monkeypatch.setattr(httpx, "post", fake_post([
        (200, {"candidates": [{"content": model_turn, "finishReason": "STOP"}],
               "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3, "thoughtsTokenCount": 7}}, None),
        (200, {"candidates": [{"content": {"role": "model", "parts": [{"text": "thinking...", "thought": True},
                                                                      {"text": "Nothing to do."}]},
                               "finishReason": "STOP"}], "usageMetadata": {}}, None)], sent))
    p = GeminiProvider(hub.settings)
    p.hub = hub
    s = p.session("be brief", TOOLS, history=[{"role": "assistant", "content": "hello"},
                                              {"role": "user", "content": "earlier"}])
    t1 = s.send("todos?", image_png=b"\x89PNG")
    assert t1.tool_calls[0].name == "list_todos" and (t1.input_tokens, t1.output_tokens) == (10, 10)
    req = sent[0]
    assert FAKE_GEMINI not in req["url"] and req["headers"]["x-goog-api-key"] == FAKE_GEMINI
    assert req["json"]["systemInstruction"]["parts"][0]["text"] == "be brief"
    assert req["json"]["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"]["type"] == "object"
    assert req["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "medium"}
    assert req["json"]["contents"][0]["role"] == "user"        # a leading assistant turn is dropped
    assert "inlineData" in req["json"]["contents"][-1]["parts"][0]
    t2 = s.submit_tool_outputs([ToolOutput(t1.tool_calls[0].id, "none")])
    assert t2.text == "Nothing to do."                         # thought parts are not shown
    contents = sent[1]["json"]["contents"]
    assert contents[-2] == model_turn                          # signature passed back unchanged
    assert contents[-1]["parts"][0]["functionResponse"] == {"name": "list_todos", "id": "fc1",
                                                            "response": {"result": "none"}}
    m = hub.usage.summary(0)["gemini"]
    assert m["calls"] == 2 and m["tin"] == 10 and m["tout"] == 10


def test_gemini_quota_on_one_model_tries_the_lighter_one(hub, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    sent = []
    monkeypatch.setattr(httpx, "post", fake_post([
        (429, {"error": {"message": "You exceeded your current quota"}}, None),
        (200, {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}]}, None)], sent))
    s = GeminiProvider(hub.settings).session("", [])
    assert s.send("hi").text == "ok"
    assert "gemini-3.5-flash:" in sent[0]["url"] and "gemini-3.5-flash-lite:" in sent[1]["url"]


@pytest.mark.parametrize("cls,host,key", [(OpenAICompatProvider, "api.openai.com", "OPENAI_API_KEY"),
                                          (GroqProvider, "api.groq.com", "GROQ_API_KEY")])
def test_openai_compatible_roundtrip(hub, monkeypatch, cls, host, key):
    monkeypatch.setenv(key, "test-key-0123456789")
    sent = []
    monkeypatch.setattr(httpx, "post", fake_post([
        (200, {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "list_todos", "arguments": "{}"}}]},
            "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}, None),
        (200, {"choices": [{"message": {"role": "assistant", "content": "None left."}, "finish_reason": "stop"}]},
         None)], sent))
    p = cls(hub.settings)
    p.hub = hub
    s = p.session("sys", TOOLS)
    t1 = s.send("todos?")
    assert host in sent[0]["url"] and sent[0]["headers"]["Authorization"] == "Bearer test-key-0123456789"
    assert sent[0]["json"]["tools"][0]["function"]["name"] == "list_todos"
    assert t1.tool_calls[0].id == "call_1" and t1.tool_calls[0].args == {}
    t2 = s.submit_tool_outputs([ToolOutput("call_1", "nothing", is_error=False)])
    assert t2.text == "None left."
    msgs = sent[1]["json"]["messages"]
    assert msgs[-2]["tool_calls"][0]["id"] == "call_1" and msgs[-1] == {"role": "tool", "tool_call_id": "call_1",
                                                                       "content": "nothing"}
    assert hub.usage.summary(0)[p.name]["calls"] == 2


# -- search --------------------------------------------------------------------------------------------------
def test_tavily_search_and_free_fallback(hub, monkeypatch):
    from jarvis.browser import web

    ddg = []
    monkeypatch.setattr(web, "ddg_search", lambda q, n=8: ddg.append(q) or [{"title": "d", "url": "https://d", "snippet": ""}])
    assert web.search_engine(hub) == "duckduckgo"              # no Tavily key
    web.search("a", 3, hub=hub)
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-" + "k" * 30)
    sent = []
    monkeypatch.setattr(httpx, "post", fake_post([
        (200, {"results": [{"title": "T", "url": "https://t", "content": "c"}]}, None),
        (432, {"detail": {"error": "plan limit exceeded"}}, None)], sent))
    assert web.search_engine(hub) == "tavily"
    assert web.search("b", 3, hub=hub) == [{"title": "T", "url": "https://t", "snippet": "c"}]
    assert sent[0]["headers"]["Authorization"].startswith("Bearer tvly-") and sent[0]["json"]["max_results"] == 3
    assert web.search("c", 3, hub=hub)[0]["url"] == "https://d"   # out of credits -> DuckDuckGo
    assert ddg == ["a", "c"] and not hub.gate("tavily")[0]        # and Tavily pauses
    m = hub.usage.summary(0)
    assert m["tavily"]["calls"] == 2 and m["tavily"]["errors"] == 1 and m["duckduckgo"]["calls"] == 2
    hub.health.reset("tavily")
    hub.settings.set("search.engine", "duckduckgo", persist=False)
    assert web.search_engine(hub) == "duckduckgo"


# -- connection tests -------------------------------------------------------------------------------------------
def test_connection_tests_use_free_endpoints_and_hide_keys(hub, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-" + "k" * 30)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_" + "ab12" * 12)
    gets = []

    def get(url, headers=None, timeout=None):
        gets.append(url)
        if "generativelanguage" in url:
            return httpx.Response(200, json={"models": [{"name": "models/gemini-3.5-flash"}]},
                                  request=httpx.Request("GET", url))
        if "tavily" in url:
            return httpx.Response(200, json={"account": {"current_plan": "Researcher", "plan_usage": 3,
                                                         "plan_limit": 1000}}, request=httpx.Request("GET", url))
        if "elevenlabs" in url:
            return httpx.Response(401, text=f'{{"detail": "bad {headers["xi-api-key"]}"}}',
                                  request=httpx.Request("GET", url))
        raise AssertionError(url)

    monkeypatch.setattr(httpx, "get", get)
    ok, d = hub.test("gemini")
    assert ok and "configured model(s) not offered: gemini-3.5-flash-lite" not in d and "1 model(s)" in d
    assert hub.test("tavily") == (True, "key accepted; plan Researcher: 3 of 1000 credits used")
    ok, d = hub.test("elevenlabs")
    assert not ok and "key rejected" in d and "ab12" not in d
    assert hub.test("openai") == (False, "no OPENAI_API_KEY set")
    hub.settings.set("providers.groq.enabled", False, persist=False)
    assert hub.test("groq") == (False, "turned off")
    assert all("search" not in u for u in gets)                 # no paid search, no generation
    assert hub.usage.summary(0)["tavily"]["calls"] == 1          # tests are logged as kind 'test'
    assert hub.gate("tavily")[0]                                 # but don't count against limits


def test_tools_and_commands(jarvis, monkeypatch):
    from jarvis.core.commands import match
    from jarvis.core.tools import execute_tool

    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    r = execute_tool(jarvis.services, "provider_status", {}, "assistant")
    assert r.ok and "Google Gemini" in r.output and "AQ.FAKE" not in r.output and "Web search: duckduckgo" in r.output
    for text, tool, args in [("test providers", "test_providers", {}), ("check my api keys", "test_providers", {}),
                             ("test gemini", "test_providers", {"provider": "gemini"}),
                             ("check the claude connection", "test_providers", {"provider": "anthropic"}),
                             ("provider status", "provider_status", {}), ("api usage", "provider_status", {}),
                             ("which model are you using", "provider_status", {})]:
        res = match(jarvis.orchestrator, text)
        assert res is not None and res.task.steps[0].tool == tool and res.task.steps[0].args == args, text


def test_elevenlabs_failure_speaks_with_the_local_voice(hub, monkeypatch):
    from jarvis.voice import tts

    hub.settings.set("voice.tts_engine", "elevenlabs", persist=False)
    monkeypatch.setattr(tts, "piper_voice_path", lambda name: None)
    engine = tts.create_tts(hub.settings, lambda s: None, lambda v: None)
    try:
        assert isinstance(engine, tts.ElevenLabsTTS)
        spoken = []
        monkeypatch.setattr(engine, "_local", lambda text: spoken.append(text))
        engine._speak("Hello there")                 # no key -> local voice, nothing sent anywhere
        assert spoken == ["Hello there"] and "not usable" in engine.last_error
    finally:
        engine.close()


def test_a_broken_credential_store_never_stops_jarvis(monkeypatch, caplog):
    """The 2.12.0 build lacked win32timezone, so every CredRead raised and the router crashed at start-up."""
    import win32cred

    from jarvis.security import credentials

    def broken(*a, **k):
        raise ModuleNotFoundError("No module named 'win32timezone'")

    monkeypatch.setenv("JARVIS_CREDENTIAL_STORE", "on")
    monkeypatch.setattr(win32cred, "CredRead", broken)        # the real store is never touched
    monkeypatch.setattr(win32cred, "CredEnumerate", broken)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with caplog.at_level(logging.WARNING):
        assert credentials.get("GEMINI_API_KEY") is None
        assert credentials.source("GEMINI_API_KEY") == "" and credentials.names() == []
    assert "could not be read" in caplog.text
