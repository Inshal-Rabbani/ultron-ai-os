"""Claude via the official Anthropic Python SDK (Messages API, manual tool loop).

A manual loop (rather than the SDK tool runner) is used because every tool call must pass
through JARVIS's own security gate, emergency stop and task-step recording, and because
the same loop drives local Ollama models.

Requires a separately purchased API key in .env (ANTHROPIC_API_KEY). A Claude Pro chat
subscription does not include API credits.
"""
from __future__ import annotations

import base64
import logging
from typing import Any

from jarvis.core.config import Settings, secret
from jarvis.integrations.llm.base import ChatSession, LLMError, LLMProvider, ToolCall, ToolOutput, TurnResult

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that accept the server-side refusal fallback parameter.
_FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}


class AnthropicSession(ChatSession):
    def __init__(self, provider: "AnthropicProvider", model: str, effort: str, system: str,
                 tools: list[dict[str, Any]], history: list[dict[str, str]] | None):
        self.p, self.model, self.effort, self.system, self.tools = provider, model, effort, system, tools
        self.messages: list[dict[str, Any]] = []
        for h in history or []:
            if h["role"] in ("user", "assistant") and h["content"].strip():
                if self.messages and self.messages[-1]["role"] == h["role"]:
                    self.messages[-1]["content"] += "\n" + h["content"]
                else:
                    self.messages.append({"role": h["role"], "content": h["content"]})
        if self.messages and self.messages[0]["role"] != "user":
            self.messages.pop(0)
        if self.messages and self.messages[-1]["role"] == "user":
            self.messages.pop()  # the new message will be the next user turn

    def send(self, text: str, image_png: bytes | None = None) -> TurnResult:
        content: list[dict[str, Any]] = []
        if image_png:
            content.append(_image_block(image_png))
        content.append({"type": "text", "text": text})
        self.messages.append({"role": "user", "content": content})
        return self._call()

    def submit_tool_outputs(self, outputs: list[ToolOutput]) -> TurnResult:
        blocks = []
        for o in outputs:
            body: list[dict[str, Any]] = [{"type": "text", "text": o.content or "(no output)"}]
            if o.image_png and self.p.supports_vision:
                body.insert(0, _image_block(o.image_png))
            blocks.append({"type": "tool_result", "tool_use_id": o.call_id, "content": body, "is_error": o.is_error})
        # All results of one assistant turn go back in a single user message.
        self.messages.append({"role": "user", "content": blocks})
        return self._call()

    def _call(self) -> TurnResult:
        import anthropic

        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=16000,
            system=self.system,
            messages=self.messages,
            output_config={"effort": self.effort},
        )
        if self.tools:
            kwargs["tools"] = self.tools
        client = self.p.client()
        use_fallback = self.p.fallbacks_enabled and self.model in _FALLBACK_MODELS
        try:
            while True:
                try:
                    if use_fallback:
                        resp = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
                    else:
                        resp = client.messages.create(**kwargs)
                    break
                except anthropic.BadRequestError as e:
                    if use_fallback and "fallback" in str(e).lower():
                        log.warning("Server-side fallbacks rejected; continuing without them")
                        self.p.fallbacks_enabled = use_fallback = False
                        continue
                    raise
        except anthropic.AuthenticationError as e:
            raise LLMError("Anthropic API key was rejected. Check ANTHROPIC_API_KEY in .env.") from e
        except anthropic.PermissionDeniedError as e:
            raise LLMError(f"Anthropic API permission denied: {e}") from e
        except anthropic.NotFoundError as e:
            raise LLMError(f"Model '{self.model}' not found for this API key.") from e
        except anthropic.RateLimitError as e:
            raise LLMError("Anthropic rate limit reached; try again shortly.", retryable=True) from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"Anthropic API error {e.status_code}: {e.message}", retryable=e.status_code >= 500) from e
        except anthropic.APIConnectionError as e:
            raise LLMError("Cannot reach the Anthropic API (network).", retryable=True) from e

        # Append the full content (thinking/fallback blocks included) unchanged.
        self.messages.append({"role": "assistant", "content": resp.content})
        text_parts, calls = [], []
        for block in resp.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                calls.append(ToolCall(block.id, block.name, dict(block.input or {})))
        text = "\n".join(t for t in text_parts if t).strip()
        if resp.stop_reason == "refusal":
            text = text or "I can't help with that request."
        elif resp.stop_reason == "max_tokens" and not calls:
            text += "\n\n[response truncated: output limit reached]"
        usage = getattr(resp, "usage", None)
        return TurnResult(text, calls, resp.stop_reason or "", getattr(resp, "model", self.model),
                          getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0)


def _image_block(png: bytes) -> dict[str, Any]:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": base64.b64encode(png).decode("ascii")}}


class AnthropicProvider(LLMProvider):
    name = "anthropic"
    supports_vision = True

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client = None
        self.fallbacks_enabled = bool(settings.get("llm.anthropic_server_fallbacks", True))

    def client(self):
        if self._client is None:
            import anthropic

            key = secret("ANTHROPIC_API_KEY")
            if not key:
                raise LLMError("ANTHROPIC_API_KEY is not set in .env")
            self._client = anthropic.Anthropic(api_key=key, timeout=float(self.settings.get("llm.request_timeout_s", 120)),
                                               max_retries=2)
        return self._client

    def available(self) -> tuple[bool, str]:
        if not secret("ANTHROPIC_API_KEY"):
            return False, "No ANTHROPIC_API_KEY in .env"
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False, "anthropic package not installed"
        return True, "API key configured"

    def model_for(self, complexity: str) -> tuple[str, str]:
        if complexity == "simple":
            return self.settings.get("llm.anthropic_model_simple", "claude-haiku-5-5"), "low"
        return self.settings.get("llm.anthropic_model_complex", "claude-opus-5-5"), self.settings.get("llm.anthropic_effort", "medium")

    def session(self, system, tools, complexity="complex", history=None) -> ChatSession:
        model, effort = self.model_for(complexity)
        return AnthropicSession(self, model, effort, system, tools, history)
