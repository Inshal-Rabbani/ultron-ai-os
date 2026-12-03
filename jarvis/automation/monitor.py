"""Monitoring & self-healing.

Every few seconds the monitor:
* checks system health (CPU, RAM, VRAM, GPU temperature, disk space, battery) and alerts
  on sustained problems, with a cooldown so the same problem is not reported repeatedly;
* watches the AI providers and reports when the active one changes or disappears;
* runs a task watchdog that flags tasks making no progress;
* restarts background services (scheduler) whose threads have died;
* evaluates user-created watchers: process exit, download finished, new files in a folder.

Watchers only *observe* and notify. They never run actions, so a stored watcher cannot
do anything harmful.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import psutil

from jarvis.core import events, system_info

if TYPE_CHECKING:
    from jarvis.core.services import Services

log = logging.getLogger(__name__)

PARTIAL_SUFFIXES = (".crdownload", ".part", ".partial", ".download", ".tmp", ".opdownload")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    level: str = "info"   # info | warning | critical


class Monitor:
    def __init__(self, services: "Services", tick_s: float = 5.0,
                 snapshot_fn: Callable[[], system_info.SystemStatus] = system_info.snapshot):
        self.s = services
        self.tick_s = tick_s
        self.snapshot_fn = snapshot_fn
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cooldown: dict[str, float] = {}
        self._sustained: dict[str, float] = {}
        self._stalled_reported: set[str] = set()
        self._last_provider: str | None = "?"
        self._last_provider_check = 0.0
        self.last_tick = 0.0
        self.cooldown_s = 600.0
        self.sustain_s = 60.0
        self.stall_s = float(services.settings.get("monitor.stall_minutes", 5)) * 60
        self.last_health: list[Check] = []

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        while not self._stop.wait(self.tick_s):
            try:
                self.tick()
            except Exception:
                log.exception("monitor tick failed")

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        self.last_tick = now
        self.check_system(now)
        self.check_tasks(now)
        self.heal_services()
        self.check_watchers(now)
        if now - self._last_provider_check > 60:
            self._last_provider_check = now
            self.check_provider()

    # -- alerts --------------------------------------------------------------
    def alert(self, key: str, level: str, text: str, source: str = "monitor", now: float | None = None,
              cooldown: bool = True) -> bool:
        now = now or time.time()
        if cooldown and now - self._cooldown.get(key, 0) < self.cooldown_s:
            return False
        self._cooldown[key] = now
        self.s.store.execute("INSERT INTO alerts(ts, level, source, text) VALUES (?,?,?,?)", (now, level, source, text))
        self.s.bus.publish(events.MONITOR_ALERT, level=level, text=text, source=source)
        self.s.notify("JARVIS " + ("warning" if level != "info" else "notice"), text)
        self.s.activity("monitor", "alert", text)
        return True

    def recent_alerts(self, limit: int = 100) -> list[dict]:
        return self.s.store.query("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,))

    def _sustained_for(self, key: str, condition: bool, now: float) -> float:
        """Seconds a condition has been continuously true (0 if false)."""
        if not condition:
            self._sustained.pop(key, None)
            return 0.0
        start = self._sustained.setdefault(key, now)
        return now - start

    # -- system health ---------------------------------------------------------
    def check_system(self, now: float) -> list[Check]:
        st = self.snapshot_fn()
        checks: list[Check] = []
        ram_pct = st.ram_used_gb / st.ram_total_gb * 100 if st.ram_total_gb else 0
        cpu_for = self._sustained_for("cpu", st.cpu >= 90, now)
        checks.append(Check("CPU", cpu_for < self.sustain_s, f"{st.cpu:.0f}%", "warning"))
        if cpu_for >= self.sustain_s:
            self.alert("cpu", "warning", f"CPU has been above 90% for {cpu_for / 60:.0f}+ min. {top_processes('cpu')}", now=now)
        ram_for = self._sustained_for("ram", ram_pct >= 92, now)
        checks.append(Check("Memory", ram_for < self.sustain_s, f"{st.ram_used_gb:.1f}/{st.ram_total_gb:.0f} GB ({ram_pct:.0f}%)", "warning"))
        if ram_for >= self.sustain_s:
            self.alert("ram", "warning", f"Memory is {ram_pct:.0f}% full. {top_processes('memory')}", now=now)
        if st.vram_total_gb:
            vpct = (st.vram_used_gb or 0) / st.vram_total_gb * 100
            checks.append(Check("VRAM", vpct < 97, f"{st.vram_used_gb:.1f}/{st.vram_total_gb:.0f} GB", "warning"))
            if vpct >= 97 and self._sustained_for("vram", True, now) >= self.sustain_s:
                self.alert("vram", "warning", "GPU memory is almost full; local AI or speech recognition may slow down or fail.", now=now)
            elif vpct < 97:
                self._sustained_for("vram", False, now)
        if st.gpu_temp is not None:
            hot = st.gpu_temp >= 87
            checks.append(Check("GPU temperature", not hot, f"{st.gpu_temp}°C", "warning"))
            if hot and self._sustained_for("gputemp", True, now) >= self.sustain_s:
                self.alert("gputemp", "warning", f"GPU is running hot ({st.gpu_temp}°C). Check ventilation.", now=now)
            elif not hot:
                self._sustained_for("gputemp", False, now)
        for drive in disk_drives():
            try:
                free_gb = shutil.disk_usage(drive).free / 1024**3
            except OSError:
                continue
            low = free_gb < 5
            checks.append(Check(f"Disk {drive}", not low, f"{free_gb:.1f} GB free", "warning"))
            if low:
                self.alert(f"disk:{drive}", "warning", f"Drive {drive} has only {free_gb:.1f} GB free.", now=now)
        if st.battery is not None:
            low = st.battery <= 15 and not st.plugged
            checks.append(Check("Battery", not low, f"{st.battery:.0f}%" + (" (charging)" if st.plugged else ""), "warning"))
            if low:
                self.alert("battery", "warning", f"Battery at {st.battery:.0f}% and not charging. Plug in soon.", now=now)
        self.last_health = checks
        return checks

    # -- providers -------------------------------------------------------------
    def check_provider(self) -> None:
        router = self.s.router
        if router is None:
            return
        try:
            router.refresh()
            name = router.describe()
        except Exception as e:
            name = f"error: {e}"
        if self._last_provider not in ("?", name):
            level = "warning" if "offline" in name else "info"
            self.alert(f"provider:{name}", level, f"AI core changed: {self._last_provider} → {name}", cooldown=False)
        self._last_provider = name

    # -- tasks -----------------------------------------------------------------
    def check_tasks(self, now: float) -> None:
        engine = self.s.tasks
        if engine is None:
            return
        pending = set(self.s.security.pending_ids()) if hasattr(self.s.security, "pending_ids") else set()
        for t in engine.active():
            idle = now - t.updated
            if idle > self.stall_s and t.id not in self._stalled_reported and not pending:
                self._stalled_reported.add(t.id)
                self.alert(f"stall:{t.id}", "warning",
                           f"Task '{t.title[:60]}' has made no progress for {idle / 60:.0f} min. You can cancel it in the Tasks panel.",
                           now=now, cooldown=False)

    # -- self-healing ----------------------------------------------------------
    def heal_services(self) -> None:
        sched = self.s.scheduler
        if sched is not None and sched._thread is not None and not sched._thread.is_alive() and not sched._stop.is_set():
            log.warning("Scheduler thread died; restarting")
            sched._thread = None
            sched.start()
            self.alert("heal:scheduler", "warning", "The scheduler stopped unexpectedly and was restarted.")

    def health_report(self) -> list[Check]:
        checks = list(self.last_health or self.check_system(time.time()))
        router = self.s.router
        if router is not None:
            desc = router.describe()
            checks.insert(0, Check("AI core", "offline" not in desc, desc, "warning"))
        sched = self.s.scheduler
        if sched is not None:
            checks.append(Check("Scheduler", bool(sched._thread and sched._thread.is_alive()), "running" if sched._thread and sched._thread.is_alive() else "stopped", "critical"))
        checks.append(Check("Monitor", self.alive or self.last_tick > time.time() - 30, "running" if self.alive else "stopped", "critical"))
        if time.time() - getattr(self, "_audit_checked", 0) > 60:
            self._audit_result = self.s.audit.verify_chain()
            self._audit_checked = time.time()
        ok, bad = self._audit_result
        checks.append(Check("Audit log integrity", ok, "intact" if ok else f"broken at entry {bad}", "critical"))
        try:
            self.s.store.query("SELECT 1")
            checks.append(Check("Database", True, "ok"))
        except Exception as e:
            checks.append(Check("Database", False, str(e), "critical"))
        active = self.s.tasks.active() if self.s.tasks else []
        checks.append(Check("Tasks", True, f"{len(active)} active"))
        checks.append(Check("Emergency stop", not self.s.security.stopped, "ACTIVE" if self.s.security.stopped else "clear", "critical"))
        return checks

    # -- watchers --------------------------------------------------------------
    def add_watcher(self, kind: str, target: str, label: str = "", params: dict | None = None) -> str:
        if kind not in WATCHERS:
            raise ValueError(f"Unknown watcher kind {kind}")
        state = WATCHERS[kind].init(target, params or {})
        wid = uuid.uuid4().hex[:8]
        self.s.store.execute(
            "INSERT INTO watchers(id, kind, target, label, params, state, created) VALUES (?,?,?,?,?,?,?)",
            (wid, kind, target, label or target, json.dumps(params or {}), json.dumps(state), time.time()))
        self.s.audit.record("monitor", "watcher.create", f"{kind}:{target}")
        return wid

    def list_watchers(self, include_done: bool = False) -> list[dict]:
        rows = self.s.store.query("SELECT * FROM watchers" + ("" if include_done else " WHERE enabled=1") + " ORDER BY created DESC")
        for r in rows:
            r["params"], r["state"] = json.loads(r["params"]), json.loads(r["state"])
        return rows

    def cancel_watcher(self, wid: str) -> bool:
        return self.s.store.execute("UPDATE watchers SET enabled=0 WHERE id=? AND enabled=1", (wid,)).rowcount > 0

    def check_watchers(self, now: float) -> int:
        fired = 0
        for w in self.list_watchers():
            kind = WATCHERS.get(w["kind"])
            if not kind:
                continue
            try:
                done, message, state = kind.check(w["target"], w["params"], w["state"], now)
            except Exception as e:
                done, message, state = False, "", {**w["state"], "error": str(e)}
            if done:
                fired += 1
                self.s.store.execute("UPDATE watchers SET enabled=0, triggered=?, state=? WHERE id=?",
                                     (now, json.dumps(state), w["id"]))
                text = f"{w['label']}: {message}"
                self.alert(f"watch:{w['id']}", "info", text, source="watcher", now=now, cooldown=False)
                self.s.bus.publish(events.CHAT_MESSAGE, role="assistant", text=f"Heads up - {text}", agent="assistant", speak=True)
            elif state != w["state"]:
                self.s.store.execute("UPDATE watchers SET state=? WHERE id=?", (json.dumps(state), w["id"]))
        return fired


# ---- watcher kinds ---------------------------------------------------------------
class ProcessExit:
    """Fires when a process (pid or executable name) is no longer running."""

    @staticmethod
    def _running(target: str) -> list[int]:
        if target.isdigit():
            return [int(target)] if psutil.pid_exists(int(target)) else []
        name = target.lower().removesuffix(".exe")
        out = []
        for p in psutil.process_iter(["name", "pid"]):
            n = (p.info.get("name") or "").lower().removesuffix(".exe")
            if n == name:
                out.append(p.info["pid"])
        return out

    @classmethod
    def init(cls, target: str, params: dict) -> dict:
        pids = cls._running(target)
        if not pids:
            raise ValueError(f"No running process matches '{target}'")
        return {"pids": pids}

    @classmethod
    def check(cls, target, params, state, now):
        alive = [pid for pid in state.get("pids", []) if psutil.pid_exists(pid)]
        if not alive:
            return True, "the process has finished.", {**state, "pids": []}
        return False, "", {**state, "pids": alive}


class FileReady:
    """Fires when a file exists, is not a partial download, and its size stopped changing."""

    @staticmethod
    def init(target: str, params: dict) -> dict:
        return {"size": -1, "stable_ticks": 0}

    @staticmethod
    def check(target, params, state, now):
        p = Path(target)
        partial = any(Path(str(p) + suf).exists() for suf in PARTIAL_SUFFIXES)
        if not p.exists() or partial:
            return False, "", {"size": -1, "stable_ticks": 0}
        size = p.stat().st_size
        stable = state.get("stable_ticks", 0) + 1 if size == state.get("size") and size > 0 else 0
        if stable >= int(params.get("stable_ticks", 2)):
            return True, f"{p.name} is ready ({size / 1024**2:.1f} MB).", {"size": size, "stable_ticks": stable}
        return False, "", {"size": size, "stable_ticks": stable}


class FolderNewFiles:
    """Fires when new completed files appear in a folder (e.g. Downloads, a render output folder)."""

    @staticmethod
    def _files(target: str) -> dict[str, int]:
        d = Path(target)
        out = {}
        for e in d.iterdir():
            if e.is_file() and not e.name.lower().endswith(PARTIAL_SUFFIXES) and not e.name.startswith("~$"):
                out[e.name] = e.stat().st_size
        return out

    @classmethod
    def init(cls, target: str, params: dict) -> dict:
        if not Path(target).is_dir():
            raise ValueError(f"Not a folder: {target}")
        return {"known": sorted(cls._files(target)), "candidates": {}}

    @classmethod
    def check(cls, target, params, state, now):
        files = cls._files(target)
        known = set(state.get("known", []))
        cand = state.get("candidates", {})
        ready = [n for n, sz in files.items() if n not in known and cand.get(n) == sz and sz > 0]
        new_cand = {n: sz for n, sz in files.items() if n not in known}
        if ready:
            return True, f"new file(s): {', '.join(sorted(ready)[:5])}", {"known": sorted(known | set(ready)), "candidates": {}}
        return False, "", {"known": sorted(known), "candidates": new_cand}


WATCHERS = {"process_exit": ProcessExit, "file_ready": FileReady, "folder_new_files": FolderNewFiles}


def disk_drives() -> list[str]:
    out = []
    for part in psutil.disk_partitions(all=False):
        if "fixed" in part.opts or (os.name == "nt" and part.fstype in ("NTFS", "ReFS", "exFAT")):
            out.append(part.mountpoint)
    return out or [os.path.abspath(os.sep)]


def top_processes(by: str = "memory", n: int = 3) -> str:
    procs = []
    for p in psutil.process_iter(["name", "memory_info", "cpu_percent"]):
        try:
            v = p.info["memory_info"].rss if by == "memory" else p.info["cpu_percent"] or 0
            procs.append((v, p.info["name"]))
        except Exception:
            continue
    procs.sort(reverse=True)
    if by == "memory":
        return "Top: " + ", ".join(f"{name} ({v / 1024**3:.1f} GB)" for v, name in procs[:n])
    return "Top: " + ", ".join(f"{name}" for v, name in procs[:n])
