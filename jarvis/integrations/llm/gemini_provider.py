"""Google Gemini through the Generative Language REST API (generateContent, native function calling, images).

The model's content is kept unchanged in the history (thought signatures included), which Gemini needs to keep
reasoning across tool calls. The key goes in the x-goog-api-key header, never in a URL.
"""
from __future__ import annotations

import base64
import json
import logging
import time
import uuid
from typing import Any

from jarvis.core.config import Settings, secret
from jarvis.integrations.llm.base import ChatSession, LLMError, LLMProvider, ToolCall, ToolOutput, TurnResult
from jarvis.integrations.llm.http import post_json

log = logging.getLogger(__name__)

BASE = "https://generativelanguage.googleapis.com/v1beta/models"

# 2.19: a model whose free-tier quota ran out is skipped until Google says it's available again, instead of being tried
# (and waited on) for every request. Shared by all sessions.
_COOLING: dict[str, float] = {}


def cool(model: str, seconds: float) -> None:
    _COOLING[model] = time.time() + max(5.0, min(float(seconds), 6 * 3600))


def cooling(model: str) -> float:
    """Seconds until the model may be used again (0 = usable)."""
    left = _COOLING.get(model, 0) - time.time()
    if left <= 0:
        _COOLING.pop(model, None)
        return 0.0
    return left


class GeminiSession(ChatSession):
    def __init__(self, provider: "GeminiProvider", model: str, thinking: str, system: str,
                 tools: list[dict[str, Any]], history: list[dict[str, str]] | None, fallback_model: str = ""):
        self.p, self.model, self.thinking, self.fallback_model = provider, model, thinking, fallback_model
        if fallback_model and fallback_model != model and cooling(model):
            self.model, self.fallback_model = fallback_model, ""      # known to be over quota: don't even try
        self.system = system
        self.tools = [{"functionDeclarations": [{"name": t["name"], "description": t["description"],
                                                 "parametersJsonSchema": t["input_schema"]} for t in tools]}] \
            if tools else []
        self.contents: list[dict[str, Any]] = []
        for h in history or []:
            if h["role"] in ("user", "assistant") and h["content"].strip():
                role = "model" if h["role"] == "assistant" else "user"
                if self.contents and self.contents[-1]["role"] == role:
                    self.contents[-1]["parts"][0]["text"] += "\n" + h["content"]
                else:
                    self.contents.append({"role": role, "parts": [{"text": h["content"]}]})
        if self.contents and self.contents[0]["role"] != "user":
            self.contents.pop(0)
        if self.contents and self.contents[-1]["role"] == "user":
            self.contents.pop()
        self._names: dict[str, tuple[str, str | None]] = {}   # our call id -> (function name, Gemini's id)
        self.json_mode = False

    def send(self, text: str, image_png: bytes | None = None) -> TurnResult:
        parts: list[dict[str, Any]] = []
        if image_png:
            parts.append({"inlineData": {"mimeType": "image/png", "data": base64.b64encode(image_png).decode("ascii")}})
        parts.append({"text": text})
        self.contents.append({"role": "user", "parts": parts})
        return self._call()

    def submit_tool_outputs(self, outputs: list[ToolOutput]) -> TurnResult:
        parts: list[dict[str, Any]] = []
        images = []
        for o in outputs:
            name, gid = self._names.get(o.call_id, ("", None))
            fr: dict[str, Any] = {"name": name, "response": {"error" if o.is_error else "result": o.content or "(no output)"}}
            if gid:
                fr["id"] = gid
            parts.append({"functionResponse": fr})
            if o.image_png:
                images.append(o.image_png)
        for png in images:   # screenshots from tools follow the results in the same turn
            parts.append({"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png).decode("ascii")}})
        self.contents.append({"role": "user", "parts": parts})
        return self._call()

    def _body(self) -> dict[str, Any]:
        gen: dict[str, Any] = {"maxOutputTokens": int(self.p.settings.get("llm.gemini_max_output_tokens", 8192))}
        if self.thinking:
            gen["thinkingConfig"] = {"thinkingLevel": self.thinking}
        if self.json_mode:
            gen["responseMimeType"] = "application/json"
        body: dict[str, Any] = {"contents": self.contents, "generationConfig": gen}
        if self.system:
            body["systemInstruction"] = {"parts": [{"text": self.system}]}
        if self.tools:
            body["tools"] = self.tools
        return body

    def _call(self) -> TurnResult:
        key = secret("GEMINI_API_KEY")
        if not key:
            raise LLMError("GEMINI_API_KEY is not set", kind="auth")
        t0 = time.time()
        has_fallback = bool(self.fallback_model and self.fallback_model != self.model)
        try:
            # with a fallback ready, never sit waiting on a rate-limited model: switch at once
            data = post_json("Gemini", f"{BASE}/{self.model}:generateContent", {"x-goog-api-key": key},
                             self._body(), self.p.timeout, retries=0 if has_fallback else 2)
        except LLMError as e:
            if e.kind == "rate_limit":
                cool(self.model, e.retry_after or 60)
            # one model's free-tier quota is separate from another's: use the lighter model until it recovers
            if e.kind == "rate_limit" and has_fallback:
                log.info("Gemini %s rate limited for %.0fs; using %s", self.model, cooling(self.model),
                         self.fallback_model)
                self.model, self.fallback_model = self.fallback_model, ""
                return self._call()
            self.p.record(self.model, False, t0, error=e)
            raise
        cands = data.get("candidates") or []
        usage = data.get("usageMetadata") or {}
        tin = usage.get("promptTokenCount", 0) or 0
        tout = (usage.get("candidatesTokenCount", 0) or 0) + (usage.get("thoughtsTokenCount", 0) or 0)
        if not cands:
            why = (data.get("promptFeedback") or {}).get("blockReason", "no answer")
            self.p.record(self.model, True, t0, tin, tout)
            return TurnResult(f"Gemini returned no answer ({why}).", [], str(why), self.model, tin, tout)
        cand = cands[0]
        content = cand.get("content") or {"role": "model", "parts": []}
        content.setdefault("role", "model")
        self.contents.append(content)      # unchanged, so thought signatures go back with the history
        texts, calls = [], []
        for part in content.get("parts") or []:
            if part.get("thought"):
                continue
            if "text" in part:
                texts.append(part["text"])
            elif "functionCall" in part:
                fc = part["functionCall"]
                cid = fc.get("id") or uuid.uuid4().hex[:10]
                args = fc.get("args") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                self._names[cid] = (fc.get("name", ""), fc.get("id"))
                calls.append(ToolCall(cid, fc.get("name", ""), args))
        finish = cand.get("finishReason", "")
        text = "\n".join(t for t in texts if t).strip()
        if finish == "MAX_TOKENS" and not calls:
            text += "\n\n[response truncated: output limit reached]"
        elif finish in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST") and not text:
            text = "Gemini declined to answer that."
        self.p.record(self.model, True, t0, tin, tout)
        return TurnResult(text, calls, finish, data.get("modelVersion", self.model), tin, tout)


class GeminiProvider(LLMProvider):
    name = "gemini"
    supports_vision = True

    def __init__(self, settings: Settings):
        self.settings = settings

    @property
    def timeout(self) -> float:
        return float(self.settings.get("providers.gemini.timeout_s", 0) or self.settings.get("llm.request_timeout_s", 120))

    def available(self) -> tuple[bool, str]:
        g = self.gate()
        if g is not None:
            return g if not g[0] else (True, f"key set · {self.model_for('complex')[0]}")
        return (True, "key set") if secret("GEMINI_API_KEY") else (False, "No GEMINI_API_KEY")

    def primary_cooling(self) -> float:
        """Seconds until the main model is off its rate limit (the router may prefer a strong free backup)."""
        return cooling(self.model_for("complex")[0])

    def model_for(self, complexity: str) -> tuple[str, str]:
        if complexity == "light":       # background jobs: the light model, so the user's requests keep the main one
            return (self.settings.get("llm.gemini_model_fallback", "gemini-3.5-flash-lite"), "low")
        if complexity == "simple":
            return (self.settings.get("llm.gemini_model_simple", "gemini-3.5-flash"),
                    self.settings.get("llm.gemini_thinking_simple", "low"))
        return (self.settings.get("llm.gemini_model_complex", "gemini-3.5-flash"),
                self.settings.get("llm.gemini_thinking_complex", "medium"))

    def session(self, system, tools, complexity="complex", history=None) -> ChatSession:
        model, thinking = self.model_for(complexity)
        fallback = self.settings.get("llm.gemini_model_fallback", "gemini-3.5-flash-lite")
        return GeminiSession(self, model, thinking, system, tools, history, fallback)

    def complete_json(self, system: str, prompt: str, complexity: str = "simple") -> str:
        model, thinking = self.model_for(complexity)
        s = GeminiSession(self, model, thinking, system, [], None)
        s.json_mode = True
        return s.send(prompt).text
