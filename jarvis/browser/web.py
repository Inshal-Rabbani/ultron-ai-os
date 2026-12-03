"""Internet research tools: web search and page reading. Output is always marked untrusted."""
from __future__ import annotations

import re

import httpx

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import check_public_url, detect_injection, wrap_untrusted

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JARVIS/0.1"
MAX_CHARS = 15_000
MAX_REDIRECTS = 5


def search(query: str, max_results: int = 8) -> list[dict]:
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
    @tool(reg, "web_search", "Search the internet (DuckDuckGo). Returns titles, URLs and snippets.",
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
            ctx.services.security.report_injection(f"search:{query}", hits)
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
            ctx.services.security.report_injection(url, hits)
        return ToolResult(True, wrap_untrusted(url, f"TITLE: {title}\n\n{text}"), {"url": str(r.url), "title": title})
