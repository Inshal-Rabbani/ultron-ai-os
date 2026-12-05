"""Provider registry (V2.12): every external service JARVIS can use, how it is billed, whether it is enabled, what it
has cost, whether it is cooling down after failures, and a connection test for each.

Rules:
* A provider is used only if it is enabled, its key is set (cloud ones) and it isn't cooling down or over a limit
  the user set (daily calls, monthly budget).
* Fallback never moves to a provider billed as "paid" unless the user allowed that (llm.allow_paid_fallback). Every
  switch is announced. A Claude Pro (or ChatGPT) subscription does not include API credits: an API key with no credits
  shows up as a failure with that explanation, not as a reason to try another paid provider.
* Keys are read through jarvis.security.credentials and only sent to their own provider; nothing here logs, returns
  or displays a key.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from jarvis.security import credentials

if TYPE_CHECKING:
    from jarvis.core.config import Settings
    from jarvis.memory.store import Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProviderInfo:
    name: str
    label: str
    kind: str          # llm | search | voice
    key: str | None    # credential name, None for local/keyless
    billing: str       # local | free | free_tier | paid
    note: str
    url: str = ""


PROVIDERS: dict[str, ProviderInfo] = {p.name: p for p in [
    ProviderInfo("anthropic", "Anthropic Claude", "llm", "ANTHROPIC_API_KEY", "paid",
                 "Primary reasoning when a key is set. Pay-as-you-go API credits; a Claude Pro subscription does "
                 "not include API credits.", "https://console.anthropic.com/settings/keys"),
    ProviderInfo("gemini", "Google Gemini", "llm", "GEMINI_API_KEY", "free_tier",
                 "General AI with images. Free tier with rate and daily limits; charges apply only if billing is "
                 "enabled on your Google project.", "https://aistudio.google.com/apikey"),
    ProviderInfo("openai", "OpenAI", "llm", "OPENAI_API_KEY", "paid",
                 "Alternative AI. Pay-as-you-go API credits, separate from a ChatGPT subscription.",
                 "https://platform.openai.com/api-keys"),
    ProviderInfo("groq", "Groq", "llm", "GROQ_API_KEY", "free_tier",
                 "Fast inference of open models. Free tier with rate limits.", "https://console.groq.com/keys"),
    ProviderInfo("ollama", "Ollama (local)", "llm", None, "local", "Local models on this PC. Free, private.",
                 "https://ollama.com"),
    ProviderInfo("tavily", "Tavily", "search", "TAVILY_API_KEY", "free_tier",
                 "Web search for research and agents. Monthly free credits; a basic search uses 1.",
                 "https://app.tavily.com"),
    ProviderInfo("duckduckgo", "DuckDuckGo", "search", None, "free",
                 "Keyless web search; used when Tavily is off, unset or failing.", ""),
    ProviderInfo("elevenlabs", "ElevenLabs", "voice", "ELEVENLABS_API_KEY", "free_tier",
                 "Natural voice. Free plan with a monthly character allowance; used only if you pick it as the "
                 "voice engine.", "https://elevenlabs.io/app/settings/api-keys"),
    ProviderInfo("piper", "Piper (local)", "voice", None, "local", "Neural voice on this PC. Free, offline.", ""),
]}

BILLING_LABEL = {"local": "Local · free", "free": "Free", "free_tier": "Free tier (limits)", "paid": "Paid"}
LLM_ORDER = ["anthropic", "gemini", "openai", "groq", "ollama"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, provider TEXT NOT NULL, kind TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '', ok INTEGER NOT NULL, error TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    units REAL NOT NULL DEFAULT 0, unit_name TEXT NOT NULL DEFAULT '', latency_ms INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL
);
CREATE INDEX IF NOT EXISTS idx_provider_usage ON provider_usage(provider, ts);
"""


def _day_start(now: float) -> float:
    return dt.datetime.combine(dt.date.fromtimestamp(now), dt.time()).timestamp()


def _month_start(now: float) -> float:
    return dt.datetime.combine(dt.date.fromtimestamp(now).replace(day=1), dt.time()).timestamp()


class UsageLog:
    """Every provider call: tokens or units (search credits, characters), latency, outcome and, where the user set a
    price, an estimated cost. No cost is invented: without a price it stays unknown."""

    def __init__(self, store: "Store", settings: "Settings"):
        self.store, self.settings = store, settings
        store.conn.executescript(SCHEMA)

    def price(self, provider: str, model: str) -> tuple[float, float] | None:
        if PROVIDERS.get(provider) and PROVIDERS[provider].billing == "local":
            return 0.0, 0.0
        prices = self.settings.get("usage.prices", {}) or {}
        p = prices.get(f"{provider}/{model}") or prices.get(provider)
        try:
            return (float(p[0]), float(p[1])) if p else None
        except (TypeError, ValueError, IndexError):
            return None

    def record(self, provider: str, kind: str, model: str = "", ok: bool = True, error: str = "",
               input_tokens: int = 0, output_tokens: int = 0, units: float = 0, unit_name: str = "",
               latency_ms: int = 0) -> None:
        cost = None
        pr = self.price(provider, model)
        if pr is not None and kind == "llm":
            cost = (input_tokens * pr[0] + output_tokens * pr[1]) / 1_000_000
        elif pr is not None and units:
            cost = units * pr[0]
        try:
            self.store.execute(
                "INSERT INTO provider_usage(ts, provider, kind, model, ok, error, input_tokens, output_tokens, units, "
                "unit_name, latency_ms, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), provider, kind, model, int(ok), credentials.redact(error)[:300], int(input_tokens or 0),
                 int(output_tokens or 0), float(units or 0), unit_name, int(latency_ms or 0), cost))
        except Exception:  # noqa: BLE001  (monitoring must never break a request)
            log.exception("usage record failed")

    def summary(self, since: float) -> dict[str, dict[str, Any]]:
        rows = self.store.query(
            "SELECT provider, COUNT(*) AS calls, SUM(1-ok) AS errors, SUM(input_tokens) AS tin, "
            "SUM(output_tokens) AS tout, SUM(units) AS units, MAX(unit_name) AS unit_name, "
            "SUM(cost_usd) AS cost, SUM(CASE WHEN cost_usd IS NULL AND kind!='test' THEN 1 ELSE 0 END) AS unpriced, "
            "AVG(latency_ms) AS latency FROM provider_usage WHERE ts>=? GROUP BY provider", (since,))
        return {r["provider"]: dict(r) for r in rows}

    def calls_since(self, provider: str, since: float, kinds: tuple[str, ...] = ("llm", "search", "voice")) -> int:
        q = ",".join("?" * len(kinds))
        return self.store.query(f"SELECT COUNT(*) AS n FROM provider_usage WHERE provider=? AND ts>=? AND kind IN ({q})",
                                (provider, since, *kinds))[0]["n"]

    def cost_since(self, provider: str, since: float) -> float:
        return self.store.query("SELECT COALESCE(SUM(cost_usd), 0) AS c FROM provider_usage WHERE provider=? AND ts>=?",
                                (provider, since))[0]["c"]


class Health:
    """Cool-down after failures (a simple circuit breaker): a rate limit waits for the provider's Retry-After (or a
    minute), 3 failures in a row pause the provider for 5 minutes, a rejected key or missing credits for an hour."""

    def __init__(self):
        self._lock = threading.Lock()
        self.state: dict[str, dict[str, Any]] = {}

    def blocked(self, name: str, now: float | None = None) -> str:
        now = now or time.time()
        with self._lock:
            st = self.state.get(name)
            if st and st.get("until", 0) > now:
                left = int(st["until"] - now)
                return f"{st['reason']} (paused for {left // 60} min {left % 60} s)" if left >= 60 else \
                    f"{st['reason']} (paused for {left} s)"
        return ""

    def failure(self, name: str, kind: str, reason: str, retry_after: float | None = None) -> None:
        now = time.time()
        with self._lock:
            st = self.state.setdefault(name, {"fails": 0, "until": 0.0, "reason": ""})
            st["fails"] += 1
            pause = 0.0
            if kind in ("auth", "credits"):
                pause = 3600
            elif kind == "rate_limit":
                pause = min(max(retry_after or 60, 5), 3600)
            elif st["fails"] >= 3:
                pause = 300
            if pause:
                st["until"], st["reason"] = now + pause, reason[:160]

    def success(self, name: str) -> None:
        with self._lock:
            self.state.pop(name, None)

    def reset(self, name: str) -> None:
        self.success(name)


class ProviderHub:
    """Settings, usage, health and connection tests for all providers. One per running JARVIS."""

    def __init__(self, settings: "Settings", store: "Store | None" = None):
        self.settings = settings
        self.usage = UsageLog(store, settings) if store is not None else None
        self.health = Health()
        self.last_test: dict[str, tuple[bool, str, float]] = {}
        global _HUB
        _HUB = self

    # -- configuration ---------------------------------------------------------------------------
    def enabled(self, name: str) -> bool:
        return bool(self.settings.get(f"providers.{name}.enabled", True))

    def key_set(self, name: str) -> bool:
        info = PROVIDERS[name]
        return info.key is None or credentials.has(info.key)

    def gate(self, name: str) -> tuple[bool, str]:
        """Whether the provider may be used now, and why not."""
        info = PROVIDERS[name]
        if not self.enabled(name):
            return False, "turned off"
        if info.key and not credentials.has(info.key):
            return False, f"no {info.key} (add it on the Providers page)"
        why = self.health.blocked(name)
        if why:
            return False, why
        if self.usage is not None:
            now = time.time()
            limit = int(self.settings.get(f"providers.{name}.daily_limit", 0) or 0)
            if limit and self.usage.calls_since(name, _day_start(now)) >= limit:
                return False, f"daily limit of {limit} call(s) reached (your setting)"
            budget = float(self.settings.get(f"providers.{name}.monthly_budget_usd", 0) or 0)
            if budget and self.usage.cost_since(name, _month_start(now)) >= budget:
                return False, f"monthly budget of ${budget:.2f} reached (your setting)"
        return True, "ready"

    def is_paid(self, name: str) -> bool:
        return PROVIDERS[name].billing == "paid"

    def llm_order(self) -> list[str]:
        order = [n for n in (self.settings.get("llm.order") or LLM_ORDER) if n in PROVIDERS and
                 PROVIDERS[n].kind == "llm"]
        return order + [n for n in LLM_ORDER if n not in order]

    # -- recording -------------------------------------------------------------------------------
    def record(self, provider: str, kind: str, ok: bool = True, error_kind: str = "", error: str = "",
               retry_after: float | None = None, **kw) -> None:
        if self.usage is not None:
            self.usage.record(provider, kind, ok=ok, error=error, **kw)
        if ok:
            self.health.success(provider)
        elif error_kind != "bad_request":     # a malformed request is our problem, not the provider's health
            self.health.failure(provider, error_kind or "error", error or "failed", retry_after)

    # -- connection tests -----------------------------------------------------------------------
    def test(self, name: str) -> tuple[bool, str]:
        """Check a provider with a free request (no generation, no search credit, no characters). The key goes
        only to that provider; the detail never contains it."""
        info = PROVIDERS[name]
        t0 = time.time()
        if not self.enabled(name):
            res = (False, "turned off")
        elif info.key and not credentials.has(info.key):
            res = (False, f"no {info.key} set")
        else:
            try:
                res = _TESTS[name](self)
            except httpx.TimeoutException:
                res = (False, "timed out")
            except httpx.HTTPError as e:
                res = (False, f"network error: {type(e).__name__}")
            except Exception as e:  # noqa: BLE001
                res = (False, f"{type(e).__name__}: {credentials.redact(str(e))[:200]}")
        res = (res[0], credentials.redact(res[1]))
        if self.usage is not None and info.key:
            self.usage.record(name, "test", ok=res[0], error="" if res[0] else res[1],
                              latency_ms=int((time.time() - t0) * 1000))
        if res[0]:
            self.health.success(name)
        self.last_test[name] = (res[0], res[1], time.time())
        return res

    def test_all(self) -> dict[str, tuple[bool, str]]:
        return {n: self.test(n) for n in PROVIDERS}

    # -- display ---------------------------------------------------------------------------------
    def rows(self, now: float | None = None) -> list[dict[str, Any]]:
        now = now or time.time()
        today = self.usage.summary(_day_start(now)) if self.usage else {}
        month = self.usage.summary(_month_start(now)) if self.usage else {}
        out = []
        for n, info in PROVIDERS.items():
            ok, why = self.gate(n)
            lt = self.last_test.get(n)
            out.append({"name": n, "label": info.label, "kind": info.kind, "billing": info.billing,
                        "billing_label": BILLING_LABEL[info.billing], "note": info.note, "url": info.url,
                        "key_name": info.key or "",
                        "key": "not needed" if info.key is None else (credentials.source(info.key) or "not set"),
                        "enabled": self.enabled(n), "usable": ok, "status": why,
                        "last_test": lt, "today": today.get(n, {}), "month": month.get(n, {})})
        return out

    def report(self, now: float | None = None) -> str:
        lines = []
        for r in self.rows(now):
            m = r["month"]
            use = ""
            if m.get("calls"):
                bits = [f"{m['calls']} call(s)"]
                if m.get("tin") or m.get("tout"):
                    bits.append(f"{(m['tin'] or 0) + (m['tout'] or 0):,} tokens")
                if m.get("units"):
                    bits.append(f"{m['units']:,.0f} {m['unit_name']}")
                if m.get("cost") is not None:
                    bits.append(f"~${m['cost']:.4f}")
                elif r["billing"] in ("paid", "free_tier"):
                    bits.append("cost not tracked (no price set)")
                use = " · this month: " + ", ".join(bits)
            lt = r["last_test"]
            state = "ready" if r["usable"] else r["status"]
            if r["usable"] and lt and not lt[0]:                # configured, but the last connection test failed
                state = f"last test failed: {lt[1]}"
            lines.append(f"{r['label']} [{r['billing_label']}] {'ON' if r['enabled'] else 'OFF'}, key: {r['key']}, "
                         f"{state}{use}")
        return "\n".join(lines)


_HUB: ProviderHub | None = None


def get_hub() -> ProviderHub | None:
    return _HUB


# -- connection tests (free endpoints only) ----------------------------------------------------------------
def _timeout(hub: ProviderHub, name: str) -> float:
    return float(hub.settings.get(f"providers.{name}.timeout_s", 20) or 20)


def _models_check(hub, name, url, headers, wanted: list[str], pick) -> tuple[bool, str]:
    r = httpx.get(url, headers=headers, timeout=_timeout(hub, name))
    if r.status_code in (401, 403):
        return False, f"key rejected ({r.status_code})"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}: {credentials.redact(r.text[:160])}"
    models = pick(r.json())
    missing = [m for m in wanted if m and m not in models]
    return True, f"key accepted, {len(models)} model(s)" + (f"; configured model(s) not offered: {', '.join(missing)}"
                                                         if missing else "")


def _t_anthropic(hub):
    key = credentials.get("ANTHROPIC_API_KEY")
    ok, detail = _models_check(hub, "anthropic", "https://api.anthropic.com/v1/models?limit=100",
                               {"x-api-key": key, "anthropic-version": "2023-06-01"},
                               [hub.settings.get("llm.anthropic_model_complex", ""),
                                hub.settings.get("llm.anthropic_model_simple", "")],
                               lambda j: [m["id"] for m in j.get("data", [])])
    return ok, detail + ("; note: listing models is free, but replies need API credits (not included in Claude Pro)"
                         if ok else "")


def _t_gemini(hub):
    return _models_check(hub, "gemini", "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                         {"x-goog-api-key": credentials.get("GEMINI_API_KEY")},
                         [hub.settings.get("llm.gemini_model_complex", ""), hub.settings.get("llm.gemini_model_simple", "")],
                         lambda j: [m["name"].split("/", 1)[-1] for m in j.get("models", [])])


def _t_openai(hub):
    return _models_check(hub, "openai", "https://api.openai.com/v1/models",
                         {"Authorization": f"Bearer {credentials.get('OPENAI_API_KEY')}"},
                         [hub.settings.get("llm.openai_model_complex", ""), hub.settings.get("llm.openai_model_simple", "")],
                         lambda j: [m["id"] for m in j.get("data", [])])


def _t_groq(hub):
    return _models_check(hub, "groq", "https://api.groq.com/openai/v1/models",
                         {"Authorization": f"Bearer {credentials.get('GROQ_API_KEY')}"},
                         [hub.settings.get("llm.groq_model_complex", ""), hub.settings.get("llm.groq_model_simple", "")],
                         lambda j: [m["id"] for m in j.get("data", [])])


def _t_ollama(hub):
    from jarvis.integrations.llm.ollama_provider import OllamaProvider

    return OllamaProvider(hub.settings).available()


def _t_tavily(hub):
    r = httpx.get("https://api.tavily.com/usage", headers={"Authorization": f"Bearer {credentials.get('TAVILY_API_KEY')}"},
                  timeout=_timeout(hub, "tavily"))
    if r.status_code in (401, 403):
        return False, f"key rejected ({r.status_code})"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    acct = r.json().get("account") or {}
    used, limit = acct.get("plan_usage"), acct.get("plan_limit")
    return True, f"key accepted; plan {acct.get('current_plan', '?')}: {used} of {limit} credits used"


def _t_duckduckgo(hub):
    from jarvis.browser.web import ddg_search

    rows = ddg_search("weather", 1)
    return (True, "search answered") if rows else (False, "no results (rate limited?)")


def _t_elevenlabs(hub):
    r = httpx.get("https://api.elevenlabs.io/v1/user/subscription",
                  headers={"xi-api-key": credentials.get("ELEVENLABS_API_KEY")}, timeout=_timeout(hub, "elevenlabs"))
    if r.status_code == 401 and "missing_permissions" in r.text:
        return True, "key accepted (it has no permission to read the subscription)"
    if r.status_code in (401, 403):
        return False, f"key rejected ({r.status_code})"
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}"
    j = r.json()
    return True, (f"key accepted; plan {j.get('tier', '?')}: {j.get('character_count', 0):,} of "
                  f"{j.get('character_limit', 0):,} characters used this period")


def _t_piper(hub):
    from jarvis.voice.tts import piper_voice_path

    name = hub.settings.get("voice.piper_voice", "en_GB-alan-medium")
    return (True, f"voice {name} installed") if piper_voice_path(name) else (False, f"voice model {name} missing")


_TESTS = {"anthropic": _t_anthropic, "gemini": _t_gemini, "openai": _t_openai, "groq": _t_groq, "ollama": _t_ollama,
          "tavily": _t_tavily, "duckduckgo": _t_duckduckgo, "elevenlabs": _t_elevenlabs, "piper": _t_piper}


# -- agent / command tools (read-only: nothing here sets, shows or removes a key) -------------------------
def register(reg) -> None:
    from jarvis.core.tools import Risk, ToolContext, ToolResult, tool

    @tool(reg, "provider_status", "Which AI, search and voice providers are configured, enabled and usable, how they are "
          "billed, and their usage this month. Never shows keys.", risk=Risk.READ)
    def provider_status(ctx: ToolContext) -> ToolResult:
        hub = ctx.services.extras.get("provider_hub")
        if hub is None:
            return ToolResult(False, "Provider registry not available")
        router = ctx.services.router
        head = f"AI in use: {router.describe()}."
        held = router.skipped_paid() if hasattr(router, "skipped_paid") else []
        if held:
            head += f" Paid providers held back because paid fallback is off: {', '.join(held)}."
        from jarvis.browser.web import search_engine

        head += f" Web search: {search_engine(hub)}."
        return ToolResult(True, head + "\n" + hub.report(), {"providers": [r["name"] for r in hub.rows()]}, True,
                          "read from the provider registry")

    @tool(reg, "test_providers", "Test the connection to every provider (or one) with free requests: no generation, "
          "no search credit, no voice characters. Never shows keys.",
          {"provider": {"type": "string", "enum": list(PROVIDERS)}}, risk=Risk.READ)
    def test_providers(ctx: ToolContext, provider: str | None = None) -> ToolResult:
        hub = ctx.services.extras.get("provider_hub")
        if hub is None:
            return ToolResult(False, "Provider registry not available")
        names = [provider] if provider in PROVIDERS else list(PROVIDERS)
        res = {n: hub.test(n) for n in names}
        ctx.services.router.refresh()
        text = "\n".join(f"{PROVIDERS[n].label}: {'OK' if ok else 'FAILED'} – {d}" for n, (ok, d) in res.items())
        return ToolResult(True, text, {n: ok for n, (ok, _) in res.items()}, True, "tested just now")
