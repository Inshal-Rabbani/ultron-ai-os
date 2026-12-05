"""Local models through Ollama's /api/chat (native tool calling)."""
from __future__ import annotations

import base64
import logging
import time
import uuid
from typing import Any

import httpx

from jarvis.core.config import Settings
from jarvis.integrations.llm.base import ChatSession, LLMError, LLMProvider, ToolCall, ToolOutput, TurnResult

log = logging.getLogger(__name__)

NUM_CTX = 8192  # keep identical everywhere: a different num_ctx forces Ollama to reload the model
VISION_HINTS = ("llava", "vision", "-vl", "gemma3", "minicpm-v", "moondream")


class OllamaSession(ChatSession):
    def __init__(self, provider: "OllamaProvider", model: str, system: str, tools: list[dict[str, Any]],
                 history: list[dict[str, str]] | None):
        self.p, self.model = provider, model
        self.tools = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in tools]
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for h in history or []:
            if h["role"] in ("user", "assistant"):
                self.messages.append({"role": h["role"], "content": h["content"]})
        self._pending_names: dict[str, str] = {}
        self.json_mode = False

    def send(self, text: str, image_png: bytes | None = None) -> TurnResult:
        msg: dict[str, Any] = {"role": "user", "content": text}
        if image_png and self.p.is_vision(self.model):
            msg["images"] = [base64.b64encode(image_png).decode("ascii")]
        self.messages.append(msg)
        return self._call()

    def submit_tool_outputs(self, outputs: list[ToolOutput]) -> TurnResult:
        for o in outputs:
            self.messages.append({"role": "tool", "content": o.content, "tool_name": self._pending_names.get(o.call_id, "")})
        return self._call()

    def _call(self) -> TurnResult:
        body: dict[str, Any] = {"model": self.model, "messages": self.messages, "stream": False,
                                "options": {"num_ctx": NUM_CTX}, "keep_alive": "30m"}
        if self.tools:
            body["tools"] = self.tools
        if self.json_mode:
            body["format"] = "json"      # Ollama constrains the reply to valid JSON
        t0 = time.time()
        try:
            r = httpx.post(f"{self.p.host}/api/chat", json=body, timeout=self.p.timeout)
        except httpx.HTTPError as e:
            err = LLMError(f"Cannot reach Ollama at {self.p.host}: {e}", retryable=True,
                           kind="timeout" if isinstance(e, httpx.TimeoutException) else "network")
            self.p.record(self.model, False, t0, error=err)
            raise err from e
        if r.status_code != 200:
            err = LLMError(f"Ollama error {r.status_code}: {r.text[:300]}",
                           kind="server" if r.status_code >= 500 else "bad_request")
            self.p.record(self.model, False, t0, error=err)
            raise err
        data = r.json()
        self.p.record(self.model, True, t0, data.get("prompt_eval_count", 0) or 0, data.get("eval_count", 0) or 0)
        msg = data.get("message", {})
        self.messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            cid = tc.get("id") or uuid.uuid4().hex[:8]
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                import json
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            self._pending_names[cid] = fn.get("name", "")
            calls.append(ToolCall(cid, fn.get("name", ""), args))
        return TurnResult((msg.get("content") or "").strip(), calls, data.get("done_reason", ""), self.model,
                          data.get("prompt_eval_count", 0) or 0, data.get("eval_count", 0) or 0)


EMBED_HINTS = ("embed", "minilm", "bge-", "e5-", "gte-", "paraphrase-multilingual", "granite-embedding")


def is_embedding_model(name: str) -> bool:
    return any(h in name.lower() for h in EMBED_HINTS)


class OllamaProvider(LLMProvider):
    name = "ollama"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.host = settings.get("llm.ollama_host", "http://127.0.0.1:11434").rstrip("/")
        # local models can be slow on long tool-heavy prompts; allow more time than the cloud API
        self.timeout = max(300.0, float(settings.get("llm.request_timeout_s", 120)))
        self._models: list[str] = []
        self._checked = 0.0

    def list_models(self, refresh: bool = False) -> list[str]:
        if refresh or time.time() - self._checked > 30:
            try:
                r = httpx.get(f"{self.host}/api/tags", timeout=3)
                self._models = [m["name"] for m in r.json().get("models", [])]
            except Exception:
                self._models = []
            self._checked = time.time()
        return self._models

    def is_vision(self, model: str) -> bool:
        return any(h in model.lower() for h in VISION_HINTS)

    @property
    def supports_vision(self) -> bool:  # type: ignore[override]
        return self.is_vision(self.pick_model())

    def pick_model(self) -> str:
        wanted = self.settings.get("llm.ollama_model", "qwen2.5:7b-instruct")
        models = [m for m in self.list_models() if not is_embedding_model(m)]   # embedders can't chat
        if wanted in models or not models:
            return wanted
        base = wanted.split(":")[0]
        for m in models:
            if m.split(":")[0] == base:
                return m
        return models[0]

    def warm_up(self) -> None:
        """Load the model into VRAM ahead of the first request (cold load can take 10-60 s)."""
        try:
            httpx.post(f"{self.host}/api/generate", json={"model": self.pick_model(), "prompt": "", "keep_alive": "30m",
                                                          "options": {"num_ctx": NUM_CTX}}, timeout=300)
        except Exception as e:
            log.info("Ollama warm-up failed: %s", e)

    def available(self) -> tuple[bool, str]:
        g = self.gate()
        if g is not None and not g[0]:
            return g
        try:
            httpx.get(f"{self.host}/api/version", timeout=5).raise_for_status()
        except Exception as e:
            log.info("Ollama check failed: %s: %s", type(e).__name__, e)
            return False, f"Ollama not running at {self.host}"
        models = [m for m in self.list_models(refresh=True) if not is_embedding_model(m)]
        if not models:
            return False, "Ollama running but no models installed (run: ollama pull qwen2.5:7b-instruct)"
        return True, f"{self.pick_model()} ({len(models)} model(s) installed)"

    def session(self, system, tools, complexity="complex", history=None) -> ChatSession:
        return OllamaSession(self, self.pick_model(), system, tools, history)

    def complete_json(self, system: str, prompt: str, complexity: str = "simple") -> str:
        s = OllamaSession(self, self.pick_model(), system, [], None)
        s.json_mode = True
        return s.send(prompt).text
