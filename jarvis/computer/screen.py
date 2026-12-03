"""Screenshots and Windows UI Automation (structured control access before coordinates)."""
from __future__ import annotations

import io
import time

from jarvis.core.config import SCREENSHOT_DIR
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.computer.windows import find_window, focus, foreground_title
from jarvis.security.guard import detect_injection, wrap_untrusted
from jarvis.security.permissions import Risk

MAX_SIDE = 1568  # keeps screenshots within vision-model size limits


def capture(region: dict | None = None) -> tuple[bytes, tuple[int, int]]:
    import mss
    from PIL import Image

    with mss.mss() as sct:
        mon = region or sct.monitors[1]
        shot = sct.grab(mon)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue(), img.size


def _uia_window(title: str):
    from pywinauto import Desktop

    w = find_window(title)
    if not w:
        raise LookupError(f"No window matching '{title}'")
    return Desktop(backend="uia").window(handle=w["hwnd"]), w


def _focused_value() -> str | None:
    try:
        from pywinauto.controls.uiawrapper import UIAWrapper
        from pywinauto.uia_defines import IUIA
        from pywinauto.uia_element_info import UIAElementInfo

        el = UIAWrapper(UIAElementInfo(IUIA().iuia.GetFocusedElement()))
        try:
            return el.iface_value.CurrentValue
        except Exception:
            return el.window_text()
    except Exception:
        return None


def _target_title(window_title: str = "") -> str:
    """The real window an input action will hit, so approval prompts name it exactly."""
    if window_title:
        w = find_window(window_title)
        return w["title"] if w else f"(no window matching '{window_title}')"
    return foreground_title() or "(unknown window)"


_DESTRUCTIVE_KEYS = ("%{F4}", "^w", "^W", "{DELETE}", "{DEL}", "{BACKSPACE}", "^x", "^X")


def _keys_risk(a: dict) -> Risk:
    keys = a.get("keys", "")
    return Risk.DESTRUCTIVE if any(k in keys for k in _DESTRUCTIVE_KEYS) else Risk.INPUT


def register(reg: ToolRegistry) -> None:
    @tool(reg, "take_screenshot", "Capture the screen (or one window) so you can see the current state.",
          {"window_title": {"type": "string", "description": "Optional window to capture"}})
    def take_screenshot(ctx: ToolContext, window_title: str = "") -> ToolResult:
        region = None
        if window_title:
            import win32gui

            w = find_window(window_title)
            if not w:
                return ToolResult(False, f"No window matching '{window_title}'", recoverable=True)
            l, t, r, b = win32gui.GetWindowRect(w["hwnd"])
            region = {"left": l, "top": t, "width": max(1, r - l), "height": max(1, b - t)}
        png, size = capture(region)
        path = SCREENSHOT_DIR / f"screen_{time.strftime('%Y%m%d_%H%M%S')}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png)
        ok = path.is_file() and path.stat().st_size > 0
        return ToolResult(True, f"Screenshot saved: {path} ({size[0]}x{size[1]}). Foreground window: '{foreground_title()}'",
                          {"path": str(path)}, ok, "image file written", image_png=png)

    @tool(reg, "get_active_window", "Return the title of the focused window.")
    def get_active_window(ctx: ToolContext) -> ToolResult:
        return ToolResult(True, foreground_title() or "(none)")

    @tool(reg, "inspect_window",
          "List UI controls (type, name, automation id) inside a window via UI Automation. Use before clicking.",
          {"window_title": {"type": "string"}, "max_items": {"type": "integer"}}, ["window_title"])
    def inspect_window(ctx: ToolContext, window_title: str, max_items: int = 120) -> ToolResult:
        win, info = _uia_window(window_title)
        rows = []
        for c in win.descendants():
            if len(rows) >= max_items:
                break
            ei = c.element_info
            name = (ei.name or "").strip()
            if not name and not ei.automation_id:
                continue
            rows.append(f"{ei.control_type}: '{name[:80]}'" + (f" id={ei.automation_id}" if ei.automation_id else ""))
        body = "\n".join(rows)
        hits = detect_injection(body)
        if hits:
            ctx.services.security.report_injection(f"window:{info['title']}", hits)
        # Control names come from whatever the window shows (web pages, e-mails): treat them as data.
        return ToolResult(True, f"Controls in '{info['title']}' ({len(rows)} shown):\n" +
                          wrap_untrusted(f"window:{info['title']}", body))

    @tool(reg, "click_control", "Click/invoke a named control (button, menu item, link) in a window using UI Automation.",
          {"window_title": {"type": "string"}, "control_name": {"type": "string"},
           "control_type": {"type": "string", "description": "Optional: Button, MenuItem, Hyperlink, ListItem, TabItem..."}},
          ["window_title", "control_name"], risk=Risk.INPUT,
          summary=lambda a: f"Click '{a.get('control_name')}' in '{_target_title(a.get('window_title', ''))}'")
    def click_control(ctx: ToolContext, window_title: str, control_name: str, control_type: str = "") -> ToolResult:
        win, info = _uia_window(window_title)
        focus(info["hwnd"])
        crit = {"title": control_name}
        if control_type:
            crit["control_type"] = control_type
        ctrl = win.child_window(**crit, found_index=0)
        if not ctrl.exists(timeout=3):
            ctrl = win.child_window(title_re=f"(?i).*{__import__('re').escape(control_name)}.*", found_index=0)
            if not ctrl.exists(timeout=2):
                return ToolResult(False, f"Control '{control_name}' not found in '{info['title']}'. Use inspect_window.",
                                  recoverable=True)
        w = ctrl.wrapper_object()
        try:
            w.invoke()
            how = "invoked"
        except Exception:
            w.click_input()
            how = "clicked"
        time.sleep(0.4)
        return ToolResult(True, f"{how} '{w.window_text()}' in '{info['title']}'. Now focused: '{foreground_title()}'",
                          {}, True, "UI Automation reported the action without error")

    @tool(reg, "type_text", "Type text into the focused control, or into a window after focusing it.",
          {"text": {"type": "string"}, "window_title": {"type": "string"}}, ["text"], risk=Risk.INPUT,
          summary=lambda a: f"Type {len(a.get('text', ''))} chars into '{_target_title(a.get('window_title', ''))}': "
                            f"{a.get('text', '')[:80]!r}")
    def type_text(ctx: ToolContext, text: str, window_title: str = "") -> ToolResult:
        from pywinauto.keyboard import send_keys

        if window_title:
            w = find_window(window_title)
            if not w or not focus(w["hwnd"]):
                return ToolResult(False, f"Could not focus '{window_title}'", recoverable=True)
        escaped = "".join("{" + c + "}" if c in "+^%~(){}[]" else c for c in text).replace("\n", "{ENTER}")
        send_keys(escaped, with_spaces=True, with_tabs=True, pause=0.01)
        time.sleep(0.3)
        value = _focused_value()
        tail = text.strip().splitlines()[-1][-40:] if text.strip() else ""
        if value is not None and tail and tail in value:
            return ToolResult(True, f"Typed text into '{foreground_title()}'", {}, True, "text found in focused control")
        return ToolResult(True, f"Typed text into '{foreground_title()}'", {}, False,
                          "could not read the focused control back to confirm")

    @tool(reg, "press_keys", "Send a key combination, pywinauto syntax: ^s = Ctrl+S, %{F4} = Alt+F4, {ENTER}, {TAB}.",
          {"keys": {"type": "string"}}, ["keys"], risk=_keys_risk,
          summary=lambda a: f"Press {a.get('keys')} in '{_target_title()}'")
    def press_keys(ctx: ToolContext, keys: str) -> ToolResult:
        from pywinauto.keyboard import send_keys

        send_keys(keys)
        time.sleep(0.3)
        return ToolResult(True, f"Sent {keys}. Focused window now: '{foreground_title()}'")

    @tool(reg, "mouse_click", "LAST RESORT: click at screen coordinates (from a screenshot). Prefer click_control.",
          {"x": {"type": "integer"}, "y": {"type": "integer"}, "button": {"type": "string"}}, ["x", "y"], risk=Risk.INPUT,
          summary=lambda a: f"Mouse {a.get('button', 'left')} click at ({a.get('x')}, {a.get('y')})")
    def mouse_click(ctx: ToolContext, x: int, y: int, button: str = "left") -> ToolResult:
        from pywinauto import mouse

        mouse.click(button=button if button in ("left", "right") else "left", coords=(int(x), int(y)))
        time.sleep(0.3)
        return ToolResult(True, f"Clicked at ({x},{y}). Focused window: '{foreground_title()}'")
