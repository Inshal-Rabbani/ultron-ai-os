"""Objectives page (V2.13): start a complex objective, follow its phases and steps, answer its questions, resume,
cancel or delete it, and open its report. Every action here is the user's own click."""
from __future__ import annotations

import html
import os
import time

from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QHeaderView, QInputDialog, QLineEdit, QMessageBox,
                               QPushButton, QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget)

from jarvis.interface import theme
from jarvis.interface.pages import page_title
from jarvis.objectives import model as M
from jarvis.objectives.engine import get_objectives

COLORS = {M.COMPLETED: theme.OK, M.PARTIAL: theme.WARN, M.FAILED: theme.DANGER, M.CANCELLED: theme.MUTED,
          M.WAITING: theme.WARN, M.PAUSED: theme.WARN, M.RUNNING: theme.ACCENT, M.QUEUED: theme.MUTED}
ITEM_COLORS = {M.PASSED: theme.OK, M.ITEM_FAILED: theme.DANGER, M.SKIPPED: theme.MUTED, M.ITEM_CANCELLED: theme.MUTED,
               M.ITEM_RUNNING: theme.ACCENT, M.CHECKING: theme.ACCENT, M.REPAIRING: theme.WARN, M.PENDING: theme.MUTED}


def _ts(t: float | None) -> str:
    return time.strftime("%d %b %H:%M", time.localtime(t)) if t else ""


class ObjectivesPage(QWidget):
    def __init__(self, services):
        super().__init__()
        self.s = services
        self.engine = get_objectives(services)
        lay = QVBoxLayout(self)
        lay.addWidget(page_title(
            "Objectives", "Give JARVIS a larger goal. It writes a brief with acceptance criteria, researches if "
                          "needed, plans steps for the specialist agents (independent steps run in parallel), checks "
                          "every step against its tool output, repairs what fails, and reports what is and isn't "
                          "done. Approvals, spending and publishing rules stay in force."))
        top = QHBoxLayout()
        self.goal = QLineEdit()
        self.goal.setPlaceholderText("Describe an objective, e.g. build a script that sorts my Downloads folder "
                                     "by file type, with tests…")
        self.goal.returnPressed.connect(self._start)
        top.addWidget(self.goal, 1)
        b = QPushButton("Start objective")
        b.clicked.connect(self._start)
        top.addWidget(b)
        lay.addLayout(top)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Id", "Goal", "Status", "Phase", "Steps", "Updated"])
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemSelectionChanged.connect(self._show)
        lay.addWidget(self.table, 2)
        self.viewer = QTextBrowser()
        self.viewer.setObjectName("panel")
        lay.addWidget(self.viewer, 5)
        row = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}
        for label, fn in [("Answer…", self._answer), ("Resume", self._resume), ("Cancel", self._cancel),
                          ("Open report", self._open), ("Delete", self._delete)]:
            btn = QPushButton(label)
            btn.clicked.connect(fn)
            row.addWidget(btn)
            self.buttons[label] = btn
        row.addStretch()
        lay.addLayout(row)
        self._rows: list[dict] = []
        self.refresh()

    # -- view -----------------------------------------------------------------------------------------
    def refresh(self) -> None:
        sel = self.selected_id()
        self._rows = self.engine.list(100)
        self.table.setRowCount(len(self._rows))
        for i, o in enumerate(self._rows):
            c = M.counts(o)
            steps = f"{c.get(M.PASSED, 0)}/{len(o['items'])}" if o["items"] else "–"
            vals = [o["id"], o["goal"], M.STATUS_LABEL[o["status"]],
                    M.PHASE_LABEL.get(o["phase"], o["phase"]) if o["status"] not in M.FINAL else "", steps,
                    _ts(o["updated"])]
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if j == 1:
                    it.setToolTip(o["goal"])
                if j == 2:
                    it.setForeground(QColor(COLORS.get(o["status"], theme.TEXT)))
                self.table.setItem(i, j, it)
            if o["id"] == sel:
                self.table.selectRow(i)
        if not self._rows:
            self.viewer.setHtml(f"<span style='color:{theme.MUTED}'>No objectives yet. Type one above, or say "
                                "'objective: …' in the chat or by voice. Examples: 'build an automated YouTube "
                                "content production workflow', 'research the three best free note-taking apps and "
                                "write a comparison with sources'.</span>")
        elif sel:
            self._show()
        self._update_buttons()

    def selected_id(self) -> str | None:
        r = self.table.currentRow()
        if 0 <= r < len(self._rows) and self.table.selectionModel().isRowSelected(r, self.table.rootIndex()):
            return self._rows[r]["id"]
        return None

    def _selected(self) -> dict | None:
        oid = self.selected_id()
        return self.engine.get(oid) if oid else None

    def _update_buttons(self) -> None:
        o = self._selected()
        st = o["status"] if o else None
        self.buttons["Answer…"].setEnabled(st == M.WAITING)
        self.buttons["Resume"].setEnabled(st in (M.WAITING, M.PAUSED, M.PARTIAL, M.FAILED, M.CANCELLED))
        self.buttons["Resume"].setText("Retry failed steps" if st in (M.PARTIAL, M.FAILED) else "Resume")
        self.buttons["Cancel"].setEnabled(st in (M.RUNNING, M.QUEUED, M.WAITING, M.PAUSED))
        self.buttons["Open report"].setEnabled(bool(o and o["report_path"] and os.path.exists(o["report_path"])))
        self.buttons["Delete"].setEnabled(bool(o) and st not in (M.RUNNING, M.QUEUED))

    def _show(self) -> None:
        self._update_buttons()
        o = self._selected()
        if not o:
            return
        e = html.escape
        col = COLORS.get(o["status"], theme.TEXT)
        parts = [f"<b style='color:{col}'>{e(M.STATUS_LABEL[o['status']]).upper()}</b> · id {e(o['id'])}"
                 + (f" · {e(M.PHASE_LABEL.get(o['phase'], ''))}" if o["status"] not in M.FINAL else "")
                 + (f" · AI: {e(o['provider'])}" if o.get("provider") else ""),
                 f"<b>Goal:</b> {e(o['goal'])}"]
        u = o["understanding"]
        if u:
            parts.append(f"<b>Result:</b> {e(u['summary'])}")
            if o["status"] == M.WAITING and u["questions"]:
                parts.append(f"<b style='color:{theme.WARN}'>Waiting for your answer:</b><br>"
                             + "<br>".join(f"• {e(q)}" for q in u["questions"])
                             + "<br><i>Press Answer…, or Resume to go ahead with these assumptions:</i><br>"
                             + "<br>".join(f"• {e(a)}" for a in u["assumptions"]))
            res = {r["criterion"]: r for r in o["criteria_results"]}
            crit = []
            for c in u["criteria"]:
                r = res.get(c)
                mark = ("" if r is None else f"<b style='color:{theme.OK if r['met'] else theme.DANGER}'>"
                        f"{'met' if r['met'] else 'not met'}</b> ")
                crit.append(f"• {mark}{e(c)}" + (f"<br>&nbsp;&nbsp;<span style='color:{theme.MUTED}'>"
                                                  f"{e(r['evidence'])}</span>" if r and r["evidence"] else ""))
            parts.append("<b>Acceptance criteria:</b><br>" + "<br>".join(crit))
        if o["items"]:
            rows = []
            for it in o["items"]:
                c = ITEM_COLORS.get(it["status"], theme.TEXT)
                dep = f" · after {', '.join(map(str, it['depends_on']))}" if it["depends_on"] else ""
                appr = (f"<br>&nbsp;&nbsp;<span style='color:{theme.WARN}'>asks your approval for "
                        f"{e(', '.join(it['needs_approval']))}</span>" if it["needs_approval"] else "")
                rev = (f"<br>&nbsp;&nbsp;<span style='color:{theme.MUTED}'>review: {e(it['reason'])}</span>"
                       if it["reason"] else "")
                rows.append(f"{it['id']}. <b style='color:{c}'>{e(it['status'])}</b> {e(it['title'])} "
                            f"<span style='color:{theme.MUTED}'>[{e(it['agent'])}{dep} · attempts "
                            f"{it['attempts']}]</span>{appr}{rev}")
            parts.append("<b>Steps:</b><br>" + "<br>".join(rows))
        if o["summary"]:
            parts.append(f"<b>Summary:</b> {e(o['summary'])}")
        if o["next_steps"]:
            parts.append("<b>Next steps:</b><br>" + "<br>".join(f"• {e(s)}" for s in o["next_steps"]))
        if o["report_path"]:
            parts.append(f"<b>Report:</b> {e(o['report_path'])}")
        if o["error"]:
            parts.append(f"<b style='color:{theme.DANGER}'>Error:</b> {e(o['error'])}")
        log = o["log"][-12:]
        if log:
            parts.append("<b>Progress:</b><br>" + "<br>".join(
                f"<span style='color:{theme.MUTED}'>{_ts(x['ts'])}</span> {e(x['text']).replace(chr(10), '<br>')}"
                for x in reversed(log)))
        self.viewer.setHtml("<br><br>".join(parts))

    # -- actions ----------------------------------------------------------------------------------------
    def _start(self) -> None:
        text = self.goal.text().strip()
        if len(text) < 8:
            QMessageBox.information(self, "Objective", "Describe the objective in a sentence or two.")
            return
        orch = self.s.extras.get("orchestrator")
        if orch is not None:
            orch.handle(f"objective: {text}", "chat")
        else:
            self.engine.start(text)
        self.goal.clear()
        self.refresh()
        if self._rows:
            self.table.selectRow(0)

    def _act(self, fn) -> None:
        try:
            fn()
        except ValueError as e:
            QMessageBox.information(self, "Objective", str(e))
        self.refresh()

    def _answer(self) -> None:
        o = self._selected()
        if not o:
            return
        text, ok = QInputDialog.getMultiLineText(self, f"Objective {o['id']}", "Your answer:")
        if ok and text.strip():
            self._act(lambda: self.engine.resume(o["id"], text.strip()))

    def _resume(self) -> None:
        o = self._selected()
        if o:
            self._act(lambda: self.engine.resume(o["id"]))

    def _cancel(self) -> None:
        o = self._selected()
        if o and QMessageBox.question(self, "Cancel objective", f"Cancel objective {o['id']}? Finished steps are "
                                      "kept; you can resume it later.") == QMessageBox.Yes:
            self._act(lambda: self.engine.cancel(o["id"]))

    def _open(self) -> None:
        o = self._selected()
        if o and o["report_path"] and os.path.exists(o["report_path"]):
            os.startfile(o["report_path"])  # noqa: S606  (the user's click; a Markdown file in the workspace)

    def _delete(self) -> None:
        o = self._selected()
        if o and QMessageBox.question(self, "Delete objective", f"Delete objective {o['id']} and its history? "
                                      "Files it made stay in the workspace. This can't be undone.") == QMessageBox.Yes:
            self._act(lambda: self.engine.delete(o["id"]))
