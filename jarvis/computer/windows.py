"""Application and window management (Win32 + Start Menu resolution), with verification."""
from __future__ import annotations

import difflib
import os
import subprocess
import time
from pathlib import Path

import psutil

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import SAFE_URI_SCHEMES, is_executable_target, uri_scheme
from jarvis.security.permissions import Risk

try:
    import win32con
    import win32gui
    import win32process
except ImportError:  # non-Windows (tests on CI)
    win32gui = None

ALIASES = {
    "notepad": "notepad.exe", "calculator": "calc.exe", "calc": "calc.exe", "paint": "mspaint.exe",
    "file explorer": "explorer.exe", "explorer": "explorer.exe", "files": "explorer.exe",
    "task manager": "taskmgr.exe", "edge": "msedge", "microsoft edge": "msedge", "chrome": "chrome",
    "google chrome": "chrome", "vs code": "code", "vscode": "code", "visual studio code": "code",
    "terminal": "wt.exe", "windows terminal": "wt.exe", "settings": "ms-settings:", "snipping tool": "snippingtool.exe",
    "word": "winword", "excel": "excel", "powerpoint": "powerpnt", "outlook": "outlook",
    "spotify": "spotify", "discord": "discord", "obs": "obs64",
}

START_MENU_DIRS = [
    Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
    Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
    Path.home() / "Desktop",
]


def start_menu_entries() -> dict[str, Path]:
    entries: dict[str, Path] = {}
    for d in START_MENU_DIRS:
        if d.is_dir():
            for p in d.rglob("*.lnk"):
                name = p.stem.lower()
                if "uninstall" not in name:
                    entries.setdefault(name, p)
    return entries


def resolve_app(name: str) -> tuple[str, str]:
    """Return (target, how). target is something os.startfile can open."""
    key = name.lower().strip().removesuffix(".exe")
    entries = start_menu_entries()
    if key in entries:
        return str(entries[key]), "start menu"
    if key in ALIASES:
        alias = ALIASES[key]
        if alias in entries:
            return str(entries[alias]), "start menu"
        return alias, "alias"
    close = difflib.get_close_matches(key, list(entries), n=1, cutoff=0.6)
    if close:
        return str(entries[close[0]]), f"start menu (matched '{close[0]}')"
    for n, p in entries.items():
        if key in n:
            return str(p), f"start menu (contains '{key}')"
    return name, "as given"


def list_top_windows() -> list[dict]:
    if win32gui is None:
        return []
    out: list[dict] = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd).strip():
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            try:
                pname = psutil.Process(pid).name()
            except psutil.Error:
                pname = "?"
            out.append({"hwnd": hwnd, "title": win32gui.GetWindowText(hwnd), "pid": pid, "process": pname})
        return True

    win32gui.EnumWindows(cb, None)
    return out


def find_window(query: str) -> dict | None:
    q = query.lower()
    wins = list_top_windows()
    for w in wins:
        if q == w["title"].lower():
            return w
    for w in wins:
        if q in w["title"].lower() or q in w["process"].lower():
            return w
    return None


def foreground_title() -> str:
    if win32gui is None:
        return ""
    return win32gui.GetWindowText(win32gui.GetForegroundWindow())


def focus(hwnd: int) -> bool:
    """Bring a window to the front WITHOUT synthetic key presses.

    An earlier version pressed Alt to get past Windows' foreground lock; when SetForegroundWindow failed the
    Alt key-up was never sent and the user's Alt key stayed stuck down. Never inject keys here. Instead the
    input queue is briefly attached to the current foreground window's thread, and always detached again.
    """
    import ctypes

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    attached, fg_thread = False, 0
    me = kernel32.GetCurrentThreadId()
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = user32.GetForegroundWindow()
        fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        if fg_thread and fg_thread != me:
            attached = bool(user32.AttachThreadInput(me, fg_thread, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass
    finally:
        if attached:
            user32.AttachThreadInput(me, fg_thread, False)
    time.sleep(0.1)
    try:
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def register(reg: ToolRegistry) -> None:
    def launch_risk(a: dict) -> Risk:
        n = a.get("name", "").strip().strip('"')
        # Installed apps by name ("notepad", "spotify.exe") are ordinary launches. Scripts, installers,
        # shortcuts, macro documents and any executable given by path run arbitrary code.
        bare_exe = n.lower().endswith(".exe") and "\\" not in n and "/" not in n
        if is_executable_target(n) and not bare_exe:
            return Risk.EXECUTE
        return Risk.WRITE

    @tool(reg, "open_application", "Open an installed application by name (e.g. 'notepad', 'chrome', 'spotify') or a URL/document.",
          {"name": {"type": "string"}}, ["name"], risk=launch_risk, summary=lambda a: f"Open {a.get('name')}")
    def open_application(ctx: ToolContext, name: str) -> ToolResult:
        scheme = uri_scheme(name)
        if scheme and scheme not in SAFE_URI_SCHEMES:
            return ToolResult(False, f"Refused: '{scheme}:' links can launch system handlers and are not opened by JARVIS. "
                                     f"Allowed: {', '.join(sorted(SAFE_URI_SCHEMES))}.")
        before = {w["hwnd"] for w in list_top_windows()}
        target, how = resolve_app(name)
        t_scheme = uri_scheme(target)
        if t_scheme and t_scheme not in SAFE_URI_SCHEMES:
            return ToolResult(False, f"Refused: '{name}' resolves to a '{t_scheme}:' link, which JARVIS does not open.")
        try:
            if target.endswith(".lnk") or ":" in target or os.path.exists(target):
                os.startfile(target)  # noqa: S606 - resolved shortcut/known target, approved by policy
            else:
                subprocess.Popen(["cmd", "/c", "start", "", target], shell=False, creationflags=0x08000000)
        except OSError as e:
            return ToolResult(False, f"Could not open '{name}' ({target}): {e}", recoverable=False)
        # Verify: a new top-level window appears.
        new = []
        for _ in range(40):
            ctx.check_stop()
            time.sleep(0.25)
            new = [w for w in list_top_windows() if w["hwnd"] not in before]
            if new:
                break
        if new:
            w = new[0]
            return ToolResult(True, f"Opened {name} via {how}: window '{w['title']}' ({w['process']})",
                              {"window": w["title"]}, True, f"new window '{w['title']}' detected")
        existing = find_window(name)
        if existing:
            return ToolResult(True, f"{name} is running: '{existing['title']}' (it may have reused an existing window)",
                              {"window": existing["title"]}, True, "matching window found")
        return ToolResult(True, f"Launched {target} via {how}, but no new window appeared within 10 s.", {}, False,
                          "no window detected")

    @tool(reg, "list_windows", "List visible top-level windows (title, process).")
    def list_windows(ctx: ToolContext) -> ToolResult:
        wins = list_top_windows()
        fg = foreground_title()
        lines = [f"{'*' if w['title'] == fg else ' '} {w['title']}  [{w['process']}]" for w in wins]
        return ToolResult(True, f"{len(wins)} windows (* = focused)\n" + "\n".join(lines), {"windows": wins})

    @tool(reg, "focus_window", "Bring a window to the front by (partial) title or process name.",
          {"title": {"type": "string"}}, ["title"], risk=Risk.WRITE)
    def focus_window(ctx: ToolContext, title: str) -> ToolResult:
        w = find_window(title)
        if not w:
            return ToolResult(False, f"No window matching '{title}'", recoverable=True)
        ok = focus(w["hwnd"])
        return ToolResult(True, f"Focused '{w['title']}'", {}, ok, "window is in the foreground" if ok else "window did not come to front")

    @tool(reg, "close_window", "Ask a window to close (like clicking X). Unsaved work may prompt a save dialog.",
          {"title": {"type": "string"}}, ["title"], risk=Risk.DESTRUCTIVE, summary=lambda a: f"Close window '{a.get('title')}'")
    def close_window(ctx: ToolContext, title: str) -> ToolResult:
        w = find_window(title)
        if not w:
            return ToolResult(False, f"No window matching '{title}'")
        win32gui.PostMessage(w["hwnd"], win32con.WM_CLOSE, 0, 0)
        for _ in range(20):
            time.sleep(0.25)
            if not win32gui.IsWindow(w["hwnd"]) or not win32gui.IsWindowVisible(w["hwnd"]):
                return ToolResult(True, f"Closed '{w['title']}'", {}, True, "window no longer exists")
        return ToolResult(True, f"Close requested for '{w['title']}', but it is still open (a save prompt may be showing).",
                          {}, False, "window still present")
