"""Chooses a provider/model per request based on configuration, availability and complexity."""
from __future__ import annotations

import logging
import re
import threading
import time

from jarvis.core import events
from jarvis.core.config import Settings
from jarvis.core.events import EventBus
from jarvis.integrations.llm.anthropic_provider import AnthropicProvider
from jarvis.integrations.llm.base import LLMProvider
from jarvis.integrations.llm.ollama_provider import OllamaProvider

log = logging.getLogger(__name__)

_COMPLEX = re.compile(
    r"\b(write|build|create|code|debug|fix|research|compare|analy[sz]e|plan|report|script|campaign|"
    r"strategy|refactor|explain why|step by step|organi[sz]e|automate|summari[sz]e)\b", re.I)


def estimate_complexity(text: str) -> str:
    if len(text) > 280 or _COMPLEX.search(text):
        return "complex"
    return "simple"


class ModelRouter:
    def __init__(self, settings: Settings, bus: EventBus):
        self.settings, self.bus = settings, bus
        self.providers: dict[str, LLMProvider] = {
            "anthropic": AnthropicProvider(settings),
            "ollama": OllamaProvider(settings),
        }
        self._status: dict[str, tuple[bool, str]] = {}
        self._lock = threading.Lock()
        self._last = 0.0

    def refresh(self) -> dict[str, tuple[bool, str]]:
        status = {name: p.available() for name, p in self.providers.items()}
        with self._lock:
            self._status, self._last = status, time.time()
        active = self.active_provider()
        self.bus.publish(events.PROVIDER_STATUS, provider=active.name if active else None,
                         status={k: {"ok": v[0], "detail": v[1]} for k, v in status.items()})
        return status

    def status(self) -> dict[str, tuple[bool, str]]:
        if time.time() - self._last > 60 or not self._status:
            self.refresh()
        return dict(self._status)

    def active_provider(self) -> LLMProvider | None:
        pref = self.settings.get("llm.provider", "auto")
        st = self._status or {n: p.available() for n, p in self.providers.items()}
        order = ["anthropic", "ollama"] if pref in ("auto", "anthropic") else ["ollama", "anthropic"]
        if pref in self.providers and st.get(pref, (False,))[0]:
            return self.providers[pref]
        if pref not in ("auto",) and pref in self.providers:
            # Preferred provider unavailable: fall back to the other one if it works.
            order = [pref] + [o for o in order if o != pref]
        for name in order:
            if st.get(name, (False,))[0]:
                return self.providers[name]
        return None

    def describe(self) -> str:
        p = self.active_provider()
        if not p:
            return "offline (no AI provider)"
        if isinstance(p, AnthropicProvider):
            return f"Claude ({p.model_for('complex')[0]} / {p.model_for('simple')[0]})"
        if isinstance(p, OllamaProvider):
            return f"Ollama ({p.pick_model()})"
        return p.name
