"""System-wide hotkey (Win32 RegisterHotKey) used for the emergency stop."""
from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import wintypes
from typing import Callable

log = logging.getLogger(__name__)

MODS = {"alt": 0x1, "ctrl": 0x2, "control": 0x2, "shift": 0x4, "win": 0x8}
WM_HOTKEY, WM_QUIT = 0x0312, 0x0012
MOD_NOREPEAT = 0x4000


def parse(combo: str) -> tuple[int, int]:
    mods, vk = MOD_NOREPEAT, 0
    for part in combo.lower().replace(" ", "").split("+"):
        if part in MODS:
            mods |= MODS[part]
        elif len(part) == 1:
            vk = ord(part.upper())
        elif part.startswith("f") and part[1:].isdigit():
            vk = 0x70 + int(part[1:]) - 1
        elif part in ("esc", "escape"):
            vk = 0x1B
        elif part == "pause":
            vk = 0x13
    if not vk:
        raise ValueError(f"Bad hotkey: {combo}")
    return mods, vk


class GlobalHotkey:
    def __init__(self, combo: str, callback: Callable[[], None]):
        self.combo, self.callback = combo, callback
        self._thread_id = None
        self.ok = False
        self._thread = threading.Thread(target=self._run, name="hotkey", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()
        try:
            mods, vk = parse(self.combo)
        except ValueError:
            log.error("Invalid emergency hotkey %s", self.combo)
            return
        if not user32.RegisterHotKey(None, 1, mods, vk):
            log.warning("Could not register global hotkey %s (in use by another app?)", self.combo)
            return
        self.ok = True
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    try:
                        self.callback()
                    except Exception:
                        log.exception("hotkey callback failed")
        finally:
            user32.UnregisterHotKey(None, 1)

    def stop(self) -> None:
        if self._thread_id:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
