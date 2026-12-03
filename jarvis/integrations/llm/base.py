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
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class ChatSession(ABC):
    @abstractmethod
    def send(self, text: str, image_png: bytes | None = None) -> TurnResult: ...

    @abstractmethod
    def submit_tool_outputs(self, outputs: list[ToolOutput]) -> TurnResult: ...


class LLMProvider(ABC):
    name: str = "base"
    supports_vision: bool = False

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
