"""Provider adapters tested against fake transports (no network, no API spend)."""
from types import SimpleNamespace

import httpx

from jarvis.core.config import Settings
from jarvis.integrations.llm.anthropic_provider import AnthropicProvider
from jarvis.integrations.llm.base import ToolOutput
from jarvis.integrations.llm.ollama_provider import OllamaProvider
from jarvis.integrations.llm.router import estimate_complexity


class FakeMessages:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def create(self, **kw):
        self.calls.append(kw)
        return self.responses.pop(0)


def block(**kw):
    return SimpleNamespace(**kw)


def test_anthropic_session_tool_roundtrip(tmp_path):
    p = AnthropicProvider(Settings(tmp_path / "s.json"))
    r1 = SimpleNamespace(content=[block(type="thinking", thinking=""), block(type="text", text="1. look"),
                                  block(type="tool_use", id="tu1", name="list_todos", input={})],
                         stop_reason="tool_use", model="claude-opus-5-5", usage=SimpleNamespace(input_tokens=5, output_tokens=7))
    r2 = SimpleNamespace(content=[block(type="text", text="You have none.")], stop_reason="end_turn",
                         model="claude-opus-5-5", usage=None)
    fake = FakeMessages([r1, r2])
    p._client = SimpleNamespace(messages=fake, beta=SimpleNamespace(messages=fake))
    s = p.session("sys", [{"name": "list_todos", "description": "d", "input_schema": {"type": "object", "properties": {}}}])
    t1 = s.send("what's on my list?")
    assert t1.tool_calls[0].name == "list_todos"
    call = fake.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["output_config"] == {"effort": "medium"}
    assert call["fallbacks"] == "default" and call["betas"]
    t2 = s.submit_tool_outputs([ToolOutput("tu1", "No open to-dos.")])
    assert t2.text == "You have none."
    msgs = fake.calls[1]["messages"]
    assert msgs[1]["content"] is r1.content  # assistant content (incl. thinking) passed back unchanged
    assert msgs[2]["content"][0]["type"] == "tool_result" and msgs[2]["content"][0]["tool_use_id"] == "tu1"


def test_anthropic_simple_route_uses_haiku(tmp_path):
    p = AnthropicProvider(Settings(tmp_path / "s.json"))
    assert p.model_for("simple") == ("claude-haiku-5-5", "low")


def test_ollama_session_tool_roundtrip(tmp_path, monkeypatch):
    replies = [
        {"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "list_todos", "arguments": {}}}]},
         "done_reason": "stop"},
        {"message": {"role": "assistant", "content": "Nothing to do."}, "done_reason": "stop"},
    ]
    sent = []

    def fake_post(url, json, timeout):
        sent.append(json)
        return httpx.Response(200, json=replies.pop(0), request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    p = OllamaProvider(Settings(tmp_path / "s.json"))
    p._models, p._checked = ["qwen2.5:7b-instruct"], 9e18
    s = p.session("sys", [{"name": "list_todos", "description": "d", "input_schema": {"type": "object", "properties": {}}}])
    t1 = s.send("todos?")
    assert t1.tool_calls[0].name == "list_todos"
    assert sent[0]["tools"][0]["function"]["name"] == "list_todos"
    t2 = s.submit_tool_outputs([ToolOutput(t1.tool_calls[0].id, "none")])
    assert t2.text == "Nothing to do."
    # the session's message list is shared, so the final assistant reply follows the tool message
    assert sent[1]["messages"][-2] == {"role": "tool", "content": "none", "tool_name": "list_todos"}


def test_complexity():
    assert estimate_complexity("hi") == "simple"
    assert estimate_complexity("research the best budget microphones and compare them") == "complex"
