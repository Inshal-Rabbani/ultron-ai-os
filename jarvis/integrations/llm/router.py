"""Chooses the AI provider: the user's order, only enabled providers with a key, never a paid one by surprise.

* The *preferred* provider is the first one in `llm.order` (or `llm.provider` if set) that is enabled and has its
  key, whatever its billing: putting it first is the user's choice.
* If it can't be used right now (cooling down after failures, over a limit, offline), the next usable provider in
  the order is used, but a provider billed as "paid" only when `llm.allow_paid_fallback` is on.
* fallbacks() gives the same list for the orchestrator's mid-task failover, which announces every switch.
"""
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
from jarvis.integrations.llm.gemini_provider import GeminiProvider
from jarvis.integrations.llm.ollama_provider import OllamaProvider
from jarvis.integrations.llm.openai_compat import GroqProvider, OpenAICompatProvider

log = logging.getLogger(__name__)

_COMPLEX = re.compile(
    r"\b(write|build|create|code|debug|fix|research|compare|analy[sz]e|plan|report|script|campaign|"
    r"strategy|refactor|explain why|step by step|organi[sz]e|automate|summari[sz]e)\b", re.I)

PAID = {"anthropic", "openai"}       # fallback for hubs that don't know (tests); the registry is authoritative
DEFAULT_ORDER = ["anthropic", "gemini", "openai", "groq", "ollama"]


def estimate_complexity(text: str) -> str:
    if len(text) > 280 or _COMPLEX.search(text):
        return "complex"
    return "simple"


class ModelRouter:
    def __init__(self, settings: Settings, bus: EventBus, hub=None):
        self.settings, self.bus, self.hub = settings, bus, hub
        self.providers: dict[str, LLMProvider] = {
            "anthropic": AnthropicProvider(settings),
            "gemini": GeminiProvider(settings),
            "openai": OpenAICompatProvider(settings),
            "groq": GroqProvider(settings),
            "ollama": OllamaProvider(settings),
        }
        for p in self.providers.values():
            p.hub = hub
        self._status: dict[str, tuple[bool, str]] = {}
        self._lock = threading.Lock()
        self._last = 0.0

    # -- status ------------------------------------------------------------------------------------
    def refresh(self) -> dict[str, tuple[bool, str]]:
        status = {}
        for name, p in self.providers.items():
            try:
                status[name] = p.available()
            except Exception as e:  # noqa: BLE001
                status[name] = (False, f"check failed: {type(e).__name__}")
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

    # -- selection ---------------------------------------------------------------------------------
    def order(self) -> list[str]:
        order = self.hub.llm_order() if self.hub is not None else \
            [n for n in (self.settings.get("llm.order") or DEFAULT_ORDER) if n in self.providers]
        order += [n for n in self.providers if n not in order]
        pref = self.settings.get("llm.provider", "auto")
        if pref in self.providers:
            order = [pref] + [n for n in order if n != pref]
        return order

    def _paid(self, name: str) -> bool:
        return self.hub.is_paid(name) if self.hub is not None else name in PAID

    def _configured(self, name: str) -> bool:
        """Enabled and has its key (ignoring temporary trouble): the user meant it to be used."""
        if self.hub is None:
            return True
        from jarvis.integrations.providers import PROVIDERS

        return self.hub.enabled(name) and (name not in PROVIDERS or self.hub.key_set(name))

    def _usable(self, name: str, st: dict[str, tuple[bool, str]]) -> bool:
        if not st.get(name, (False,))[0]:
            return False
        if self.hub is not None and not self.hub.gate(name)[0]:   # live: cool-downs and limits change quickly
            return False
        return True

    def preferred(self) -> str | None:
        return next((n for n in self.order() if self._configured(n)), None)

    def candidates(self) -> list[str]:
        """Usable providers in order: the preferred one (paid or not), then non-paid ones, plus paid ones only if
        the user allowed paid fallback."""
        st = self._status or {n: p.available() for n, p in self.providers.items()}
        pref = self.preferred()
        allow_paid = bool(self.settings.get("llm.allow_paid_fallback", False))
        out = []
        for name in self.order():
            if not self._usable(name, st):
                continue
            if name != pref and self._paid(name) and not allow_paid:
                continue
            out.append(name)
        # 2.19: Gemini's main model is over its free quota (only its light model is left): a strong free backup
        # (Groq's gpt-oss-120b) answers better and faster than the light model
        if len(out) > 1 and out[0] == "gemini" and "groq" in out and self.settings.get("llm.prefer_strong_backup", True):
            g = self.providers.get("gemini")
            if g is not None and getattr(g, "primary_cooling", lambda: 0)() > 0:
                out.remove("groq")
                out.insert(0, "groq")
        return out

    def complex_provider(self) -> LLMProvider | None:
        """The user's choice for hard jobs (llm.complex_provider, e.g. OpenAI), when it is turned on, has its key and
        is under its limits (a monthly budget that is used up makes it unusable until next month)."""
        name = self.settings.get("llm.complex_provider", "") or ""
        if name not in self.providers or not self._configured(name):
            return None
        st = self._status or {n: p.available() for n, p in self.providers.items()}
        return self.providers[name] if self._usable(name, st) else None

    def active_provider(self, complexity: str = "simple") -> LLMProvider | None:
        if complexity == "complex":
            p = self.complex_provider()
            if p is not None:
                return p
        c = self.candidates()
        return self.providers[c[0]] if c else None

    def fallbacks(self, current: LLMProvider | None) -> list[LLMProvider]:
        """Where a failed request may continue (same rules; never the provider that just failed)."""
        self.refresh()
        return [self.providers[n] for n in self.candidates() if self.providers[n] is not current]

    def skipped_paid(self) -> list[str]:
        """Paid providers that are usable but held back because paid fallback is off (for the UI's explanation)."""
        st = self._status or {}
        pref = self.preferred()
        if self.settings.get("llm.allow_paid_fallback", False):
            return []
        return [n for n in self.order() if n != pref and self._paid(n) and self._usable(n, st)]

    def describe(self) -> str:
        base = self._describe(self.active_provider())
        hard = self.complex_provider()
        if hard is not None and hard is not self.active_provider():
            return f"{base} · hard jobs: {self._describe(hard)}"
        return base

    def _describe(self, p) -> str:
        if not p:
            return "offline (no AI provider)"
        if isinstance(p, AnthropicProvider):
            return f"Claude ({p.model_for('complex')[0]} / {p.model_for('simple')[0]})"
        if isinstance(p, GeminiProvider):
            return f"Gemini ({p.model_for('complex')[0]})"
        if isinstance(p, OpenAICompatProvider):     # OpenAI and Groq
            return f"{p.label} ({p.model_for('complex')})"
        if isinstance(p, OllamaProvider):
            return f"Ollama ({p.pick_model()})"
        return p.name
