"""Command and code execution. Always requires approval; never inherits secrets.

Code runs in a separate process inside data/sandbox with a scrubbed environment,
isolated Python mode (-I), a timeout and an output cap. This is process isolation,
not a VM: approval remains the main control. Blocked command patterns are refused
even with approval (see security/guard.py).
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import sys
import time
import uuid
from pathlib import Path

import psutil

from jarvis.core.config import FROZEN, SANDBOX_DIR
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import screen_command
from jarvis.security.permissions import Risk

log = logging.getLogger(__name__)
MAX_OUT = 12_000
_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH)", re.I)


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


CREATE_NO_WINDOW = 0x08000000
CREATE_SUSPENDED = 0x00000004


class JobLimits:
    """A Windows Job Object around a child process: caps total memory and process count, and
    kills the whole process tree (not just the top process) on timeout, emergency stop or exit."""

    def __init__(self, memory_mb: int = 2048, max_processes: int = 32):
        self.memory_mb, self.max_processes, self.job = memory_mb, max_processes, None

    def attach(self, pid: int) -> bool:
        try:
            import win32api
            import win32con
            import win32job

            job = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] = (
                win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | win32job.JOB_OBJECT_LIMIT_JOB_MEMORY |
                win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS | win32job.JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION)
            info["BasicLimitInformation"]["ActiveProcessLimit"] = self.max_processes
            info["JobMemoryLimit"] = self.memory_mb * 1024 * 1024
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
            h = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
            win32job.AssignProcessToJobObject(job, h)
            self.job = job
            return True
        except Exception as e:  # pragma: no cover - only when pywin32 is unavailable
            log.warning("Could not apply job limits to PID %s: %s", pid, e)
            return False

    def kill_all(self) -> None:
        if self.job is not None:
            try:
                import win32job

                win32job.TerminateJobObject(self.job, 1)
            except Exception:
                pass

    def close(self) -> None:
        if self.job is not None:
            try:
                self.job.Close()  # KILL_ON_JOB_CLOSE ends any leftover background children
            except Exception:
                pass
            self.job = None


def _run(cmd: list[str], cwd: Path, timeout: int, ctx: ToolContext) -> tuple[int | None, str]:
    limits = JobLimits(int(ctx.services.settings.get("security.sandbox_memory_mb", 2048) or 2048))
    # Start suspended so the process (and anything it spawns) is inside the job before it runs.
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW | CREATE_SUSPENDED)
    limits.attach(proc.pid)
    try:
        psutil.Process(proc.pid).resume()
    except psutil.Error:
        pass
    # Drain the pipe continuously: a child that writes more than the pipe buffer (~4 KB) would otherwise block
    # on write and never exit, and every verbose run would end as a timeout.
    chunks: list[bytes] = []
    total = [0]

    def drain():
        for block in iter(lambda: proc.stdout.read1(65536), b""):
            chunks.append(block)
            total[0] += len(block)
            while total[0] > MAX_OUT * 8 and len(chunks) > 1:   # keep memory bounded; only the tail is returned
                total[0] -= len(chunks.pop(0))

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()

    def output() -> str:
        reader.join(5)
        return b"".join(chunks).decode("utf-8", "replace")[-MAX_OUT:]

    deadline = time.time() + timeout
    try:
        while proc.poll() is None:
            if time.time() > deadline:
                limits.kill_all()
                proc.kill()
                proc.wait(5)
                return None, output() + f"\n[killed: exceeded {timeout}s timeout]"
            try:
                ctx.check_stop()
            except Exception:
                limits.kill_all()
                proc.kill()
                raise
            time.sleep(0.1)
        return proc.returncode, output()
    finally:
        limits.close()


def python_exe() -> str:
    """Interpreter for user code. In the packaged app sys.executable is JARVIS.exe, so use an
    installed Python instead (the 'py' launcher or python on PATH)."""
    if not FROZEN:
        return sys.executable
    import shutil

    for name in ("py", "python", "python3"):
        found = shutil.which(name)
        if found and "windowsapps" not in found.lower():  # skip the Microsoft Store stub
            return found
    raise RuntimeError("No Python installation found. Install Python 3.11+ to let JARVIS run code.")


def project_dir(name: str) -> Path:
    safe = re.sub(r"[^\w\-]+", "_", name or "scratch")[:60] or "scratch"
    p = SANDBOX_DIR / "projects" / safe
    p.mkdir(parents=True, exist_ok=True)
    return p


def is_folder_path(project: str) -> bool:
    """'D:\\MyApp', '~/code/site' or '%USERPROFILE%\\x' name a real folder; anything else is a sandbox project name."""
    s = os.path.expandvars(os.path.expanduser((project or "").strip().strip('"')))
    return bool(re.match(r"^[A-Za-z]:[\\/]", s) or s.startswith("\\\\"))


def resolve_project(project: str) -> tuple[Path, bool]:
    """The project's root folder and whether it is a sandbox project. A folder path must already exist and may not be
    a protected system location or part of JARVIS itself."""
    from jarvis.security.guard import is_jarvis_internal, is_protected_path

    if not is_folder_path(project):
        return project_dir(project), True
    p = Path(os.path.expandvars(os.path.expanduser(project.strip().strip('"')))).resolve()
    if not p.is_dir():
        raise FileNotFoundError(f"There is no folder {p}.")
    if is_protected_path(p) or is_jarvis_internal(p) or p == Path(p.anchor):
        raise PermissionError(f"{p} is a system location (or a whole drive, or JARVIS itself); pick a project folder.")
    sandbox = SANDBOX_DIR.resolve()
    return p, p == sandbox or sandbox in p.parents


def python_for(base: Path) -> str:
    """The project's own virtual environment when it has one (made by setup_project_env), else the installed Python."""
    for venv in (".venv", "venv"):
        exe = base / venv / "Scripts" / "python.exe"
        if exe.is_file():
            return str(exe)
    return python_exe()


def code_write_risk(a: dict) -> Risk:
    """Writing in a sandbox project is routine; changing files in the user's own folders asks (unless obey mode)."""
    return Risk.WRITE if not is_folder_path(a.get("project", "")) else Risk.DESTRUCTIVE


def register(reg: ToolRegistry) -> None:
    @tool(reg, "run_command", "Run a PowerShell command (needs user approval each time; dangerous commands are blocked).",
          {"command": {"type": "string"}, "cwd": {"type": "string"}, "timeout_s": {"type": "integer"}},
          ["command"], risk=Risk.EXECUTE, force_ask=lambda a: True, summary=lambda a: f"Run: {a.get('command', '')[:200]}")
    def run_command(ctx: ToolContext, command: str, cwd: str = "", timeout_s: int = 60) -> ToolResult:
        why = screen_command(command)
        if why:
            ctx.services.audit.record(ctx.agent, "blocked_command", command, "execute", "blocked", why)
            ctx.services.security.bus.publish("security.alert", level="warning", text=f"Blocked command ({why}): {command[:120]}")
            return ToolResult(False, f"Blocked: this command {why}. JARVIS will not run it.")
        workdir = Path(cwd).expanduser() if cwd else SANDBOX_DIR
        code, out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command], workdir,
                         max(1, min(int(timeout_s), 600)), ctx)
        ok = code == 0
        return ToolResult(ok, f"exit code {code}\n{out}", {"exit_code": code}, ok, f"exit code {code}",
                          recoverable=code is None)

    @tool(reg, "write_code_file", "Create or replace a whole source file in a project. project = a sandbox project "
                                  "name (e.g. 'snake_game') or the full path of the user's own project folder "
                                  "(e.g. 'D:\\MyApp'). For changing part of an existing file use edit_code instead.",
          {"project": {"type": "string"}, "filename": {"type": "string"}, "content": {"type": "string"}},
          ["project", "filename", "content"], risk=code_write_risk,
          summary=lambda a: f"Write {a.get('project')}/{a.get('filename')}")
    def write_code_file(ctx: ToolContext, project: str, filename: str, content: str) -> ToolResult:
        from jarvis.computer.coding import backup, guard_code_write

        try:
            base, _ = resolve_project(project)
            target = guard_code_write(base, filename)
        except (OSError, PermissionError, ValueError) as e:
            return ToolResult(False, str(e), recoverable=True)
        saved = backup(base, target) if target.exists() else None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        ok = target.read_text(encoding="utf-8") == content
        note = f" (previous version saved to {saved})" if saved else ""
        return ToolResult(True, f"Wrote {target}{note}", {"path": str(target), "backup": str(saved or "")}, ok,
                          "re-read matches" if ok else "mismatch")

    @tool(reg, "run_python", "Run Python code (or a file in a sandbox project) in an isolated process. Needs approval.",
          {"code": {"type": "string", "description": "Python source to run (ignored if file is given)"},
           "project": {"type": "string"}, "file": {"type": "string"}, "timeout_s": {"type": "integer"}},
          [], risk=Risk.EXECUTE, summary=lambda a: f"Run Python {a.get('file') or '(' + str(len(a.get('code', ''))) + ' chars)'}")
    def run_python(ctx: ToolContext, code: str = "", project: str = "scratch", file: str = "", timeout_s: int = 60) -> ToolResult:
        try:
            base, in_sandbox = resolve_project(project)
        except (OSError, PermissionError) as e:
            return ToolResult(False, str(e), recoverable=True)
        if file:
            script = (base / file).resolve()
            if base.resolve() not in script.parents or not script.is_file():
                return ToolResult(False, f"{file} not found in project {project}", recoverable=True)
        elif code:
            runs = base if in_sandbox else SANDBOX_DIR / "_runs"     # never leave temp scripts in the user's folder
            runs.mkdir(parents=True, exist_ok=True)
            script = runs / f"_run_{uuid.uuid4().hex[:6]}.py"
            script.write_text(code, encoding="utf-8")
        else:
            return ToolResult(False, "Provide code or file", recoverable=True)
        flags = ["-I", "-B"] if code or in_sandbox else ["-B"]       # a project's own script may import its modules
        rc, out = _run([python_for(base), *flags, str(script)], base, max(1, min(int(timeout_s), 600)), ctx)
        return ToolResult(rc == 0, f"exit code {rc}\n{out}", {"exit_code": rc}, rc == 0, f"exit code {rc}",
                          recoverable=False)

    @tool(reg, "run_tests", "Run pytest for a sandbox project and report results. Needs approval.",
          {"project": {"type": "string"}, "timeout_s": {"type": "integer"}}, ["project"], risk=Risk.EXECUTE,
          summary=lambda a: f"Run tests in sandbox project {a.get('project')}")
    def run_tests(ctx: ToolContext, project: str, timeout_s: int = 120) -> ToolResult:
        try:
            base, _ = resolve_project(project)
        except (OSError, PermissionError) as e:
            return ToolResult(False, str(e), recoverable=True)
        rc, out = _run([python_for(base), "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"], base,
                       max(1, min(int(timeout_s), 600)), ctx)
        passed = rc == 0
        return ToolResult(rc in (0, 1, 5), f"pytest exit code {rc}\n{out}", {"exit_code": rc}, passed,
                          "all tests passed" if passed else f"pytest exit code {rc}")
