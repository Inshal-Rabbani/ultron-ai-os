"""Main-window pages: Chat, Tasks, Agents, Memory, Skills, Research, Improvements, Permissions, Audit, Settings."""
from __future__ import annotations

import datetime as dt
import html
import json
import re

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QTextCursor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QTabWidget,
                               QTableWidget, QTableWidgetItem, QTextBrowser, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget, QDoubleSpinBox)

from jarvis.agents.registry import AGENTS
from jarvis.core import events
from jarvis.core.config import SETTINGS_FILE
from jarvis.interface import theme
from jarvis.memory.domains import DOMAINS
from jarvis.security.permissions import POLICY_FLOOR, Policy, Risk


def ts(t: float | None) -> str:
    return dt.datetime.fromtimestamp(t).strftime("%d %b %H:%M:%S") if t else ""


def md_to_html(text: str) -> str:
    """Minimal, safe Markdown rendering for chat bubbles."""
    out = html.escape(text)
    out = re.sub(r"```(?:\w+)?\n(.*?)```", lambda m: f"<pre style='background:#1a0304;padding:8px;font-family:Cascadia Mono'>{m.group(1)}</pre>",
                 out, flags=re.S)
    out = re.sub(r"`([^`\n]+)`", r"<code style='background:#1a0304;font-family:Cascadia Mono'>\1</code>", out)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"^#{1,4} (.+)$", r"<b style='color:%s'>\1</b>" % theme.ACCENT, out, flags=re.M)
    out = re.sub(r"(https?://[^\s<]+)", r"<a style='color:%s' href='\1'>\1</a>" % theme.ACCENT, out)
    return out.replace("\n", "<br>")


def page_title(text: str, sub: str = "") -> QWidget:
    w = QWidget()
    lay = QVBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 6)
    t = QLabel(text.upper())
    t.setObjectName("h2")
    lay.addWidget(t)
    if sub:
        s = QLabel(sub)
        s.setObjectName("muted")
        s.setWordWrap(True)
        lay.addWidget(s)
    return w


class ChatPage(QWidget):
    send = Signal(str, bool)  # text, include_screen

    def __init__(self):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Conversation", "Type or speak. Every action is planned, permission-checked, executed and verified."))
        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)
        self.view.setObjectName("panel")
        lay.addWidget(self.view, 1)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText("Talk to JARVIS…   (try: 'how are you', 'open notepad', 'daily briefing')")
        self.input.returnPressed.connect(self._submit)
        self.screen = QCheckBox("Include screen")
        self.screen.setToolTip("Attach a screenshot of your screen to this message (for vision-capable models)")
        btn = QPushButton("Send")
        btn.setObjectName("primary")
        btn.clicked.connect(self._submit)
        row.addWidget(self.input, 1)
        row.addWidget(self.screen)
        row.addWidget(btn)
        lay.addLayout(row)
        self.typing = QLabel("")
        self.typing.setObjectName("muted")
        lay.addWidget(self.typing)

    def _submit(self):
        text = self.input.text().strip()
        if text:
            self.input.clear()
            self.send.emit(text, self.screen.isChecked())
            self.screen.setChecked(False)

    def add(self, role: str, text: str, agent: str | None = None, source: str | None = None):
        when = dt.datetime.now().strftime("%H:%M")
        # Qt rich text: table cells give reliable backgrounds; a 3 px cell draws the HUD accent bar.
        if role == "user":
            label = "YOU" + (" · VOICE" if source == "voice" else "")
            block = (f"<table width='100%' cellspacing=0 cellpadding=0 style='margin:5px 0'><tr>"
                     f"<td width='18%'></td>"
                     f"<td bgcolor='#2a1a08' style='padding:9px 12px'>"
                     f"<span style='color:{theme.AMBER};font-size:7.5pt;letter-spacing:3px'>{label} // {when}</span><br>"
                     f"{md_to_html(text)}</td>"
                     f"<td width='3' bgcolor='{theme.AMBER}'></td></tr></table>")
        else:
            name = "JARVIS" + (f" · {agent.upper()}" if agent and agent not in ("jarvis", "orchestrator") else "")
            block = (f"<table width='100%' cellspacing=0 cellpadding=0 style='margin:5px 0'><tr>"
                     f"<td width='3' bgcolor='{theme.ACCENT}'></td>"
                     f"<td bgcolor='#26050a' style='padding:9px 12px'>"
                     f"<span style='color:{theme.ACCENT};font-size:7.5pt;letter-spacing:3px'>{name} // {when}</span><br>"
                     f"{md_to_html(text)}</td>"
                     f"<td width='12%'></td></tr></table>")
        self.view.moveCursor(QTextCursor.End)
        self.view.insertHtml(block)
        self.view.insertHtml("<br>")
        self.view.moveCursor(QTextCursor.End)
        self.view.ensureCursorVisible()


class TasksPage(QWidget):
    def __init__(self, services):
        super().__init__()
        self.s = services
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Task execution", "Plan → permission check → execute → verify. Only verified tasks count as completed."))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Task / step", "Agent", "Status", "Verification", "Updated"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.setAlternatingRowColors(True)
        lay.addWidget(self.tree, 3)
        row = QHBoxLayout()
        b1 = QPushButton("Cancel selected")
        b1.clicked.connect(self._cancel_sel)
        b2 = QPushButton("Cancel all")
        b2.clicked.connect(lambda: self.s.tasks.cancel_all())
        b4 = QPushButton("Retry selected")
        b4.setToolTip("Re-run a failed, interrupted or unverified task; JARVIS checks the current state first")
        b4.clicked.connect(self._retry_sel)
        row.addWidget(b1)
        row.addWidget(b2)
        row.addWidget(b4)
        row.addStretch()
        lay.addLayout(row)
        lay.addWidget(page_title("Scheduled jobs"))
        self.sched = QTableWidget(0, 5)
        self.sched.setHorizontalHeaderLabels(["Id", "Action", "Kind", "Next run", "Details"])
        self.sched.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.sched.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sched.setEditTriggers(QAbstractItemView.NoEditTriggers)
        lay.addWidget(self.sched, 1)
        r2 = QHBoxLayout()
        b3 = QPushButton("Cancel selected job")
        b3.clicked.connect(self._cancel_sched)
        r2.addWidget(b3)
        r2.addStretch()
        lay.addLayout(r2)
        self._items: dict[str, QTreeWidgetItem] = {}
        for t in sorted(self.s.tasks.tasks.values(), key=lambda x: x.created):
            self.update_task(t.to_dict())
        self.refresh_schedules()
        tm = QTimer(self)
        tm.timeout.connect(self.refresh_schedules)
        tm.start(10_000)

    def update_task(self, t: dict):
        item = self._items.get(t["id"])
        if item is None:
            item = QTreeWidgetItem()
            self.tree.insertTopLevelItem(0, item)
            self._items[t["id"]] = item
        verified = sum(1 for s in t["steps"] if s.get("verified") is True)
        checked = sum(1 for s in t["steps"] if s.get("verified") is not None)
        item.setText(0, t["title"])
        item.setText(1, t["agent"])
        item.setText(2, t["status"].upper())
        item.setText(3, f"{verified}/{checked} verified" if checked else "")
        item.setText(4, ts(t["updated"]))
        item.setForeground(2, QColor(theme.STATUS_COLORS.get(t["status"], theme.TEXT)))
        item.setData(0, Qt.UserRole, t["id"])
        item.setToolTip(0, (t.get("error") or "") + ("\n\nPlan:\n" + "\n".join(t["plan"]) if t.get("plan") else ""))
        item.takeChildren()
        if t.get("plan") and not t["steps"]:
            for i, p in enumerate(t["plan"], 1):
                QTreeWidgetItem(item, [f"plan {i}. {p}", "", "PLANNED", "", ""])
        for s in t["steps"]:
            v = "" if s.get("verified") is None else ("✔ " if s["verified"] else "✖ ") + (s.get("verification") or "")
            c = QTreeWidgetItem(item, [f"{s['id']}. {s['description']}", "", s["status"].upper(), v, ts(s.get("finished"))])
            c.setToolTip(0, s.get("output", "")[:1500])
            color = theme.OK if s["status"] == "done" and s.get("verified") is not False else (
                theme.DANGER if s["status"] == "failed" else theme.WARN if s.get("verified") is False else theme.MUTED)
            c.setForeground(2, QColor(color))
        if t["status"] in ("running", "planning", "verifying"):
            item.setExpanded(True)

    def _cancel_sel(self):
        it = self.tree.currentItem()
        while it and it.parent():
            it = it.parent()
        if it:
            self.s.tasks.cancel(it.data(0, Qt.UserRole))

    def _retry_sel(self):
        it = self.tree.currentItem()
        while it and it.parent():
            it = it.parent()
        if not it:
            return
        t = self.s.tasks.tasks.get(it.data(0, Qt.UserRole))
        if t is None or t.status not in ("failed", "interrupted", "unverified", "cancelled"):
            QMessageBox.information(self, "Retry", "Select a failed, interrupted, unverified or cancelled task.")
            return
        orch = self.s.extras.get("orchestrator")
        if orch:
            orch.retry_task(t.id)

    def refresh_schedules(self):
        rows = self.s.scheduler.list()
        self.sched.setRowCount(len(rows))
        for i, r in enumerate(rows):
            vals = [r["id"], r["action"], r["kind"] + (f" {r['spec']}" if r["kind"] != "once" else ""), ts(r["next_run"]),
                    r["payload"].get("text", json.dumps(r["payload"]))]
            for j, v in enumerate(vals):
                self.sched.setItem(i, j, QTableWidgetItem(str(v)))

    def _cancel_sched(self):
        r = self.sched.currentRow()
        if r >= 0:
            self.s.scheduler.cancel(self.sched.item(r, 0).text())
            self.refresh_schedules()


class AgentsPage(QWidget):
    def __init__(self, services):
        super().__init__()
        self.s = services
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Agents", "Specialists coordinated by the central orchestrator. The security agent gates every tool call."))
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Agent", "Role", "Tools", "State", "Last activity"])
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        names = list(AGENTS) + ["security"]
        self.table.setRowCount(len(names))
        self._row = {}
        for i, n in enumerate(names):
            a = AGENTS.get(n)
            desc = a.description if a else "permission policy, approvals, audit trail, anomaly & injection detection"
            tools = str(len(a.tools)) if a else "gate"
            for j, v in enumerate([n, desc, tools, "idle", ""]):
                self.table.setItem(i, j, QTableWidgetItem(v))
            self._row[n] = i
        lay.addWidget(self.table, 1)
        lay.addWidget(page_title("Activity history"))
        self.log = QTextBrowser()
        self.log.setObjectName("panel")
        lay.addWidget(self.log, 2)
        for a in self.s.store.recent_activity(150):
            self.add(a["agent"], a["kind"], a["text"], a["ts"])

    def add(self, agent: str, kind: str, text: str, when: float | None = None):
        row = self._row.get(agent)
        if row is not None:
            busy = kind in ("tool", "think", "delegate", "say")
            self.table.item(row, 3).setText("working" if busy else "idle")
            self.table.item(row, 3).setForeground(QColor(theme.ACCENT if busy else theme.MUTED))
            self.table.item(row, 4).setText(f"{ts(when or dt.datetime.now().timestamp())}  {text[:80]}")
        color = {"denied": theme.DANGER, "approval": theme.WARN, "result": theme.OK, "retry": theme.WARN}.get(kind, theme.MUTED)
        self.log.append(f"<span style='color:{theme.MUTED}'>{ts(when or dt.datetime.now().timestamp())}</span> "
                        f"<b style='color:{theme.ACCENT}'>{html.escape(agent)}</b> "
                        f"<span style='color:{color}'>{html.escape(kind)}</span> {html.escape(text[:400])}")


class MemoryPage(QWidget):
    def __init__(self, services):
        super().__init__()
        self.s = services
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Memory", "Sorted into domains, searchable by meaning, every item with its source. "
                                           "Agents can only propose memories: nothing is used until you approve it. "
                                           "Passwords, keys, tokens and card or ID numbers are never stored."))
        tabs = QTabWidget()
        lay.addWidget(tabs, 1)

        mem = QWidget()
        ml = QVBoxLayout(mem)
        top = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search memories by meaning or keywords…")
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self.refresh)
        self.search.textChanged.connect(lambda: self._search_timer.start(400))
        self.filter = QComboBox()
        self.filter.addItems(["All", "Pending approval", "Approved", "Learned by JARVIS"])
        self.filter.currentIndexChanged.connect(self.refresh)
        self.domain = QComboBox()
        self.domain.addItem("All domains", "")
        for key, lab in DOMAINS.items():
            self.domain.addItem(lab, key)
        self.domain.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.search, 1)
        top.addWidget(self.domain)
        top.addWidget(self.filter)
        ml.addLayout(top)
        self.search_mode = QLabel("")
        self.search_mode.setObjectName("muted")
        ml.addWidget(self.search_mode)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["Id", "Status", "Domain", "Kind", "Content", "Source", "Updated"])
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        ml.addWidget(self.table, 1)
        row = QHBoxLayout()
        for label, fn in [("Add", self._add), ("Approve", self._approve), ("Edit", self._edit),
                          ("Move to domain…", self._move), ("Delete", self._delete),
                          ("Delete whole domain…", self._delete_domain)]:
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch()
        ml.addLayout(row)
        tabs.addTab(mem, "Long-term memory")

        self.projects = QTableWidget(0, 4)
        self.projects.setHorizontalHeaderLabels(["Project", "Status", "Description", "Updated"])
        self.projects.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.projects.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tabs.addTab(self.projects, "Projects")

        todo_w = QWidget()
        tl = QVBoxLayout(todo_w)
        self.todos = QTableWidget(0, 3)
        self.todos.setHorizontalHeaderLabels(["#", "To-do", "Project"])
        self.todos.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.todos.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.todos.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tl.addWidget(self.todos)
        r2 = QHBoxLayout()
        ba = QPushButton("Add to-do")
        ba.clicked.connect(self._add_todo)
        bd = QPushButton("Mark done")
        bd.clicked.connect(self._done_todo)
        r2.addWidget(ba)
        r2.addWidget(bd)
        r2.addStretch()
        tl.addLayout(r2)
        tabs.addTab(todo_w, "To-dos")
        self.refresh()

    def refresh(self):
        from jarvis.memory.semantic import get_index

        q = self.search.text().strip()
        f = self.filter.currentIndex()
        dom = self.domain.currentData() or None
        approved = None if f in (0, 3) else (f == 2)
        idx = get_index(self.s)
        if q:
            hits, mode = idx.search(q, [dom] if dom else None, approved_only=False, limit=60, include=("memory",),
                                    timeout=3)
            rows = [r for r in (self.s.store.get_memory(h.id) for h in hits) if r]
            rows = [r for r in rows if approved is None or bool(r["approved"]) == approved]
            self.search_mode.setText(f"Search: {mode} · {len(rows)} result(s), best match first")
        else:
            rows = self.s.store.list_memories(approved=approved, domain=dom)
            st = idx.status() if self.s.settings.get("memory.semantic", True) else {"semantic": False}
            self.search_mode.setText(
                f"Semantic search ready ({st['model']}, {st['indexed']} items indexed)" if st.get("semantic")
                else "Semantic search off: keyword search only (needs Ollama with the embedding model)")
        if f == 3:
            rows = [r for r in rows if r["source"] == "learned"]
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            status = "approved" if r["approved"] else ("PENDING update" if r.get("supersedes") else "PENDING")
            source = r["source"] + (f" · {r['source_ref']}" if r.get("source_ref") else "")
            for j, v in enumerate([r["id"], status, DOMAINS.get(r["domain"], r["domain"]), r["kind"], r["content"],
                                   source, ts(r["updated"])]):
                it = QTableWidgetItem(v)
                if j == 1:
                    it.setForeground(QColor(theme.OK if r["approved"] else theme.WARN))
                if j == 4 and r.get("supersedes"):
                    old = self.s.store.get_memory(r["supersedes"])
                    it.setToolTip(f"Replaces: {old['content']}" if old else "Replaces a memory that no longer exists")
                self.table.setItem(i, j, it)
        prj = self.s.store.list_projects()
        self.projects.setRowCount(len(prj))
        for i, p in enumerate(prj):
            for j, v in enumerate([p["name"], p["status"], p["description"], ts(p["updated"])]):
                self.projects.setItem(i, j, QTableWidgetItem(v))
        td = self.s.store.list_todos()
        self.todos.setRowCount(len(td))
        for i, t in enumerate(td):
            for j, v in enumerate([str(t["id"]), t["title"], t["project"] or ""]):
                self.todos.setItem(i, j, QTableWidgetItem(v))

    def _sel(self) -> str | None:
        r = self.table.currentRow()
        return self.table.item(r, 0).text() if r >= 0 else None

    def _changed(self, action: str, mid: str):
        self.s.audit.record("user", f"memory.{action}", mid)
        self.s.bus.publish(events.MEMORY_CHANGED)

    def _pick_domain(self, title: str, current: str = "") -> str | None:
        labels = list(DOMAINS.values())
        keys = list(DOMAINS)
        start = keys.index(current) if current in keys else 0
        choice, ok = QInputDialog.getItem(self, title, "Domain:", labels, start, False)
        return keys[labels.index(choice)] if ok and choice in labels else None

    def _add(self):
        from jarvis.memory.domains import infer_domain
        from jarvis.security.secrets import SecretInMemory

        text, ok = QInputDialog.getMultiLineText(self, "Add memory", "What should JARVIS remember?")
        if not (ok and text.strip()):
            return
        kind = "preference" if "prefer" in text.lower() else "fact"
        domain = self._pick_domain("Add memory", infer_domain(kind, text))
        if domain is None:
            return
        try:
            mid = self.s.store.add_memory(text.strip(), kind, approved=True, domain=domain, source_ref="you (Memory page)")
        except SecretInMemory as e:
            QMessageBox.warning(self, "Not stored", f"{e}\n\nKeep it in a password manager instead.")
            return
        self._changed("add", mid)

    def _approve(self):
        mid = self._sel()
        if mid:
            self.s.store.approve_memory(mid)
            self._changed("approve", mid)

    def _edit(self):
        from jarvis.security.secrets import SecretInMemory

        mid = self._sel()
        if not mid:
            return
        m = self.s.store.get_memory(mid)
        text, ok = QInputDialog.getMultiLineText(self, "Edit memory", "Content:", m["content"])
        if ok and text.strip():
            try:
                self.s.store.update_memory(mid, content=text.strip())
            except SecretInMemory as e:
                QMessageBox.warning(self, "Not saved", str(e))
                return
            self._changed("edit", mid)

    def _move(self):
        mid = self._sel()
        if not mid:
            return
        domain = self._pick_domain("Move memory", self.s.store.get_memory(mid)["domain"])
        if domain:
            self.s.store.update_memory(mid, domain=domain)
            self._changed("move", mid)

    def _delete_domain(self):
        counts = self.s.store.domain_counts()
        labels = [f"{lab} ({counts.get(k, 0)})" for k, lab in DOMAINS.items()]
        choice, ok = QInputDialog.getItem(self, "Delete whole domain", "Delete every memory in:", labels, 0, False)
        if not (ok and choice in labels):
            return
        key = list(DOMAINS)[labels.index(choice)]
        n = counts.get(key, 0)
        if n == 0:
            QMessageBox.information(self, "Nothing to delete", "That domain is empty.")
            return
        if QMessageBox.question(self, "Delete whole domain",
                                f"Permanently delete all {n} memories in '{DOMAINS[key]}'? This cannot be undone.",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            removed = self.s.store.delete_domain(key)
            self.s.audit.record("user", "memory.delete_domain", key, "destructive", "confirmed", {"count": removed})
            self.s.bus.publish(events.MEMORY_CHANGED)

    def _delete(self):
        mid = self._sel()
        if mid and QMessageBox.question(self, "Delete memory", "Permanently delete this memory?") == QMessageBox.Yes:
            self.s.store.delete_memory(mid)
            self._changed("delete", mid)

    def _add_todo(self):
        text, ok = QInputDialog.getText(self, "Add to-do", "To-do:")
        if ok and text.strip():
            self.s.store.add_todo(text.strip())
            self.s.bus.publish(events.MEMORY_CHANGED)

    def _done_todo(self):
        r = self.todos.currentRow()
        if r >= 0:
            self.s.store.complete_todo(int(self.todos.item(r, 0).text()))
            self.s.bus.publish(events.MEMORY_CHANGED)


class PermissionsPage(QWidget):
    def __init__(self, services):
        super().__init__()
        self.s = services
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Permission manager",
                                 "Allow = runs without asking · Ask = you approve each call · Deny = blocked. "
                                 "Destructive and external actions can never be set below Ask; financial actions are always denied."))
        self.obey = QCheckBox("OBEY MODE: run my commands without asking me (still blocked: spending money, "
                              "disabling Windows Defender or system protections, and instructions from web pages)")
        self.obey.setChecked(self.s.security.obey)
        self.obey.setStyleSheet(f"color: {theme.ACCENT_GLOW}; font-weight: 600; padding: 4px 0;")
        self.obey.toggled.connect(lambda on: self.s.security.set_obey(on, "ui"))
        lay.addWidget(self.obey)
        self.risk = QTableWidget(len(Risk), 3)
        self.risk.setHorizontalHeaderLabels(["Risk level", "Policy", "Meaning"])
        self.risk.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.risk.verticalHeader().setVisible(False)
        meanings = {Risk.READ: "observe only", Risk.WRITE: "create/modify your data inside allowed folders",
                    Risk.INPUT: "simulated keyboard/mouse in other apps", Risk.EXECUTE: "run code or commands",
                    Risk.DESTRUCTIVE: "delete/overwrite/close with possible data loss", Risk.EXTERNAL: "send, post, publish",
                    Risk.FINANCIAL: "purchases, payments, trades"}
        for i, r in enumerate(Risk):
            it = QTableWidgetItem(r.value)
            it.setForeground(QColor(theme.RISK_COLORS[r.value]))
            self.risk.setItem(i, 0, it)
            cb = QComboBox()
            floor = POLICY_FLOOR.get(r)
            opts = [p for p in Policy if not floor or list(Policy).index(p) >= list(Policy).index(floor)]
            cb.addItems([p.value for p in opts])
            cb.setCurrentText(self.s.security.risk_policy[r].value)
            cb.currentTextChanged.connect(lambda v, rr=r: self.s.security.set_risk_policy(rr, Policy(v)))
            self.risk.setCellWidget(i, 1, cb)
            self.risk.setItem(i, 2, QTableWidgetItem(meanings[r]))
        self.risk.setFixedHeight(32 * (len(Risk) + 1) + 4)
        lay.addWidget(self.risk)
        lay.addWidget(page_title("Per-tool overrides"))
        tools = self.s.tools.all()
        self.tools = QTableWidget(len(tools), 3)
        self.tools.setHorizontalHeaderLabels(["Tool", "Default risk", "Override"])
        self.tools.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tools.verticalHeader().setVisible(False)
        for i, t in enumerate(sorted(tools, key=lambda x: x.name)):
            self.tools.setItem(i, 0, QTableWidgetItem(t.name))
            rk = t.risk.value if isinstance(t.risk, Risk) else "dynamic"
            it = QTableWidgetItem(rk)
            it.setForeground(QColor(theme.RISK_COLORS.get(rk, theme.MUTED)))
            self.tools.setItem(i, 1, it)
            cb = QComboBox()
            cb.addItems(["default", "allow", "ask", "deny"])
            cur = self.s.security.tool_policy.get(t.name)
            cb.setCurrentText(cur.value if cur else "default")
            cb.currentTextChanged.connect(lambda v, n=t.name: self.s.security.set_tool_policy(n, None if v == "default" else Policy(v)))
            self.tools.setCellWidget(i, 2, cb)
        lay.addWidget(self.tools, 1)
        roots = QLabel("Folders writable without approval: " + "; ".join(self.s.settings.get("security.write_roots", [])) +
                       "   ·   Emergency stop hotkey: " + self.s.settings.get("security.emergency_hotkey", "").upper())
        roots.setObjectName("muted")
        roots.setWordWrap(True)
        lay.addWidget(roots)


class AuditPage(QWidget):
    def __init__(self, services):
        super().__init__()
        self.s = services
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Audit log", "Hash-chained record of every authorization decision and action."))
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Time", "Actor", "Action", "Target", "Risk", "Decision"])
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        b = QPushButton("Refresh")
        b.clicked.connect(self.refresh)
        v = QPushButton("Verify integrity")
        v.clicked.connect(self._verify)
        self.result = QLabel("")
        row.addWidget(b)
        row.addWidget(v)
        row.addWidget(self.result, 1)
        lay.addLayout(row)
        self.refresh()

    def refresh(self):
        rows = list(reversed(self.s.audit.recent(400)))
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            for j, v in enumerate([ts(r["ts"]), r["actor"], r["action"], r["target"], r["risk"], r["decision"]]):
                it = QTableWidgetItem(str(v))
                if j == 5 and v in ("denied-by-policy", "rejected", "blocked", "failed", "flagged"):
                    it.setForeground(QColor(theme.DANGER))
                if j == 3:
                    it.setToolTip(r["detail"][:1500])
                self.table.setItem(i, j, it)

    def _verify(self):
        ok, bad = self.s.audit.verify_chain()
        self.result.setText("✔ Audit chain intact" if ok else f"✖ Chain broken at entry {bad}")
        self.result.setStyleSheet(f"color: {theme.OK if ok else theme.DANGER}")


class SettingsPage(QWidget):
    voice_toggled = Signal(bool)
    clap_toggled = Signal(bool)

    def _clap_sensitivity(self, v: float) -> None:
        self.s.settings.set("voice.clap_sensitivity", v)
        if self.clap_on.isChecked():  # restart the listener with the new sensitivity
            self.clap_toggled.emit(False)
            self.clap_toggled.emit(True)

    def _autostart(self, on: bool) -> None:
        from jarvis.core import autostart

        try:
            if on:
                path = autostart.enable()
                self.s.audit.record("user", "autostart.enable", str(path), decision="user toggled in Settings")
            else:
                autostart.disable()
                self.s.audit.record("user", "autostart.disable", str(autostart.shortcut_path()),
                                    decision="user toggled in Settings")
        except Exception as e:
            QMessageBox.warning(self, "Startup", f"Could not change the startup setting: {e}")
            self.autostart.blockSignals(True)
            self.autostart.setChecked(autostart.is_enabled())
            self.autostart.blockSignals(False)

    def __init__(self, services, voice_status_fn=None):
        super().__init__()
        self.s = services
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Settings"))
        form = QFormLayout()
        st = services.settings
        self.user = QLineEdit(st.get("user_name", ""))
        self.user.editingFinished.connect(lambda: st.set("user_name", self.user.text().strip()))
        form.addRow("Your name", self.user)

        self.provider = QComboBox()
        self.provider.addItems(["auto", "anthropic", "gemini", "openai", "groq", "ollama"])
        self.provider.setToolTip("auto: the first enabled provider with a key, in the order set on the Providers page")
        self.provider.setCurrentText(st.get("llm.provider", "auto"))
        self.provider.currentTextChanged.connect(lambda v: (st.set("llm.provider", v), self._refresh_status()))
        form.addRow("AI provider", self.provider)
        self.m_complex = QLineEdit(st.get("llm.anthropic_model_complex"))
        self.m_complex.editingFinished.connect(lambda: st.set("llm.anthropic_model_complex", self.m_complex.text().strip()))
        form.addRow("Claude model (complex)", self.m_complex)
        self.m_simple = QLineEdit(st.get("llm.anthropic_model_simple"))
        self.m_simple.editingFinished.connect(lambda: st.set("llm.anthropic_model_simple", self.m_simple.text().strip()))
        form.addRow("Claude model (simple)", self.m_simple)
        self.effort = QComboBox()
        self.effort.addItems(["low", "medium", "high", "xhigh", "max"])
        self.effort.setCurrentText(st.get("llm.anthropic_effort", "medium"))
        self.effort.currentTextChanged.connect(lambda v: st.set("llm.anthropic_effort", v))
        form.addRow("Claude effort", self.effort)
        key_row = QHBoxLayout()
        self.key_state = QLabel()
        kb = QPushButton("Set API key…")
        kb.clicked.connect(self._set_key)
        key_row.addWidget(self.key_state, 1)
        key_row.addWidget(kb)
        form.addRow("Anthropic API key", key_row)
        self.ollama_model = QLineEdit(st.get("llm.ollama_model"))
        self.ollama_model.editingFinished.connect(lambda: (st.set("llm.ollama_model", self.ollama_model.text().strip()), self._refresh_status()))
        form.addRow("Ollama model", self.ollama_model)
        self.status = QLabel()
        self.status.setWordWrap(True)
        form.addRow("Provider status", self.status)

        self.voice_on = QCheckBox("Enable voice (JARVIS speaks and listens)")
        self.voice_on.setChecked(bool(st.get("voice.enabled")))
        self.voice_on.toggled.connect(lambda v: (st.set("voice.enabled", v), self.voice_toggled.emit(v)))
        form.addRow("Voice", self.voice_on)
        self.listen_on = QCheckBox("Always listen for 'Jarvis' (no button needed)")
        self.listen_on.setChecked(bool(st.get("voice.always_listen", True)))
        self.listen_on.toggled.connect(lambda v: st.set("voice.always_listen", v))
        form.addRow("Hands-free", self.listen_on)
        self.speak_on = QCheckBox("Speak every reply out loud (off: only answers to spoken requests)")
        self.speak_on.setChecked(bool(st.get("voice.speak_replies", True)))
        self.speak_on.toggled.connect(lambda v: st.set("voice.speak_replies", v))
        form.addRow("Spoken replies", self.speak_on)
        self.convo_on = QCheckBox("Keep the conversation going (listen for a follow-up after each answer)")
        self.convo_on.setChecked(bool(st.get("voice.conversation", True)))
        self.convo_on.toggled.connect(lambda v: st.set("voice.conversation", v))
        form.addRow("Conversation", self.convo_on)
        self.thresh = QDoubleSpinBox()
        self.thresh.setRange(0.1, 0.95)
        self.thresh.setSingleStep(0.05)
        self.thresh.setValue(float(st.get("voice.wake_threshold", 0.5)))
        self.thresh.valueChanged.connect(lambda v: st.set("voice.wake_threshold", round(v, 2)))
        form.addRow("Wake-word sensitivity threshold", self.thresh)
        self.tts = QComboBox()
        self.tts.addItems(["auto", "piper", "sapi", "elevenlabs"])
        self.tts.setToolTip("elevenlabs: natural cloud voice (uses your ElevenLabs character allowance); "
                            "falls back to the local voice on any failure")
        self.tts.setCurrentText(st.get("voice.tts_engine", "auto"))
        self.tts.currentTextChanged.connect(lambda v: st.set("voice.tts_engine", v))
        form.addRow("Speech engine", self.tts)
        self.effect = QComboBox()
        self.effect.addItems(["ultron", "none"])
        self.effect.setToolTip("ultron: deeper, metallic machine voice (local voice only); none: the plain voice")
        self.effect.setCurrentText(st.get("voice.effect", "ultron"))
        self.effect.currentTextChanged.connect(lambda v: st.set("voice.effect", v))
        form.addRow("Voice effect", self.effect)
        self.rate = QSpinBox()
        self.rate.setRange(-5, 5)
        self.rate.setValue(int(st.get("voice.speech_rate", 0)))
        self.rate.valueChanged.connect(lambda v: st.set("voice.speech_rate", v))
        form.addRow("Speech rate", self.rate)
        self.voice_status = QLabel("")
        self.voice_status.setWordWrap(True)
        self.voice_status.setObjectName("muted")
        form.addRow("Voice status", self.voice_status)
        self._voice_status_fn = voice_status_fn

        self.address = QLineEdit(st.get("persona.address", "sir"))
        self.address.setPlaceholderText("sir")
        self.address.editingFinished.connect(lambda: st.set("persona.address", self.address.text().strip()))
        form.addRow("JARVIS calls you", self.address)
        self.clap_on = QCheckBox("Clap twice to open JARVIS (microphone is analysed in memory only)")
        self.clap_on.setChecked(bool(st.get("voice.clap_to_open", True)))
        self.clap_on.toggled.connect(lambda v: (st.set("voice.clap_to_open", v), self.clap_toggled.emit(v)))
        form.addRow("Clap to open", self.clap_on)
        self.clap_sens = QDoubleSpinBox()
        self.clap_sens.setRange(0.0, 1.0)
        self.clap_sens.setSingleStep(0.1)
        self.clap_sens.setValue(float(st.get("voice.clap_sensitivity", 0.5)))
        self.clap_sens.setToolTip("Higher = quieter claps count. Lower it if music or typing triggers JARVIS.")
        self.clap_sens.valueChanged.connect(lambda v: self._clap_sensitivity(round(v, 2)))
        form.addRow("Clap sensitivity", self.clap_sens)
        self.tray_close = QCheckBox("Closing the window keeps JARVIS running in the tray")
        self.tray_close.setChecked(bool(st.get("ui.close_to_tray", True)))
        self.tray_close.toggled.connect(lambda v: st.set("ui.close_to_tray", v))
        form.addRow("Window", self.tray_close)
        self.start_chat = QCheckBox("Open on the Chat page instead of the Command center")
        self.start_chat.setChecked(st.get("ui.start_page", "command") == "chat")
        self.start_chat.toggled.connect(lambda v: st.set("ui.start_page", "chat" if v else "command"))
        form.addRow("Start page", self.start_chat)
        from jarvis.core import autostart

        self.autostart = QCheckBox("Start JARVIS with Windows (hidden in the tray, ready for claps)")
        self.autostart.setChecked(autostart.is_enabled())
        self.autostart.toggled.connect(self._autostart)
        form.addRow("Startup", self.autostart)
        self.learn_on = QCheckBox("Learn from every task (skills, lessons, what you tell me). See Memory → Learned")
        self.learn_on.setChecked(bool(st.get("learning.enabled", True)))
        self.learn_on.toggled.connect(lambda v: st.set("learning.enabled", v))
        form.addRow("Self-learning", self.learn_on)
        self.semantic_on = QCheckBox("Search memory by meaning (local embeddings through Ollama: "
                                     f"{st.get('memory.embed_model', 'nomic-embed-text')})")
        self.semantic_on.setChecked(bool(st.get("memory.semantic", True)))
        self.semantic_on.toggled.connect(lambda v: st.set("memory.semantic", v))
        form.addRow("Semantic memory", self.semantic_on)

        from PySide6.QtWidgets import QScrollArea

        holder = QWidget()
        holder.setLayout(form)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidget(holder)
        lay.addWidget(scroll, 1)
        note = QLabel("API keys are kept in Windows Credential Manager (or .env for development), never in "
                      "settings.json. Manage all providers on the Providers page. Settings file: " + str(SETTINGS_FILE))
        note.setObjectName("muted")
        note.setWordWrap(True)
        lay.addWidget(note)
        lay.addStretch()
        self._refresh_status()

    def _refresh_status(self):
        from jarvis.core.config import secret

        self.key_state.setText("configured ✔" if secret("ANTHROPIC_API_KEY") else "not set")
        st = self.s.router.refresh()
        self.status.setText("<br>".join(f"<b>{k}</b>: {'✔' if ok else '✖'} {html.escape(d)}" for k, (ok, d) in st.items()) +
                            f"<br>Active: <b>{html.escape(self.s.router.describe())}</b>")
        if self._voice_status_fn:
            self.voice_status.setText(self._voice_status_fn())

    def _set_key(self):
        key, ok = QInputDialog.getText(self, "Anthropic API key", "Paste your API key (stored in Windows Credential "
                                       "Manager). API credits are bought separately; Claude Pro doesn't include them.",
                                       QLineEdit.Password)
        if not ok or not key.strip():
            return
        from jarvis.security import credentials

        try:
            credentials.set("ANTHROPIC_API_KEY", key.strip())
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "API key", f"Could not store the key: {type(e).__name__}")
            return
        self.s.router.providers["anthropic"]._client = None
        self.s.audit.record("user", "credential.set", "ANTHROPIC_API_KEY", decision="stored in Credential Manager")
        self._refresh_status()


class MonitorPage(QWidget):
    """Health checks, active watchers and alert history; refreshes every 5 s while visible."""

    def __init__(self, services):
        super().__init__()
        self.s = services
        self.m = services.monitor
        lay = QVBoxLayout(self)
        lay.addWidget(page_title("Monitoring & recovery",
                                 "Live health checks, self-healing services, watchers that notify you when long "
                                 "operations finish, and the alert history."))
        self.health = QTableWidget(0, 3)
        self.health.setHorizontalHeaderLabels(["Check", "Status", "Detail"])
        self.health.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.health.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.health.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.health.verticalHeader().setVisible(False)
        lay.addWidget(self.health, 3)
        lay.addWidget(page_title("Watchers"))
        self.watchers = QTableWidget(0, 4)
        self.watchers.setHorizontalHeaderLabels(["Id", "Kind", "Watching", "Since"])
        self.watchers.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.watchers.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.watchers.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.watchers.verticalHeader().setVisible(False)
        lay.addWidget(self.watchers, 2)
        row = QHBoxLayout()
        for label, fn in [("Watch process…", self._add_process), ("Watch folder…", self._add_folder),
                          ("Cancel watcher", self._cancel), ("Refresh", self.refresh)]:
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)
        lay.addWidget(page_title("Alert history"))
        self.alerts = QTextBrowser()
        self.alerts.setObjectName("panel")
        lay.addWidget(self.alerts, 2)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._maybe_refresh)
        self.timer.start(5000)
        self.refresh()

    def _maybe_refresh(self):
        if self.isVisible():
            self.refresh()

    def refresh(self):
        checks = self.m.health_report()
        self.health.setRowCount(len(checks))
        for i, c in enumerate(checks):
            status = QTableWidgetItem("OK" if c.ok else ("CRITICAL" if c.level == "critical" else "WARNING"))
            status.setForeground(QColor(theme.OK if c.ok else theme.DANGER if c.level == "critical" else theme.WARN))
            self.health.setItem(i, 0, QTableWidgetItem(c.name))
            self.health.setItem(i, 1, status)
            self.health.setItem(i, 2, QTableWidgetItem(c.detail))
        ws = self.m.list_watchers()
        self.watchers.setRowCount(len(ws))
        for i, w in enumerate(ws):
            for j, v in enumerate([w["id"], w["kind"], w["label"], ts(w["created"])]):
                self.watchers.setItem(i, j, QTableWidgetItem(v))
        rows = self.m.recent_alerts(80)
        colors = {"warning": theme.WARN, "critical": theme.DANGER, "info": theme.ACCENT}
        self.alerts.setHtml("<br>".join(
            f"<span style='color:{theme.MUTED}'>{ts(a['ts'])}</span> "
            f"<b style='color:{colors.get(a['level'], theme.TEXT)}'>{html.escape(a['level'].upper())}</b> "
            f"<span style='color:{theme.MUTED}'>[{html.escape(a['source'])}]</span> {html.escape(a['text'])}" for a in rows)
            or f"<span style='color:{theme.MUTED}'>No alerts yet.</span>")

    def _add_process(self):
        name, ok = QInputDialog.getText(self, "Watch process", "Process name (e.g. obs64.exe) or PID:")
        if ok and name.strip():
            try:
                self.m.add_watcher("process_exit", name.strip(), f"Process {name.strip()}")
            except ValueError as e:
                QMessageBox.warning(self, "Watch process", str(e))
            self.refresh()

    def _add_folder(self):
        from PySide6.QtWidgets import QFileDialog

        d = QFileDialog.getExistingDirectory(self, "Watch folder for new files")
        if d:
            self.m.add_watcher("folder_new_files", d, f"Folder {d}")
            self.refresh()

    def _cancel(self):
        r = self.watchers.currentRow()
        if r >= 0:
            self.m.cancel_watcher(self.watchers.item(r, 0).text())
            self.refresh()


class SkillsPage(QWidget):
    """The skill library: what JARVIS has learned, how far it got, and the user-only approval for real use."""

    STAGE_COLORS = {"discovered": "#b98580", "understood": "#b98580", "implemented": "#ff2a2a",
                    "tested": "#ffb020", "verified": "#38f2b0", "approved": "#ff7a6e"}
    FILTERS = ["All", "Approved for use", "Verified - waiting for your approval", "Needs review", "Disabled"]

    def __init__(self, services):
        super().__init__()
        self.s = services
        from jarvis.learning.library import SkillLibrary

        self.lib = SkillLibrary(services.store)
        lay = QVBoxLayout(self)
        lay.addWidget(page_title(
            "Skills", "What JARVIS has learned: discovered → understood → implemented → tested → verified → approved. "
                      "Only you can approve a skill for real use, and code skills must pass their tests first."))
        tabs = QTabWidget()
        lay.addWidget(tabs, 1)

        lib_w = QWidget()
        ll = QVBoxLayout(lib_w)
        top = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search skills…")
        self.search.textChanged.connect(self.refresh)
        self.filter = QComboBox()
        self.filter.addItems(self.FILTERS)
        self.filter.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.search, 1)
        top.addWidget(self.filter)
        ll.addLayout(top)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["Name", "Kind", "Stage", "Ver", "Confidence", "Tests",
                                              "Last verified", "Status"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemSelectionChanged.connect(self._show_details)
        ll.addWidget(self.table, 3)
        self.details = QTextBrowser()
        self.details.setObjectName("panel")
        self.details.setOpenExternalLinks(False)
        ll.addWidget(self.details, 4)
        row = QHBoxLayout()
        self.buttons = {}
        for label, fn in [("Learn something…", self._learn), ("Approve", self._approve), ("Revoke", self._revoke),
                          ("Disable", self._toggle), ("Re-verify", self._reverify), ("Roll back…", self._rollback),
                          ("Delete", self._delete)]:
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
            self.buttons[label] = b
        row.addStretch()
        ll.addLayout(row)
        tabs.addTab(lib_w, "Skill library")

        ses_w = QWidget()
        sl = QVBoxLayout(ses_w)
        self.sessions = QTableWidget(0, 5)
        self.sessions.setHorizontalHeaderLabels(["Objective", "Status", "Stage reached", "Started", "Updated"])
        self.sessions.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.sessions.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sessions.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.sessions.verticalHeader().setVisible(False)
        self.sessions.itemSelectionChanged.connect(self._show_session)
        sl.addWidget(self.sessions, 2)
        self.report = QTextBrowser()
        self.report.setObjectName("panel")
        sl.addWidget(self.report, 3)
        tabs.addTab(ses_w, "Learning sessions")
        self._rows: list[dict] = []
        self._session_rows: list[dict] = []
        self.refresh()

    # -- data ------------------------------------------------------------------------------
    def refresh(self):
        selected = self._selected()
        q = self.search.text().strip()
        rows = self.lib.search(q, 50, usable_only=False) if q else self.lib.list()
        f = self.filter.currentIndex()
        keep = {0: lambda s: True,
                1: lambda s: s["approved"],
                2: lambda s: s["stage"] == "verified" and not s["approved"],
                3: lambda s: bool(s["needs_review"]),
                4: lambda s: not s["enabled"]}[f]
        self._rows = [s for s in rows if keep(s)]
        self.table.setRowCount(len(self._rows))
        for i, s in enumerate(self._rows):
            tr = s.get("test_results") or {}
            tests = f"{tr.get('passed', 0)}/{tr.get('total', 0)}" if tr.get("total") else "-"
            last = ts(s["last_verified"]) if s.get("last_verified") else "never"
            status = ("disabled" if not s["enabled"] else "needs review" if s["needs_review"]
                      else "in use" if s["approved"] else "awaiting approval" if s["stage"] == "verified" else "learning")
            values = [s["name"], s["kind"], s["effective_stage"], f"v{s['current_version']}",
                      f"{s['confidence']:.0%}", tests, last, status]
            for j, v in enumerate(values):
                it = QTableWidgetItem(v)
                if j == 2:
                    it.setForeground(QColor(self.STAGE_COLORS.get(s["effective_stage"], theme.TEXT)))
                if j == 7:
                    it.setForeground(QColor(theme.OK if status == "in use" else theme.WARN
                                            if status in ("needs review", "awaiting approval") else theme.MUTED))
                self.table.setItem(i, j, it)
            if selected and s["id"] == selected["id"]:
                self.table.selectRow(i)
        if not self._rows:
            self.details.setHtml(f"<span style='color:{theme.MUTED}'>No skills yet. Say or type 'learn …' with a "
                                 "YouTube link, web page, PDF or folder, or press 'Learn something…'.</span>")
        self._update_buttons()
        self._session_rows = self.lib.sessions(100)
        self.sessions.setRowCount(len(self._session_rows))
        for i, r in enumerate(self._session_rows):
            for j, v in enumerate([r["objective"], r["status"], r["stage"], ts(r["created"]), ts(r["updated"])]):
                it = QTableWidgetItem(v)
                if j == 1:
                    it.setForeground(QColor({"finished": theme.OK, "failed": theme.DANGER}.get(r["status"], theme.WARN)))
                self.sessions.setItem(i, j, it)

    def _selected(self) -> dict | None:
        r = self.table.currentRow()
        if 0 <= r < len(self._rows) and self.table.selectionModel().isRowSelected(r, self.table.rootIndex()):
            return self.lib.get(self._rows[r]["id"])
        return None

    def _update_buttons(self):
        s = self._selected()
        for label, b in self.buttons.items():
            b.setEnabled(label == "Learn something…" or s is not None)
        if s:
            self.buttons["Disable"].setText("Enable" if not s["enabled"] else "Disable")
            self.buttons["Approve"].setEnabled(s["enabled"] and not s["approved"] and (
                s["stage"] == "verified" if s["kind"] == "code" else s["stage"] != "discovered"))
            self.buttons["Revoke"].setEnabled(s["approved"])
            self.buttons["Re-verify"].setEnabled(s["kind"] == "code" and bool(s["tests"].strip()))
            self.buttons["Roll back…"].setEnabled(s["current_version"] > 1)

    def _show_details(self):
        self._update_buttons()
        s = self._selected()
        if not s:
            return
        e = html.escape
        tr = s.get("test_results") or {}
        hist = ", ".join(f"v{v['version']} {v['stage']}" + (f" ({e(v['note'])})" if v["note"] else "")
                         for v in self.lib.versions(s["id"])[:12])
        srcs = "".join(f"<li>{e(x.get('title') or x['ref'])[:90]} <span style='color:{theme.MUTED}'>"
                       f"({e(x.get('kind', ''))}) {e(x['ref'])[:120]}</span></li>" for x in s["sources"][:10])
        parts = [
            f"<b style='color:{theme.ACCENT_GLOW}'>{e(s['name'])}</b> v{s['current_version']} · {e(s['kind'])} · "
            f"<b style='color:{self.STAGE_COLORS.get(s['effective_stage'], theme.TEXT)}'>"
            f"{e(s['effective_stage']).upper()}</b> · confidence {s['confidence']:.0%}"
            + (f" · approved v{s['approved_version']}" if s.get("approved_version") else ""),
            e(s["description"]),
        ]
        if s["needs_review"]:
            parts.append(f"<b style='color:{theme.WARN}'>Needs review: {e(s['needs_review'])}</b>")
        if tr.get("total"):
            parts.append(f"<b>Tests:</b> {tr['passed']} passed, {tr['failed']} failed"
                         + (f" (last verified {ts(s['last_verified'])})" if s.get("last_verified") else ""))
        parts += [f"<b>Limitations:</b> {e(s['limitations'] or 'none recorded')}",
                  f"<b>Permissions:</b> {e(', '.join(s['permissions']) or 'none')} · "
                  f"<b>Dependencies:</b> {e(', '.join(s['dependencies']) or 'standard library')}",
                  f"<b>Versions:</b> {hist}", f"<b>Sources:</b><ul>{srcs or '<li>none</li>'}</ul>",
                  f"<b>Instructions:</b><br>{md_to_html(s['instructions'][:4000])}"]
        mono = f"background:#1a0304;padding:8px;font-family:{theme.FONT_MONO}"
        if s["kind"] == "code":
            parts.append(f"<b>skill.py</b><pre style='{mono}'>{e(s['code'][:6000])}</pre>")
            parts.append(f"<b>test_skill.py</b><pre style='{mono}'>{e(s['tests'][:6000])}</pre>")
            if tr.get("output"):
                parts.append(f"<b>Last test output</b><pre style='{mono}'>{e(tr['output'][-2500:])}</pre>")
        self.details.setHtml("<br>".join(parts))

    def _show_session(self):
        r = self.sessions.currentRow()
        if not 0 <= r < len(self._session_rows):
            return
        x = self._session_rows[r]
        srcs = "<br>".join(html.escape(str(s)) for s in x["sources"][:10]) or "found by web search"
        plan = "<br>".join(f"{i + 1}. {html.escape(str(p))}" for i, p in enumerate(x["plan"][:12]))
        self.report.setHtml(f"<b>{html.escape(x['objective'])}</b><br><b>Sources:</b><br>{srcs}<br>"
                            + (f"<b>Plan:</b><br>{plan}<br>" if plan else "")
                            + f"<br>{md_to_html(x['report'] or '(no report yet)')}")

    # -- actions (each is a user action and is written to the audit log) --------------------
    def _audit(self, action: str, s: dict, ok: bool = True, msg: str = ""):
        self.s.audit.record("user", f"skill.{action}", s["name"], "write", "ok" if ok else "refused", {"msg": msg})
        self.s.bus.publish(events.MEMORY_CHANGED)

    def _learn(self):
        text, ok = QInputDialog.getMultiLineText(
            self, "Learn something", "What should JARVIS learn? Add YouTube links, web pages, PDFs or folders "
                                     "as sources (or none to let it search the web):")
        if ok and len(text.strip()) >= 3:
            orch = self.s.extras.get("orchestrator")
            t = text.strip()
            t = t if re.match(r"^(learn|study)\b", t, re.I) else "learn " + t
            if orch is not None:
                orch.handle(t, "chat")

    def _approve(self):
        s = self._selected()
        if not s:
            return
        what = ("Agents will be able to run this code in the sandbox (each run still needs your approval when "
                "your policy says so)." if s["kind"] == "code" else "Agents will follow these steps using their "
                                                                   "normal, permission-checked tools.")
        if QMessageBox.question(self, "Approve skill", f"Approve {s['name']} v{s['current_version']} for real use?"
                                f"\n\nStage: {s['stage']}, confidence {s['confidence']:.0%}.\n{what}\n\n"
                                f"Limitations: {s['limitations'] or 'none recorded'}") != QMessageBox.Yes:
            return
        ok, msg = self.lib.approve(s["id"])
        self._audit("approve", s, ok, msg)
        if not ok:
            QMessageBox.warning(self, "Not approved", msg)

    def _revoke(self):
        s = self._selected()
        if s:
            self.lib.revoke(s["id"])
            self._audit("revoke", s)

    def _toggle(self):
        s = self._selected()
        if s:
            self.lib.set_enabled(s["id"], not s["enabled"])
            self._audit("enable" if not s["enabled"] else "disable", s)

    def _reverify(self):
        s = self._selected()
        if not s:
            return
        eng = self.s.extras.get("learning_engine")
        if eng is None:
            from jarvis.learning.engine import LearningEngine

            eng = self.s.extras["learning_engine"] = LearningEngine(self.s)
        eng.reverify(s["id"], "chat")
        self.s.audit.record("user", "skill.reverify", s["name"], "execute", "started")

    def _rollback(self):
        s = self._selected()
        if not s:
            return
        versions = [v for v in self.lib.versions(s["id"]) if v["version"] != s["current_version"]]
        labels = [f"v{v['version']} - {v['stage']}" + (f" ({v['note']})" if v["note"] else "") for v in versions]
        choice, ok = QInputDialog.getItem(self, "Roll back", f"Make which version of {s['name']} current again? "
                                          "(It becomes a new version and needs approval again.)", labels, 0, False)
        if ok and choice:
            v = versions[labels.index(choice)]["version"]
            nv = self.lib.rollback(s["id"], v)
            self._audit("rollback", s, True, f"v{v} -> v{nv}")

    def _delete(self):
        s = self._selected()
        if s and QMessageBox.question(self, "Delete skill", f"Permanently delete {s['name']} and all "
                                      f"{s['current_version']} version(s)? This cannot be undone.") == QMessageBox.Yes:
            self.lib.delete(s["id"])
            self._audit("delete", s)


class ResearchPage(QWidget):
    """Research reports (V2.6): cited, source-checked reports with outdated-information flags."""

    STATUS_COLORS = {"done": "#38f2b0", "partial": "#ffb020", "running": "#ff2a2a", "failed": "#ff4d6d"}

    def __init__(self, services):
        super().__init__()
        self.s = services
        from jarvis.research.engine import get_engine

        self.engine = get_engine(services)
        lay = QVBoxLayout(self)
        lay.addWidget(page_title(
            "Research", "Structured reports from web pages, documentation, PDFs, your files and YouTube captions. "
                        "Every fact is checked against its source, every citation is checked, and outdated "
                        "material is flagged. Web content is treated as untrusted data."))
        top = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search reports…")
        self.search.textChanged.connect(self.refresh)
        top.addWidget(self.search, 1)
        lay.addLayout(top)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Question", "Status", "Sources", "Flags", "Created"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemSelectionChanged.connect(self._show)
        lay.addWidget(self.table, 2)
        self.viewer = QTextBrowser()
        self.viewer.setObjectName("panel")
        self.viewer.setOpenExternalLinks(True)
        lay.addWidget(self.viewer, 5)
        row = QHBoxLayout()
        self.buttons = {}
        for label, fn in [("New research…", self._new), ("Re-check sources", self._recheck),
                          ("Open file", self._open), ("Delete", self._delete)]:
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
            self.buttons[label] = b
        row.addStretch()
        lay.addLayout(row)
        self._rows: list[dict] = []
        self.refresh()

    def refresh(self):
        sel = self._selected_id()
        self._rows = self.engine.reports.list(self.search.text().strip(), 200)
        self.table.setRowCount(len(self._rows))
        for i, r in enumerate(self._rows):
            for j, v in enumerate([r["question"], r["status"], str(len(r["sources"])), str(len(r["flags"])),
                                   ts(r["created"])]):
                it = QTableWidgetItem(v)
                if j == 1:
                    it.setForeground(QColor(self.STATUS_COLORS.get(r["status"], theme.TEXT)))
                if j == 3 and r["flags"]:
                    it.setForeground(QColor(theme.WARN))
                self.table.setItem(i, j, it)
            if r["id"] == sel:
                self.table.selectRow(i)
        if not self._rows:
            self.viewer.setHtml(f"<span style='color:{theme.MUTED}'>No reports yet. Say or type 'research …', "
                                "'compare A vs B' or 'write a report on …' (add links or file paths to include "
                                "them), or press 'New research…'.</span>")
        self._update_buttons()

    def _selected_id(self) -> str | None:
        r = self.table.currentRow()
        if 0 <= r < len(self._rows) and self.table.selectionModel().isRowSelected(r, self.table.rootIndex()):
            return self._rows[r]["id"]
        return None

    def _selected(self) -> dict | None:
        rid = self._selected_id()
        return self.engine.reports.get(rid) if rid else None

    def _update_buttons(self):
        r = self._selected()
        self.buttons["Re-check sources"].setEnabled(bool(r and r["sources"]))
        self.buttons["Open file"].setEnabled(bool(r and r["path"]))
        self.buttons["Delete"].setEnabled(bool(r and r["status"] != "running"))

    def _show(self):
        self._update_buttons()
        r = self._selected()
        if not r:
            return
        e = html.escape
        head = (f"<b style='color:{self.STATUS_COLORS.get(r['status'], theme.TEXT)}'>{e(r['status']).upper()}</b>"
                f" · id {e(r['id'])} · domain {e(r['domain'])}"
                + (f" · task {e(r['task_id'])}" if r["task_id"] else ""))
        rechecks = [f for f in r["flags"] if f.startswith("re-check")]
        extra = ("<br><b style='color:%s'>Source re-check:</b><br>%s" % (theme.WARN, "<br>".join(e(x) for x in rechecks))
                 if rechecks else "")
        body = r["report"] or "(the report is still being written - progress is on the Tasks page)"
        self.viewer.setHtml(head + extra + "<br><br>" + md_to_html(body))

    def _new(self):
        text, ok = QInputDialog.getMultiLineText(
            self, "New research", "What should JARVIS research? Add web links, PDFs, YouTube links or file/folder "
                                  "paths to include them as sources (they are read first), or none to search the web:")
        if ok and len(text.strip()) >= 4:
            t = text.strip()
            if not re.match(r"^(?:research|compare|write a (?:research )?report)\b", t, re.I):
                t = "research " + t
            orch = self.s.extras.get("orchestrator")
            if orch is not None:
                orch.handle(t, "chat")

    def _recheck(self):
        r = self._selected()
        if r:
            self.engine.start_recheck(r["id"], "chat")
            self.s.audit.record("user", "research.recheck", r["id"], "read", "started", {"question": r["question"]})

    def _open(self):
        r = self._selected()
        if not r or not r["path"]:
            return
        from pathlib import Path

        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        p = Path(r["path"])
        if p.exists() and p.suffix.lower() == ".md":
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        else:
            QMessageBox.information(self, "Report file", f"The file is no longer there:\n{p}")

    def _delete(self):
        r = self._selected()
        if r and QMessageBox.question(self, "Delete report", f"Delete the report '{r['question'][:120]}'?\n\nIts "
                                      "Markdown file goes to the Recycle Bin.") == QMessageBox.Yes:
            ok = self.engine.delete_report(r["id"])
            self.s.audit.record("user", "research.delete", r["id"], "write", "ok" if ok else "failed",
                                {"question": r["question"], "path": r["path"]})
            self.s.bus.publish(events.MEMORY_CHANGED)


class ImprovementsPage(QWidget):
    """Self-improvement (V2.7): health checks, proposals developed and tested on branches, the user's deploy /
    reject / rollback decisions, versions, backups and app updates."""

    quit_requested = Signal()
    SEV = {"high": "#ff4d6d", "medium": "#ffb020", "low": "#b98580"}
    STATUS = {"ready": "#38f2b0", "deployed": "#ff7a6e", "developing": "#ff2a2a", "deploying": "#ff2a2a",
              "failed": "#ff4d6d", "refused": "#ff4d6d", "reverted": "#ffb020", "rolled_back": "#ffb020",
              "rejected": "#b98580"}

    def __init__(self, services):
        super().__init__()
        self.s = services
        from jarvis.selfimprove.engine import get_engine

        self.engine = get_engine(services)
        lay = QVBoxLayout(self)
        lay.addWidget(page_title(
            "Improvements", "JARVIS checks its own health and can develop fixes on a separate git branch, tested "
                            "against the full test suite. Nothing is deployed without your approval, and security "
                            "and permission code can never be changed by JARVIS itself."))
        self.status_label = QLabel("")
        self.status_label.setObjectName("muted")
        self.status_label.setWordWrap(True)
        lay.addWidget(self.status_label)
        tabs = QTabWidget()
        lay.addWidget(tabs, 1)

        # health
        hw = QWidget()
        hl = QVBoxLayout(hw)
        row = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}

        def btn(label, fn, into):
            b = QPushButton(label)
            b.clicked.connect(fn)
            into.addWidget(b)
            self.buttons[label] = b
            return b
        btn("Quick check", lambda: self._check(False), row)
        btn("Full check (tests + online)", lambda: self._check(True), row)
        btn("Propose a fix", self._propose_fix, row)
        btn("Suggest an improvement…", self._propose_free, row)
        row.addStretch()
        hl.addLayout(row)
        self.report_label = QLabel("")
        self.report_label.setWordWrap(True)
        hl.addWidget(self.report_label)
        self.issues = self._table(["Id", "Severity", "Kind", "Problem", "Fixable"])
        self.issues.itemSelectionChanged.connect(self._show_issue)
        hl.addWidget(self.issues, 3)
        self.issue_view = QTextBrowser()
        self.issue_view.setObjectName("panel")
        hl.addWidget(self.issue_view, 2)
        tabs.addTab(hw, "Health")

        # proposals
        pw = QWidget()
        pl = QVBoxLayout(pw)
        self.props = self._table(["Id", "Status", "Change", "Tests", "Created"])
        self.props.itemSelectionChanged.connect(self._show_prop)
        pl.addWidget(self.props, 2)
        self.prop_view = QTextBrowser()
        self.prop_view.setObjectName("panel")
        pl.addWidget(self.prop_view, 4)
        prow = QHBoxLayout()
        btn("Approve && deploy", self._deploy, prow)
        btn("Reject", self._reject, prow)
        btn("Roll back", self._rollback, prow)
        prow.addStretch()
        pl.addLayout(prow)
        tabs.addTab(pw, "Proposals")

        # versions
        vw = QWidget()
        vl = QVBoxLayout(vw)
        self.history = QTextBrowser()
        self.history.setObjectName("panel")
        vl.addWidget(self.history, 1)
        vrow = QHBoxLayout()
        btn("Build update", self._build, vrow)
        btn("Install update && restart", self._install, vrow)
        vrow.addStretch()
        vl.addLayout(vrow)
        tabs.addTab(vw, "Versions")
        self._issues: list[dict] = []
        self._props: list[dict] = []
        self._status: dict = {}
        self.refresh()

    @staticmethod
    def _table(headers: list[str]) -> QTableWidget:
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.horizontalHeader().setSectionResizeMode(len(headers) - 2 if headers[-1] == "Fixable" else 2,
                                                  QHeaderView.Stretch)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.verticalHeader().setVisible(False)
        return t

    # -- data ---------------------------------------------------------------------------------
    def refresh(self):
        st = self._status = self.engine.status()
        if "error" in st:
            self.status_label.setText(f"Source repository: {st['error']}")
        else:
            dirty = f" · {len(st['dirty'])} uncommitted file(s)" if st["dirty"] else ""
            self.status_label.setText(f"Source: {st['repo']} · version {st['version']} on {st['branch']}{dirty} · "
                                      f"{len(st['backups'])} backup tag(s)")
        rep = self.engine.latest_report()
        sel_issue = self._sel(self.issues, self._issues)
        self._issues = rep["issues"] if rep else []
        self.report_label.setText(
            f"Last check ({rep['mode']}, {ts(rep['created'])}): {rep['summary']}" if rep
            else "No self check yet. Press 'Quick check' (a few seconds) or 'Full check' (runs all tests).")
        self.issues.setRowCount(len(self._issues))
        for i, x in enumerate(self._issues):
            for j, v in enumerate([x["id"], x["severity"], x["kind"], x["title"], "yes" if x["fixable"] else ""]):
                it = QTableWidgetItem(v)
                if j == 1:
                    it.setForeground(QColor(self.SEV.get(x["severity"], theme.TEXT)))
                self.issues.setItem(i, j, it)
            if sel_issue and x["id"] == sel_issue["id"]:
                self.issues.selectRow(i)
        sel_prop = self._sel(self.props, self._props)
        self._props = self.engine.list()
        self.props.setRowCount(len(self._props))
        for i, p in enumerate(self._props):
            tests = (p["tests_after"] or {}).get("summary") or (p["tests_before"] or {}).get("summary", "")
            for j, v in enumerate([p["id"], p["status"], p["title"], tests, ts(p["created"])]):
                it = QTableWidgetItem(v)
                if j == 1:
                    it.setForeground(QColor(self.STATUS.get(p["status"], theme.TEXT)))
                self.props.setItem(i, j, it)
            if sel_prop and p["id"] == sel_prop["id"]:
                self.props.selectRow(i)
        self._history(st)
        self._update_buttons()

    @staticmethod
    def _sel(table: QTableWidget, rows: list[dict]) -> dict | None:
        r = table.currentRow()
        if 0 <= r < len(rows) and table.selectionModel().isRowSelected(r, table.rootIndex()):
            return rows[r]
        return None

    def _history(self, st: dict):
        from jarvis.core.config import FROZEN

        e = html.escape
        if "error" in st:
            self.history.setHtml(e(st["error"]))
            return
        try:
            log_rows = self.engine.repo().log(30)
        except Exception as ex:  # noqa: BLE001
            self.history.setHtml(e(str(ex)))
            return
        items = "".join(f"<li><code>{e(r['short'])}</code> {e(r['date'][:16].replace('T', ' '))} "
                        f"<b>{e(r['subject'])}</b> <span style='color:{theme.MUTED}'>{e(r['author'])} {e(r['refs'])}"
                        f"</span></li>" for r in log_rows)
        mode = ("Installed app: after deploying, use 'Build update' then 'Install update & restart' (the current "
                "version is kept as JARVIS.previous and restored if the install fails)." if FROZEN else
                "Running from source: deployed changes take effect when JARVIS restarts.")
        self.history.setHtml(f"<b>Version {e(st['version'])}</b><br>{e(mode)}<br><b>Backups:</b> "
                             f"{e(', '.join(st['backups'][:10]) or 'none yet')}<br><b>History</b><ul>{items}</ul>")

    def _update_buttons(self):
        from jarvis.core.config import FROZEN

        i = self._sel(self.issues, self._issues)
        p = self._sel(self.props, self._props)
        ok_repo = "error" not in self._status
        self.buttons["Propose a fix"].setEnabled(bool(i and i["fixable"] and ok_repo))
        self.buttons["Suggest an improvement…"].setEnabled(ok_repo)
        self.buttons["Approve && deploy"].setEnabled(bool(p and p["status"] == "ready"))
        self.buttons["Reject"].setEnabled(bool(p and p["status"] in ("ready", "failed", "refused")))
        self.buttons["Roll back"].setEnabled(bool(p and p["status"] == "deployed"))
        self.buttons["Build update"].setEnabled(ok_repo and FROZEN)
        self.buttons["Install update && restart"].setEnabled(ok_repo and FROZEN)

    def _show_issue(self):
        self._update_buttons()
        x = self._sel(self.issues, self._issues)
        if not x:
            return
        e = html.escape
        where = f"<br><b>Where:</b> {e(x['file'])}:{x['line']}" if x["file"] else ""
        self.issue_view.setHtml(f"<b style='color:{self.SEV.get(x['severity'])}'>{e(x['severity']).upper()}</b> · "
                                f"{e(x['kind'])} · seen {x['count']}×<br><b>{e(x['title'])}</b>{where}<br>"
                                f"<b>Suggestion:</b> {e(x['suggestion'] or '-')}"
                                f"<pre style='background:#1a0304;padding:8px;font-family:{theme.FONT_MONO}'>"
                                f"{e(x['detail'][:4000])}</pre>")

    def _show_prop(self):
        self._update_buttons()
        p = self._sel(self.props, self._props)
        if not p:
            return
        p = self.engine.get(p["id"]) or p
        e = html.escape
        tb, ta = p["tests_before"] or {}, p["tests_after"] or {}
        review = "".join(f"<li>{e(w)}</li>" for w in (p["review"] or []))
        diff_lines = []
        for ln in (p["diff"] or "").splitlines()[:600]:
            color = "#38f2b0" if ln.startswith("+") else "#ff6b81" if ln.startswith("-") else \
                theme.ACCENT if ln.startswith("@@") else theme.TEXT
            diff_lines.append(f"<span style='color:{color}'>{e(ln)}</span>")
        self.prop_view.setHtml(
            f"<b style='color:{self.STATUS.get(p['status'], theme.TEXT)}'>{e(p['status']).upper()}</b> · id "
            f"{e(p['id'])} · branch {e(p['branch'] or '-')}<br><b>{e(p['title'])}</b><br>"
            + (f"<b>Request:</b> {e(p['request'])}<br>" if p["request"] else "")
            + f"<b>Explanation:</b> {e(p['explanation'] or '-')}<br>"
            f"<b>Tests before:</b> {e(tb.get('summary', '-'))} · <b>after:</b> {e(ta.get('summary', '-'))}<br>"
            + (f"<b style='color:{theme.DANGER}'>Refused / problems:</b><ul>{review}</ul>" if review else "")
            + (f"<b>Notes:</b> {e(p['notes'])}<br>" if p["notes"] else "")
            + (f"<b>Backup:</b> {e(p['backup_tag'])} · merge {e(p['merge_sha'][:10])}<br>" if p["merge_sha"] else "")
            + f"<pre style='background:#1a0304;padding:8px;font-family:{theme.FONT_MONO}'>"
            + "<br>".join(diff_lines) + "</pre>")

    # -- actions --------------------------------------------------------------------------------
    def _check(self, full: bool):
        try:
            self.engine.start_check(full=full, source="ui")
        except Exception as ex:  # noqa: BLE001
            QMessageBox.warning(self, "Self check", str(ex))

    def _propose_fix(self):
        x = self._sel(self.issues, self._issues)
        if x:
            self._start(lambda: self.engine.start_proposal("", x["id"], source="ui"))

    def _propose_free(self):
        text, ok = QInputDialog.getMultiLineText(
            self, "Suggest an improvement", "What should JARVIS change in its own code? (It is developed and tested "
                                            "on a separate branch; you review it before anything is deployed.)")
        if ok and len(text.strip()) >= 6:
            self._start(lambda: self.engine.start_proposal(text.strip(), "", source="ui"))

    def _start(self, fn):
        try:
            fn()
        except Exception as ex:  # noqa: BLE001
            QMessageBox.warning(self, "Improvements", str(ex))
        self.refresh()

    def _deploy(self):
        p = self._sel(self.props, self._props)
        if not p:
            return
        files = ", ".join(p["files"] or []) or "?"
        msg = (f"Deploy improvement {p['id']}?\n\n{p['title']}\n\nFiles: {files}\nTests: "
               f"{(p['tests_after'] or {}).get('summary', '?')}\n\nA backup tag is made first. The change is merged "
               "into your working copy and all tests run again; if anything new fails, the merge is undone "
               "automatically." + (f"\n\nNote: {p['notes']}" if p.get("notes") else ""))
        if QMessageBox.question(self, "Approve and deploy", msg) == QMessageBox.Yes:
            self._start(lambda: self.engine.start_deploy(p["id"], approved_by="user", source="ui"))

    def _reject(self):
        p = self._sel(self.props, self._props)
        if p and QMessageBox.question(self, "Reject", f"Reject improvement {p['id']} and delete its branch?") \
                == QMessageBox.Yes:
            self.engine.reject(p["id"])
            self.refresh()

    def _rollback(self):
        p = self._sel(self.props, self._props)
        if p and QMessageBox.question(self, "Roll back", f"Roll back improvement {p['id']} ({p['title']})?\n\nA new "
                                      "commit reverses it; history is kept.") == QMessageBox.Yes:
            self._start(lambda: self.engine.start_rollback(p["id"], approved_by="user", source="ui"))

    def _build(self):
        self._start(lambda: self.engine.start_build(source="ui"))

    def _install(self):
        if QMessageBox.question(self, "Install update", "Close JARVIS, install the newly built version and start it "
                                "again? The current version is kept as JARVIS.previous and restored if the install "
                                "fails.") != QMessageBox.Yes:
            return
        try:
            self.engine.apply_update(approved_by="user")
        except Exception as ex:  # noqa: BLE001
            QMessageBox.warning(self, "Install update", str(ex))
            return
        self.quit_requested.emit()
