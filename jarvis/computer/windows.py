"""Application and window management (Win32 + Start Menu resolution), with verification."""
from __future__ import annotations

import difflib
import os
import re
import subprocess
import time
from pathlib import Path

import psutil

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import EXECUTABLE_EXTS, SAFE_URI_SCHEMES, is_executable_target, uri_scheme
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

# Websites people name like apps ("open YouTube"). An installed app with the same name (a Start Menu entry) wins.
WEBSITES = {
    "youtube": "https://www.youtube.com", "yt": "https://www.youtube.com", "youtube music": "https://music.youtube.com",
    "youtube studio": "https://studio.youtube.com", "chatgpt": "https://chatgpt.com", "chat gpt": "https://chatgpt.com",
    "gmail": "https://mail.google.com", "google": "https://www.google.com", "google drive": "https://drive.google.com",
    "google docs": "https://docs.google.com", "google sheets": "https://sheets.google.com",
    "google maps": "https://maps.google.com", "google calendar": "https://calendar.google.com",
    "gemini": "https://gemini.google.com", "claude": "https://claude.ai", "github": "https://github.com",
    "instagram": "https://www.instagram.com", "facebook": "https://www.facebook.com", "twitter": "https://x.com",
    "linkedin": "https://www.linkedin.com", "reddit": "https://www.reddit.com", "netflix": "https://www.netflix.com",
    "amazon": "https://www.amazon.in", "flipkart": "https://www.flipkart.com", "wikipedia": "https://www.wikipedia.org",
    "twitch": "https://www.twitch.tv", "whatsapp": "https://web.whatsapp.com", "spotify": "https://open.spotify.com",
    "discord": "https://discord.com/app", "outlook": "https://outlook.live.com", "canva": "https://www.canva.com",
}
BROWSERS = {"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe",
            "iexplore.exe", "applicationframehost.exe"}
_SUFFIX = re.compile(r"\s+(?:web\s?site|site|web\s?app|app|application|in (?:the |my )?browser)$", re.I)
_DOMAIN = re.compile(r"(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?:/\S*)?", re.I)

def _is_domain(k: str) -> bool:
    """'youtube.com', 'github.com/x': a web address. A file name like 'invoice.hta' or 'run.bat' is not one, even
    though its extension looks like a top-level domain ('.com' is the exception: sites far outnumber DOS programs)."""
    if not _DOMAIN.fullmatch(k):
        return False
    ext = "." + k.split("/", 1)[0].rsplit(".", 1)[-1].lower()
    return ext == ".com" or ext not in EXECUTABLE_EXTS


# Typed and spoken variants that similarity matching alone can miss (keys are lower case, letters and digits only).
SPOKEN = {
    "utube": "youtube", "youtub": "youtube", "yutube": "youtube", "youtoob": "youtube", "yotube": "youtube",
    "youtubee": "youtube", "youtubr": "youtube", "youtuve": "youtube", "yt": "youtube", "utub": "youtube",
    "chatgbt": "chatgpt", "chatgtp": "chatgpt", "chatgp": "chatgpt", "chadgpt": "chatgpt", "chatgpd": "chatgpt",
    "chatjpt": "chatgpt", "chatgbd": "chatgpt", "chartgpt": "chatgpt", "chatgpg": "chatgpt", "chatgdp": "chatgpt",
    "chatcpt": "chatgpt", "chatjbt": "chatgpt", "chatgptt": "chatgpt", "gpt": "chatgpt", "openai": "chatgpt",
    "jimail": "gmail", "gemail": "gmail", "gmial": "gmail", "gamil": "gmail", "gmai": "gmail",
    "insta": "instagram", "instagaram": "instagram", "instragram": "instagram", "fb": "facebook",
    "whatsap": "whatsapp", "watsapp": "whatsapp", "whatapp": "whatsapp", "watsap": "whatsapp",
    "notpad": "notepad", "notepade": "notepad", "nodepad": "notepad", "calci": "calculator", "calcu": "calculator",
    "calculater": "calculator", "calculator": "calculator", "crome": "chrome", "chorme": "chrome", "googlechrom": "chrome",
    "spotfy": "spotify", "spotifi": "spotify", "discort": "discord", "netflex": "netflix", "gogle": "google",
    "googel": "google", "githab": "github", "gitub": "github", "vscode": "vs code", "settin": "settings",
    "setting": "settings", "fileexplorer": "file explorer", "myfiles": "file explorer", "thispc": "file explorer",
}

START_MENU_DIRS = [
    Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
    Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
]
# Desktop shortcuts (games installers often put them only here, e.g. on the Public desktop). Not searched recursively.
DESKTOP_DIRS = [
    Path.home() / "Desktop",
    Path.home() / "OneDrive" / "Desktop",
    Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop",
]
SHORTCUT_EXTS = (".lnk", ".url")      # .url: Steam and other launchers' game shortcuts


def shortcut_dirs() -> list[Path]:
    return START_MENU_DIRS + DESKTOP_DIRS


def is_installed_shortcut(target: str) -> bool:
    """A .lnk/.url the user already has in the Start Menu or on a desktop: opening it is an ordinary app launch."""
    try:
        p = Path(target.strip().strip('"')).resolve()
    except (OSError, ValueError):
        return False
    if p.suffix.lower() not in SHORTCUT_EXTS or not p.is_file():
        return False
    for d in shortcut_dirs():
        try:
            if d.is_dir() and p.is_relative_to(d.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


def start_menu_entries() -> dict[str, Path]:
    entries: dict[str, Path] = {}
    for dirs, deep in ((START_MENU_DIRS, True), (DESKTOP_DIRS, False)):
        for d in dirs:
            if not d.is_dir():
                continue
            for ext in SHORTCUT_EXTS:
                for p in (d.rglob if deep else d.glob)("*" + ext):
                    name = p.stem.lower()
                    if "uninstall" not in name:
                        entries.setdefault(name, p)
    return entries


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def understand_name(name: str) -> str:
    """The app or website the user most likely meant, despite typos, spacing and mis-heard speech ('chat gbt',
    'you tube', 'notpad'). Returns a known name, or the cleaned input when nothing is close enough."""
    key = _SUFFIX.sub("", name.lower().strip().removesuffix(".exe")).strip()
    n = _norm(key)
    if not n:
        return key
    if n in SPOKEN:
        return SPOKEN[n]
    known: dict[str, str] = {}
    for k in list(WEBSITES) + list(ALIASES) + list(start_menu_entries()):
        known.setdefault(_norm(k), k)
    if n in known:
        return known[n]
    if len(n) >= 4:
        close = difflib.get_close_matches(n, list(known), n=1, cutoff=0.8)
        if close:
            return known[close[0]]
    return key


def is_site_name(n: str) -> bool:
    """'youtube.com', 'www.github.com/x': a web address without its https:// (never a path)."""
    k = _SUFFIX.sub("", n.lower().strip()).strip()
    return _is_domain(k) and "\\" not in n and not n.startswith((".", "/"))


def resolve_app(name: str, _understood: bool = False) -> tuple[str, str]:
    """Return (target, how). target is something os.startfile can open. how is 'website' for a web address."""
    key = name.lower().strip().removesuffix(".exe")
    entries = start_menu_entries()
    if key in entries:
        return str(entries[key]), "start menu"
    site = _SUFFIX.sub("", key).strip()
    if site in WEBSITES and not (key in ALIASES and ALIASES[key] in entries) and site not in entries:
        return WEBSITES[site], "website"
    if _is_domain(site):
        return "https://" + site, "website"
    if not _understood:                                  # typos and mis-heard names ("chat gbt", "you tube")
        meant = understand_name(name)
        if meant and meant != site and meant != key:
            target, how = resolve_app(meant, True)
            return target, f"{how}, understood '{name}' as '{meant}'"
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
            try:
                cls = win32gui.GetClassName(hwnd)
            except Exception:  # noqa: BLE001
                cls = ""
            out.append({"hwnd": hwnd, "title": win32gui.GetWindowText(hwnd), "pid": pid, "process": pname,
                        "cls": cls})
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


def bring_to_front(hwnd: int) -> bool:
    """focus(); if Windows' foreground lock keeps the window behind, minimise and restore it (a window that is
    restored comes to the top). Never sends key presses."""
    if focus(hwnd):
        return True
    try:
        import ctypes

        user32 = ctypes.windll.user32
        user32.ShowWindow(hwnd, 6)   # SW_MINIMIZE
        user32.ShowWindow(hwnd, 9)   # SW_RESTORE
        time.sleep(0.2)
        return focus(hwnd) or user32.GetForegroundWindow() == hwnd
    except Exception:  # noqa: BLE001
        return False


def launch_failed_window(w: dict, name: str) -> bool:
    """A window that shows the launch failed rather than the app: a command-prompt window, or the shell's
    'Windows cannot find ...' dialog (it carries the name that was asked for as its title)."""
    proc = w.get("process", "").lower()
    if proc in ("cmd.exe", "conhost.exe"):
        return True
    return w.get("cls") == "#32770" and proc == "explorer.exe" and w.get("title", "").lower() == name.lower()


def site_label(url: str) -> str:
    """'https://www.youtube.com/results?x' -> 'youtube' (what the browser tab's title usually contains)."""
    host = re.sub(r"^[a-z]+://", "", url.lower()).split("/")[0]
    parts = [p for p in host.split(".") if p not in ("www", "m", "web", "open", "mail", "music", "studio")]
    label = parts[0] if parts else host
    return {"mail": "gmail", "x": "x", "chatgpt": "chatgpt"}.get(label, label)


def register(reg: ToolRegistry) -> None:
    def launch_risk(a: dict) -> Risk:
        n = a.get("name", "").strip().strip('"')
        # Installed apps by name ("notepad", "spotify.exe") and web pages are ordinary launches. Scripts,
        # installers, shortcuts, macro documents and any executable given by path run arbitrary code.
        if uri_scheme(n) in SAFE_URI_SCHEMES:
            return Risk.WRITE           # a web page, a mail draft or a Settings page: nothing runs
        if uri_scheme(n) is None and is_site_name(n):
            return Risk.WRITE           # 'youtube.com' is opened as https://youtube.com (not as a .com program)
        if is_installed_shortcut(n):
            return Risk.WRITE           # a shortcut already in the Start Menu or on a desktop: an ordinary launch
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
            import ctypes

            ctypes.windll.user32.AllowSetForegroundWindow(-1)   # ASFW_ANY: let the app we start come to the front
        except Exception:  # noqa: BLE001
            pass
        try:
            if target.endswith(".lnk") or ":" in target or os.path.exists(target):
                os.startfile(target)  # noqa: S606 - resolved shortcut/known target, approved by policy
            else:
                subprocess.Popen(["cmd", "/c", "start", "", target], shell=False, creationflags=0x08000000)
        except OSError as e:
            return ToolResult(False, f"Could not open '{name}' ({target}): {e}", recoverable=False)
        if how == "website" or uri_scheme(target) in ("http", "https"):
            return _verify_site(ctx, name, target, before)
        # Verify: a new top-level window of the app appears (not an error dialog or a command prompt).
        new, failed = [], []
        for _ in range(40):
            ctx.check_stop()
            time.sleep(0.25)
            fresh = [w for w in list_top_windows() if w["hwnd"] not in before]
            failed = [w for w in fresh if launch_failed_window(w, target) or launch_failed_window(w, name)]
            new = [w for w in fresh if w not in failed]
            if new:
                break
            if failed:
                time.sleep(0.75)          # give a slow app a moment in case the prompt was only its launcher
                fresh = [w for w in list_top_windows() if w["hwnd"] not in before]
                new = [w for w in fresh if not (launch_failed_window(w, target) or launch_failed_window(w, name))]
                break
        if new:
            w = new[0]
            front = bring_to_front(w["hwnd"])
            return ToolResult(True, f"Opened {name} via {how}: window '{w['title']}' ({w['process']})"
                              + ("" if front else ". Windows kept it behind other windows; it's in the taskbar."),
                              {"window": w["title"], "foreground": front}, True, f"new window '{w['title']}' detected")
        for w in failed:                  # close the error dialog we caused; leave consoles alone
            if w.get("cls") == "#32770":
                try:
                    win32gui.PostMessage(w["hwnd"], win32con.WM_CLOSE, 0, 0)
                except Exception:  # noqa: BLE001
                    pass
        if failed:
            return ToolResult(False, f"Windows couldn't find an app called '{name}', so nothing opened. If it's a "
                                     "website, open its address (https://...); otherwise check the app's exact name "
                                     "in the Start Menu.", {}, False, "launch failed", recoverable=False)
        existing = find_window(name)
        if existing:
            front = bring_to_front(existing["hwnd"])
            return ToolResult(True, f"{name} is running: '{existing['title']}' (it may have reused an existing window)",
                              {"window": existing["title"], "foreground": front}, True, "matching window found")
        return ToolResult(True, f"Launched {target} via {how}, but no new window appeared within 10 s.", {}, False,
                          "no window detected")

    def _verify_site(ctx: ToolContext, name: str, url: str, before: set) -> ToolResult:
        """The page opens in the default browser, often as a new tab in an existing window: wait for a browser
        window that is new or whose title shows the site, and bring it to the front."""
        label = site_label(url)
        hit = None
        for _ in range(40):
            ctx.check_stop()
            time.sleep(0.25)
            wins = [w for w in list_top_windows() if w["process"].lower() in BROWSERS]
            hit = next((w for w in wins if label in w["title"].lower()), None) or (
                next((w for w in wins if w["hwnd"] not in before), None) if _ > 12 else None)
            if hit:
                break
        if hit:
            front = bring_to_front(hit["hwnd"])
            return ToolResult(True, f"Opened {url} in your browser: '{hit['title']}'"
                              + (" (in front)" if front else ". Windows kept it behind; it's in the taskbar."),
                              {"window": hit["title"], "url": url, "foreground": front}, True,
                              f"browser window '{hit['title']}' found")
        return ToolResult(True, f"Asked your default browser to open {url}, but I couldn't see its window within "
                                "10 s.", {"url": url}, False, "no browser window detected")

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
