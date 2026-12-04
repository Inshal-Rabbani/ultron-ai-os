"""Insights page (V2.10): what the proactive scan found, the daily briefing, and notification preferences."""
from __future__ import annotations

import datetime as dt
import html
import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QSplitter, QTableWidget,
                               QTableWidgetItem, QTabWidget, QTextBrowser, QVBoxLayout, QWidget)

from jarvis.interface import theme
from jarvis.proactive.engine import get_proactive, parse_quiet
from jarvis.proactive.insights import CATEGORIES, LEVELS

LEVEL_COLORS = {"warning": theme.DANGER, "attention": theme.WARN, "info": theme.ACCENT}


class _Bridge(QObject):
    done = Signal(object, object)


def _when(ts) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%d %b %H:%M") if ts else ""


class InsightsPage(QWidget):
    open_page = Signal(str)          # the main window switches to that page
    prefs_changed = Signal()

    def __init__(self, services):
        super().__init__()
        self.s = services
        self.eng = get_proactive(services)
        self._rows: list[dict] = []
        self._bridge = _Bridge()
        self._bridge.done.connect(lambda cb, res: cb(res))
        lay = QVBoxLayout(self)
        from jarvis.interface.pages import page_title

        lay.addWidget(page_title(
            "Insights", "What JARVIS noticed: stalled projects, overdue to-dos, failing jobs, operational problems, "
                        "things waiting for your decision and skills worth learning. Each item shows its evidence. "
                        "Nothing is done until you accept it, and notifications follow your preferences."))
        top = QHBoxLayout()
        self.scan_btn = QPushButton("Scan now")
        self.scan_btn.clicked.connect(self.scan_now)
        self.brief_btn = QPushButton("Briefing")
        self.brief_btn.clicked.connect(self.show_briefing)
        self.status = QLabel()
        self.status.setObjectName("muted")
        top.addWidget(self.scan_btn)
        top.addWidget(self.brief_btn)
        top.addWidget(self.status, 1)
        lay.addLayout(top)
        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)
        self._build_open()
        self._build_history()
        self.brief_view = QTextBrowser()
        self.tabs.addTab(self.brief_view, "Briefing")
        self._build_prefs()
        self.tabs.currentChanged.connect(lambda _: self.refresh())
        self.refresh()

    # -- helpers ----------------------------------------------------------------------------------------------
    def _bg(self, fn, cb, busy: QPushButton | None = None) -> None:
        if busy is not None:
            busy.setEnabled(False)

        def run():
            try:
                res = fn()
            except Exception as e:  # noqa: BLE001
                res = e
            self._bridge.done.emit(lambda r: (busy.setEnabled(True) if busy is not None else None, cb(r)), res)
        threading.Thread(target=run, name="insights-ui", daemon=True).start()

    @staticmethod
    def _table(headers: list[str], stretch: int) -> QTableWidget:
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        t.verticalHeader().setVisible(False)
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        t.horizontalHeader().setSectionResizeMode(stretch, QHeaderView.Stretch)
        return t

    # -- open insights ----------------------------------------------------------------------------------------
    def _build_open(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        split = QSplitter(Qt.Vertical)
        self.table = self._table(["Level", "Area", "Insight", "Since", "Id"], 2)
        self.table.itemSelectionChanged.connect(self._show_selected)
        split.addWidget(self.table)
        bottom = QWidget()
        bl = QVBoxLayout(bottom)
        self.detail = QTextBrowser()
        bl.addWidget(self.detail, 1)
        row = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}
        for label, fn in (("Accept", self._accept), ("Snooze 3 days", lambda: self._snooze(3)),
                          ("Snooze 1 week", lambda: self._snooze(7)), ("Dismiss", self._dismiss)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            b.setEnabled(False)
            row.addWidget(b)
            self.buttons[label] = b
        row.addStretch()
        bl.addLayout(row)
        split.addWidget(bottom)
        split.setSizes([360, 260])
        lay.addWidget(split)
        self.open_tab = w
        self.tabs.addTab(w, "Open")

    def refresh(self):
        cur = self.tabs.currentWidget()
        if cur is self.open_tab:
            self._fill_open()
        elif cur is self.hist_tab:
            self._fill_history()
        elif cur is self.prefs_tab:
            self._load_prefs()
        last = self.eng.last_scan
        quiet = self.eng.why_quiet()
        self.status.setText(("Last scan " + _when(last["time"]) + f": {last['found']} found"
                             + (f", errors in {', '.join(last['errors'])}" if last.get("errors") else "")
                             if last else "Not scanned yet this session.")
                            + (f"  ·  Notifications paused: {quiet}" if quiet else ""))

    def _fill_open(self):
        sel = self.selected()
        self._rows = self.eng.insights.list(("open", "snoozed"))
        self.table.setRowCount(len(self._rows))
        for r, i in enumerate(self._rows):
            level = i["level"] + (" (snoozed)" if i["status"] == "snoozed" else "")
            vals = [level, CATEGORIES[i["category"]], i["title"], _when(i["first_seen"]), i["id"]]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c == 0:
                    item.setForeground(QColor(LEVEL_COLORS[i["level"]] if i["status"] == "open" else theme.MUTED))
                self.table.setItem(r, c, item)
        if sel:
            for r, i in enumerate(self._rows):
                if i["key"] == sel["key"]:
                    self.table.selectRow(r)
        self._show_selected()

    def selected(self) -> dict | None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return self._rows[rows[0].row()] if rows and rows[0].row() < len(self._rows) else None

    def _show_selected(self):
        i = self.selected()
        for b in self.buttons.values():
            b.setEnabled(i is not None)
        if not i:
            self.detail.setHtml("<p style='color:%s'>Select an insight to see its evidence.</p>" % theme.MUTED
                                if self._rows else "<p>Nothing needs your attention.</p>")
            return
        self.buttons["Accept"].setEnabled(bool(i["action"]))
        self.buttons["Accept"].setText(i["action"]["label"] if i["action"] else "Accept")
        parts = [f"<h3 style='color:{LEVEL_COLORS[i['level']]}'>{html.escape(i['title'])}</h3>"]
        if i["detail"]:
            parts.append(f"<p>{html.escape(i['detail'])}</p>")
        if i["evidence"]:
            parts.append(f"<p><b>Evidence:</b> {html.escape(i['evidence'])}</p>")
        parts.append(f"<p style='color:{theme.MUTED}'>Id {i['id']} · first seen {_when(i['first_seen'])} · last "
                     f"checked {_when(i['last_seen'])}"
                     + (f" · notified {_when(i['notified_at'])}" if i["notified_at"] else "")
                     + (f" · snoozed until {_when(i['snooze_until'])}" if i["status"] == "snoozed" else "") + "</p>")
        self.detail.setHtml("".join(parts))

    def accept_selected(self) -> tuple[str, object]:
        i = self.selected()
        if not i:
            raise ValueError("select an insight first")
        return self.eng.accept(i["id"], "ui")

    def _accept(self):
        i = self.selected()
        if not i or not i["action"]:
            return
        try:
            msg, task = self.accept_selected()
        except (ValueError, PermissionError, RuntimeError) as e:
            QMessageBox.warning(self, "Insights", str(e))
            return
        if i["action"]["kind"] == "open":
            self.open_page.emit(i["action"]["arg"])
        else:
            self.open_page.emit("Chat")         # the command and its progress appear in the chat
        self.refresh()

    def _snooze(self, days: int):
        i = self.selected()
        if i:
            self.eng.snooze(i["id"], days, "ui")
            self.refresh()

    def _dismiss(self):
        i = self.selected()
        if i:
            self.eng.dismiss(i["id"], "ui")
            self.refresh()

    def scan_now(self):
        self.status.setText("Scanning…")
        self._bg(lambda: self.eng.scan(notify=False), lambda r: (
            QMessageBox.warning(self, "Insights", f"Scan failed: {r}") if isinstance(r, Exception) else None,
            self.refresh()), self.scan_btn)

    def show_briefing(self):
        self.tabs.setCurrentWidget(self.brief_view)
        self.brief_view.setPlainText("Preparing the briefing…")
        self._bg(lambda: self.eng.briefing(), lambda r: (
            self.brief_view.setPlainText(f"Couldn't build the briefing: {r}" if isinstance(r, Exception) else r),
            self.refresh()), self.brief_btn)

    # -- history ---------------------------------------------------------------------------------------------
    def _build_history(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.hist = self._table(["Status", "Area", "Insight", "First seen", "Closed", "Id"], 2)
        lay.addWidget(self.hist, 1)
        lay.addWidget(QLabel("Recent notifications"))
        self.notif = QTextBrowser()
        lay.addWidget(self.notif, 1)
        self.hist_tab = w
        self.tabs.addTab(w, "History")

    def _fill_history(self):
        rows = self.eng.insights.list(("dismissed", "done", "resolved"), limit=300)
        rows.sort(key=lambda r: -(r["closed_at"] or 0))
        self.hist.setRowCount(len(rows))
        for r, i in enumerate(rows):
            for c, v in enumerate([i["status"], CATEGORIES[i["category"]], i["title"], _when(i["first_seen"]),
                                   _when(i["closed_at"]), i["id"]]):
                self.hist.setItem(r, c, QTableWidgetItem(v))
        self.notif.setPlainText("\n\n".join(f"{_when(n['ts'])}\n{n['text']}"
                                            for n in self.eng.insights.recent_log("notify", 30))
                                or "No notifications yet.")

    # -- preferences ---------------------------------------------------------------------------------------------
    def _build_prefs(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        form = QFormLayout()
        self.p_enabled = QCheckBox("Scan in the background")
        self.p_notify = QCheckBox("Notify me (tray and chat)")
        self.p_speak = QCheckBox("Also say notifications out loud")
        self.p_level = QComboBox()
        for lv in LEVELS:
            self.p_level.addItem({"info": "everything (info and up)", "attention": "needs attention and warnings",
                                  "warning": "warnings only"}[lv], lv)
        self.p_quiet = QLineEdit()
        self.p_quiet.setPlaceholderText("22:00-07:00 (empty: none)")
        self.p_max = QSpinBox()
        self.p_max.setRange(0, 50)
        self.p_remind = QSpinBox()
        self.p_remind.setRange(1, 60)
        self.p_remind.setSuffix(" days")
        self.p_scan = QSpinBox()
        self.p_scan.setRange(15, 24 * 60)
        self.p_scan.setSuffix(" min")
        self.p_stale = QSpinBox()
        self.p_stale.setRange(1, 365)
        self.p_stale.setSuffix(" days")
        for label, wid in (("", self.p_enabled), ("", self.p_notify), ("", self.p_speak),
                           ("Notify about", self.p_level), ("Quiet hours", self.p_quiet),
                           ("Max notifications per day", self.p_max), ("Remind again after", self.p_remind),
                           ("Scan every", self.p_scan), ("A project is stalled after", self.p_stale)):
            form.addRow(label, wid)
        lay.addLayout(form)
        lay.addWidget(QLabel("Areas to watch"))
        self.p_cats: dict[str, QCheckBox] = {}
        grid = QHBoxLayout()
        col = None
        for n, (k, label) in enumerate(CATEGORIES.items()):
            if n % 3 == 0:
                col = QVBoxLayout()
                grid.addLayout(col)
            cb = QCheckBox(label)
            col.addWidget(cb)
            self.p_cats[k] = cb
        grid.addStretch()
        lay.addLayout(grid)
        save = QPushButton("Save preferences")
        save.clicked.connect(self.save_prefs)
        lay.addWidget(save, 0, Qt.AlignLeft)
        lay.addStretch()
        self.prefs_tab = w
        self.tabs.addTab(w, "Preferences")

    def _load_prefs(self):
        c = self.eng.cfg()
        self.p_enabled.setChecked(bool(c["enabled"]))
        self.p_notify.setChecked(bool(c["notify"]))
        self.p_speak.setChecked(bool(c["speak"]))
        self.p_level.setCurrentIndex(max(0, self.p_level.findData(c["min_level"])))
        self.p_quiet.setText(c["quiet_hours"] or "")
        self.p_max.setValue(int(c["max_per_day"]))
        self.p_remind.setValue(int(c["remind_days"]))
        self.p_scan.setValue(int(c["scan_minutes"]))
        self.p_stale.setValue(int(c["project_stale_days"]))
        for k, cb in self.p_cats.items():
            cb.setChecked(bool(c["categories"].get(k, True)))

    def save_prefs(self) -> bool:
        quiet = self.p_quiet.text().strip()
        if quiet and not parse_quiet(quiet):
            QMessageBox.warning(self, "Insights", "Quiet hours look like 22:00-07:00.")
            return False
        vals = {"enabled": self.p_enabled.isChecked(), "notify": self.p_notify.isChecked(),
                "speak": self.p_speak.isChecked(), "min_level": self.p_level.currentData(), "quiet_hours": quiet,
                "max_per_day": self.p_max.value(), "remind_days": self.p_remind.value(),
                "scan_minutes": self.p_scan.value(), "project_stale_days": self.p_stale.value(),
                "categories": {k: cb.isChecked() for k, cb in self.p_cats.items()}}
        for k, v in vals.items():
            self.s.settings.set(f"proactive.{k}", v)
        self.s.audit.record("user", "settings.change", "proactive", "write", "ok", vals)
        self.prefs_changed.emit()
        self.refresh()
        return True
