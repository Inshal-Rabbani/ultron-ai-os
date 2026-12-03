"""Start JARVIS with Windows (quietly, in the tray) via a shortcut in the user's Startup folder.

Per-user and reversible: nothing in the registry, no admin rights. Turning it off deletes the shortcut.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from jarvis.core.config import FROZEN, ROOT

SHORTCUT_NAME = "JARVIS.lnk"


def startup_dir() -> Path:
    return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "Microsoft" / "Windows" / \
        "Start Menu" / "Programs" / "Startup"


def shortcut_path() -> Path:
    return startup_dir() / SHORTCUT_NAME


def launch_command() -> tuple[str, str, str]:
    """(target, arguments, working dir) that start JARVIS hidden in the tray."""
    if FROZEN:
        return sys.executable, "--tray", str(ROOT)
    pyw = Path(sys.executable).with_name("pythonw.exe")
    return str(pyw if pyw.exists() else sys.executable), f'"{ROOT / "main.py"}" --tray', str(ROOT)


def is_enabled() -> bool:
    return shortcut_path().exists()


def enable() -> Path:
    import win32com.client

    target, args, cwd = launch_command()
    path = shortcut_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lnk = win32com.client.Dispatch("WScript.Shell").CreateShortcut(str(path))
    lnk.TargetPath, lnk.Arguments, lnk.WorkingDirectory = target, args, cwd
    lnk.Description = "JARVIS (starts in the tray; clap twice to open)"
    if FROZEN:
        lnk.IconLocation = f"{target},0"
    lnk.Save()
    return path


def disable() -> None:
    try:
        shortcut_path().unlink()
    except FileNotFoundError:
        pass
