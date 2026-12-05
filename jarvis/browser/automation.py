"""Browser automation with Playwright, driving the installed Microsoft Edge (no extra download).

Playwright's sync API is bound to the thread that created it, so all browser work runs on
one dedicated worker thread fed through a queue. JARVIS uses its own browser profile in
data/browser_profile - never the user's main profile, cookies or saved passwords.
"""
from __future__ import annotations

import logging
import queue
import threading
from concurrent.futures import Future
from typing import Any, Callable

from jarvis.core.config import DATA_DIR, SCREENSHOT_DIR
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import check_public_url, detect_injection, wrap_untrusted
from jarvis.security.permissions import Risk

log = logging.getLogger(__name__)


class BrowserController:
    def __init__(self) -> None:
        self._q: "queue.Queue[tuple[Callable, Future] | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ctx = None
        self._page = None
        self._pw = None

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker, name="browser", daemon=True)
            self._thread.start()

    def _worker(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                break
            fn, fut = item
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn())
                except BaseException as e:  # noqa: BLE001 - forwarded to caller
                    fut.set_exception(e)
        self._close_inner()

    def call(self, fn: Callable[[], Any], timeout: float = 60) -> Any:
        self._ensure_thread()
        fut: Future = Future()
        self._q.put((fn, fut))
        return fut.result(timeout=timeout)

    def page(self):
        """Must be called on the browser thread."""
        if self._page is None or self._page.is_closed():
            if self._pw is None:
                from playwright.sync_api import sync_playwright

                self._pw = sync_playwright().start()
            if self._ctx is None:
                profile = DATA_DIR / "browser_profile"
                profile.mkdir(parents=True, exist_ok=True)
                try:
                    self._ctx = self._pw.chromium.launch_persistent_context(str(profile), channel="msedge", headless=False,
                                                                           viewport={"width": 1280, "height": 860})
                except Exception:
                    log.info("Edge channel unavailable; trying bundled Chromium")
                    self._ctx = self._pw.chromium.launch_persistent_context(str(profile), headless=False)
                self._ctx.route("**/*", _navigation_guard)
            self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        return self._page

    def _close_inner(self) -> None:
        try:
            if self._ctx:
                self._ctx.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._ctx = self._page = self._pw = None

    def close(self) -> None:
        if self._thread and self._thread.is_alive():
            self._q.put(None)


def _navigation_guard(route) -> None:
    """Block page navigations (including redirects and link clicks) to local/private network
    addresses. Sub-resources are not checked: they can't be read back by the agent."""
    req = route.request
    if req.is_navigation_request():
        why = check_public_url(req.url) if req.url.startswith(("http:", "https:")) else (
            None if req.url.startswith(("about:", "data:", "blob:")) else "only http(s) pages are opened")
        if why:
            log.warning("Blocked browser navigation to %s: %s", req.url, why)
            route.abort("blockedbyclient")
            return
    route.continue_()


BROWSER = BrowserController()


def _page_text(page, limit: int = 12_000) -> str:
    text = page.inner_text("body", timeout=10_000)
    return text[:limit] + ("\n...[truncated]" if len(text) > limit else "")


def register(reg: ToolRegistry) -> None:
    @tool(reg, "browser_open", "Open a URL in JARVIS's automated Edge window and return the page title and text.",
          {"url": {"type": "string"}}, ["url"], risk=Risk.WRITE)
    def browser_open(ctx: ToolContext, url: str) -> ToolResult:
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        why = check_public_url(url)
        if why:
            return ToolResult(False, f"Refused: {why}")

        def go():
            p = BROWSER.page()
            p.goto(url, wait_until="domcontentloaded", timeout=30_000)
            p.bring_to_front()
            return p.url, p.title(), _page_text(p)

        final, title, text = BROWSER.call(go)
        hits = detect_injection(text)
        if hits:
            ctx.services.security.report_injection(final, hits, ctx.task_id)
        return ToolResult(True, wrap_untrusted(final, f"TITLE: {title}\nURL: {final}\n\n{text}"), {"url": final},
                          bool(title or text), f"page loaded: {final}")

    @tool(reg, "browser_read", "Read the text of the current page in the automated browser.")
    def browser_read(ctx: ToolContext) -> ToolResult:
        url, title, text = BROWSER.call(lambda: (BROWSER.page().url, BROWSER.page().title(), _page_text(BROWSER.page())))
        return ToolResult(True, wrap_untrusted(url, f"TITLE: {title}\nURL: {url}\n\n{text}"))

    @tool(reg, "browser_click", "Click a link/button in the automated browser by its visible text (or a CSS selector).",
          {"target": {"type": "string"}}, ["target"], risk=Risk.INPUT, summary=lambda a: f"Browser click '{a.get('target')}'")
    def browser_click(ctx: ToolContext, target: str) -> ToolResult:
        def click():
            p = BROWSER.page()
            before = p.url
            loc = p.get_by_text(target, exact=False).first
            if loc.count() == 0:
                loc = p.locator(target).first
            loc.click(timeout=10_000)
            p.wait_for_load_state("domcontentloaded", timeout=15_000)
            return before, p.url, p.title()

        before, after, title = BROWSER.call(click)
        return ToolResult(True, f"Clicked '{target}'. Now at: {title} ({after})", {"url": after}, True,
                          "navigated" if after != before else "click performed (same URL)")

    @tool(reg, "browser_fill", "Type into a form field (CSS selector or label) in the automated browser. Never for passwords or payment data.",
          {"field": {"type": "string"}, "text": {"type": "string"}, "submit": {"type": "boolean"}},
          ["field", "text"], risk=lambda a: Risk.EXTERNAL if a.get("submit") else Risk.INPUT,
          summary=lambda a: f"Fill '{a.get('field')}'" + (" and SUBMIT" if a.get("submit") else ""))
    def browser_fill(ctx: ToolContext, field: str, text: str, submit: bool = False) -> ToolResult:
        def fill():
            p = BROWSER.page()
            loc = p.get_by_label(field).first
            if loc.count() == 0:
                loc = p.locator(field).first
            itype = (loc.get_attribute("type") or "").lower()
            auto = (loc.get_attribute("autocomplete") or "").lower()
            if itype == "password" or "cc-" in auto or "password" in auto:
                raise PermissionError("Refused: JARVIS never enters passwords or payment details. Please type them yourself.")
            loc.fill(text, timeout=10_000)
            value = loc.input_value()
            if submit:
                loc.press("Enter")
            return value

        value = BROWSER.call(fill)
        ok = value == text
        return ToolResult(True, f"Filled '{field}'" + (" and submitted" if submit else ""), {}, ok,
                          "field value matches" if ok else "field value differs after typing")

    @tool(reg, "browser_screenshot", "Screenshot the automated browser page.")
    def browser_screenshot(ctx: ToolContext) -> ToolResult:
        import time

        path = SCREENSHOT_DIR / f"browser_{time.strftime('%Y%m%d_%H%M%S')}.png"
        png = BROWSER.call(lambda: BROWSER.page().screenshot(path=str(path)))
        return ToolResult(True, f"Saved {path}", {"path": str(path)}, path.exists(), "file written", image_png=png)
