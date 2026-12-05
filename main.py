"""PROJECT JARVIS entry point.

    python main.py              # desktop interface
    python main.py --cli        # text console (no GUI)
    python main.py --check      # environment & capability report
    python main.py --selftest   # launch GUI, verify it renders, exit (used in CI / smoke tests)
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from jarvis.core.logging_setup import setup_logging


def _instance_name() -> str:
    import hashlib
    import os

    from jarvis.core.config import USER_DIR

    who = os.environ.get("USERNAME", "user") + str(USER_DIR).lower()
    return "JARVIS-" + hashlib.sha1(who.encode()).hexdigest()[:12]


def run_gui(selftest: bool = False, page: int = 0, tray: bool = False) -> int:
    from PySide6.QtCore import QTimer
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    from PySide6.QtWidgets import QApplication

    app = QApplication(sys.argv)
    app.setApplicationName("JARVIS")
    # The window hides to the tray on close; quitting happens from the tray menu.
    app.setQuitOnLastWindowClosed(selftest)

    server = None
    if not selftest:
        # Single instance: a second launch (Start Menu, startup, double-click) just brings up the running JARVIS.
        name = _instance_name()
        probe = QLocalSocket()
        probe.connectToServer(name)
        if probe.waitForConnected(400):
            probe.write(b"show")
            probe.flush()
            probe.waitForBytesWritten(1000)
            probe.disconnectFromServer()
            return 0
        QLocalServer.removeServer(name)
        server = QLocalServer()
        server.listen(name)

    from jarvis.app import Jarvis
    from jarvis.core import events
    from jarvis.interface.main_window import MainWindow
    from jarvis.interface.theme import QSS

    app.setStyleSheet(QSS)
    import sqlite3

    try:
        jarvis = Jarvis()
        if selftest:
            jarvis.settings.set("voice.clap_to_open", False, persist=False)  # no microphone during a self-test
            jarvis.settings.set("voice.enabled", False, persist=False)
        jarvis.start()
    except sqlite3.DatabaseError as e:
        _database_damaged(e)
        return 2
    win = MainWindow(jarvis)
    if server is not None:
        def on_connection():
            conn = server.nextPendingConnection()
            if conn is not None:
                conn.waitForReadyRead(500)
                conn.readAll()
                conn.disconnectFromServer()
                jarvis.bus.publish(events.SHOW_WINDOW, reason="launch")
        server.newConnection.connect(on_connection)
    if tray or jarvis.settings.get("ui.start_minimized"):
        win.tray.showMessage("JARVIS is running", "Clap twice or click the tray icon to open me.", win.windowIcon(), 4000)
    else:
        win.show()
    if selftest:
        win._nav(page)

        def check():
            ok = win.isVisible() and win.width() > 0
            grab = win.grab()
            from jarvis.core.config import DATA_DIR
            path = DATA_DIR / "selftest.png"
            grab.save(str(path))
            result = json.dumps({"window_visible": ok, "screenshot": str(path), "size": [grab.width(), grab.height()],
                                 "tools": len(jarvis.services.tools.names()), "ai": jarvis.services.router.describe()})
            (DATA_DIR / "selftest.json").write_text(result, encoding="utf-8")
            print(result)
            app.exit(0 if ok else 1)
        QTimer.singleShot(2500, check)
    code = app.exec()
    jarvis.shutdown()
    return code


def _database_damaged(err: Exception) -> None:
    """Explain a damaged database and how to restore the newest automatic backup (the user decides)."""
    from PySide6.QtWidgets import QMessageBox

    from jarvis.core.config import DATA_DIR

    backups = sorted((DATA_DIR.parent / "backups" / "db").glob("jarvis-*.db"))
    if backups:
        how = (f"The newest automatic backup is:\n{backups[-1]}\n\nTo restore it: make sure JARVIS isn't running, "
               f"move jarvis.db, jarvis.db-wal and jarvis.db-shm out of\n{DATA_DIR}\nto a safe place, then copy the "
               "backup there and rename it jarvis.db.")
    else:
        how = (f"There's no automatic backup yet. Keep a copy of the jarvis.db files in\n{DATA_DIR}\n"
               "before changing anything.")
    QMessageBox.critical(None, "JARVIS can't open its database",
                         f"JARVIS's database is damaged, so it stopped instead of risking more damage.\n\n{err}\n\n{how}")


def run_cli() -> int:
    import threading

    from jarvis.app import Jarvis
    from jarvis.core import events

    jarvis = Jarvis()
    jarvis.start()
    done = threading.Event()

    def on_chat(ev):
        if ev.data.get("role") == "assistant":
            print(f"\nJARVIS> {ev.data['text']}\n")
            done.set()

    def on_approval(ev):
        r = ev.data["request"]
        ans = input(f"\n[APPROVAL] {r['risk'].upper()}: {r['summary']}\nApprove? [y/N] ").strip().lower()
        jarvis.security.resolve(r["id"], ans in ("y", "yes"))

    jarvis.bus.subscribe(events.CHAT_MESSAGE, on_chat)
    jarvis.bus.subscribe(events.APPROVAL_REQUEST, lambda ev: threading.Thread(target=on_approval, args=(ev,)).start())
    print(f"JARVIS console. AI core: {jarvis.services.router.describe()}. Type 'exit' to quit.")
    try:
        while True:
            text = input("YOU> ").strip()
            if text.lower() in ("exit", "quit"):
                break
            done.clear()
            jarvis.orchestrator.handle(text, "cli")
            done.wait(600)
    except (EOFError, KeyboardInterrupt):
        pass
    jarvis.shutdown()
    return 0


def run_check() -> int:
    from jarvis.core import system_info
    from jarvis.core.config import Settings, load_secrets
    from jarvis.core.events import EventBus
    from jarvis.integrations.llm.router import ModelRouter

    load_secrets()
    report = system_info.environment_report()
    report["cuda_for_whisper"] = system_info.cuda_available_for_ctranslate2()
    report["providers"] = {k: {"ok": v[0], "detail": v[1]} for k, v in ModelRouter(Settings(), EventBus()).refresh().items()}
    try:
        from jarvis.voice.service import capability_report
        report["voice"] = capability_report()
    except Exception as e:
        report["voice"] = f"unavailable: {e}"
    from jarvis.core.config import DATA_DIR, FROZEN, MODELS_DIR, USER_DIR

    report["paths"] = {"frozen": FROZEN, "user_dir": str(USER_DIR), "models": str(MODELS_DIR)}
    text = json.dumps(report, indent=2)
    (DATA_DIR / "check.json").write_text(text, encoding="utf-8")
    print(text)
    return 0


def run_voice_selftest() -> int:
    """Offline voice-pipeline check (no microphone or speakers): Piper speaks a phrase into memory,
    the wake-word model scores it and Whisper transcribes it. Used to verify packaged builds."""
    import time

    import numpy as np

    from jarvis.core.config import DATA_DIR, Settings
    from jarvis.voice.service import load_wake_model
    from jarvis.voice.stt import Transcriber
    from jarvis.voice.tts import piper_voice_path

    result: dict = {}
    t0 = time.time()
    from piper import PiperVoice

    voice = PiperVoice.load(str(piper_voice_path(Settings().get("voice.piper_voice", "en_GB-alan-medium"))))
    audio = np.concatenate([c.audio_int16_array for c in voice.synthesize("Hey Jarvis. What time is it?")])
    sr = voice.config.sample_rate
    pcm16k = np.interp(np.arange(0, len(audio), sr / 16000), np.arange(len(audio)), audio).astype(np.int16)
    result["tts_seconds_of_audio"] = round(len(audio) / sr, 2)
    wake = load_wake_model()
    scores = [max(wake.predict(pcm16k[i:i + 1280]).values()) for i in range(0, len(pcm16k) - 1280, 1280)]
    result["wake_score"] = round(float(max(scores)), 3)
    stt = Transcriber()
    result["stt_model"] = stt.load()
    result["transcript"] = stt.transcribe(pcm16k.astype(np.float32) / 32768.0)
    result["seconds"] = round(time.time() - t0, 1)
    result["ok"] = result["wake_score"] >= 0.5 and "time" in result["transcript"].lower()
    text = json.dumps(result)
    (DATA_DIR / "voicetest.json").write_text(text, encoding="utf-8")
    print(text)
    return 0 if result["ok"] else 1


def _attach_console(interactive: bool) -> None:
    """The packaged JARVIS.exe is a windowed app. For --check/--selftest print into the terminal
    that started it; for --cli open a console window if there is none."""
    import ctypes

    k32 = ctypes.windll.kernel32
    if not k32.AttachConsole(-1):  # ATTACH_PARENT_PROCESS
        if not interactive:
            return
        k32.AllocConsole()
    sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)  # noqa: SIM115
    sys.stderr = sys.stdout
    if interactive:
        sys.stdin = open("CONIN$", "r", encoding="utf-8")  # noqa: SIM115


def main() -> int:
    ap = argparse.ArgumentParser(description="PROJECT JARVIS")
    ap.add_argument("--cli", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--page", type=int, default=0, help="page index to show in --selftest")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--tray", action="store_true", help="start hidden in the tray (used at Windows startup)")
    ap.add_argument("--voicetest", action="store_true", help="offline check of TTS, wake word and STT")
    args = ap.parse_args()
    from jarvis.core.config import FROZEN, ensure_dirs, install_bundled_models

    if FROZEN and (args.check or args.cli or args.selftest or args.voicetest):
        _attach_console(interactive=args.cli)
    ensure_dirs()
    setup_logging(logging.DEBUG if args.debug else logging.INFO)
    if FROZEN:
        copied = install_bundled_models()
        if copied:
            logging.getLogger("jarvis").info("Installed %d bundled model file(s)", len(copied))
    if args.voicetest:
        try:
            return run_voice_selftest()
        except Exception:
            import traceback

            from jarvis.core.config import DATA_DIR

            err = traceback.format_exc()
            logging.getLogger("jarvis").error("Voice self-test failed:\n%s", err)
            (DATA_DIR / "voicetest.json").write_text(json.dumps({"ok": False, "error": err}), encoding="utf-8")
            print(err)
            return 2
    if args.check:
        return run_check()
    if args.cli:
        return run_cli()
    return run_gui(selftest=args.selftest, page=args.page, tray=args.tray)


if __name__ == "__main__":
    sys.exit(main())
