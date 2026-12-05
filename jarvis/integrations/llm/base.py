"""Provider-neutral LLM interface.

Each provider keeps its *native* message history inside a ChatSession, so provider
specific blocks (e.g. Claude thinking blocks) are passed back unchanged between turns.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class ToolOutput:
    call_id: str
    content: str
    is_error: bool = False
    image_png: bytes | None = None


@dataclass
class TurnResult:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


class LLMError(Exception):
    """kind: rate_limit | auth | credits | timeout | network | server | bad_request | error."""

    def __init__(self, message: str, retryable: bool = False, kind: str = "error", retry_after: float | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.kind = kind
        self.retry_after = retry_after


class ChatSession(ABC):
    @abstractmethod
    def send(self, text: str, image_png: bytes | None = None) -> TurnResult: ...

    @abstractmethod
    def submit_tool_outputs(self, outputs: list[ToolOutput]) -> TurnResult: ...


class LLMProvider(ABC):
    name: str = "base"
    supports_vision: bool = False
    hub: Any = None          # ProviderHub, attached by the router: usage log and cool-downs

    def record(self, model: str, ok: bool, t0: float, input_tokens: int = 0, output_tokens: int = 0,
               error: "LLMError | None" = None) -> None:
        """Usage and health bookkeeping for one request (never raises)."""
        if self.hub is None:
            return
        import time

        try:
            self.hub.record(self.name, "llm", ok=ok, model=model, input_tokens=input_tokens,
                            output_tokens=output_tokens, latency_ms=int((time.time() - t0) * 1000),
                            error_kind=error.kind if error else "", error=str(error) if error else "",
                            retry_after=error.retry_after if error else None)
        except Exception:  # noqa: BLE001
            pass

    def gate(self) -> tuple[bool, str] | None:
        """The hub's verdict (enabled, key, cool-down, limits), or None without a hub."""
        return self.hub.gate(self.name) if self.hub is not None else None

    @abstractmethod
    def available(self) -> tuple[bool, str]:
        """(is_usable, human readable detail)."""

    @abstractmethod
    def session(self, system: str, tools: list[dict[str, Any]], complexity: str = "complex",
                history: list[dict[str, str]] | None = None) -> ChatSession:
        """Start a conversation. tools use Anthropic-style schemas (name/description/input_schema)."""

    def complete(self, system: str, prompt: str, complexity: str = "simple") -> str:
        return self.session(system, [], complexity).send(prompt).text

    def complete_json(self, system: str, prompt: str, complexity: str = "simple") -> str:
        """Like complete(), for prompts that ask for one JSON object. Providers that can constrain the output to
        valid JSON override this; the caller still parses and validates the reply."""
        return self.complete(system, prompt, complexity)
