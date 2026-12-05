"""Internet research tools: web search and page reading. Output is always marked untrusted."""
from __future__ import annotations

import logging
import re
import time

import httpx

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import check_public_url, detect_injection, wrap_untrusted

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JARVIS/0.1"
MAX_CHARS = 15_000
MAX_REDIRECTS = 5
log = logging.getLogger(__name__)
TAVILY_URL = "https://api.tavily.com/search"


def search_engine(hub=None) -> str:
    """'tavily' or 'duckduckgo': Tavily when chosen (or auto) and usable, else the keyless DuckDuckGo."""
    from jarvis.integrations.providers import get_hub

    hub = hub or get_hub()
    if hub is None:
        return "duckduckgo"
    want = hub.settings.get("search.engine", "auto")
    if want in ("auto", "tavily") and hub.gate("tavily")[0]:
        return "tavily"
    return "duckduckgo"


def search(query: str, max_results: int = 8, hub=None) -> list[dict]:
    """Web search: Tavily if configured and usable, otherwise (or if it fails) DuckDuckGo, which is free."""
    from jarvis.integrations.providers import get_hub

    hub = hub or get_hub()
    if search_engine(hub) == "tavily":
        try:
            return tavily_search(query, max_results, hub)
        except Exception as e:  # noqa: BLE001  (falling back to a free engine is always allowed)
            log.warning("Tavily search failed (%s); using DuckDuckGo", e)
    t0 = time.time()
    try:
        rows = ddg_search(query, max_results)
    except Exception as e:
        if hub is not None:
            hub.record("duckduckgo", "search", ok=False, error_kind="network", error=str(e)[:200],
                       latency_ms=int((time.time() - t0) * 1000))
        raise
    if hub is not None:
        hub.record("duckduckgo", "search", ok=True, units=1, unit_name="searches",
                   latency_ms=int((time.time() - t0) * 1000))
    return rows


def tavily_search(query: str, max_results: int, hub) -> list[dict]:
    from jarvis.security.credentials import get as get_key, redact

    key = get_key("TAVILY_API_KEY")
    if not key:
        raise RuntimeError("TAVILY_API_KEY is not set")
    t0 = time.time()
    timeout = float(hub.settings.get("providers.tavily.timeout_s", 0) or 30)
    try:
        r = httpx.post(TAVILY_URL, headers={"Authorization": f"Bearer {key}"}, timeout=timeout,
                       json={"query": query, "max_results": max(1, min(int(max_results), 20)),
                             "search_depth": "basic"})
    except httpx.HTTPError as e:
        hub.record("tavily", "search", ok=False, error_kind="timeout" if isinstance(e, httpx.TimeoutException)
                   else "network", error=type(e).__name__, latency_ms=int((time.time() - t0) * 1000))
        raise RuntimeError(f"Tavily unreachable ({type(e).__name__})") from e
    ms = int((time.time() - t0) * 1000)
    if r.status_code != 200:
        kind = {401: "auth", 403: "auth", 429: "rate_limit", 432: "credits", 433: "credits"}.get(
            r.status_code, "server" if r.status_code >= 500 else "bad_request")
        msg = redact(r.text[:200])
        hub.record("tavily", "search", ok=False, error_kind=kind, error=f"HTTP {r.status_code}: {msg}", latency_ms=ms)
        raise RuntimeError(f"Tavily HTTP {r.status_code}")
    rows = r.json().get("results") or []
    hub.record("tavily", "search", ok=True, units=1, unit_name="credits", latency_ms=ms)
    return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": (x.get("content") or "")[:500]}
            for x in rows if x.get("url")]


def ddg_search(query: str, max_results: int = 8) -> list[dict]:
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS  # type: ignore
    import time as _time

    # The metasearch backends answer "No results found" intermittently (rate limits); a short retry fixes most.
    last: Exception | None = None
    for attempt, backend in enumerate(("auto", "auto", "duckduckgo")):
        if attempt:
            _time.sleep(1.5 * attempt)
        try:
            with DDGS() as d:
                rows = d.text(query, max_results=max_results, backend=backend)
            if rows:
                return [{"title": r.get("title", ""), "url": r.get("href") or r.get("url", ""),
                         "snippet": r.get("body", "")} for r in rows]
        except Exception as e:  # noqa: BLE001 - retried, then re-raised
            last = e
    if last is not None:
        raise last
    return []


def html_to_text(html: str) -> tuple[str, str]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "").strip() if soup.title else ""
    for t in soup(["script", "style", "noscript", "svg", "nav", "footer", "header", "form", "iframe"]):
        t.decompose()
    main = soup.find("article") or soup.find("main") or soup.body or soup
    text = main.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return title, text


class RefusedURL(Exception):
    """The URL (or a redirect target) points at a local/private address or redirects too often."""


def safe_get(url: str, timeout: float = 20) -> httpx.Response:
    """GET a public URL. Redirects are followed by hand so every hop is checked (a public page may redirect
    to a router admin page or a cloud metadata address)."""
    why = check_public_url(url)
    if why:
        raise RefusedURL(f"Refused: {why}")
    with httpx.Client(follow_redirects=False, timeout=timeout, headers={"User-Agent": UA}) as c:
        r = c.get(url)
        for _ in range(MAX_REDIRECTS):
            if not r.is_redirect:
                return r
            nxt = str(r.url.join(r.headers.get("location", "")))
            why = check_public_url(nxt)
            if why:
                raise RefusedURL(f"Refused redirect to {nxt}: {why}")
            r = c.get(nxt)
        if r.is_redirect:
            raise RefusedURL("Too many redirects")
        return r


def register(reg: ToolRegistry) -> None:
    @tool(reg, "web_search", "Search the internet (Tavily when configured, else DuckDuckGo). Returns titles, URLs "
          "and snippets.",
          {"query": {"type": "string"}, "max_results": {"type": "integer"}}, ["query"])
    def web_search(ctx: ToolContext, query: str, max_results: int = 8) -> ToolResult:
        try:
            results = search(query, max(1, min(int(max_results), 20)))
        except Exception as e:
            return ToolResult(False, f"Search failed: {e}", recoverable=True)
        if not results:
            return ToolResult(True, "No results.")
        body = "\n\n".join(f"[{i}] {r['title']}\n{r['url']}\n{r['snippet']}" for i, r in enumerate(results, 1))
        hits = detect_injection(body)
        if hits:
            ctx.services.security.report_injection(f"search:{query}", hits, ctx.task_id)
        return ToolResult(True, wrap_untrusted(f"web_search:{query}", body), {"results": results})

    @tool(reg, "fetch_url", "Download a web page and return its readable text.",
          {"url": {"type": "string"}}, ["url"])
    def fetch_url(ctx: ToolContext, url: str) -> ToolResult:
        try:
            r = safe_get(url)
        except RefusedURL as e:
            return ToolResult(False, str(e), recoverable=False)
        except httpx.HTTPError as e:
            return ToolResult(False, f"Fetch failed: {e}", recoverable=True)
        ctype = r.headers.get("content-type", "")
        if r.status_code >= 400:
            return ToolResult(False, f"HTTP {r.status_code} for {url}", recoverable=r.status_code >= 500)
        if "html" in ctype:
            title, text = html_to_text(r.text[:3_000_000])
        elif "text" in ctype or "json" in ctype:
            title, text = url, r.text
        else:
            return ToolResult(False, f"Unsupported content type: {ctype}")
        trunc = len(text) > MAX_CHARS
        text = text[:MAX_CHARS] + ("\n...[truncated]" if trunc else "")
        hits = detect_injection(text)
        if hits:
            ctx.services.security.report_injection(url, hits, ctx.task_id)
        return ToolResult(True, wrap_untrusted(url, f"TITLE: {title}\n\n{text}"), {"url": str(r.url), "title": title})
