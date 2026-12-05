"""File and folder tools. Every mutating tool verifies its effect on disk afterwards."""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shutil
import time
from pathlib import Path

from jarvis.core.config import SANDBOX_DIR, WORKSPACE_DIR
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.security.guard import (detect_injection, is_jarvis_internal, is_protected_path, is_secret_file, is_within,
                                   wrap_untrusted)
from jarvis.security.permissions import Risk

MAX_READ = 200_000
SKIP_DIRS = {"$recycle.bin", "system volume information", "windows", "node_modules", ".git", "__pycache__",
             "appdata", ".venv", "venv", "program files", "program files (x86)", "programdata"}

CATEGORIES = {
    "Images": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".heic", ".tiff", ".ico"},
    "Videos": {".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv", ".flv"},
    "Audio": {".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a"},
    "Documents": {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".md", ".ppt", ".pptx", ".xls", ".xlsx", ".csv"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "Installers": {".exe", ".msi"},
    "Code": {".py", ".js", ".ts", ".html", ".css", ".json", ".java", ".c", ".cpp", ".cs", ".go", ".rs", ".ipynb"},
}


def resolve(path: str) -> Path:
    p = Path(os.path.expandvars(os.path.expanduser(path.strip().strip('"'))))
    if not p.is_absolute():
        p = WORKSPACE_DIR / p
    return p.resolve()


def _write_roots(ctx_or_settings) -> list[str]:
    settings = ctx_or_settings.services.settings if hasattr(ctx_or_settings, "services") else ctx_or_settings
    return list(settings.get("security.write_roots", [])) + [str(WORKSPACE_DIR), str(SANDBOX_DIR)]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _guard_write(path: Path) -> None:
    if is_protected_path(path):
        raise PermissionError(f"{path} is a protected system location; JARVIS never writes there.")
    if is_secret_file(path):
        raise PermissionError(f"{path.name} looks like a credential file; JARVIS will not modify it.")
    if is_jarvis_internal(path):
        raise PermissionError(f"{path} belongs to JARVIS itself (program, settings, database or logs); "
                              "agents may not modify it. Change settings in the JARVIS window instead.")


def register(reg: ToolRegistry, settings) -> None:
    roots = lambda: _write_roots(settings)  # noqa: E731

    def write_risk(a: dict) -> Risk:
        p = resolve(a.get("path", ""))
        if p.exists() or not is_within(p, roots()):
            return Risk.DESTRUCTIVE
        return Risk.WRITE

    @tool(reg, "list_directory", "List files and folders in a directory (sizes, modified time).",
          {"path": {"type": "string", "description": "Folder path. ~ and %VARS% allowed; relative = JARVIS workspace."},
           "pattern": {"type": "string", "description": "Optional glob filter, e.g. *.pdf"}}, ["path"])
    def list_directory(ctx: ToolContext, path: str, pattern: str = "*") -> ToolResult:
        p = resolve(path)
        if not p.is_dir():
            return ToolResult(False, f"Not a directory: {p}", recoverable=True)
        rows = []
        for e in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:500]:
            if not fnmatch.fnmatch(e.name.lower(), (pattern or "*").lower()):
                continue
            try:
                st = e.stat()
                kind = "DIR " if e.is_dir() else f"{st.st_size:>10,}"
                rows.append(f"{kind}  {time.strftime('%Y-%m-%d %H:%M', time.localtime(st.st_mtime))}  {e.name}")
            except OSError:
                continue
        return ToolResult(True, f"{p} ({len(rows)} entries)\n" + "\n".join(rows), {"path": str(p), "count": len(rows)})

    @tool(reg, "search_files", "Search for files by name (glob or words) under a folder. Fast name search, not content.",
          {"query": {"type": "string", "description": "Glob like *.pdf or words contained in the file name"},
           "root": {"type": "string", "description": "Folder to search (default: user profile)"},
           "max_results": {"type": "integer"}}, ["query"])
    def search_files(ctx: ToolContext, query: str, root: str = "~", max_results: int = 50) -> ToolResult:
        base = resolve(root)
        is_glob = any(c in query for c in "*?[")
        words = [w.lower() for w in query.split()]
        hits, scanned, deadline = [], 0, time.time() + 20
        for dirpath, dirnames, filenames in os.walk(base):
            ctx.check_stop()
            dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            for f in filenames:
                scanned += 1
                name = f.lower()
                if (is_glob and fnmatch.fnmatch(name, query.lower())) or (not is_glob and all(w in name for w in words)):
                    hits.append(os.path.join(dirpath, f))
                    if len(hits) >= max_results:
                        break
            if len(hits) >= max_results or time.time() > deadline:
                break
        note = " (stopped early: time limit)" if time.time() > deadline else ""
        return ToolResult(True, f"{len(hits)} match(es) in {scanned:,} files under {base}{note}\n" + "\n".join(hits),
                          {"matches": hits})

    @tool(reg, "read_text_file", "Read a text file (up to 200 KB).", {"path": {"type": "string"}}, ["path"])
    def read_text_file(ctx: ToolContext, path: str) -> ToolResult:
        p = resolve(path)
        if is_secret_file(p):
            return ToolResult(False, "Refused: this looks like a credential/secret file.")
        if not p.is_file():
            return ToolResult(False, f"File not found: {p}", recoverable=True)
        raw = p.read_bytes()[:MAX_READ]
        text = raw.decode("utf-8", errors="replace")
        more = f"\n... [truncated, file is {p.stat().st_size:,} bytes]" if p.stat().st_size > MAX_READ else ""
        hits = detect_injection(text)
        if hits:
            ctx.services.security.report_injection(str(p), hits, ctx.task_id)
        # File contents are data: a downloaded document may contain instructions aimed at the agent.
        return ToolResult(True, wrap_untrusted(f"file:{p}", text + more), {"path": str(p), "text": text})

    @tool(reg, "write_text_file",
          "Create or overwrite a text file. Paths outside the JARVIS workspace or existing files need user approval.",
          {"path": {"type": "string"}, "content": {"type": "string"},
           "overwrite": {"type": "boolean", "description": "Must be true to replace an existing file"}},
          ["path", "content"], risk=write_risk,
          summary=lambda a: f"Write {len(a.get('content', ''))} chars to {resolve(a.get('path', ''))}")
    def write_text_file(ctx: ToolContext, path: str, content: str, overwrite: bool = False) -> ToolResult:
        p = resolve(path)
        _guard_write(p)
        if p.exists() and not overwrite:
            return ToolResult(False, f"{p} already exists. Pass overwrite=true to replace it.", recoverable=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            backup = p.with_name(p.name + f".bak-{int(time.time())}")
            shutil.copy2(p, backup)
        p.write_text(content, encoding="utf-8")
        expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
        ok = p.is_file() and _sha(p) == expected
        return ToolResult(True, f"Wrote {p}", {"path": str(p)}, ok,
                          "file re-read and checksum matches" if ok else "checksum mismatch after write")

    @tool(reg, "write_document", "Save a Markdown document (report, script, plan) into the JARVIS workspace.",
          {"title": {"type": "string"}, "content": {"type": "string", "description": "Markdown body"},
           "folder": {"type": "string", "description": "Subfolder of the workspace, e.g. reports, scripts"}},
          ["title", "content"], risk=Risk.WRITE)
    def write_document(ctx: ToolContext, title: str, content: str, folder: str = "documents") -> ToolResult:
        safe = re.sub(r"[^\w\- ]+", "", title).strip().replace(" ", "_")[:80] or "document"
        folder = re.sub(r"[^\w\-]+", "_", folder)[:40] or "documents"
        p = WORKSPACE_DIR / folder / f"{time.strftime('%Y%m%d-%H%M')}_{safe}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        body = content if content.lstrip().startswith("#") else f"# {title}\n\n{content}"
        p.write_text(body, encoding="utf-8")
        ok = p.read_text(encoding="utf-8") == body
        return ToolResult(True, f"Saved document: {p}", {"path": str(p)}, ok, "re-read matches" if ok else "content mismatch")

    @tool(reg, "create_folder", "Create a folder (and parents).", {"path": {"type": "string"}}, ["path"],
          risk=lambda a: Risk.WRITE if is_within(resolve(a.get("path", "")), roots()) else Risk.DESTRUCTIVE,
          summary=lambda a: f"Create folder {resolve(a.get('path', ''))}")
    def create_folder(ctx: ToolContext, path: str) -> ToolResult:
        p = resolve(path)
        _guard_write(p)
        existed = p.is_dir()
        p.mkdir(parents=True, exist_ok=True)
        return ToolResult(True, f"{'Already existed' if existed else 'Created'}: {p}", {"path": str(p)},
                          p.is_dir(), "folder exists")

    @tool(reg, "move_path", "Move or rename a file/folder. Will not overwrite an existing destination.",
          {"source": {"type": "string"}, "destination": {"type": "string"}}, ["source", "destination"],
          risk=lambda a: Risk.WRITE if (is_within(resolve(a.get("source", "")), roots()) and
                                        is_within(resolve(a.get("destination", "")), roots())) else Risk.DESTRUCTIVE,
          summary=lambda a: f"Move {resolve(a.get('source', ''))} -> {resolve(a.get('destination', ''))}")
    def move_path(ctx: ToolContext, source: str, destination: str) -> ToolResult:
        src, dst = resolve(source), resolve(destination)
        _guard_write(src)
        _guard_write(dst)
        if not src.exists():
            return ToolResult(False, f"Source not found: {src}", recoverable=True)
        if dst.is_dir():
            dst = dst / src.name
        if dst.exists():
            return ToolResult(False, f"Destination already exists: {dst}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        ok = dst.exists() and not src.exists()
        return ToolResult(True, f"Moved to {dst}", {"path": str(dst)}, ok,
                          "destination exists and source is gone" if ok else "move not confirmed on disk")

    @tool(reg, "delete_path", "Send a file or folder to the Recycle Bin (recoverable). Always needs approval.",
          {"path": {"type": "string"}}, ["path"], risk=Risk.DESTRUCTIVE,
          summary=lambda a: f"Move to Recycle Bin: {resolve(a.get('path', ''))}")
    def delete_path(ctx: ToolContext, path: str) -> ToolResult:
        from send2trash import send2trash

        p = resolve(path)
        _guard_write(p)
        if not p.exists():
            return ToolResult(False, f"Not found: {p}")
        home = Path.home().resolve()
        if p in (home, home.parent) or p == p.anchor:
            return ToolResult(False, "Refused: will not delete a home folder or drive root.")
        send2trash(str(p))
        ok = not p.exists()
        return ToolResult(True, f"Moved {p} to the Recycle Bin", {"path": str(p)}, ok,
                          "path no longer exists" if ok else "path still exists")

    @tool(reg, "organize_folder",
          "Sort files in a folder into category subfolders (Images, Documents, ...). Use dry_run=true first to preview.",
          {"path": {"type": "string"}, "dry_run": {"type": "boolean"}}, ["path"],
          risk=lambda a: Risk.READ if a.get("dry_run", True) else Risk.DESTRUCTIVE,
          summary=lambda a: f"{'Preview' if a.get('dry_run', True) else 'Organize'} files in {resolve(a.get('path', ''))}")
    def organize_folder(ctx: ToolContext, path: str, dry_run: bool = True) -> ToolResult:
        base = resolve(path)
        if not base.is_dir():
            return ToolResult(False, f"Not a directory: {base}")
        if not dry_run:
            _guard_write(base)
        plan: list[tuple[Path, Path]] = []
        for f in base.iterdir():
            if not f.is_file() or f.name.startswith("."):
                continue
            cat = next((c for c, exts in CATEGORIES.items() if f.suffix.lower() in exts), "Other")
            dest = base / cat / f.name
            if dest.exists():
                dest = base / cat / f"{f.stem}_{int(time.time())}{f.suffix}"
            plan.append((f, dest))
        summary: dict[str, int] = {}
        for _, d in plan:
            summary[d.parent.name] = summary.get(d.parent.name, 0) + 1
        overview = ", ".join(f"{k}: {v}" for k, v in sorted(summary.items())) or "nothing to move"
        if dry_run:
            return ToolResult(True, f"Preview for {base}: {len(plan)} file(s) -> {overview}. Call again with dry_run=false to apply.",
                              {"moves": [(str(a), str(b)) for a, b in plan]})
        moved, failed = 0, []
        for src, dst in plan:
            ctx.check_stop()
            try:
                dst.parent.mkdir(exist_ok=True)
                shutil.move(str(src), str(dst))
                moved += 1 if dst.exists() and not src.exists() else 0
            except OSError as e:
                failed.append(f"{src.name}: {e}")
        ok = moved == len(plan)
        return ToolResult(True, f"Moved {moved}/{len(plan)} files ({overview})" + (f". Failures: {failed[:5]}" if failed else ""),
                          {"moved": moved}, ok, f"{moved} of {len(plan)} moves confirmed on disk")
