"""Coding tools (2.15): work on code like a developer does: look around a project, search it, make exact edits, give it
its own package environment, run its programs and tests, and undo an edit.

A project is either a sandbox project (a name: data/sandbox/projects/<name>) or one of the user's own folders (a full
path such as D:\\MyApp). In the user's folders every change is backed up first (data/sandbox/backups) and asks for
approval unless obey mode is on. Programs run through the same Job Object limits, scrubbed environment (no API keys)
and command screen as run_command, but without a shell: only known developer programs, arguments passed as a list.
Publishing (git push, npm publish, ...) and system-wide installs are refused here: the user does those themselves.
"""
from __future__ import annotations

import difflib
import os
import re
import shlex
import shutil
import time
from pathlib import Path

from jarvis.computer.shell import _run, is_folder_path, python_exe, python_for, resolve_project
from jarvis.core.config import SANDBOX_DIR
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import (detect_injection, is_jarvis_internal, is_protected_path, is_secret_file,
                                   screen_command, wrap_untrusted)
from jarvis.security.permissions import Risk

SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", "dist", "build",
        ".next", "target", ".idea", ".vs", "bin", "obj", ".tox"}
MAX_FILE = 1_000_000
BACKUPS = SANDBOX_DIR / "backups"

# Developer programs run_in_project may start. python/pip/pytest map to the project's own environment.
PROGRAMS = {"python", "py", "pip", "pytest", "node", "npm", "npx", "git", "tsc", "deno", "bun", "dotnet", "go",
            "cargo", "rustc", "java", "javac", "gcc", "g++", "make", "uv", "yarn", "pnpm"}
_PUBLISH = re.compile(r"^(?:git\s+push|npm\s+publish|yarn\s+publish|pnpm\s+publish|cargo\s+publish|twine|gh\s|"
                      r"dotnet\s+nuget\s+push|uv\s+publish|bun\s+publish)\b", re.I)
_GLOBAL = re.compile(r"(?:^|\s)(?:-g|--global|--system|--location[= ]global|--user)(?:\s|$)", re.I)
_CMD_UNSAFE = re.compile(r"[&|<>^%!\"\r\n]")        # arguments a .cmd/.bat wrapper could misread as commands
_PKG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9,._-]+\])?"
                  r"(?:(?:==|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!-]+(?:,(?:==|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!-]+)*)?$")


# ---- helpers --------------------------------------------------------------------------------------------------------
def guard_code_write(base: Path, filename: str) -> Path:
    target = (base / (filename or "").strip().strip('"')).resolve()
    if base.resolve() not in target.parents:
        raise ValueError("The file must be inside the project folder.")
    if ".git" in target.relative_to(base.resolve()).parts:
        raise PermissionError("JARVIS doesn't edit files inside .git; use git commands instead.")
    if is_protected_path(target) or is_jarvis_internal(target):
        raise PermissionError(f"{target} is a protected location.")
    if is_secret_file(target):
        raise PermissionError(f"{target.name} looks like a credential file; JARVIS will not modify it.")
    return target


def _readable(base: Path, filename: str) -> Path:
    target = (base / (filename or "").strip().strip('"')).resolve()
    if base.resolve() not in target.parents:
        raise ValueError("The file must be inside the project folder.")
    if is_secret_file(target):
        raise PermissionError(f"{target.name} looks like a credential file; JARVIS doesn't read it.")
    if not target.is_file():
        raise FileNotFoundError(f"There is no file {filename} in {base}.")
    return target


def backup(base: Path, target: Path) -> Path:
    """Copy a file before changing it: data/sandbox/backups/<project>/<time>/<relative path>."""
    rel = target.resolve().relative_to(base.resolve())
    dest = BACKUPS / re.sub(r"[^\w\-]+", "_", base.name)[:60] / time.strftime("%Y%m%d-%H%M%S") / rel
    n = 1
    while dest.exists():
        dest = dest.with_name(f"{rel.name}.{n}")
        n += 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target, dest)
    return dest


def latest_backup(base: Path, target: Path) -> Path | None:
    root = BACKUPS / re.sub(r"[^\w\-]+", "_", base.name)[:60]
    rel = target.resolve().relative_to(base.resolve())
    if not root.is_dir():
        return None
    for stamp in sorted((d for d in root.iterdir() if d.is_dir()), reverse=True):
        folder = stamp / rel.parent
        names = {rel.name} | {f"{rel.name}.{i}" for i in range(1, 100)}
        hits = sorted((p for p in folder.glob(rel.name + "*") if p.is_file() and p.name in names),
                      key=lambda p: int(p.name.rsplit(".", 1)[1]) if p.name != rel.name else 0)
        if hits:
            return hits[-1]
    return None


def _text(p: Path) -> str | None:
    raw = p.read_bytes()[:MAX_FILE]
    if b"\x00" in raw[:4096]:
        return None
    return raw.decode("utf-8", "replace")


def walk(base: Path, limit: int = 400):
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d.lower() not in SKIP and not d.startswith("."))
        for f in sorted(files):
            yield Path(root) / f
            limit -= 1
            if limit <= 0:
                return


def _closest(text: str, old: str) -> str:
    first = next((ln.strip() for ln in old.splitlines() if ln.strip()), "")
    lines = text.split("\n")
    near = [f"{i + 1}| {ln}" for i, ln in enumerate(lines) if first and first[:40] in ln]
    if not near:
        best = difflib.get_close_matches(first, [ln.strip() for ln in lines], n=3, cutoff=0.6)
        near = [f"{i + 1}| {ln}" for i, ln in enumerate(lines) if ln.strip() in best]
    return ("Closest lines in the file:\n" + "\n".join(near[:5])) if near else "Read the file again with read_code."


def split_command(command: str) -> list[str]:
    parts = shlex.split(command, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]


def program_argv(base: Path, argv: list[str]) -> list[str]:
    """Map the first word to a real program: python/pip/pytest use the project's environment."""
    prog = argv[0].lower().removesuffix(".exe").removesuffix(".cmd")
    rest = argv[1:]
    if prog in ("python", "py"):
        return [python_for(base), *rest]
    if prog in ("pip", "pytest"):
        return [python_for(base), "-m", prog, *rest]
    found = shutil.which(prog)
    if not found:
        raise FileNotFoundError(f"{prog} isn't installed (or isn't on PATH).")
    if found.lower().endswith((".cmd", ".bat")) and any(_CMD_UNSAFE.search(a) for a in rest):
        raise PermissionError("That argument has characters (& | < > ^ % ! \") that a .cmd program could treat as a "
                              "second command; write it differently.")
    return [found, *rest]


def _venv_python(base: Path) -> Path | None:
    for venv in (".venv", "venv"):
        exe = base / venv / "Scripts" / "python.exe"
        if exe.is_file():
            return exe
    return None


# ---- tools ----------------------------------------------------------------------------------------------------------
_PROJECT = {"type": "string", "description": "A sandbox project name (e.g. 'snake_game') or the full path of the user's "
                                             "own project folder (e.g. 'D:\\MyApp')."}


def register(reg: ToolRegistry) -> None:
    def project_or_error(project: str):
        try:
            return resolve_project(project)
        except (OSError, PermissionError) as e:
            return ToolResult(False, str(e), recoverable=True)

    @tool(reg, "code_files", "List a project's files (skips .git, node_modules, virtual environments, build output).",
          {"project": _PROJECT, "pattern": {"type": "string", "description": "Optional filter, e.g. *.py"}},
          ["project"], risk=Risk.READ, summary=lambda a: f"List files of {a.get('project')}")
    def code_files(ctx: ToolContext, project: str, pattern: str = "") -> ToolResult:
        r = project_or_error(project)
        if isinstance(r, ToolResult):
            return r
        base, _ = r
        rows = []
        for p in walk(base):
            rel = p.relative_to(base).as_posix()
            if pattern and not Path(rel).match(pattern) and not p.match(pattern):
                continue
            rows.append(f"{rel}  ({p.stat().st_size:,} bytes)")
        return ToolResult(True, f"{base}\n" + ("\n".join(rows) or "(no files yet)"), {"root": str(base), "count": len(rows)})

    @tool(reg, "read_code", "Read a source file with line numbers ('12| code'). The numbers are not part of the file.",
          {"project": _PROJECT, "file": {"type": "string"}, "start": {"type": "integer"},
           "lines": {"type": "integer", "description": "How many lines (default 300, max 800)"}},
          ["project", "file"], risk=Risk.READ, summary=lambda a: f"Read {a.get('project')}/{a.get('file')}")
    def read_code(ctx: ToolContext, project: str, file: str, start: int = 1, lines: int = 300) -> ToolResult:
        r = project_or_error(project)
        if isinstance(r, ToolResult):
            return r
        base, in_sandbox = r
        try:
            p = _readable(base, file)
        except (OSError, PermissionError, ValueError) as e:
            return ToolResult(False, str(e), recoverable=True)
        text = _text(p)
        if text is None:
            return ToolResult(False, f"{file} is a binary file.", recoverable=True)
        all_lines = text.replace("\r\n", "\n").split("\n")
        start = max(1, int(start or 1))
        n = max(1, min(int(lines or 300), 800))
        chunk = all_lines[start - 1:start - 1 + n]
        body = "\n".join(f"{start + i}| {ln}" for i, ln in enumerate(chunk))
        if start - 1 + n < len(all_lines):
            body += f"\n... ({len(all_lines)} lines in all; read on with start={start + n})"
        hits = detect_injection(text)
        if hits:
            ctx.services.security.report_injection(str(p), hits, ctx.task_id)
        out = body if in_sandbox and not hits else wrap_untrusted(f"file:{p}", body)
        return ToolResult(True, out, {"path": str(p), "total_lines": len(all_lines)})

    @tool(reg, "search_code", "Search a project's files for a regular expression (or plain text); returns file:line "
                              "matches.",
          {"project": _PROJECT, "pattern": {"type": "string"},
           "glob": {"type": "string", "description": "Optional file filter, e.g. *.py"}},
          ["project", "pattern"], risk=Risk.READ, summary=lambda a: f"Search {a.get('project')} for {a.get('pattern')}")
    def search_code(ctx: ToolContext, project: str, pattern: str, glob: str = "") -> ToolResult:
        r = project_or_error(project)
        if isinstance(r, ToolResult):
            return r
        base, in_sandbox = r
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
        hits: list[str] = []
        for p in walk(base, 3000):
            if glob and not p.match(glob):
                continue
            if is_secret_file(p) or p.stat().st_size > MAX_FILE:
                continue
            text = _text(p)
            if text is None:
                continue
            for i, ln in enumerate(text.split("\n"), 1):
                if rx.search(ln):
                    hits.append(f"{p.relative_to(base).as_posix()}:{i}: {ln.strip()[:200]}")
                    if len(hits) >= 100:
                        break
            if len(hits) >= 100:
                break
        out = "\n".join(hits) or f"No matches for {pattern!r}."
        if hits and not in_sandbox:
            out = wrap_untrusted(f"search:{base}", out)
        return ToolResult(True, out, {"matches": len(hits)})

    @tool(reg, "edit_code", "Change part of a file: replace old_text (copied exactly from the file, without the line "
                            "numbers, with enough lines around it to be unique) with new_text. Backs the file up first.",
          {"project": _PROJECT, "file": {"type": "string"}, "old_text": {"type": "string"},
           "new_text": {"type": "string"},
           "replace_all": {"type": "boolean", "description": "Replace every occurrence (e.g. renaming)"}},
          ["project", "file", "old_text", "new_text"],
          risk=lambda a: Risk.DESTRUCTIVE if is_folder_path(a.get("project", "")) else Risk.WRITE,
          summary=lambda a: f"Edit {a.get('project')}/{a.get('file')}")
    def edit_code(ctx: ToolContext, project: str, file: str, old_text: str, new_text: str,
                  replace_all: bool = False) -> ToolResult:
        r = project_or_error(project)
        if isinstance(r, ToolResult):
            return r
        base, _ = r
        try:
            p = guard_code_write(base, file)
            if not p.is_file():
                return ToolResult(False, f"There is no file {file}; create it with write_code_file.", recoverable=True)
        except (OSError, PermissionError, ValueError) as e:
            return ToolResult(False, str(e), recoverable=True)
        raw = p.read_bytes().decode("utf-8", "replace")
        nl = "\r\n" if "\r\n" in raw else "\n"
        text = raw.replace("\r\n", "\n")
        old, new = old_text.replace("\r\n", "\n"), new_text.replace("\r\n", "\n")
        if not old:
            return ToolResult(False, "old_text is empty.", recoverable=True)
        count = text.count(old)
        if count == 0:
            return ToolResult(False, f"old_text was not found in {file}. " + _closest(text, old), recoverable=True)
        if count > 1 and not replace_all:
            return ToolResult(False, f"old_text occurs {count} times in {file}; include more surrounding lines so it "
                                     "is unique, or set replace_all.", recoverable=True)
        saved = backup(base, p)
        updated = text.replace(old, new)
        p.write_bytes(updated.replace("\n", nl).encode("utf-8"))
        ok = p.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n") == updated
        diff = "\n".join(list(difflib.unified_diff(text.split("\n"), updated.split("\n"), file, file, n=1,
                                                   lineterm=""))[2:60])
        return ToolResult(True, f"Edited {p} ({count} change{'s' if count > 1 else ''}; backup {saved}).\n{diff}",
                          {"path": str(p), "backup": str(saved), "changes": count}, ok,
                          "re-read shows the change" if ok else "file differs after writing")

    @tool(reg, "undo_code_edit", "Put a file back the way it was before the last edit_code / write_code_file change.",
          {"project": _PROJECT, "file": {"type": "string"}}, ["project", "file"],
          risk=lambda a: Risk.DESTRUCTIVE if is_folder_path(a.get("project", "")) else Risk.WRITE,
          summary=lambda a: f"Undo the last change to {a.get('project')}/{a.get('file')}")
    def undo_code_edit(ctx: ToolContext, project: str, file: str) -> ToolResult:
        r = project_or_error(project)
        if isinstance(r, ToolResult):
            return r
        base, _ = r
        try:
            p = guard_code_write(base, file)
        except (OSError, PermissionError, ValueError) as e:
            return ToolResult(False, str(e), recoverable=True)
        last = latest_backup(base, p)
        if last is None:
            return ToolResult(False, f"No saved earlier version of {file}.", recoverable=True)
        data = last.read_bytes()
        p.write_bytes(data)
        last.unlink()                         # the next undo goes one step further back
        ok = p.read_bytes() == data
        return ToolResult(True, f"Restored {p} from {last}.", {"path": str(p)}, ok, "file matches the backup")

    @tool(reg, "setup_project_env", "Give a Python project its own virtual environment (.venv) and install packages "
                                    "from PyPI into it (names like 'flask', 'requests==2.32.3', or the project's "
                                    "requirements.txt). run_python, run_tests and run_in_project then use it.",
          {"project": _PROJECT, "packages": {"type": "array", "items": {"type": "string"}},
           "requirements": {"type": "boolean", "description": "Install the project's requirements.txt"}},
          ["project"], risk=Risk.EXECUTE,
          summary=lambda a: f"Set up {a.get('project')}/.venv and install "
                            f"{', '.join(a.get('packages') or []) or ('requirements.txt' if a.get('requirements') else 'nothing')}"
                            " from PyPI")
    def setup_project_env(ctx: ToolContext, project: str, packages: list | None = None,
                          requirements: bool = False) -> ToolResult:
        r = project_or_error(project)
        if isinstance(r, ToolResult):
            return r
        base, _ = r
        pkgs = [str(x).strip() for x in (packages or []) if str(x).strip()]
        if requirements:
            req = base / "requirements.txt"
            if not req.is_file():
                return ToolResult(False, "This project has no requirements.txt.", recoverable=True)
            for ln in req.read_text(encoding="utf-8", errors="replace").splitlines():
                ln = ln.split("#", 1)[0].strip()
                if ln:
                    pkgs.append(ln.replace(" ", ""))
        bad = [x for x in pkgs if not _PKG.match(x)]
        if bad:
            return ToolResult(False, "Only plain PyPI package names (optionally with versions) are installed here; "
                                     f"refused: {', '.join(bad[:5])}", recoverable=True)
        steps = []
        if _venv_python(base) is None:
            rc, out = _run([python_exe(), "-m", "venv", ".venv"], base, 300, ctx)
            if rc != 0 or _venv_python(base) is None:
                return ToolResult(False, f"Couldn't create the virtual environment: {out[-500:]}")
            steps.append("created .venv")
        if pkgs:
            rc, out = _run([str(_venv_python(base)), "-m", "pip", "install", "--disable-pip-version-check",
                            "--no-input", *pkgs], base, 900, ctx)
            if rc != 0:
                return ToolResult(False, f"pip install failed (exit {rc}):\n{out[-1500:]}", recoverable=True)
            rc2, frozen = _run([str(_venv_python(base)), "-m", "pip", "list", "--format=freeze",
                                "--disable-pip-version-check"], base, 120, ctx)
            have = {ln.split("==")[0].lower().replace("_", "-") for ln in frozen.splitlines() if "==" in ln}
            want = {re.split(r"[\[=<>!~]", x)[0].lower().replace("_", "-") for x in pkgs}
            missing = sorted(want - have)
            steps.append(f"installed {', '.join(pkgs)}")
            return ToolResult(not missing, "; ".join(steps) + (f"; missing afterwards: {missing}" if missing else ""),
                              {"venv": str(base / '.venv'), "packages": pkgs}, not missing,
                              "found in pip list" if not missing else "")
        return ToolResult(True, "; ".join(steps) or "The project already has a virtual environment.",
                          {"venv": str(base / ".venv")}, True, "venv python exists")

    @tool(reg, "run_in_project", "Run a developer program inside a project folder: python, pip, pytest, node, npm, npx, "
                                 "git, tsc, dotnet, go, cargo, java, gcc, make... e.g. 'npm install', 'node app.js', "
                                 "'git status', 'git commit -am \"msg\"', 'pip install flask'. No shell (no pipes or "
                                 "&&). Publishing (git push, npm publish) and global installs are not allowed here.",
          {"project": _PROJECT, "command": {"type": "string"}, "timeout_s": {"type": "integer"}},
          ["project", "command"], risk=Risk.EXECUTE,
          summary=lambda a: f"In {a.get('project')}: {a.get('command', '')[:200]}")
    def run_in_project(ctx: ToolContext, project: str, command: str, timeout_s: int = 120) -> ToolResult:
        r = project_or_error(project)
        if isinstance(r, ToolResult):
            return r
        base, _ = r
        command = (command or "").strip()
        why = screen_command(command)
        if why:
            ctx.services.audit.record(ctx.agent, "blocked_command", command, "execute", "blocked", why)
            return ToolResult(False, f"Blocked: this command {why}.")
        if re.search(r"(?:&&|\|\||[|;<>`]|\$\()", command.replace("->", "")):
            return ToolResult(False, "No shell here: run one program at a time, without pipes, ;, && or redirects.",
                              recoverable=True)
        if _PUBLISH.match(command):
            return ToolResult(False, "Publishing (pushing code or packages) isn't done from here; run it yourself "
                                     "when you've checked the change.")
        if _GLOBAL.search(command):
            return ToolResult(False, "System-wide or global installs and settings aren't done from here; keep it in "
                                     "the project (setup_project_env for Python, plain 'npm install' for Node).",
                              recoverable=True)
        try:
            argv = split_command(command)
        except ValueError as e:
            return ToolResult(False, f"Couldn't read the command: {e}", recoverable=True)
        if not argv or argv[0].lower().removesuffix(".exe").removesuffix(".cmd") not in PROGRAMS:
            return ToolResult(False, f"run_in_project runs developer programs ({', '.join(sorted(PROGRAMS))}); "
                                     f"'{argv[0] if argv else ''}' isn't one.", recoverable=True)
        prog = argv[0].lower()
        if prog == "pip" and len(argv) > 1 and argv[1] == "install" and _venv_python(base) is None:
            return ToolResult(False, "This project has no virtual environment, so pip would install into your main "
                                     "Python. Use setup_project_env first.", recoverable=True)
        try:
            real = program_argv(base, argv)
        except (OSError, PermissionError) as e:
            return ToolResult(False, str(e), recoverable=True)
        code, out = _run(real, base, max(1, min(int(timeout_s or 120), 1800)), ctx)
        ok = code == 0
        return ToolResult(ok, f"exit code {code}\n{out}", {"exit_code": code}, ok, f"exit code {code}",
                          recoverable=code is None or not ok)


CODING = ["code_files", "read_code", "search_code", "edit_code", "undo_code_edit", "setup_project_env",
          "run_in_project"]
