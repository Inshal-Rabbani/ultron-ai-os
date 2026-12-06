"""Application bootstrap: builds the service graph used by the GUI, CLI and tests."""
from __future__ import annotations

import logging
from pathlib import Path

from jarvis.automation import tools as automation_tools
from jarvis.automation.monitor import Monitor
from jarvis.automation.scheduler import Scheduler
from jarvis.automation.task_engine import TaskEngine
from jarvis.automation.tools import full_briefing
from jarvis.browser import automation as browser_tools
from jarvis.browser import web as web_tools
from jarvis.computer import files as file_tools
from jarvis.computer import screen as screen_tools
from jarvis.computer import coding as coding_tools
from jarvis.computer import documents as document_tools
from jarvis.computer import vision as vision_tools
from jarvis.integrations import mail_calendar as google_tools
from jarvis.computer import shell as shell_tools
from jarvis.computer import apps_weather as apps_tools
from jarvis.computer import system_control as system_tools
from jarvis.computer import windows as window_tools
from jarvis.computer import utilities as utility_tools
from jarvis.core import events, overview
from jarvis.core.config import DATA_DIR, Settings, ensure_dirs, load_secrets
from jarvis.core.events import EventBus
from jarvis.core.orchestrator import Orchestrator
from jarvis.core.services import Services
from jarvis.core.tools import ToolRegistry
from jarvis.integrations.llm.router import ModelRouter
from jarvis.learning import tools as learning_tools
from jarvis.research import tools as research_tools
from jarvis.selfimprove import tools as selfimprove_tools
from jarvis.business import tools as business_tools
from jarvis.proactive import tools as proactive_tools
from jarvis.memory import tools as memory_tools
from jarvis.memory.store import Store
from jarvis.security.audit import AuditLog
from jarvis.security.permissions import SecurityManager

log = logging.getLogger(__name__)


def build_tools(settings: Settings) -> ToolRegistry:
    reg = ToolRegistry()
    file_tools.register(reg, settings)
    window_tools.register(reg)
    system_tools.register(reg)
    apps_tools.register(reg)
    screen_tools.register(reg)
    shell_tools.register(reg)
    coding_tools.register(reg)
    document_tools.register(reg, settings)
    vision_tools.register(reg)
    utility_tools.register(reg, settings)
    google_tools.register(reg)
    web_tools.register(reg)
    browser_tools.register(reg)
    memory_tools.register(reg)
    automation_tools.register(reg)
    automation_tools.register_monitor_tools(reg)
    learning_tools.register(reg)
    research_tools.register(reg)
    selfimprove_tools.register(reg)
    business_tools.register(reg)
    proactive_tools.register(reg)
    overview.register(reg)
    from jarvis.integrations import providers as provider_tools

    provider_tools.register(reg)
    from jarvis.objectives import tools as objective_tools

    objective_tools.register(reg)
    try:                                  # the trading lab is a separate module: its failure must not stop JARVIS
        from jarvis.trading import tools as trading_tools

        trading_tools.register(reg)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("trading lab tools unavailable")
    return reg


def install_crash_hooks(services: Services) -> None:
    """Uncaught errors in any thread are logged and surfaced instead of silently killing a component."""
    import sys
    import threading

    def report(where: str, exc_type, exc, tb) -> None:
        log.error("Uncaught exception in %s", where, exc_info=(exc_type, exc, tb))
        try:
            services.audit.record("system", "crash", where, decision="logged", detail=f"{exc_type.__name__}: {exc}")
            services.bus.publish(events.MONITOR_ALERT, level="warning", source="crash",
                                 text=f"Internal error in {where}: {exc_type.__name__}: {exc}. Logged to logs/jarvis.log.")
        except Exception:
            pass

    def thread_hook(args) -> None:
        if args.exc_type is SystemExit:
            return
        report(f"thread '{args.thread.name if args.thread else '?'}'", args.exc_type, args.exc_value, args.exc_traceback)

    def main_hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        report("main thread", exc_type, exc, tb)

    threading.excepthook = thread_hook
    sys.excepthook = main_hook


class Jarvis:
    """Owns every subsystem; start() launches background services, shutdown() stops them."""

    def __init__(self, db_path: Path | str | None = None, settings_path: Path | None = None,
                 policy_path: Path | None = None):
        ensure_dirs()
        load_secrets()
        self.settings = Settings(settings_path) if settings_path else Settings()
        self.bus = EventBus()
        self.store = Store(db_path or DATA_DIR / "jarvis.db")
        self.audit = AuditLog(self.store)
        kwargs = {"policy_file": policy_path} if policy_path else {}
        self.security = SecurityManager(self.bus, self.audit, self.settings.get("security.approval_timeout_s", 120), **kwargs)
        self.services = Services(self.settings, self.bus, self.store, self.audit, self.security, build_tools(self.settings))
        from jarvis.integrations.providers import ProviderHub

        self.provider_hub = ProviderHub(self.settings, self.store)   # usage, cool-downs, connection tests
        self.services.extras["provider_hub"] = self.provider_hub
        self.services.router = ModelRouter(self.settings, self.bus, self.provider_hub)
        self.services.tasks = TaskEngine(self.services)
        self.services.scheduler = Scheduler(self.services)
        self.services.monitor = Monitor(self.services)
        self.services.extras["monitor"] = self.services.monitor
        self.orchestrator = Orchestrator(self.services)
        self.services.extras["orchestrator"] = self.orchestrator
        from jarvis.objectives.engine import get_objectives

        get_objectives(self.services)        # V2.13: objectives that were running when JARVIS closed are paused
        from jarvis.learning.engine import LearningEngine

        self.services.extras["learning_engine"] = LearningEngine(self.services)
        from jarvis.memory.semantic import get_index

        self.memory_index = get_index(self.services)   # V2.5 semantic search (index kept in step in the background)
        self.voice = None
        self._register_scheduled_actions()

    def _register_scheduled_actions(self) -> None:
        sched = self.services.scheduler

        def reminder(payload: dict) -> None:
            text = payload.get("text", "Reminder")
            self.services.notify("Reminder", text)
            self.orchestrator.reply(f"Reminder: {text}", "assistant")

        def briefing(payload: dict) -> None:
            self.orchestrator.reply(full_briefing(self.services), "assistant")

        def proactive_scan(payload: dict) -> None:   # read-only scan; notifies per the user's preferences
            from jarvis.proactive.engine import get_proactive

            eng = get_proactive(self.services)
            if eng.cfg()["enabled"]:
                eng.scan(notify=True)

        sched.register_action("proactive_scan", proactive_scan)

        sched.register_action("reminder", reminder)
        sched.register_action("briefing", briefing)

        def self_check(payload: dict) -> None:   # read-only health check; never changes code
            from jarvis.selfimprove.engine import get_engine

            try:
                get_engine(self.services).start_check(full=bool(payload.get("full")), source="schedule")
            except Exception:
                log.exception("scheduled self check failed")

        sched.register_action("self_check", self_check)

        def business_check(payload: dict) -> None:   # read-only: low stock and items awaiting approval
            from jarvis.business.service import get_business

            try:
                notes = get_business(self.services).check()
            except Exception:
                log.exception("business check failed")
                return
            if notes:
                self.services.notify("Business", "\n".join(notes))

        sched.register_action("business_check", business_check)

        def trading_tick(payload: dict) -> None:   # paper bots, loss limits, price alerts (no real orders exist)
            if not (self.services.extras.get("trading_lab") or self._trading_active()):
                return
            try:
                from jarvis.trading.lab import get_lab

                get_lab(self.services).broker.tick()
            except Exception:
                log.exception("trading tick failed")

        sched.register_action("trading_tick", trading_tick)

        def objective_repeat(payload: dict) -> None:   # the user scheduled this objective to run again
            from jarvis.objectives.engine import get_objectives

            try:
                get_objectives(self.services).repeat(payload.get("id", ""))
            except Exception:  # noqa: BLE001
                log.exception("scheduled objective failed to start")

        sched.register_action("objective_repeat", objective_repeat)

        def db_backup(payload: dict) -> None:
            self.backup_database()

        sched.register_action("db_backup", db_backup)

    def check_database(self) -> str:
        """Stop with a clear error if the database is damaged, instead of failing somewhere later."""
        import sqlite3

        from jarvis.memory import dbsafety

        state = dbsafety.quick_check(self.store)
        if state != "ok":
            log.error("database check failed: %s", state)
            raise sqlite3.DatabaseError(f"database check failed: {state}")
        return state

    def backup_database(self) -> str | None:
        from jarvis.memory import dbsafety

        try:
            path = dbsafety.backup(self.store, keep=int(self.settings.get("backup.keep", 7)))
        except Exception as e:  # noqa: BLE001
            log.error("database backup failed: %s", e)
            self.bus.publish(events.MONITOR_ALERT, level="warning", source="backup",
                             text=f"Database backup failed: {e}")
            return None
        return str(path) if path else None

    def _schedule_db_backup(self) -> None:
        """A consistent backup every day (and now, if the newest one is over a day old)."""
        import threading
        import time

        from jarvis.memory import dbsafety

        sched = self.services.scheduler
        if not [r for r in sched.list() if r["action"] == "db_backup"]:
            sched.every(24 * 3600, "db_backup", {})
        last = dbsafety.latest_backup(self.store)
        if self.store.path != ":memory:" and (last is None or time.time() - last.stat().st_mtime > 24 * 3600):
            threading.Thread(target=self.backup_database, name="db-backup", daemon=True).start()

    def start(self) -> None:
        self.check_database()
        self.audit.record("system", "startup")
        self.services.scheduler.start()
        self.services.monitor.start()
        install_crash_hooks(self.services)
        try:
            self.services.router.refresh()
            active = self.services.router.active_provider()
            if active is not None and hasattr(active, "warm_up"):
                import threading
                threading.Thread(target=active.warm_up, name="llm-warmup", daemon=True).start()
        except Exception:
            log.exception("provider refresh failed")
        self._start_memory_index()
        self._schedule_self_check()
        self._schedule_business_check()
        self._schedule_trading_tick()
        if self.settings.get("backup.enabled", True):
            self._schedule_db_backup()
        self.schedule_proactive_scan()
        self._first_proactive_scan()

    def _first_proactive_scan(self, delay: float = 90.0) -> None:
        """Scan once shortly after start, so insights don't wait for the first hourly run (same preferences)."""
        import threading

        def run():
            try:
                from jarvis.proactive.engine import get_proactive

                eng = get_proactive(self.services)
                if eng.cfg()["enabled"] and not self.services.security.stopped:
                    eng.scan(notify=True)
            except Exception:  # noqa: BLE001
                log.exception("first proactive scan failed")

        t = threading.Timer(delay, run)
        t.daemon = True
        t.start()
        self._proactive_timer = t

    def schedule_proactive_scan(self) -> None:
        """One interval job at proactive.scan_minutes (re-created when the interval changes), none when it's off."""
        sched = self.services.scheduler
        mine = [r for r in sched.list() if r["action"] == "proactive_scan"]
        on = bool(self.settings.get("proactive.enabled", True))
        seconds = max(15, int(self.settings.get("proactive.scan_minutes", 60) or 60)) * 60
        keep = [r for r in mine if on and int(r["spec"]) == seconds]
        for r in mine:
            if r not in keep[:1]:
                sched.cancel(r["id"])
        if on and not keep:
            sched.every(seconds, "proactive_scan", {})

    def _trading_active(self) -> bool:
        """True if the lab has bots or alerts (checked without opening it when its database doesn't exist)."""
        from pathlib import Path

        path = str(getattr(self.store, "path", ":memory:"))
        if path == ":memory:" or not Path(path).with_name("trading.db").exists():
            return False
        import sqlite3

        try:
            con = sqlite3.connect(Path(path).with_name("trading.db"))
            try:
                n = con.execute("SELECT (SELECT COUNT(*) FROM bots WHERE enabled=1) + (SELECT COUNT(*) FROM alerts "
                                "WHERE active=1) + (SELECT COUNT(*) FROM paper_positions)").fetchone()[0]
            finally:
                con.close()
            return n > 0
        except Exception:  # noqa: BLE001
            return False

    def _schedule_trading_tick(self) -> None:
        sched = self.services.scheduler
        if not [r for r in sched.list() if r["action"] == "trading_tick"]:
            sched.every(int(self.settings.get("trading.tick_seconds", 300)), "trading_tick", {})

    def _schedule_business_check(self) -> None:
        sched = self.services.scheduler
        mine = [r for r in sched.list() if r["action"] == "business_check"]
        on = bool(self.settings.get("business.daily_check", True))
        if on and not mine:
            sched.every(24 * 3600, "business_check", {})
        elif not on:
            for r in mine:
                sched.cancel(r["id"])

    def _schedule_self_check(self) -> None:
        sched = self.services.scheduler
        mine = [r for r in sched.list() if r["action"] == "self_check"]
        if self.settings.get("selfimprove.auto_check", True) and not mine:
            sched.every(24 * 3600, "self_check", {"full": False})
        elif not self.settings.get("selfimprove.auto_check", True):
            for r in mine:
                sched.cancel(r["id"])

    def _start_memory_index(self) -> None:
        """Embed new/changed memories in the background (debounced on MEMORY_CHANGED) and warn once about any
        credential stored by an older version, so the user can delete it."""
        import threading

        from jarvis.security.secrets import find_secret

        idx = self.memory_index
        idx.sync_in_background()
        timer: list[threading.Timer | None] = [None]

        def changed(event=None, **_):   # the bus passes the event positionally
            if timer[0] is not None:
                timer[0].cancel()
            timer[0] = threading.Timer(3.0, idx.sync_in_background)
            timer[0].daemon = True
            timer[0].start()

        self.bus.subscribe(events.MEMORY_CHANGED, changed)
        bad = [r["id"] for r in self.store.query("SELECT id, content FROM memories") if find_secret(r["content"])]
        if bad:
            self.bus.publish(events.SECURITY_ALERT, level="warning",
                             text=f"{len(bad)} stored memory item(s) look like credentials (ids: {', '.join(bad[:5])}). "
                                  "They are excluded from search; delete them on the Memory page.")

    def shutdown(self) -> None:
        if getattr(self, "_proactive_timer", None) is not None:
            self._proactive_timer.cancel()
        self.audit.record("system", "shutdown")
        self.services.scheduler.stop()
        self.services.monitor.stop()
        self.services.tasks.shutdown()
        if self.voice:
            self.voice.stop()
        browser_tools.BROWSER.close()
        self.bus.publish(events.NOTIFICATION, title="JARVIS", text="Shutting down")
        self.store.close()
