"""Command center (V2.11): the landing page. One live panel per subsystem, a command line and an activity pulse.

Everything shown comes from jarvis.core.overview (stored records only, read-only). Clicking a panel opens the page
that manages it; nothing here changes anything except the command line, which goes through the normal chat path.
"""
from __future__ import annotations

import html
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea,
                               QSizePolicy, QVBoxLayout, QWidget)

from jarvis.core import overview
from jarvis.interface import theme
from jarvis.interface.pages import page_title
from jarvis.interface.widgets import HudFrame

STATUS_COLOR = {"ok": theme.OK, "idle": theme.MUTED, "attention": theme.WARN, "warning": theme.DANGER}
STATUS_WORD = {"ok": "NOMINAL", "idle": "IDLE", "attention": "REVIEW", "warning": "ALERT"}
ORDER = [["tasks", "agents", "insights"], ["learning", "research", "memory"], ["business", "trading", "health"],
         ["security"]]


def _wrappable(text: str) -> str:
    """Escape, and allow line breaks inside long unbroken tokens (dotted names, paths) so narrow panels wrap them."""
    out = html.escape(text)
    for ch in (".", "/", "\\", "_"):
        out = out.replace(ch, ch + "\u200b")
    return out


class Tile(HudFrame):
    """One subsystem: title, status, headline, a few lines of detail; click (or the button) to open its page."""

    open_page = Signal(str)

    def __init__(self, key: str, parent=None):
        super().__init__(parent=parent)
        self.key = key
        self.page = overview.TITLES[key][1]
        self.status = "idle"
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(150)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 12, 8)
        lay.setSpacing(4)
        top = QHBoxLayout()
        self.title = QLabel(overview.TITLES[key][0].upper())
        self.title.setObjectName("h2")
        self.badge = QLabel("")
        self.badge.setObjectName("clock")
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)   # never wider than its column
        self.title.setStyleSheet("letter-spacing: 3px;")
        top.addWidget(self.title, 1)
        top.addWidget(self.badge)
        lay.addLayout(top)
        self.headline = QLabel("…")
        self.headline.setWordWrap(True)
        self.headline.setStyleSheet(f"font-size: 12.5pt; font-weight: 600; color: {theme.ACCENT_GLOW};")
        self.headline.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        lay.addWidget(self.headline)
        self.body = QLabel("")
        self.body.setWordWrap(True)
        self.body.setTextFormat(Qt.RichText)
        self.body.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.body.setStyleSheet(f"font-family: '{theme.FONT_MONO}'; font-size: 8.5pt; color: {theme.TEXT};")
        self.body.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        lay.addWidget(self.body, 1)
        self.open_btn = QPushButton(f"Open {self.page}  ›")
        self.open_btn.setObjectName("nav")
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.open_btn.clicked.connect(lambda: self.open_page.emit(self.page))
        lay.addWidget(self.open_btn, 0, Qt.AlignRight)

    def set_section(self, sec: dict) -> None:
        self.status = sec["status"]
        col = STATUS_COLOR.get(self.status, theme.MUTED)
        self.badge.setText(f"<span style='color:{col}'>● {STATUS_WORD.get(self.status, '')}</span>")
        self.headline.setText(html.escape(sec["headline"]))
        self.headline.setStyleSheet(f"font-size: 12.5pt; font-weight: 600; color: "
                                    f"{theme.ACCENT_GLOW if self.status in ('ok', 'idle') else col};")
        self.body.setText("<br>".join(f"<span style='color:{theme.MUTED}'>›</span> {_wrappable(ln)}"
                                      for ln in sec["lines"][:6]) or f"<span style='color:{theme.MUTED}'>—</span>")
        self.setToolTip("\n".join([sec["headline"], *sec["lines"]]))
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.open_page.emit(self.page)
        super().mouseReleaseEvent(e)

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        col = QColor(STATUS_COLOR.get(self.status, theme.MUTED))
        p.fillRect(QRectF(0, 18, 3, self.height() - 36), col)    # status bar on the left edge
        p.end()


class ActivityPulse(QWidget):
    """Agent activity per 2-minute slot over the last hour (real counts), with a sweeping scan line."""

    SLOTS = 30

    def __init__(self, parent=None):
        super().__init__(parent)
        self.counts = [0] * self.SLOTS
        self.setMinimumHeight(54)
        self.setMaximumHeight(64)
        self._t0 = time.time()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update)

    def set_counts(self, counts: list[int]) -> None:
        self.counts = list(counts)[-self.SLOTS:]
        self.update()

    def showEvent(self, e):
        self.timer.start(50)    # animate only while visible
        super().showEvent(e)

    def hideEvent(self, e):
        self.timer.stop()
        super().hideEvent(e)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        top, base = 14, h - 4
        p.setPen(QColor(theme.MUTED))
        f = QFont(theme.FONT_HUD, 7)
        f.setLetterSpacing(QFont.AbsoluteSpacing, 2)
        p.setFont(f)
        total = sum(self.counts)
        p.drawText(QRectF(0, 0, w, 12), Qt.AlignLeft, "AGENT ACTIVITY · LAST 60 MIN")
        p.drawText(QRectF(0, 0, w, 12), Qt.AlignRight, f"{total} EVENT(S)")
        n = len(self.counts)
        peak = max(self.counts) or 1
        bw = w / n
        for i, c in enumerate(self.counts):
            bh = max(1.5, (base - top) * c / peak) if c else 1.5
            col = QColor(theme.ACCENT if c else theme.ACCENT_SOFT)
            col.setAlpha(110 + int(145 * (i + 1) / n))
            p.fillRect(QRectF(i * bw + 1, base - bh, max(1.0, bw - 2), bh), col)
        # sweep line (purely decorative motion; it carries no data)
        x = ((time.time() - self._t0) % 4.0) / 4.0 * w
        g = QLinearGradient(QPointF(x - 40, 0), QPointF(x, 0))
        c0 = QColor(theme.ACCENT_GLOW)
        c0.setAlpha(0)
        c1 = QColor(theme.ACCENT_GLOW)
        c1.setAlpha(90)
        g.setColorAt(0, c0)
        g.setColorAt(1, c1)
        p.fillRect(QRectF(x - 40, top, 40, base - top), g)
        p.setPen(QPen(QColor(theme.ACCENT_GLOW), 1))
        p.drawLine(QPointF(x, top), QPointF(x, base))
        p.setPen(QPen(QColor(theme.BORDER), 1))
        p.drawLine(QPointF(0, base + 0.5), QPointF(w, base + 0.5))
        p.end()


class Chip(QLabel):
    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        self.label = label
        self.setObjectName("panel")
        self.setStyleSheet("padding: 4px 10px;")
        self.set("—")

    def set(self, value: str, color: str = theme.TEXT) -> None:
        self.setText(f"<span style='color:{theme.MUTED};letter-spacing:2px;font-size:7.5pt'>{self.label}</span>"
                     f"&nbsp; <b style='color:{color}'>{html.escape(value)}</b>")


class CommandPage(QWidget):
    open_page = Signal(str)
    send = Signal(str)

    def __init__(self, services):
        super().__init__()
        self.s = services
        self.snap: dict | None = None
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Command center", "Everything JARVIS is doing, read live from its records. "
                                                   "Click a panel to open it."))
        self.strip = QGridLayout()
        self.strip.setSpacing(6)
        self.chips = {k: Chip(k) for k in ("AI CORE", "SAFETY", "APPROVALS", "VOICE", "UPDATED")}
        lay.addLayout(self.strip)

        cmd = QHBoxLayout()
        self.command = QLineEdit()
        self.command.setPlaceholderText("Tell JARVIS what to do…  (Enter sends it to the chat)")
        self.command.returnPressed.connect(self._submit)
        go = QPushButton("Send")
        go.setObjectName("primary")
        go.clicked.connect(self._submit)
        self.refresh_btn = QPushButton("⟳")
        self.refresh_btn.setToolTip("Refresh now (it also refreshes by itself every few seconds)")
        self.refresh_btn.clicked.connect(self.refresh)
        cmd.addWidget(self.command, 1)
        cmd.addWidget(go)
        cmd.addWidget(self.refresh_btn)
        lay.addLayout(cmd)

        self.pulse = ActivityPulse()
        lay.addWidget(self.pulse)

        holder = QWidget()
        self.grid = QGridLayout(holder)
        self.grid.setContentsMargins(0, 0, 4, 0)
        self.grid.setSpacing(10)
        self.tiles: dict[str, Tile] = {}
        for key in (k for row in ORDER for k in row):
            t = Tile(key)
            t.open_page.connect(self.open_page)
            self.tiles[key] = t
        self.columns = 0
        self._reflow(3)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)   # panels shrink and wrap instead
        scroll.setWidget(holder)
        lay.addWidget(scroll, 1)

        self.voice_state = "off"
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(int(services.settings.get("ui.command_refresh_s", 5) or 5) * 1000)
        self._soon = QTimer(self)
        self._soon.setSingleShot(True)
        self._soon.timeout.connect(self.refresh)
        self.refresh()

    # -- layout: panels and chips reflow to the width (3, 2 or 1 columns) ---------------------------
    def _reflow(self, cols: int) -> None:
        if cols == self.columns:
            return
        self.columns = cols
        for w in self.tiles.values():
            self.grid.removeWidget(w)
        keys = [k for row in ORDER for k in row]
        for i, key in enumerate(keys):
            r, c = divmod(i, cols)
            last_alone = i == len(keys) - 1 and c == 0
            self.grid.addWidget(self.tiles[key], r, c, 1, cols if last_alone else 1)
        for c in range(3):
            self.grid.setColumnStretch(c, 1 if c < cols else 0)
        for w in self.chips.values():
            self.strip.removeWidget(w)
        per = {3: 5, 2: 3, 1: 2}[cols]
        for i, w in enumerate(self.chips.values()):
            self.strip.addWidget(w, *divmod(i, per))
        for c in range(5):
            self.strip.setColumnStretch(c, 1 if c < per else 0)

    def resizeEvent(self, e):
        w = e.size().width()
        self._reflow(3 if w >= 860 else 2 if w >= 540 else 1)
        super().resizeEvent(e)

    # -- updates ---------------------------------------------------------------------------------
    def _tick(self):
        if self.isVisible():
            self.refresh()

    def schedule_refresh(self, ms: int = 400) -> None:
        """Debounced refresh after an event (only while the page is shown)."""
        if self.isVisible() and not self._soon.isActive():
            self._soon.start(ms)

    def set_voice(self, state: str) -> None:
        self.voice_state = state or "off"
        col = theme.OK if self.voice_state in ("listening", "recording", "speaking") else theme.MUTED
        self.chips["VOICE"].set(self.voice_state.upper(), col)

    def refresh(self) -> None:
        now = time.time()
        snap = overview.snapshot(self.s, now)
        self.snap = snap
        for key, tile in self.tiles.items():
            if key in snap["sections"]:
                tile.set_section(snap["sections"][key])
        s = self.s
        prov = s.router.active_provider() if s.router else None
        self.chips["AI CORE"].set(s.router.describe().split(" (")[0] if prov else "OFFLINE",
                                  theme.OK if prov else theme.WARN)
        self.chips["SAFETY"].set("HALTED" if snap["stopped"] else "ARMED", theme.DANGER if snap["stopped"] else theme.OK)
        n = len(s.security.pending_ids())
        self.chips["APPROVALS"].set(f"{n} WAITING" if n else "NONE", theme.WARN if n else theme.MUTED)
        self.chips["UPDATED"].set(time.strftime("%H:%M:%S", time.localtime(now)), theme.MUTED)
        self.set_voice(self.voice_state)
        rows = s.store.query("SELECT ts FROM agent_activity WHERE ts>? AND kind!='tool_done'", (now - 3600,))
        counts = [0] * ActivityPulse.SLOTS
        for r in rows:
            i = int((r["ts"] - (now - 3600)) // 120)
            if 0 <= i < len(counts):
                counts[i] += 1
        self.pulse.set_counts(counts)

    def _submit(self):
        text = self.command.text().strip()
        if text:
            self.command.clear()
            self.send.emit(text)

    def attention_count(self) -> int:
        if not self.snap:
            return 0
        return sum(1 for sec in self.snap["sections"].values() if sec["status"] in ("attention", "warning"))
