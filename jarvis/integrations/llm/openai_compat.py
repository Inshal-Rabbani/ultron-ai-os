"""OpenAI and Groq through the Chat Completions REST format (both speak it), with native function calling.

No SDK is needed: the same small adapter serves both, and the key goes only in the Authorization header of a request
to that provider's own host.
"""
from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any

from jarvis.core.config import Settings, secret
from jarvis.integrations.llm.base import ChatSession, LLMError, LLMProvider, ToolCall, ToolOutput, TurnResult
from jarvis.integrations.llm.http import post_json


def _image_part(png: bytes) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}}


class CompatSession(ChatSession):
    def __init__(self, provider: "OpenAICompatProvider", model: str, system: str, tools: list[dict[str, Any]],
                 history: list[dict[str, str]] | None):
        self.p, self.model = provider, model
        self.tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                        "parameters": t["input_schema"]}} for t in tools]
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
        for h in history or []:
            if h["role"] in ("user", "assistant") and h["content"].strip():
                self.messages.append({"role": h["role"], "content": h["content"]})
        self.json_mode = False

    def send(self, text: str, image_png: bytes | None = None) -> TurnResult:
        if image_png and self.p.vision_ok(self.model):
            self.messages.append({"role": "user", "content": [{"type": "text", "text": text}, _image_part(image_png)]})
        else:
            self.messages.append({"role": "user", "content": text})
        return self._call()

    def submit_tool_outputs(self, outputs: list[ToolOutput]) -> TurnResult:
        images = []
        for o in outputs:
            content = o.content or "(no output)"
            self.messages.append({"role": "tool", "tool_call_id": o.call_id,
                                  "content": f"ERROR: {content}" if o.is_error else content})
            if o.image_png and self.p.vision_ok(self.model):
                images.append(o.image_png)
        if images:   # tool messages can't carry images; a user turn right after them can
            self.messages.append({"role": "user", "content": [{"type": "text", "text": "Screenshot from the tool:"}]
                                  + [_image_part(png) for png in images]})
        return self._call()

    def _call(self) -> TurnResult:
        key = secret(self.p.key_name)
        if not key:
            raise LLMError(f"{self.p.key_name} is not set", kind="auth")
        body: dict[str, Any] = {"model": self.model, "messages": self.messages,
                                "max_completion_tokens": int(self.p.settings.get(f"llm.{self.p.name}_max_output_tokens",
                                                                                 8192))}
        if self.tools:
            body["tools"] = self.tools
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        t0 = time.time()
        try:
            data = post_json(self.p.label, f"{self.p.base_url}/chat/completions",
                             {"Authorization": f"Bearer {key}"}, body, self.p.timeout)
        except LLMError as e:
            self.p.record(self.model, False, t0, error=e)
            raise
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        keep = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("tool_calls"):
            keep["tool_calls"] = msg["tool_calls"]
        self.messages.append(keep)
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args or "{}")
                except json.JSONDecodeError:
                    args = {}
            calls.append(ToolCall(tc.get("id") or uuid.uuid4().hex[:10], fn.get("name", ""), args))
        usage = data.get("usage") or {}
        tin, tout = usage.get("prompt_tokens", 0) or 0, usage.get("completion_tokens", 0) or 0
        text = (msg.get("content") or "").strip()
        finish = choice.get("finish_reason") or ""
        if finish == "length" and not calls:
            text += "\n\n[response truncated: output limit reached]"
        self.p.record(self.model, True, t0, tin, tout)
        return TurnResult(text, calls, finish, data.get("model", self.model), tin, tout)


class OpenAICompatProvider(LLMProvider):
    name = "openai"
    label = "OpenAI"
    key_name = "OPENAI_API_KEY"
    base_url = "https://api.openai.com/v1"
    defaults = ("gpt-5", "gpt-5-mini")
    vision_hints: tuple[str, ...] = ("gpt-4o", "gpt-4.1", "gpt-5", "o3", "o4")

    def __init__(self, settings: Settings):
        self.settings = settings

    @property
    def timeout(self) -> float:
        return float(self.settings.get(f"providers.{self.name}.timeout_s", 0) or
                     self.settings.get("llm.request_timeout_s", 120))

    @property
    def supports_vision(self) -> bool:  # type: ignore[override]
        return self.vision_ok(self.model_for("complex"))

    def vision_ok(self, model: str) -> bool:
        return any(h in model.lower() for h in self.vision_hints)

    def model_for(self, complexity: str) -> str:
        if complexity == "simple":
            return self.settings.get(f"llm.{self.name}_model_simple", self.defaults[1])
        return self.settings.get(f"llm.{self.name}_model_complex", self.defaults[0])

    def available(self) -> tuple[bool, str]:
        g = self.gate()
        if g is not None:
            return g if not g[0] else (True, f"key set · {self.model_for('complex')}")
        return (True, "key set") if secret(self.key_name) else (False, f"No {self.key_name}")

    def session(self, system, tools, complexity="complex", history=None) -> ChatSession:
        return CompatSession(self, self.model_for(complexity), system, tools, history)

    def complete_json(self, system: str, prompt: str, complexity: str = "simple") -> str:
        s = CompatSession(self, self.model_for(complexity), system, [], None)
        s.json_mode = True
        return s.send(prompt).text


class GroqProvider(OpenAICompatProvider):
    name = "groq"
    label = "Groq"
    key_name = "GROQ_API_KEY"
    base_url = "https://api.groq.com/openai/v1"
    defaults = ("openai/gpt-oss-120b", "llama-3.1-8b-instant")
    vision_hints = ("llama-4", "vision")
