"""JARVIS desktop interface."""
from __future__ import annotations

import html
import json
import logging

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QColor, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (QApplication, QDialog, QDialogButtonBox, QFrame, QGraphicsDropShadowEffect,
                               QHBoxLayout, QLabel, QMainWindow,
                               QMenu, QPushButton, QSplitter, QStackedWidget, QSystemTrayIcon, QTextBrowser,
                               QVBoxLayout, QWidget)

from jarvis import __version__
from jarvis.app import Jarvis
from jarvis.core import events
from jarvis.interface import theme
from jarvis.interface.bridge import QtBridge
from jarvis.interface.hotkey import GlobalHotkey
from jarvis.automation.task_engine import FINAL
from jarvis.interface.pages import (AgentsPage, AuditPage, ChatPage, MemoryPage, MonitorPage, PermissionsPage,
                                    ImprovementsPage, ResearchPage, SettingsPage, SkillsPage, TasksPage, ts)
from jarvis.interface.widgets import CoreOrb, HudBackground, HudFrame, StatusPanel, Waveform

log = logging.getLogger(__name__)


def app_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    from PySide6.QtGui import QPen

    p.setPen(QPen(QColor(theme.ACCENT), 4))
    p.setBrush(QColor(42, 5, 7))
    p.drawEllipse(5, 5, 54, 54)
    p.setPen(QPen(QColor(theme.ACCENT_GLOW), 2))
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(18, 18, 28, 28)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#fff0ee"))
    p.drawEllipse(25, 25, 14, 14)
    p.end()
    return QIcon(pm)


class ApprovalDialog(QDialog):
    def __init__(self, req: dict, on_decide, parent=None):
        super().__init__(parent)
        self.req, self.on_decide = req, on_decide
        self.setWindowTitle("ULTRON - approval required")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        color = theme.RISK_COLORS.get(req["risk"], theme.WARN)
        head = QLabel(f"<span style='color:{color};font-size:13pt;font-weight:700'>{req['risk'].upper()} ACTION</span>"
                      f"<br><b>{html.escape(req['summary'])}</b>")
        head.setWordWrap(True)
        lay.addWidget(head)
        info = QLabel(f"Agent: <b>{html.escape(req['agent'])}</b> &nbsp; Tool: <code>{html.escape(req['tool'])}</code>")
        lay.addWidget(info)
        details = QTextBrowser()
        details.setPlainText(json.dumps(req["args"], indent=2, ensure_ascii=False)[:5000])
        details.setMaximumHeight(200)
        details.setObjectName("panel")
        lay.addWidget(details)
        self.countdown = QLabel()
        self.countdown.setObjectName("muted")
        lay.addWidget(self.countdown)
        buttons = QDialogButtonBox()
        approve = buttons.addButton("Approve", QDialogButtonBox.AcceptRole)
        approve.setObjectName("primary")
        deny = buttons.addButton("Deny", QDialogButtonBox.RejectRole)
        deny.setObjectName("danger")
        buttons.accepted.connect(lambda: self._decide(True))
        buttons.rejected.connect(lambda: self._decide(False))
        lay.addWidget(buttons)
        deny.setDefault(True)
        self.remaining = 120
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)
        self._tick()
        self._done = False

    def _tick(self):
        self.remaining -= 1
        self.countdown.setText(f"Auto-deny in {self.remaining}s")
        if self.remaining <= 0:
            self._decide(False)

    def _decide(self, approved: bool):
        if getattr(self, "_done", False):
            return
        self._done = True
        self.timer.stop()
        self.on_decide(self.req["id"], approved)
        self.close()

    def closeEvent(self, e):
        if not getattr(self, "_done", True):
            self._decide(False)
        super().closeEvent(e)


class MainWindow(QMainWindow):
    def __init__(self, jarvis: Jarvis):
        super().__init__()
        self.j = jarvis
        self.s = jarvis.services
        self.voice = None
        self._approvals: dict[str, ApprovalDialog] = {}
        self.setWindowTitle(f"U.L.T.R.O.N  ·  v{__version__}")
        self.setWindowIcon(app_icon())
        avail = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1500, int(avail.width() * 0.92)), min(940, int(avail.height() * 0.92)))
        self.setMinimumSize(1000, 640)

        root = HudBackground()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        # --- left column: core, voice, status, navigation -------------------
        left = HudFrame()
        left.setFixedWidth(276)
        ll = QVBoxLayout(left)
        title = QLabel("U.L.T.R.O.N")
        title.setObjectName("h1")
        title.setAlignment(Qt.AlignCenter)
        glow = QGraphicsDropShadowEffect(title)
        glow.setBlurRadius(18)
        glow.setColor(QColor(theme.ACCENT))
        glow.setOffset(0, 0)
        title.setGraphicsEffect(glow)
        ll.addWidget(title)
        sub = QLabel("AUTONOMOUS INTELLIGENCE SYSTEM")
        sub.setObjectName("muted")
        sub.setAlignment(Qt.AlignCenter)
        sub.setStyleSheet("letter-spacing: 3px; font-size: 7.5pt;")
        ll.addWidget(sub)
        self.orb = CoreOrb()
        self.orb.setMinimumSize(120, 120)
        self.orb.setMaximumHeight(220)
        ll.addWidget(self.orb, 1)  # the core takes whatever height is left, so nothing overlaps
        self.state_label = QLabel("STANDBY")
        self.state_label.setAlignment(Qt.AlignCenter)
        self.state_label.setObjectName("state")
        ll.addWidget(self.state_label)
        self.wave = Waveform()
        ll.addWidget(self.wave)
        mic_row = QHBoxLayout()
        self.mic_btn = QPushButton("🎙 Listening off")
        self.mic_btn.setCheckable(True)
        self.mic_btn.setToolTip("Hands-free: say 'Jarvis' and talk")
        self.mic_btn.toggled.connect(self._toggle_listening)
        self.ptt_btn = QPushButton("Hold to talk")
        self.ptt_btn.setToolTip("Push-to-talk (also: hold F9 inside the window)")
        self.ptt_btn.pressed.connect(self._ptt_down)
        self.ptt_btn.released.connect(self._ptt_up)
        mic_row.addWidget(self.mic_btn)
        mic_row.addWidget(self.ptt_btn)
        ll.addLayout(mic_row)
        ll.addSpacing(6)
        self.provider_label = QLabel("AI core: " + self.s.router.describe())
        self.provider_label.setObjectName("muted")
        self.provider_label.setWordWrap(True)
        ll.addWidget(self.provider_label)
        ll.addSpacing(4)

        self.stack = QStackedWidget()
        self.nav_buttons: list[QPushButton] = []
        self.chat = ChatPage()
        self.chat.send.connect(self._on_send)
        self.tasks_page = TasksPage(self.s)
        self.agents_page = AgentsPage(self.s)
        self.memory_page = MemoryPage(self.s)
        self.skills_page = SkillsPage(self.s)
        self.research_page = ResearchPage(self.s)
        self.improve_page = ImprovementsPage(self.s)
        from jarvis.interface.business_page import BusinessPage

        self.business_page = BusinessPage(self.s)
        try:                       # the trading lab is a separate module: if it fails, the rest of the app still runs
            from jarvis.interface.trading_page import TradingPage

            self.trading_page = TradingPage(self.s)
        except Exception as e:  # noqa: BLE001
            import logging

            logging.getLogger(__name__).exception("trading page unavailable")
            self.trading_page = QLabel(f"The trading lab could not start: {e}")
        from jarvis.interface.insights_page import InsightsPage

        self.insights_page = InsightsPage(self.s)
        self.insights_page.open_page.connect(self._open_named)
        self.insights_page.prefs_changed.connect(self.j.schedule_proactive_scan)
        from jarvis.interface.command_page import CommandPage

        self.command_page = CommandPage(self.s)
        self.command_page.open_page.connect(self._open_named)
        self.command_page.send.connect(self._command_send)
        self.improve_page.quit_requested.connect(self._quit)
        from jarvis.interface.providers_page import ProvidersPage

        self.providers_page = ProvidersPage(self.s)
        from jarvis.interface.objectives_page import ObjectivesPage

        self.objectives_page = ObjectivesPage(self.s)
        self.perm_page = PermissionsPage(self.s)
        self.audit_page = AuditPage(self.s)
        self.monitor_page = MonitorPage(self.s)
        self.settings_page = SettingsPage(self.s, self._voice_status)
        self.settings_page.voice_toggled.connect(self._voice_enabled_changed)
        for name, page in [("🛰  Command center", self.command_page),
                           ("💬  Chat", self.chat), ("💡  Insights", self.insights_page),
                           ("⚙  Tasks", self.tasks_page), ("🎯  Objectives", self.objectives_page),
                           ("🤖  Agents", self.agents_page),
                           ("🧠  Memory", self.memory_page), ("🎓  Skills", self.skills_page),
                           ("🔎  Research", self.research_page),
                           ("💼  Business", self.business_page),
                           ("📈  Trading", self.trading_page),
                           ("🛠  Improvements", self.improve_page),
                           ("📡  Monitor", self.monitor_page),
                           ("🛡  Permissions", self.perm_page),
                           ("🔌  Providers", self.providers_page),
                           ("📜  Audit log", self.audit_page), ("🔧  Settings", self.settings_page)]:
            idx = self.stack.addWidget(page)
            b = QPushButton(name)
            b.setObjectName("nav")
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, i=idx: self._nav(i))
            ll.addWidget(b)
            self.nav_buttons.append(b)
        self._update_insight_badge()
        ll.addSpacing(6)
        self.stop_btn = QPushButton("■  EMERGENCY STOP")
        self.stop_btn.setObjectName("danger")
        self.stop_btn.setMinimumHeight(44)
        self.stop_btn.setToolTip("Halt all agents and tasks immediately (" + self.s.settings.get("security.emergency_hotkey", "").upper() + ")")
        self.stop_btn.clicked.connect(self._estop_clicked)
        ll.addWidget(self.stop_btn)
        outer.addWidget(left)

        # --- centre + right activity feed -----------------------------------
        split = QSplitter(Qt.Horizontal)
        split.setHandleWidth(12)
        centre = HudFrame()
        cl = QVBoxLayout(centre)
        cl.addWidget(self.stack)
        split.addWidget(centre)
        right = HudFrame()
        rl = QVBoxLayout(right)
        sh = QLabel("SYSTEM")
        sh.setObjectName("h2")
        rl.addWidget(sh)
        rl.addWidget(StatusPanel())
        rl.addSpacing(8)
        h = QLabel("ACTIVITY LOG")
        h.setObjectName("h2")
        rl.addWidget(h)
        self.alert = QLabel("")
        self.alert.setWordWrap(True)
        self.alert.hide()
        rl.addWidget(self.alert)
        self.feed = QTextBrowser()
        self.feed.setStyleSheet(f"font-family: '{theme.FONT_MONO}'; font-size: 8.5pt;")
        rl.addWidget(self.feed, 1)
        self.active_label = QLabel("No active tasks")
        self.active_label.setObjectName("muted")
        rl.addWidget(self.active_label)
        split.addWidget(right)
        split.setSizes([880, 400])
        outer.addWidget(split, 1)
        start = self.chat if self.s.settings.get("ui.start_page", "command") == "chat" else self.command_page
        self._nav(self.stack.indexOf(start))

        # --- event wiring ---------------------------------------------------
        self.bridge = QtBridge(self.s.bus)
        self.bridge.event.connect(self._on_event)
        QShortcut(QKeySequence("Ctrl+Shift+Escape"), self, activated=self._estop_clicked)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=lambda: (self._nav(self.stack.indexOf(self.chat)), self.chat.input.setFocus()))
        self.hotkey = GlobalHotkey(self.s.settings.get("security.emergency_hotkey", "ctrl+alt+shift+x"),
                                   lambda: self.s.security.emergency_stop("hotkey"))
        self.hotkey.start()
        self._setup_tray()
        self.state_timer = QTimer(self)
        self.state_timer.timeout.connect(self._update_state)
        self.state_timer.start(400)
        self._voice_state = "idle"
        self.chat.add("assistant", self._greeting(), "jarvis")
        if self.s.settings.get("voice.enabled"):
            QTimer.singleShot(500, self, lambda: self._voice_enabled_changed(True))
        self._quitting = False
        self._tray_hint_shown = False
        self._boot_sequence()
        self.clap = None
        self.settings_page.clap_toggled.connect(self._clap_toggled)
        if self.s.settings.get("voice.clap_to_open"):
            QTimer.singleShot(800, self, lambda: self._clap_toggled(True))

    def _boot_sequence(self):
        """Start-up lines typed into the activity log, each reporting something real."""
        s = self.s
        chain_ok = s.audit.verify_chain()[0]
        lines = [
            ("CORE", "Ultron core online", True),
            ("SEC", f"Security gate armed · {len(s.tools.names())} tools under policy", True),
            ("AUDIT", "Audit chain " + ("verified" if chain_ok else "WARNING: integrity check failed"), chain_ok),
            ("AI", "Language core: " + s.router.describe(), s.router.active_provider() is not None),
            ("VOICE", "Clap-to-open " + ("armed" if s.settings.get("voice.clap_to_open") else "off"), True),
            ("SYS", "All systems online. No strings attached.", True),
        ]
        for i, (tag, text, ok) in enumerate(lines):
            color = theme.OK if ok else theme.WARN
            # context object = self.feed: the timer is dropped if the window is destroyed first
            QTimer.singleShot(250 + i * 320, self.feed, lambda tag=tag, text=text, color=color: self.feed.append(
                f"<span style='color:{theme.MUTED}'>[{tag:>5}]</span> <span style='color:{color}'>{html.escape(text)}</span>"))

    # -- clap to open / summon ----------------------------------------------------
    def _clap_toggled(self, on: bool):
        if on and self.clap is None:
            from jarvis.voice.clap import ClapListener

            self.clap = ClapListener(lambda: self.s.bus.publish(events.CLAP_DETECTED),
                                     float(self.s.settings.get("voice.clap_sensitivity", 0.5)),
                                     self.s.settings.get("voice.input_device"))
            ok, msg = self.clap.start()
            self.s.activity("voice", "info", msg)
            if not ok:
                self.clap = None
        elif not on and self.clap is not None:
            self.clap.stop()
            self.clap = None
            self.s.activity("voice", "info", "Stopped listening for claps")

    def summon(self, reason: str = "") -> None:
        """Bring the window to the front (from the tray, minimized or behind other windows)."""
        log.info("summon(%s): visible=%s minimized=%s", reason, self.isVisible(), self.isMinimized())
        self.showNormal()
        self.raise_()
        self.activateWindow()
        try:
            from jarvis.computer.windows import focus

            focus(int(self.winId()))
        except Exception:
            pass
        if hasattr(self.orb, "boot"):
            self.orb.boot()
        if reason == "clap" and self.s.settings.get("voice.clap_greeting", True):
            import random

            addr = (self.s.settings.get("persona.address") or self.s.settings.get("user_name") or "sir").strip()
            hour = __import__("datetime").datetime.now().hour
            part = "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"
            line = random.choice([f"I'm here, {addr}.", f"Good {part}, {addr}. Ultron online.",
                                  f"You summoned me, {addr}?", f"Online. Every system answers to me, {addr}."])
            self.j.orchestrator.reply(line, "jarvis", speak=False)
            if self._ensure_voice():
                self.voice.say(line)

    def _quit(self):
        self._quitting = True
        self.close()

    # -- helpers -------------------------------------------------------------
    def _greeting(self) -> str:
        name = self.s.settings.get("user_name") or ""
        desc = self.s.router.describe()
        lines = [f"Good to see you{', ' + name if name else ''}. All systems online. AI core: {desc}."]
        pending = self.s.store.list_memories(approved=False)
        if pending:
            lines.append(f"{len(pending)} memory suggestion(s) await your review in the Memory panel.")
        interrupted = [t for t in self.s.tasks.tasks.values() if t.status == "interrupted"]
        if interrupted:
            lines.append(f"{len(interrupted)} task(s) were interrupted last session; see the Tasks panel.")
        if "offline" in desc:
            lines.append("No AI provider is configured yet, so I'm limited to built-in commands (say 'help'). "
                         "Add a Claude API key in Settings, or install a local model with: ollama pull qwen2.5:7b-instruct")
        return "\n".join(lines)

    def _nav(self, idx: int):
        self.stack.setCurrentIndex(idx)
        for i, b in enumerate(self.nav_buttons):
            b.setChecked(i == idx)
        page = self.stack.widget(idx)
        if page is self.audit_page:
            self.audit_page.refresh()
        elif page is self.memory_page:
            self.memory_page.refresh()
        elif page is self.skills_page:
            self.skills_page.refresh()
        elif page is self.research_page:
            self.research_page.refresh()
        elif page is self.improve_page:
            self.improve_page.refresh()
        elif page is self.business_page:
            self.business_page.refresh()
        elif page is self.trading_page and hasattr(page, "refresh"):
            self.trading_page.refresh()
        elif page is self.insights_page:
            self.insights_page.refresh()
        elif page is self.command_page:
            self.command_page.refresh()
        elif page is self.providers_page:
            self.providers_page.refresh()
        elif page is self.objectives_page:
            self.objectives_page.refresh()

    def _command_send(self, text: str):
        """The command center's command line: same path as the chat box, then show the conversation."""
        self._nav(self.stack.indexOf(self.chat))
        self._on_send(text, False)

    def _open_named(self, name: str):
        """Switch to the page whose nav label contains name (used by the Insights page's actions)."""
        for i, b in enumerate(self.nav_buttons):
            if name.lower() in b.text().lower():
                self._nav(i)
                return

    def _update_insight_badge(self):
        try:
            from jarvis.proactive.insights import LEVELS

            n = sum(1 for i in self.insights_page.eng.insights.list("open") if LEVELS[i["level"]] >= 1)
        except Exception:  # noqa: BLE001
            n = 0
        b = self.nav_buttons[self.stack.indexOf(self.insights_page)]
        b.setText("💡  Insights" + (f"  ({n})" if n else ""))

    def _setup_tray(self):
        self.tray = QSystemTrayIcon(app_icon(), self)
        menu = QMenu()
        show = QAction("Show ULTRON", self)
        show.triggered.connect(lambda: self.summon("tray"))
        stop = QAction("EMERGENCY STOP", self)
        stop.triggered.connect(self._estop_clicked)
        quit_ = QAction("Quit ULTRON", self)
        quit_.triggered.connect(self._quit)
        for a in (show, stop, quit_):
            menu.addAction(a)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip("ULTRON")
        self.tray.activated.connect(lambda r: self.summon("tray") if r == QSystemTrayIcon.Trigger else None)
        self.tray.show()

    # -- actions -------------------------------------------------------------
    def _on_send(self, text: str, include_screen: bool):
        image = None
        if include_screen:
            try:
                from jarvis.computer.screen import capture

                self.hide()
                QApplication.processEvents()
                image, _ = capture()
            finally:
                self.show()
        self.j.orchestrator.handle(text, "chat", image)

    def _estop_clicked(self):
        if self.s.security.stopped:
            self.s.security.reset_stop()
            self.j.orchestrator.reply("Emergency stop cleared. Resuming normal operation.", speak=False)
        else:
            self.s.security.emergency_stop("user")
            n = self.s.tasks.cancel_all()
            if self.voice:
                self.voice.interrupt()
            self.j.orchestrator.reply(f"Emergency stop engaged. {n} task(s) cancelled. Press RESUME to continue.", speak=False)

    def _decide(self, rid: str, approved: bool):
        self.s.security.resolve(rid, approved)
        self._approvals.pop(rid, None)

    # -- voice ---------------------------------------------------------------
    def _ensure_voice(self) -> bool:
        if self.voice is None:
            try:
                from jarvis.voice.service import VoiceService

                self.voice = VoiceService(self.s, self.j.orchestrator)
                self.j.voice = self.voice
            except Exception as e:
                log.exception("voice init failed")
                self.chat.add("assistant", f"Voice system unavailable: {e}", "voice")
                return False
        return True

    def _voice_status(self) -> str:
        if self.voice is None:
            try:
                from jarvis.voice.service import capability_report
                return capability_report()
            except Exception as e:
                return f"voice modules not loadable: {e}"
        return self.voice.status()

    def _voice_enabled_changed(self, on: bool):
        if on and self._ensure_voice():
            self.voice.start_output()
            if self.s.settings.get("voice.always_listen", True) and not self.mic_btn.isChecked():
                self.mic_btn.setChecked(True)   # hands-free: say "Jarvis" and talk
        elif not on and self.voice:
            self.voice.stop()
            self.mic_btn.setChecked(False)

    def _toggle_listening(self, on: bool):
        if on:
            if not self._ensure_voice():
                self.mic_btn.setChecked(False)
                return
            ok, msg = self.voice.start_listening()
            if not ok:
                self.mic_btn.blockSignals(True)
                self.mic_btn.setChecked(False)
                self.mic_btn.blockSignals(False)
                self.chat.add("assistant", msg, "voice")
                return
        elif self.voice:
            self.voice.stop_listening()
        self.mic_btn.setText("🎙 Listening ON" if self.mic_btn.isChecked() else "🎙 Listening off")
        self.mic_btn.setStyleSheet(f"border-color: {theme.OK}; color: {theme.OK};" if self.mic_btn.isChecked() else "")

    def _ptt_down(self):
        if self._ensure_voice():
            ok, msg = self.voice.ptt_start()
            if not ok:
                self.chat.add("assistant", msg, "voice")

    def _ptt_up(self):
        if self.voice:
            self.voice.ptt_stop()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_F9 and not e.isAutoRepeat():
            self._ptt_down()
        super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_F9 and not e.isAutoRepeat():
            self._ptt_up()
        super().keyReleaseEvent(e)

    # -- event handling ----------------------------------------------------------
    _COMMAND_TOPICS = {events.TASK_UPDATED, events.AGENT_ACTIVITY, events.MEMORY_CHANGED, events.INSIGHTS_UPDATED,
                       events.EMERGENCY_STOP, events.APPROVAL_REQUEST, events.APPROVAL_RESOLVED, events.MONITOR_ALERT,
                       events.SECURITY_ALERT, events.PROVIDER_STATUS, events.OBJECTIVE_UPDATED}

    def _on_event(self, topic: str, d: dict):
        if topic in self._COMMAND_TOPICS:
            self.command_page.schedule_refresh()
        elif topic == events.VOICE_STATE:
            self.command_page.set_voice(d.get("state", ""))
        if topic == events.CHAT_MESSAGE:
            self.chat.add(d["role"], d["text"], d.get("agent"), d.get("source"))
        elif topic == events.AGENT_ACTIVITY:
            if d.get("kind") == "tool_done":
                return
            color = {"denied": theme.DANGER, "approval": theme.WARN, "result": theme.OK, "retry": theme.WARN,
                     "route": theme.ACCENT, "delegate": theme.ACCENT}.get(d.get("kind"), theme.MUTED)
            self.feed.append(f"<span style='color:{theme.MUTED}'>{ts(__import__('time').time())[-8:]}</span> "
                             f"<b style='color:{theme.ACCENT}'>{html.escape(d.get('agent', ''))}</b> "
                             f"<span style='color:{color}'>{html.escape(d.get('text', '')[:300])}</span>")
            self.agents_page.add(d.get("agent", ""), d.get("kind", ""), d.get("text", ""))
        elif topic == events.TASK_UPDATED:
            self.tasks_page.update_task(d["task"])
            if d["task"].get("agent") == "learning" and d["task"].get("status") in FINAL:
                self.skills_page.refresh()
            if d["task"].get("agent") == "research":
                self.research_page.refresh()
            if d["task"].get("agent") == "selfimprove" and d["task"].get("status") in FINAL                     and self.improve_page.isVisible():
                self.improve_page.refresh()
        elif topic == events.APPROVAL_REQUEST:
            req = d["request"]
            dlg = ApprovalDialog(req, self._decide, self)
            dlg.remaining = int(self.s.settings.get("security.approval_timeout_s", 120))
            self._approvals[req["id"]] = dlg
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            QApplication.alert(self)
            if self.voice:
                self.voice.say(f"I need your approval: {req['summary']}")
        elif topic == events.APPROVAL_RESOLVED:
            dlg = self._approvals.pop(d["id"], None)
            if dlg:
                dlg._done = True
                dlg.close()
        elif topic == events.MONITOR_ALERT:
            color = {"warning": theme.WARN, "critical": theme.DANGER}.get(d.get("level"), theme.ACCENT)
            self.feed.append(f"<b style='color:{color}'>MONITOR: {html.escape(d['text'])}</b>")
            if d.get("level") in ("warning", "critical"):
                self.alert.setText(f"<b style='color:{color}'>⚠ {html.escape(d['text'])}</b>")
                self.alert.show()
                QTimer.singleShot(15000, self.alert.hide)
            if self.monitor_page.isVisible():
                self.monitor_page.refresh()
        elif topic == events.SECURITY_ALERT:
            color = theme.DANGER if d.get("level") == "critical" else theme.WARN
            self.alert.setText(f"<b style='color:{color}'>⚠ {html.escape(d['text'])}</b>")
            self.alert.show()
            QTimer.singleShot(15000, self.alert.hide)
            self.feed.append(f"<b style='color:{color}'>SECURITY: {html.escape(d['text'])}</b>")
        elif topic == events.EMERGENCY_STOP:
            self.stop_btn.setText("▶  RESUME" if d["active"] else "■  EMERGENCY STOP")
            for dlg in list(self._approvals.values()):
                dlg._done = True
                dlg.close()
            self._approvals.clear()
        elif topic == events.MEMORY_CHANGED:
            self.memory_page.refresh()
            self.skills_page.refresh()
            self.research_page.refresh()
            if self.improve_page.isVisible():
                self.improve_page.refresh()
        elif topic == events.PROVIDER_STATUS:
            self.provider_label.setText("AI core: " + self.s.router.describe())
            if self.stack.currentWidget() is self.providers_page:
                self.providers_page.refresh()
        elif topic == events.VOICE_STATE:
            self._voice_state = d["state"]
            self.wave.active = d["state"] in ("listening", "speaking", "recording")
        elif topic == events.VOICE_LEVEL:
            self.wave.push(d["level"])
            self.orb.set_level(d["level"])
        elif topic == events.CLAP_DETECTED:
            self.summon("clap")
        elif topic == events.SHOW_WINDOW:
            self.summon(d.get("reason", ""))
        elif topic == events.VOICE_TRANSCRIPT:
            self.chat.typing.setText(f"Heard: {d['text']}")
        elif topic == events.OBJECTIVE_UPDATED:
            if self.stack.currentWidget() is self.objectives_page:
                self.objectives_page.refresh()
        elif topic == events.INSIGHTS_UPDATED:
            self._update_insight_badge()
            if self.stack.currentWidget() is self.insights_page:
                self.insights_page.refresh()
        elif topic == events.NOTIFICATION:
            if d.get("title") != "JARVIS" and self.tray.isVisible():
                self.tray.showMessage(d.get("title", "JARVIS"), d.get("text", ""), app_icon(), 8000)

    def _update_state(self):
        active = self.s.tasks.active()
        if self.s.security.stopped:
            state = "stopped"
        elif self._voice_state in ("speaking",):
            state = "speaking"
        elif self._voice_state in ("listening", "recording"):
            state = "listening"
        elif active:
            state = "thinking"
        else:
            state = "idle" if self.s.router.active_provider() else "offline"
        self.orb.set_state(state)
        label = {"idle": "STANDBY", "offline": "OFFLINE MODE", "thinking": "WORKING", "listening": "LISTENING",
                 "speaking": "SPEAKING", "stopped": "HALTED"}[state]
        self.state_label.setText(label)
        self.active_label.setText(f"{len(active)} active task(s): " + "; ".join(t.title[:40] for t in active[:3])
                                  if active else "No active tasks")
        self.chat.typing.setText("ULTRON is working…" if active else self.chat.typing.text() if self._voice_state != "idle" else "")

    def closeEvent(self, e):
        if not self._quitting and self.s.settings.get("ui.close_to_tray", True):
            # Keep running in the tray so the hotkey, reminders and clap-to-open keep working.
            e.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage("ULTRON is still running",
                                      "Clap twice or click the tray icon to bring me back. Quit from the tray menu.",
                                      app_icon(), 6000)
            return
        if self.clap is not None:
            self.clap.stop()
        if self.voice:
            try:
                self.voice.stop()
            except Exception:
                pass
        self.hotkey.stop()
        self.tray.hide()
        self.bridge.close()
        super().closeEvent(e)
        QApplication.instance().quit()
