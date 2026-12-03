"""The JARVIS source repository: git operations and test runs. Every git call is a fixed argument list (no shell),
with a timeout. Changes are developed in separate worktrees, so the user's working copy is never touched until a
change is deployed."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from jarvis.core.config import FROZEN, ROOT

CREATE_NO_WINDOW = 0x08000000
WORKTREES = ".worktrees"
BACKUP_PREFIX = "jarvis-backup-"


class RepoError(Exception):
    pass


def find_repo(setting: str = "") -> Path | None:
    """The source checkout: the setting, else this source tree, else (packaged app) the folder recorded at build."""
    candidates = []
    if setting:
        candidates.append(Path(setting))
    if not FROZEN:
        candidates.append(ROOT)
    else:
        marker = ROOT / "source_dir.txt"
        if marker.exists():
            candidates.append(Path(marker.read_text(encoding="utf-8-sig").strip()))   # tolerate a BOM
    for c in candidates:
        if (c / ".git").exists() and (c / "jarvis").is_dir():
            return c.resolve()
    return None


@dataclass
class TestRun:
    __test__ = False               # not a pytest test class
    ok: bool                       # the run itself finished (not a timeout/crash)
    passed: int = 0
    failed: int = 0
    errors: int = 0
    failing: list[str] = field(default_factory=list)   # node ids
    output: str = ""
    seconds: float = 0.0

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.errors

    def summary(self) -> str:
        if not self.ok:
            return "the test run did not finish: " + self.output.strip().splitlines()[-1][:200] if self.output.strip() \
                else "the test run did not finish"
        return f"{self.passed} passed, {self.failed} failed, {self.errors} errors in {self.seconds:.0f}s"


def parse_pytest(output: str) -> tuple[int, int, int, list[str]]:
    tail = output[-3000:]
    nums = {k: int(v) for v, k in re.findall(r"(\d+) (passed|failed|errors?)\b", tail)}
    failing = sorted(set(re.findall(r"^(?:FAILED|ERROR) (\S+?)(?: - .*)?$", output, re.M)))
    return nums.get("passed", 0), nums.get("failed", 0), nums.get("errors", 0) + nums.get("error", 0), failing


class Repo:
    def __init__(self, path: Path, git: str | None = None):
        self.path = Path(path)
        self.git_exe = git or shutil.which("git")
        if not self.git_exe:
            raise RepoError("git is not installed")
        self._lock = threading.Lock()

    # -- git ------------------------------------------------------------------------------------
    def git(self, *args: str, cwd: Path | None = None, timeout: int = 120, check: bool = True) -> str:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_",))}
        env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            r = subprocess.run([self.git_exe, *args], cwd=str(cwd or self.path), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout, env=env,
                               creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        except subprocess.TimeoutExpired as e:
            raise RepoError(f"git {args[0]} timed out") from e
        if check and r.returncode != 0:
            raise RepoError(f"git {' '.join(args[:3])} failed: {(r.stderr or r.stdout).strip()[:400]}")
        return r.stdout.strip()

    def head(self, ref: str = "HEAD") -> str:
        return self.git("rev-parse", ref)

    def branch(self) -> str:
        return self.git("rev-parse", "--abbrev-ref", "HEAD")

    def main_branch(self) -> str:
        for b in ("main", "master"):
            if self.git("rev-parse", "--verify", "--quiet", b, check=False):
                return b
        return self.branch()

    def dirty(self) -> list[str]:
        """Tracked files with uncommitted changes in the working copy (untracked files are ignored)."""
        out = self.git("status", "--porcelain", "--untracked-files=no")
        return [ln[3:] for ln in out.splitlines() if ln.strip()]

    def describe(self) -> str:
        return self.git("describe", "--tags", "--always", "--dirty", check=False) or self.head()[:8]

    def log(self, n: int = 30, ref: str = "") -> list[dict]:
        out = self.git("log", f"-{n}", "--date=iso-strict", "--pretty=%H%x1f%h%x1f%ad%x1f%an%x1f%s%x1f%D",
                       *([ref] if ref else []))
        rows = []
        for ln in out.splitlines():
            p = ln.split("\x1f")
            if len(p) >= 5:
                rows.append({"sha": p[0], "short": p[1], "date": p[2], "author": p[3], "subject": p[4],
                             "refs": p[5] if len(p) > 5 else ""})
        return rows

    def tags(self, prefix: str = BACKUP_PREFIX) -> list[str]:
        return [t for t in self.git("tag", "--list", f"{prefix}*", "--sort=-creatordate").splitlines() if t]

    def backup_tag(self) -> str:
        name = BACKUP_PREFIX + time.strftime("%Y%m%d-%H%M%S")
        self.git("tag", name, "HEAD")
        return name

    def changed_files(self, base: str, ref: str) -> list[tuple[str, str]]:
        """[(status, path)] between base and ref: A added, M modified, D deleted, R renamed (new path)."""
        out = self.git("diff", "--name-status", "--no-renames", f"{base}...{ref}")
        rows = []
        for ln in out.splitlines():
            p = ln.split("\t")
            if len(p) >= 2:
                rows.append((p[0][0], p[-1].replace("\\", "/")))
        return rows

    def diff(self, base: str, ref: str, cwd: Path | None = None) -> str:
        return self.git("diff", f"{base}...{ref}", cwd=cwd)

    def show_file(self, ref: str, path: str) -> str:
        return self.git("show", f"{ref}:{path}", check=False)

    # -- worktrees --------------------------------------------------------------------------------
    def worktree_path(self, name: str) -> Path:
        return self.path / WORKTREES / name

    def add_worktree(self, branch: str, base: str) -> Path:
        wt = self.worktree_path(re.sub(r"[^\w.-]+", "-", branch))
        if wt.exists():
            self.remove_worktree(wt)
        wt.parent.mkdir(parents=True, exist_ok=True)
        self.git("worktree", "add", "-B", branch, str(wt), base, timeout=300)
        return wt

    def remove_worktree(self, wt: Path) -> None:
        self.git("worktree", "remove", "--force", str(wt), check=False, timeout=300)
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        self.git("worktree", "prune", check=False)

    def commit_all(self, cwd: Path, message: str) -> str:
        self.git("add", "-A", cwd=cwd)
        if not self.git("status", "--porcelain", cwd=cwd):
            raise RepoError("nothing to commit")
        self.git("-c", "user.name=JARVIS", "-c", "user.email=jarvis@localhost", "commit", "-q", "-m", message,
                 cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def delete_branch(self, branch: str) -> None:
        self.git("branch", "-D", branch, check=False)

    # -- merge / revert on the main working copy --------------------------------------------------
    def merge(self, branch: str, message: str) -> str:
        r = self.git("-c", "user.name=JARVIS", "-c", "user.email=jarvis@localhost", "merge", "--no-ff",
                     "-m", message, branch, check=False, timeout=300)
        if self.git("rev-parse", "-q", "--verify", "MERGE_HEAD", check=False):
            self.git("merge", "--abort", check=False)
            raise RepoError(f"the change no longer merges cleanly: {r[:300]}")
        return self.head()

    def revert_merge(self, sha: str, message: str = "") -> str:
        self.git("-c", "user.name=JARVIS", "-c", "user.email=jarvis@localhost", "revert", "--no-edit",
                 "-m", "1", sha, timeout=300)
        if message:
            self.git("-c", "user.name=JARVIS", "-c", "user.email=jarvis@localhost", "commit", "--amend", "-q",
                     "-m", message)
        return self.head()

    # -- tests ----------------------------------------------------------------------------------
    def python(self) -> str:
        venv = self.path / ".venv" / "Scripts" / "python.exe"
        if venv.exists():
            return str(venv)
        if not FROZEN:
            return sys.executable
        raise RepoError(f"no Python environment at {venv}")

    def run_tests(self, cwd: Path, args: list[str] | None = None, timeout: int = 1200,
                  stop=None, memory_mb: int = 6144) -> TestRun:
        """Run pytest in cwd inside a Job Object (memory cap, whole process tree killed on timeout or stop)."""
        from jarvis.computer.shell import CREATE_SUSPENDED, JobLimits, clean_env

        cmd = [self.python(), "-m", "pytest", *(args or ["tests"]), "-q", "--no-header", "-p", "no:cacheprovider",
               "-o", "console_output_style=classic", "-rfE"]
        env = clean_env()
        env["QT_QPA_PLATFORM"] = "offscreen"
        env.pop("JARVIS_HOME", None)
        t0 = time.time()
        limits = JobLimits(memory_mb, max_processes=64)
        proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW | CREATE_SUSPENDED)
        limits.attach(proc.pid)
        try:
            import psutil

            psutil.Process(proc.pid).resume()
        except Exception:
            pass
        chunks: list[bytes] = []
        reader = threading.Thread(target=lambda: [chunks.append(b) for b in iter(lambda: proc.stdout.read1(65536), b"")],
                                  daemon=True)
        reader.start()
        killed = ""
        try:
            while proc.poll() is None:
                if time.time() - t0 > timeout:
                    killed = f"[killed: the tests exceeded {timeout}s]"
                    break
                if stop is not None and stop():
                    killed = "[stopped]"
                    break
                time.sleep(0.2)
            if killed:
                limits.kill_all()
                proc.kill()
                proc.wait(10)
        finally:
            limits.close()
        reader.join(10)
        out = b"".join(chunks).decode("utf-8", "replace")[-200_000:]
        if killed:
            return TestRun(False, output=out + "\n" + killed, seconds=time.time() - t0)
        passed, failed, errors, failing = parse_pytest(out)
        finished = bool(re.search(r"\d+ (passed|failed|errors?)|no tests ran", out[-3000:]))
        return TestRun(finished, passed, failed, errors, failing, out, time.time() - t0)
