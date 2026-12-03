"""Holographic HUD theme: cyan light on near-black glass, amber for highlights and the user's own lines."""

ACCENT = "#22d3ff"        # holographic cyan
ACCENT_SOFT = "#0b4a63"   # dim cyan (selections, pressed)
ACCENT_GLOW = "#8ff0ff"   # bright cyan (headlines, active)
AMBER = "#ffa53a"         # warm highlight (user, warnings of interest)
BG = "#02060b"
PANEL = "#04101a"
PANEL_2 = "#071a28"
BORDER = "#0f3a4f"
TEXT = "#d6f6ff"
MUTED = "#6aa3b8"
DANGER = "#ff3b4e"
WARN = "#ffb020"
OK = "#38f2b0"

FONT_HUD = "Bahnschrift"          # built into Windows 10/11; condensed technical look
FONT_MONO = "Cascadia Mono"

RISK_COLORS = {"read": OK, "write": ACCENT, "input": WARN, "execute": WARN, "destructive": DANGER,
               "external": DANGER, "financial": DANGER}
STATUS_COLORS = {"completed": OK, "unverified": WARN, "failed": DANGER, "cancelled": MUTED, "interrupted": WARN,
                 "running": ACCENT, "verifying": ACCENT, "planning": ACCENT, "queued": MUTED}

QSS = f"""
* {{ font-family: '{FONT_HUD}', 'Segoe UI'; font-size: 10pt; color: {TEXT}; }}
QMainWindow {{ background: {BG}; }}
QWidget {{ background: transparent; }}
QFrame#panel, QWidget#panel {{ background: rgba(4, 22, 34, 175); border: 1px solid rgba(34, 211, 255, 55); border-radius: 2px; }}
QLabel#h1 {{ font-size: 19pt; font-weight: 600; letter-spacing: 8px; color: {ACCENT_GLOW}; }}
QLabel#h2 {{ font-size: 10.5pt; font-weight: 600; letter-spacing: 4px; color: {ACCENT}; }}
QLabel#muted {{ color: {MUTED}; }}
QLabel#state {{ font-size: 12pt; font-weight: 600; letter-spacing: 6px; color: {ACCENT_GLOW}; }}
QLabel#clock {{ font-family: '{FONT_MONO}'; font-size: 9pt; color: {MUTED}; letter-spacing: 1px; }}
QPushButton {{ background: rgba(7, 34, 50, 200); border: 1px solid rgba(34, 211, 255, 70); border-radius: 2px;
    padding: 6px 12px; letter-spacing: 1px; }}
QPushButton:hover {{ border-color: {ACCENT}; background: rgba(12, 60, 84, 220); color: {ACCENT_GLOW}; }}
QPushButton:pressed {{ background: {ACCENT_SOFT}; }}
QPushButton:checked {{ background: rgba(34, 211, 255, 45); border-color: {ACCENT}; color: {ACCENT_GLOW}; }}
QPushButton:disabled {{ color: {MUTED}; }}
QPushButton#danger {{ background: rgba(70, 6, 16, 220); border: 1px solid {DANGER}; color: #ffd6db; font-weight: 700;
    letter-spacing: 3px; }}
QPushButton#danger:hover {{ background: rgba(110, 10, 26, 235); }}
QPushButton#primary {{ background: rgba(34, 211, 255, 40); border: 1px solid {ACCENT}; font-weight: 600; color: {ACCENT_GLOW}; }}
QPushButton#nav {{ text-align: left; padding: 5px 14px; border: none; border-left: 2px solid transparent;
    background: transparent; color: {MUTED}; letter-spacing: 2px; }}
QPushButton#nav:hover {{ color: {TEXT}; background: rgba(34, 211, 255, 18); }}
QPushButton#nav:checked {{ color: {ACCENT_GLOW}; border-left: 2px solid {ACCENT};
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 rgba(34,211,255,70), stop:1 rgba(34,211,255,0)); }}
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: rgba(5, 26, 40, 220); border: 1px solid rgba(34, 211, 255, 60); border-radius: 2px; padding: 6px;
    selection-background-color: {ACCENT_SOFT}; }}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {ACCENT}; }}
QTextBrowser {{ background: transparent; border: none; }}
QComboBox QAbstractItemView {{ background: {PANEL_2}; border: 1px solid {ACCENT_SOFT}; selection-background-color: {ACCENT_SOFT}; }}
QTreeWidget, QTableWidget, QListWidget {{ background: rgba(4, 18, 28, 200); border: 1px solid rgba(34, 211, 255, 45);
    border-radius: 2px; alternate-background-color: rgba(34, 211, 255, 10); gridline-color: {BORDER}; }}
QHeaderView::section {{ background: rgba(7, 34, 50, 230); color: {ACCENT}; border: none;
    border-bottom: 1px solid rgba(34, 211, 255, 80); padding: 6px; letter-spacing: 2px; }}
QTreeWidget::item:selected, QTableWidget::item:selected, QListWidget::item:selected {{ background: rgba(34, 211, 255, 50); }}
QTabWidget::pane {{ border: 1px solid rgba(34, 211, 255, 50); border-radius: 2px; top: -1px; }}
QTabBar::tab {{ background: rgba(7, 34, 50, 200); padding: 7px 16px; border: 1px solid rgba(34, 211, 255, 40);
    border-bottom: none; color: {MUTED}; letter-spacing: 2px; }}
QTabBar::tab:selected {{ color: {ACCENT_GLOW}; border-color: {ACCENT}; }}
QScrollBar:vertical {{ background: transparent; width: 7px; }}
QScrollBar::handle:vertical {{ background: rgba(34, 211, 255, 60); border-radius: 3px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {ACCENT}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar:horizontal {{ height: 7px; background: transparent; }}
QScrollBar::handle:horizontal {{ background: rgba(34, 211, 255, 60); border-radius: 3px; }}
QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid {ACCENT}; border-radius: 1px; background: transparent; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; }}
QProgressBar {{ background: rgba(34, 211, 255, 25); border: none; border-radius: 0; height: 4px; }}
QProgressBar::chunk {{ background: {ACCENT}; }}
QToolTip {{ background: {PANEL_2}; color: {TEXT}; border: 1px solid {ACCENT}; }}
QSplitter::handle {{ background: transparent; }}
QDialog {{ background: {PANEL}; }}
QScrollArea {{ background: transparent; border: none; }}
"""
