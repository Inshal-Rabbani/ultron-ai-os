"""Film the actual ULTRON Qt widget in an isolated, disposable Windows session.

Run only on a clean runner. This uses QWidget.grab, never a desktop capture.
The video is silent. The inputs are scripted, and both answers must come from
the same submit path as an interactive keyboard request.
"""
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch


def record(folder):
    os.environ.update(QT_QPA_PLATFORM="windows", JARVIS_CREDENTIAL_STORE="off",
                      JARVIS_HOME=str(folder))
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtGui import QFont, QFontDatabase, QImage, QRawFont
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    import imageio_ffmpeg
    from jarvis.app import Jarvis
    from jarvis.interface.main_window import MainWindow, GlobalHotkey
    from jarvis.interface.theme import QSS
    from offline_demo import examples

    class Offline:
        def describe(self):
            return "Offline demo"

        def active_provider(self):
            return None

        def refresh(self):
            return {}

    app = QApplication([])
    # The offscreen backend on Windows does not reliably discover system fonts.
    # Keep the widget capture, but use the Windows platform's native font database.
    fonts = Path(os.environ["WINDIR"]) / "Fonts"
    for name in ("segoeui.ttf", "seguisb.ttf", "seguiemj.ttf", "consola.ttf"):
        if (fonts / name).is_file():
            QFontDatabase.addApplicationFont(str(fonts / name))
    font = QFont("Segoe UI", 10)
    raw = QRawFont.fromFont(font)
    assert raw.isValid() and all(raw.glyphIndexesForString("ULTRON 123")), "Missing UI font"
    app.setFont(font)
    app.setStyleSheet(QSS)
    with patch("jarvis.app.load_secrets"):
        j = Jarvis()
    j.services.router = Offline()
    for setting in ("voice.enabled", "voice.clap_to_open", "learning.enabled",
                    "memory.semantic", "research.web_search", "selfimprove.auto_check"):
        j.settings.set(setting, False, persist=False)
    with patch.object(GlobalHotkey, "start"), patch.object(GlobalHotkey, "stop"):
        win = MainWindow(j)
        win.resize(1440, 900)
        win.show()
        app.processEvents()
        win.tray.hide()
        fps = 12
        video = imageio_ffmpeg.write_frames(
            "windows-demo.mp4", (1440, 900), fps=fps, codec="libx264", pix_fmt_in="rgb24",
            pix_fmt_out="yuv420p", macro_block_size=2, quality=8,
            output_params=["-movflags", "+faststart", "-preset", "veryfast"])
        video.send(None)

        def film(frames):
            for _ in range(frames):
                start = time.monotonic()
                app.processEvents()
                img = win.grab().toImage().scaled(1440, 900).convertToFormat(QImage.Format_RGB888)
                video.send(bytes(img.constBits()))
                QTest.qWait(max(1, round(1000 * (1 / fps - time.monotonic() + start))))

        try:
            film(5 * fps)
            for ix, (question, answer) in enumerate(list(examples())[:2]):
                field = win.chat.input if ix else win.command_page.command
                field.setFocus()
                for ch in question:
                    field.insert(ch)
                    film(2)
                film(fps)
                QTest.keyClick(field, Qt.Key_Return)
                film(7 * fps)
                assert answer in win.chat.view.toPlainText(), "Expected offline answer missing"
                print("Verified in conversation:", answer)
            win.nav_buttons[0].click()
            film(5 * fps)
        finally:
            video.close()
            for timer in win.findChildren(QTimer):
                timer.stop()
            win.bridge.close()
            win.hide()
            j.services.tasks.shutdown()
            j.store.close()


if __name__ == "__main__":
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use the isolated Windows demo workflow.")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        record(Path(scratch))

