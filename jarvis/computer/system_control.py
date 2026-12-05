"""System controls (2.14): volume, media, brightness, lock/sleep/shutdown, clipboard, minimise/maximise windows.

No synthetic keystrokes (they can leave modifier keys stuck): volume uses the Windows Core Audio API (so the level is
read back and verified), media commands are WM_APPCOMMAND messages to the taskbar, brightness goes through WMI,
windows through ShowWindow. Shutdown and restart wait 30 seconds and can be cancelled ("cancel shutdown").
"""
from __future__ import annotations

import ctypes
import logging
import subprocess
import time
from ctypes import POINTER, c_float, c_uint, c_void_p
from ctypes.wintypes import BOOL, DWORD

from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.permissions import Risk

log = logging.getLogger(__name__)
NO_WINDOW = 0x08000000

# ---- Core Audio (default speakers) --------------------------------------------------------------------------------
try:
    import comtypes
    from comtypes import CLSCTX_ALL, COMMETHOD, GUID, HRESULT, IUnknown

    class IAudioEndpointVolume(IUnknown):
        _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
        _methods_ = [
            COMMETHOD([], HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
            COMMETHOD([], HRESULT, "UnregisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
            COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(c_uint), "pnChannelCount")),
            COMMETHOD([], HRESULT, "SetMasterVolumeLevel", (["in"], c_float, "fLevelDB"), (["in"], POINTER(GUID), "ctx")),
            COMMETHOD([], HRESULT, "SetMasterVolumeLevelScalar", (["in"], c_float, "fLevel"), (["in"], POINTER(GUID), "ctx")),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "pfLevelDB")),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "pfLevel")),
            COMMETHOD([], HRESULT, "SetChannelVolumeLevel", (["in"], c_uint, "n"), (["in"], c_float, "db"), (["in"], POINTER(GUID), "ctx")),
            COMMETHOD([], HRESULT, "SetChannelVolumeLevelScalar", (["in"], c_uint, "n"), (["in"], c_float, "lv"), (["in"], POINTER(GUID), "ctx")),
            COMMETHOD([], HRESULT, "GetChannelVolumeLevel", (["in"], c_uint, "n"), (["out"], POINTER(c_float), "db")),
            COMMETHOD([], HRESULT, "GetChannelVolumeLevelScalar", (["in"], c_uint, "n"), (["out"], POINTER(c_float), "lv")),
            COMMETHOD([], HRESULT, "SetMute", (["in"], BOOL, "bMute"), (["in"], POINTER(GUID), "ctx")),
            COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(BOOL), "pbMute")),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], DWORD, "ctx"),
                      (["in"], c_void_p, "params"), (["out"], POINTER(POINTER(IUnknown)), "ppInterface")),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], DWORD, "flow"), (["in"], DWORD, "mask"),
                      (["out"], POINTER(c_void_p), "ppDevices")),
            COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], DWORD, "flow"), (["in"], DWORD, "role"),
                      (["out"], POINTER(POINTER(IMMDevice)), "ppEndpoint")),
        ]

    _CLSID_ENUM = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
except Exception:  # noqa: BLE001
    comtypes = None


def _endpoint():
    if comtypes is None:
        raise RuntimeError("Windows audio control isn't available")
    comtypes.CoInitialize()           # tools run on worker threads
    enum = comtypes.CoCreateInstance(_CLSID_ENUM, IMMDeviceEnumerator, CLSCTX_ALL)
    dev = enum.GetDefaultAudioEndpoint(0, 1)            # speakers, multimedia
    return dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume)


def get_volume() -> tuple[int, bool]:
    ep = _endpoint()
    return round(ep.GetMasterVolumeLevelScalar() * 100), bool(ep.GetMute())


def set_volume(level: int | None = None, mute: bool | None = None) -> tuple[int, bool]:
    ep = _endpoint()
    if level is not None:
        ep.SetMasterVolumeLevelScalar(max(0, min(100, int(level))) / 100.0, None)
    if mute is not None:
        ep.SetMute(bool(mute), None)
    return round(ep.GetMasterVolumeLevelScalar() * 100), bool(ep.GetMute())


# ---- media keys as app commands -----------------------------------------------------------------------------------
WM_APPCOMMAND = 0x0319
MEDIA = {"play_pause": 14, "next": 11, "previous": 12, "stop": 13}


def send_app_command(cmd: int) -> bool:
    import win32gui

    hwnd = win32gui.FindWindow("Shell_TrayWnd", None)
    if not hwnd:
        return False
    win32gui.SendMessage(hwnd, WM_APPCOMMAND, hwnd, cmd << 16)
    return True


# ---- brightness (laptop screen) -------------------------------------------------------------------------------------
def _ps(script: str, timeout: float = 15) -> str:
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True,
                       text=True, timeout=timeout, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:200] or "PowerShell failed")
    return r.stdout.strip()


def get_brightness() -> int:
    out = _ps("(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness | Select-Object -First 1)"
              ".CurrentBrightness")
    return int(out.split()[0])


def set_brightness(level: int) -> int:
    level = max(0, min(100, int(level)))
    _ps("Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods | Invoke-CimMethod "
        f"-MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={level}}} | Out-Null")
    time.sleep(0.3)
    return get_brightness()


# ---- clipboard ------------------------------------------------------------------------------------------------------
def clipboard_get() -> str:
    import win32clipboard as cb

    cb.OpenClipboard()
    try:
        return cb.GetClipboardData(cb.CF_UNICODETEXT) if cb.IsClipboardFormatAvailable(cb.CF_UNICODETEXT) else ""
    finally:
        cb.CloseClipboard()


def clipboard_set(text: str) -> None:
    import win32clipboard as cb

    cb.OpenClipboard()
    try:
        cb.EmptyClipboard()
        cb.SetClipboardData(cb.CF_UNICODETEXT, text)
    finally:
        cb.CloseClipboard()


# ---- power ----------------------------------------------------------------------------------------------------------
POWER = ("lock", "sleep", "shutdown", "restart", "cancel")


def power_risk(a: dict) -> Risk:
    return Risk.DESTRUCTIVE if a.get("action") in ("sleep", "shutdown", "restart") else Risk.WRITE


def do_power(action: str) -> str:
    if action == "lock":
        if not ctypes.windll.user32.LockWorkStation():
            raise RuntimeError("Windows refused to lock")
        return "Locked the computer."
    if action == "cancel":
        r = subprocess.run(["shutdown.exe", "/a"], capture_output=True, text=True, creationflags=NO_WINDOW)
        return "Cancelled the shutdown." if r.returncode == 0 else "There was no shutdown to cancel."
    if action in ("shutdown", "restart"):
        flag = "/s" if action == "shutdown" else "/r"
        subprocess.run(["shutdown.exe", flag, "/t", "30", "/c", f"ULTRON: {action} in 30 seconds. Say 'cancel "
                        f"shutdown' to stop it."], check=True, creationflags=NO_WINDOW)
        return f"{action.capitalize()} in 30 seconds. Save your work, or say 'cancel shutdown'."
    if action == "sleep":
        subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"], creationflags=NO_WINDOW)
        return "Going to sleep."
    raise ValueError(f"unknown power action {action!r}")


# ---- windows --------------------------------------------------------------------------------------------------------
def window_state(title: str, action: str) -> tuple[bool, str]:
    import win32con
    import win32gui

    from jarvis.computer.windows import find_window

    if action in ("minimize_all", "restore_all"):
        import win32com.client

        shell = win32com.client.Dispatch("Shell.Application")
        shell.MinimizeAll() if action == "minimize_all" else shell.UndoMinimizeALL()
        return True, "Minimised every window." if action == "minimize_all" else "Brought the windows back."
    w = find_window(title or "")
    if not w:
        return False, f"No window matching '{title}'."
    flag = {"minimize": win32con.SW_MINIMIZE, "maximize": win32con.SW_MAXIMIZE, "restore": win32con.SW_RESTORE}[action]
    win32gui.ShowWindow(w["hwnd"], flag)
    time.sleep(0.2)
    placement = win32gui.GetWindowPlacement(w["hwnd"])[1]
    want = {"minimize": win32con.SW_SHOWMINIMIZED, "maximize": win32con.SW_SHOWMAXIMIZED,
            "restore": win32con.SW_SHOWNORMAL}[action]
    return placement == want, f"{action.capitalize()}d '{w['title']}'."


def register(reg: ToolRegistry) -> None:
    @tool(reg, "volume", "Change or read the speaker volume: set a level 0-100, step up/down, mute, unmute or get it.",
          {"action": {"type": "string", "enum": ["set", "up", "down", "mute", "unmute", "get"]},
           "level": {"type": "integer", "description": "0-100 for set; step size for up/down (default 10)"}},
          ["action"], risk=Risk.WRITE, summary=lambda a: f"Volume {a.get('action')} {a.get('level', '')}".strip())
    def volume(ctx: ToolContext, action: str, level: int | None = None) -> ToolResult:
        cur, muted = get_volume()
        if action == "get":
            return ToolResult(True, f"Volume {cur}%" + (" (muted)" if muted else ""), {"level": cur, "muted": muted})
        step = int(level) if level is not None else 10
        target = {"set": level if level is not None else cur, "up": cur + step, "down": cur - step}.get(action)
        mute = {"mute": True, "unmute": False}.get(action, False if action in ("set", "up") else None)
        new, muted = set_volume(None if target is None else max(0, min(100, int(target))), mute)
        ok = (target is None or abs(new - max(0, min(100, int(target)))) <= 1) and (mute is None or muted == mute)
        return ToolResult(ok, f"Volume {new}%" + (" (muted)" if muted else ""), {"level": new, "muted": muted},
                          ok, "read back from Windows audio")

    @tool(reg, "media_control", "Control music or video playing on the PC (Spotify, YouTube, any player): "
                                "play_pause, next, previous, stop.",
          {"action": {"type": "string", "enum": list(MEDIA)}}, ["action"], risk=Risk.WRITE,
          summary=lambda a: f"Media: {a.get('action')}")
    def media_control(ctx: ToolContext, action: str) -> ToolResult:
        if action not in MEDIA:
            return ToolResult(False, f"Unknown media action '{action}'", recoverable=True)
        sent = send_app_command(MEDIA[action])
        return ToolResult(sent, f"Sent media {action.replace('_', '/')}." if sent else "The taskbar wasn't found.",
                          verification="Windows gives no confirmation for media commands")

    @tool(reg, "brightness", "Read or set the laptop screen brightness (0-100), or step it up/down.",
          {"action": {"type": "string", "enum": ["set", "up", "down", "get"]},
           "level": {"type": "integer", "description": "0-100 for set; step for up/down (default 15)"}},
          ["action"], risk=Risk.WRITE, summary=lambda a: f"Brightness {a.get('action')} {a.get('level', '')}".strip())
    def brightness(ctx: ToolContext, action: str, level: int | None = None) -> ToolResult:
        try:
            cur = get_brightness()
            if action == "get":
                return ToolResult(True, f"Brightness {cur}%", {"level": cur})
            step = int(level) if level is not None else 15
            target = max(0, min(100, int({"set": level if level is not None else cur, "up": cur + step,
                                          "down": cur - step}[action])))
            new = set_brightness(target)
        except Exception as e:  # noqa: BLE001
            return ToolResult(False, f"Couldn't change brightness: {e} (external monitors usually can't be "
                                     "controlled this way)")
        ok = abs(new - target) <= 2
        return ToolResult(ok, f"Brightness {new}%", {"level": new}, ok, "read back from the display")

    @tool(reg, "power", "Lock the computer, put it to sleep, shut it down or restart it (30 s delay), or cancel a "
                        "pending shutdown.",
          {"action": {"type": "string", "enum": list(POWER)}}, ["action"], risk=power_risk,
          summary=lambda a: f"Power: {a.get('action')}")
    def power(ctx: ToolContext, action: str) -> ToolResult:
        if action not in POWER:
            return ToolResult(False, f"Unknown power action '{action}'", recoverable=True)
        try:
            return ToolResult(True, do_power(action))
        except Exception as e:  # noqa: BLE001
            return ToolResult(False, f"Couldn't {action}: {e}")

    @tool(reg, "clipboard", "Read the clipboard text, or put text on the clipboard (to paste somewhere).",
          {"action": {"type": "string", "enum": ["get", "set"]}, "text": {"type": "string"}}, ["action"],
          risk=lambda a: Risk.READ if a.get("action") == "get" else Risk.WRITE,
          summary=lambda a: "Read the clipboard" if a.get("action") == "get" else "Copy text to the clipboard")
    def clipboard(ctx: ToolContext, action: str, text: str = "") -> ToolResult:
        from jarvis.security.secrets import redact_secrets

        if action == "set":
            clipboard_set(text)
            ok = clipboard_get() == text
            return ToolResult(ok, "Copied to the clipboard." if ok else "The clipboard didn't take it.",
                              verified=ok, verification="read back")
        got = clipboard_get()
        return ToolResult(True, redact_secrets(got[:4000]) if got else "(the clipboard has no text)")

    @tool(reg, "window_state", "Minimise, maximise or restore a window by title, or minimise / restore all windows.",
          {"action": {"type": "string", "enum": ["minimize", "maximize", "restore", "minimize_all", "restore_all"]},
           "title": {"type": "string", "description": "part of the window title (not needed for *_all)"}},
          ["action"], risk=Risk.WRITE, summary=lambda a: f"Window {a.get('action')} {a.get('title', '')}".strip())
    def window_state_tool(ctx: ToolContext, action: str, title: str = "") -> ToolResult:
        ok, msg = window_state(title, action)
        return ToolResult(ok, msg, verified=ok if not action.endswith("_all") else None)


SYSTEM = ["volume", "media_control", "brightness", "power", "clipboard", "window_state"]
