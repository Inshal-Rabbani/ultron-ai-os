"""HUD widgets: arc-reactor core, holographic background and frames, circular gauges, waveform, system status."""
from __future__ import annotations

import math
import time
from collections import deque

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QFont, QLinearGradient, QPainter, QPainterPath, QPen,
                           QPixmap, QPolygonF, QRadialGradient)
from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QWidget

from jarvis.core import system_info
from jarvis.interface import theme

STATE_COLORS = {
    "idle": QColor(34, 211, 255),
    "listening": QColor(56, 242, 176),
    "thinking": QColor(255, 165, 58),
    "speaking": QColor(143, 240, 255),
    "stopped": QColor(255, 59, 78),
    "offline": QColor(80, 120, 140),
}


def _alpha(c: QColor, a: int) -> QColor:
    out = QColor(c)
    out.setAlpha(max(0, min(255, int(a))))
    return out


def _ease(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1 - (1 - x) ** 3


class CoreOrb(QWidget):
    """Arc-reactor style core. Ring speed, colour and glow follow JARVIS's state and the audio level.
    boot() plays a power-up sequence (rings spin up from the centre)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(170, 170)
        self.state = "idle"
        self.level = 0.0
        self._smooth = 0.0
        self._t0 = time.time()
        self._boot_t = time.time()
        self._spin = 0.0
        self._last = time.time()
        self._color = QColor(STATE_COLORS["idle"])
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update)
        self.timer.start(16)

    def set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.setToolTip(f"JARVIS: {state}")

    def set_level(self, level: float) -> None:
        self.level = max(0.0, min(1.0, level))

    def boot(self) -> None:
        self._boot_t = time.time()

    def paintEvent(self, _):
        now = time.time()
        t = now - self._t0
        dt, self._last = now - self._last, now
        boot = now - self._boot_t                      # seconds since power-up
        self._smooth += (self.level - self._smooth) * 0.25
        target = STATE_COLORS.get(self.state, STATE_COLORS["idle"])
        c = self._color
        self._color = QColor(int(c.red() + (target.red() - c.red()) * 0.08),
                             int(c.green() + (target.green() - c.green()) * 0.08),
                             int(c.blue() + (target.blue() - c.blue()) * 0.08))
        col = self._color
        speed = {"idle": 0.35, "listening": 0.9, "thinking": 2.6, "speaking": 1.3, "stopped": 0.0,
                 "offline": 0.1}.get(self.state, 0.4)
        speed *= 1 + 3 * max(0.0, 1 - boot / 1.6)       # spins fast while booting, then settles
        self._spin += dt * speed
        s = self._spin
        amp = self._smooth if self.state in ("listening", "speaking") else 0.0
        pulse = 0.5 + 0.5 * math.sin(t * (4 if self.state == "thinking" else 1.8))

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        cx, cy = w / 2, h / 2
        R = min(w, h) / 2 - 4
        ctr = QPointF(cx, cy)

        def grow(delay: float) -> float:              # staggered ring reveal during boot
            return _ease((boot - delay) / 0.6)

        # ambient glow
        glow = QRadialGradient(ctr, R)
        glow.setColorAt(0.0, _alpha(col, 70 + 60 * pulse + 120 * amp))
        glow.setColorAt(0.55, _alpha(col, 25 + 20 * pulse))
        glow.setColorAt(1.0, _alpha(col, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(glow))
        p.drawEllipse(ctr, R, R)

        # outer tick scale (rotates slowly)
        g = grow(0.0)
        if g > 0:
            for i in range(72):
                a = math.radians(i * 5 + s * 12)
                major = i % 6 == 0
                r1, r2 = R * 0.99 * g, R * (0.92 if major else 0.955) * g
                p.setPen(QPen(_alpha(col, 160 if major else 70), 1.6 if major else 1.0))
                p.drawLine(QPointF(cx + r1 * math.cos(a), cy + r1 * math.sin(a)),
                           QPointF(cx + r2 * math.cos(a), cy + r2 * math.sin(a)))

        # segmented ring (counter-rotating), with a few bright segments
        g = grow(0.15)
        if g > 0:
            rr = R * 0.84 * g
            rect = QRectF(cx - rr, cy - rr, 2 * rr, 2 * rr)
            for i in range(24):
                start = i * 15 - s * 25
                bright = i % 6 == int(t * 2) % 6
                p.setPen(QPen(_alpha(col, 230 if bright else 120), 5 if bright else 4, Qt.SolidLine, Qt.FlatCap))
                p.drawArc(rect, int(start * 16), int(10 * 16))

        # partial arcs (data rings)
        for frac, width, dirn, span, delay in ((0.74, 1.6, 1.0, 250, 0.3), (0.69, 1.0, -1.7, 140, 0.35),
                                               (0.64, 2.4, 2.4, 70, 0.4)):
            g = grow(delay)
            if g <= 0:
                continue
            rr = R * frac * g
            rect = QRectF(cx - rr, cy - rr, 2 * rr, 2 * rr)
            p.setPen(QPen(_alpha(col, 200), width, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(rect, int(((s * 40 * dirn) % 360) * 16), int(span * 16))
            p.setPen(QPen(_alpha(col, 30), 1))
            p.drawEllipse(rect)

        # coil ring: 10 trapezoid coils around the core
        g = grow(0.45)
        if g > 0:
            r_out, r_in = R * 0.57 * g, R * 0.43 * g
            for i in range(10):
                a0 = math.radians(i * 36 + 6 - s * 8)
                a1 = math.radians(i * 36 + 30 - s * 8)
                poly = QPolygonF([QPointF(cx + r_in * math.cos(a0), cy + r_in * math.sin(a0)),
                                  QPointF(cx + r_out * math.cos(a0 - 0.03), cy + r_out * math.sin(a0 - 0.03)),
                                  QPointF(cx + r_out * math.cos(a1 + 0.03), cy + r_out * math.sin(a1 + 0.03)),
                                  QPointF(cx + r_in * math.cos(a1), cy + r_in * math.sin(a1))])
                fill = QLinearGradient(QPointF(cx, cy - r_out), QPointF(cx, cy + r_out))
                fill.setColorAt(0, _alpha(col, 110 + 60 * pulse))
                fill.setColorAt(1, _alpha(col.darker(160), 90))
                p.setBrush(QBrush(fill))
                p.setPen(QPen(_alpha(col.lighter(130), 200), 1))
                p.drawPolygon(poly)

        # audio-reactive ring
        if amp > 0.01:
            path = QPainterPath()
            for i in range(97):
                a = 2 * math.pi * i / 96
                wob = 1 + 0.14 * amp * math.sin(a * 7 + t * 13) + 0.07 * amp * math.sin(a * 13 - t * 9)
                pt = QPointF(cx + R * 0.4 * wob * math.cos(a), cy + R * 0.4 * wob * math.sin(a))
                path.moveTo(pt) if i == 0 else path.lineTo(pt)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(255, 255, 255, int(160 * amp)), 1.6))
            p.drawPath(path)

        # core
        g = grow(0.6)
        core_r = R * (0.30 + 0.025 * pulse + 0.07 * amp) * max(g, 0.05)
        cg = QRadialGradient(ctr, core_r)
        cg.setColorAt(0.0, QColor(255, 255, 255, 255))
        cg.setColorAt(0.35, _alpha(col.lighter(160), 240))
        cg.setColorAt(0.8, _alpha(col, 150))
        cg.setColorAt(1.0, _alpha(col, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(cg))
        p.drawEllipse(ctr, core_r, core_r)
        p.setPen(QPen(_alpha(col.lighter(150), 220), 1.5))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(ctr, core_r * 0.78, core_r * 0.78)

        # radar sweep
        sweep = QConicalGradient(ctr, -s * 70)
        sweep.setColorAt(0.0, _alpha(col, 80))
        sweep.setColorAt(0.18, _alpha(col, 0))
        sweep.setColorAt(1.0, _alpha(col, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(sweep))
        p.drawEllipse(ctr, R * 0.88, R * 0.88)

        # label (only when halted; the core speaks for itself otherwise)
        if boot > 0.9 and self.state == "stopped":
            f = QFont(theme.FONT_HUD, max(7, int(R * 0.085)), QFont.DemiBold)
            f.setLetterSpacing(QFont.AbsoluteSpacing, 3)
            p.setFont(f)
            p.setPen(QColor(3, 18, 28, 235))
            p.drawText(QRectF(cx - R, cy - 12, 2 * R, 24), Qt.AlignCenter,
                       "HALTED" if self.state == "stopped" else "J.A.R.V.I.S")
        p.end()


class HudBackground(QWidget):
    """Window backdrop: deep gradient, faint hex grid, vignette and corner marks. Cached; repainted on resize."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cache: QPixmap | None = None

    def resizeEvent(self, e):
        self._cache = None
        super().resizeEvent(e)

    def _render(self) -> QPixmap:
        w, h = max(1, self.width()), max(1, self.height())
        pm = QPixmap(w, h)
        pm.fill(QColor(theme.BG))
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        bg = QRadialGradient(QPointF(w * 0.45, h * 0.4), max(w, h) * 0.75)
        bg.setColorAt(0.0, QColor(6, 34, 52))
        bg.setColorAt(0.6, QColor(3, 14, 24))
        bg.setColorAt(1.0, QColor(1, 4, 8))
        p.fillRect(0, 0, w, h, QBrush(bg))
        # hex grid
        size = 22.0
        hx, hy = size * math.sqrt(3), size * 1.5
        p.setPen(QPen(QColor(34, 211, 255, 14), 1))
        row = 0
        y = -size
        while y < h + size:
            x = -hx + (hx / 2 if row % 2 else 0)
            while x < w + hx:
                pts = [QPointF(x + size * math.cos(math.radians(60 * k + 30)),
                               y + size * math.sin(math.radians(60 * k + 30))) for k in range(6)]
                p.drawPolygon(QPolygonF(pts))
                x += hx
            y += hy
            row += 1
        # horizontal scanlines
        p.setPen(QPen(QColor(0, 0, 0, 40), 1))
        for yy in range(0, h, 3):
            p.drawLine(0, yy, w, yy)
        # vignette
        vg = QRadialGradient(QPointF(w / 2, h / 2), max(w, h) * 0.7)
        vg.setColorAt(0.6, QColor(0, 0, 0, 0))
        vg.setColorAt(1.0, QColor(0, 0, 0, 170))
        p.fillRect(0, 0, w, h, QBrush(vg))
        p.end()
        return pm

    def paintEvent(self, _):
        if self._cache is None or self._cache.size() != self.size():
            self._cache = self._render()
        p = QPainter(self)
        p.drawPixmap(0, 0, self._cache)
        p.end()


class HudFrame(QFrame):
    """Translucent panel with bright corner brackets and an optional title tab."""

    def __init__(self, title: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("panel")
        self.title = title.upper()

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width() - 1, self.height() - 1
        c = QColor(theme.ACCENT)
        p.setPen(QPen(c, 2))
        L = 14
        for (x, y, dx, dy) in ((0, 0, 1, 1), (w, 0, -1, 1), (0, h, 1, -1), (w, h, -1, -1)):
            p.drawLine(QPointF(x, y), QPointF(x + L * dx, y))
            p.drawLine(QPointF(x, y), QPointF(x, y + L * dy))
        # top highlight line
        top = QLinearGradient(QPointF(0, 0), QPointF(w, 0))
        top.setColorAt(0.0, _alpha(c, 0))
        top.setColorAt(0.5, _alpha(c, 120))
        top.setColorAt(1.0, _alpha(c, 0))
        p.setPen(QPen(QBrush(top), 1))
        p.drawLine(QPointF(L + 6, 0.5), QPointF(w - L - 6, 0.5))
        p.end()


class ArcGauge(QWidget):
    """Circular 270-degree gauge with a value in the middle."""

    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        self.label = label
        self.value = 0.0
        self.shown = 0.0
        self.text = "-"
        self.setMinimumSize(82, 82)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._step)

    def set_value(self, pct: float, text: str) -> None:
        self.value = max(0.0, min(100.0, float(pct)))
        self.text = text
        self._timer.start(16)

    def _step(self):
        self.shown += (self.value - self.shown) * 0.18
        if abs(self.value - self.shown) < 0.2:
            self.shown = self.value
            self._timer.stop()
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        side = min(self.width(), self.height()) - 6
        rect = QRectF((self.width() - side) / 2, 3, side, side)
        col = QColor(theme.DANGER if self.value > 90 else theme.AMBER if self.value > 75 else theme.ACCENT)
        p.setPen(QPen(_alpha(col, 40), 6, Qt.SolidLine, Qt.FlatCap))
        p.drawArc(rect, -45 * 16, 270 * 16)
        p.setPen(QPen(col, 6, Qt.SolidLine, Qt.FlatCap))
        p.drawArc(rect, 225 * 16, int(-270 * 16 * self.shown / 100))
        inner = rect.adjusted(9, 9, -9, -9)
        p.setPen(QPen(_alpha(col, 60), 1, Qt.DotLine))
        p.drawEllipse(inner)
        p.setPen(QColor(theme.TEXT))
        p.setFont(QFont(theme.FONT_HUD, max(8, int(side * 0.12)), QFont.DemiBold))
        p.drawText(rect.adjusted(0, -6, 0, -6), Qt.AlignCenter, self.text)
        f = QFont(theme.FONT_HUD, max(6, int(side * 0.085)))
        f.setLetterSpacing(QFont.AbsoluteSpacing, 2)
        p.setFont(f)
        p.setPen(QColor(theme.MUTED))
        p.drawText(rect.adjusted(0, side * 0.22, 0, side * 0.22), Qt.AlignCenter, self.label)
        p.end()


class Waveform(QWidget):
    """Mirrored voice-level bars, centred like an audio analyser."""

    def __init__(self, parent=None, bars: int = 48):
        super().__init__(parent)
        self.setMinimumHeight(42)
        self.levels: deque[float] = deque([0.0] * bars, maxlen=bars)
        self.active = False
        self._current = 0.0
        self._t0 = time.time()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(40)

    def push(self, level: float) -> None:
        self._current = max(self._current * 0.6, min(1.0, level))

    def _tick(self):
        idle = 0.04 + 0.03 * math.sin((time.time() - self._t0) * 3) if not self.active else 0.0
        self.levels.append(max(self._current, idle))
        self._current *= 0.7
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        n = len(self.levels)
        bw = w / n
        base = QColor(theme.ACCENT if self.active else theme.MUTED)
        lv = list(self.levels)
        for i in range(n):
            # mirror: newest samples in the middle, spreading outwards
            v = lv[n - 1 - abs(i - n // 2) * 2] if abs(i - n // 2) * 2 < n else 0
            bh = max(2.0, v * (h - 4))
            c = _alpha(base, 90 + 165 * (1 - abs(i - n / 2) / (n / 2)))
            p.setPen(Qt.NoPen)
            p.setBrush(c)
            p.drawRect(QRectF(i * bw + 1, (h - bh) / 2, max(1.0, bw - 2), bh))
        p.setPen(QPen(_alpha(base, 60), 1))
        p.drawLine(QPointF(0, h / 2), QPointF(w, h / 2))
        p.end()


class StatusPanel(QWidget):
    """CPU / RAM / GPU / VRAM gauges plus battery and clock, refreshed every 2 seconds."""

    def __init__(self, parent=None):
        super().__init__(parent)
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(4)
        self.gauges: dict[str, ArcGauge] = {}
        for i, key in enumerate(["CPU", "RAM", "GPU", "VRAM"]):
            g = ArcGauge(key)
            grid.addWidget(g, 0, i)
            self.gauges[key] = g
        self.extra = QLabel("")
        self.extra.setObjectName("clock")
        self.extra.setAlignment(Qt.AlignCenter)
        grid.addWidget(self.extra, 1, 0, 1, 4)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(2000)
        self.refresh()

    def refresh(self):
        st = system_info.snapshot()
        self.gauges["CPU"].set_value(st.cpu, f"{st.cpu:.0f}%")
        self.gauges["RAM"].set_value(st.ram_used_gb / st.ram_total_gb * 100, f"{st.ram_used_gb:.1f}G")
        if st.gpu_name:
            self.gauges["GPU"].set_value(st.gpu_util or 0, f"{st.gpu_temp}°" if st.gpu_temp else f"{st.gpu_util:.0f}%")
            self.gauges["VRAM"].set_value((st.vram_used_gb or 0) / (st.vram_total_gb or 1) * 100, f"{st.vram_used_gb:.1f}G")
        else:
            self.gauges["GPU"].set_value(0, "n/a")
            self.gauges["VRAM"].set_value(0, "n/a")
        bits = []
        if st.battery is not None:
            bits.append(f"PWR {st.battery:.0f}%{' +' if st.plugged else ''}")
        bits.append(time.strftime("%a %d %b  %H:%M:%S").upper())
        self.extra.setText("   //   ".join(bits))
