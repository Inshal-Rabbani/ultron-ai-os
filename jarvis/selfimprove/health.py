"""Health checks: what is going wrong or getting slow, and what could be better. Read-only: nothing here changes code.

Each check returns Issue dicts:
  {id, kind, severity (high|medium|low), title, detail, file, line, count, fixable, suggestion}
`fixable` means a code proposal could address it (the file exists and is not protected).
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import statistics
import time
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.selfimprove import policy

if TYPE_CHECKING:
    from jarvis.core.services import Services
    from jarvis.selfimprove.repo import Repo

log = logging.getLogger(__name__)

_RECORD = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (ERROR|CRITICAL)\s+(\S+): (.*)$")
_ANY_RECORD = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ ")
_FRAME = re.compile(r'File "(?:[^"]*?[\\/])?(jarvis[\\/][\w\\/]+\.py)", line (\d+)')
_EXC = re.compile(r"^(\w+(?:\.\w+)*(?:Error|Exception|Exit|Interrupt|Warning)|\w+Error)\b:?\s?(.*)$")


def issue(kind: str, key: str, severity: str, title: str, detail: str = "", file: str = "", line: int = 0,
          count: int = 1, suggestion: str = "", repo: Path | None = None, fixable: bool | None = None) -> dict:
    file = file.replace("\\", "/")
    if fixable is None:
        fixable = bool(file) and not policy.protected(file) and (repo is None or (repo / file).exists())
    return {"id": hashlib.sha1(f"{kind}|{key}".encode()).hexdigest()[:8], "kind": kind, "severity": severity,
            "title": title[:200], "detail": detail[:3000], "file": file, "line": int(line or 0), "count": count,
            "fixable": bool(fixable), "suggestion": suggestion[:400]}


def _innermost(tb: str) -> tuple[str, int]:
    frames = _FRAME.findall(tb or "")
    if not frames:
        return "", 0
    f, ln = frames[-1]
    return f.replace("\\", "/"), int(ln)


def locate(tb: str, repo: Path | None) -> tuple[str, int]:
    """Where to look for the cause. A call-signature error ('X.<locals>.f() takes 0 positional arguments') happens
    in the caller's frame but is caused by the function it names, so find that function's definition first."""
    file, line = _innermost(tb)
    m = re.search(r"([\w.<>]+)\(\) (?:takes|got an unexpected|missing \d+ required)", tb or "")
    if m and repo is not None:
        for name in [p for p in m.group(1).split(".") if p.isidentifier()]:
            hits = []
            for f in (repo / "jarvis").rglob("*.py"):
                try:
                    text = f.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for mm in re.finditer(rf"^\s*def {re.escape(name)}\(", text, re.M):
                    hits.append((f.relative_to(repo).as_posix(), text[:mm.start()].count("\n") + 1))
            if len(hits) == 1:
                return hits[0]
    return file, line


def _exception(tb: str) -> str:
    for ln in reversed([x.strip() for x in (tb or "").splitlines() if x.strip()]):
        m = _EXC.match(ln)
        if m:
            return ln[:200]
    return ""


# -- errors in the log -------------------------------------------------------------------------------

def log_errors(log_dir: Path, days: int = 14, repo: Path | None = None, max_bytes: int = 3_000_000) -> list[dict]:
    files = sorted(Path(log_dir).glob("jarvis.log*"), key=lambda p: p.stat().st_mtime, reverse=True)
    text, budget = [], max_bytes
    for f in files:
        if budget <= 0:
            break
        try:
            data = f.read_bytes()[-budget:]
        except OSError:
            continue
        budget -= len(data)
        text.insert(0, data.decode("utf-8", "replace"))
    cutoff = time.time() - days * 86400
    groups: dict[str, dict] = {}
    cur: dict | None = None

    def close():
        if cur is None:
            return
        file, line = locate(cur["tb"], repo)
        exc = _exception(cur["tb"]) or cur["msg"][:160]
        key = f"{cur['logger']}|{file}:{line}|{exc.split(':')[0]}"
        g = groups.setdefault(key, {"n": 0, "last": cur["ts"], "sample": cur, "file": file, "line": line,
                                    "exc": exc})
        g["n"] += 1
        g["last"] = max(g["last"], cur["ts"])
        g["sample"] = cur

    for ln in "\n".join(text).splitlines():
        m = _RECORD.match(ln)
        if m:
            close()
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
            cur = {"ts": ts, "level": m.group(2), "logger": m.group(3), "msg": m.group(4), "tb": ""} \
                if ts >= cutoff else None
        elif _ANY_RECORD.match(ln):
            close()
            cur = None
        elif cur is not None and len(cur["tb"]) < 6000:
            cur["tb"] += ln + "\n"
    close()
    out = []
    for key, g in groups.items():
        s = g["sample"]
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(g["last"]))
        where = f" at {g['file']}:{g['line']}" if g["file"] else ""
        out.append(issue("error", key, "high" if g["n"] >= 3 or s["level"] == "CRITICAL" else "medium",
                         f"{g['exc'] or s['msg'][:120]}{where}",
                         f"{g['n']} time(s), last {when}. Logger {s['logger']}: {s['msg'][:300]}\n{s['tb'][-2000:]}",
                         g["file"], g["line"], g["n"],
                         "Diagnose the traceback and fix the cause (with a regression test).", repo))
    return sorted(out, key=lambda i: -i["count"])


# -- tasks: failures and performance --------------------------------------------------------------

def _tasks(store, days: int) -> list[dict]:
    rows = store.query("SELECT data FROM tasks WHERE created >= ? ORDER BY created DESC LIMIT 2000",
                       (time.time() - days * 86400,))
    out = []
    for r in rows:
        try:
            out.append(json.loads(r["data"]))
        except (ValueError, TypeError):
            continue
    return out


def task_failures(store, days: int = 30, repo: Path | None = None) -> list[dict]:
    tasks = _tasks(store, days)
    crashes: dict[str, list[dict]] = defaultdict(list)
    steps: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for t in tasks:
        err = t.get("error") or ""
        if "Traceback" in err:
            file, line = locate(err, repo)
            crashes[f"{file}:{line}|{_exception(err).split(':')[0]}"].append(t)
        for s in t.get("steps") or []:
            if s.get("status") == "failed":
                what = s.get("tool") or re.sub(r"\[S\d+\].*|\d+", "#", s.get("description", ""))[:40]
                first = (s.get("output") or "").strip().splitlines()[:1]
                reason = re.sub(r"\d+", "#", first[0])[:80] if first else ""
                steps[f"{what}|{reason}"].append((t, s))
    out = []
    for key, ts in crashes.items():
        err = ts[0]["error"]
        file, line = locate(err, repo)
        out.append(issue("task", "crash|" + key, "high", f"Task crash: {_exception(err) or 'exception'}"
                         + (f" at {file}:{line}" if file else ""),
                         f"{len(ts)} task(s), e.g. '{ts[0].get('title', '')}'.\n{err[-2000:]}", file, line, len(ts),
                         "Fix the exception so the task fails gracefully or succeeds.", repo))
    for key, items in steps.items():
        if len(items) < 2:
            continue
        what, reason = key.split("|", 1)
        t, s = items[0]
        out.append(issue("task", "step|" + key, "medium" if len(items) >= 5 else "low",
                         f"Step '{what}' failed {len(items)} times" + (f": {reason}" if reason else ""),
                         f"e.g. task '{t.get('title', '')}': {(s.get('output') or '')[:600]}", count=len(items),
                         suggestion="Check whether the tool, its inputs or the agent's use of it is at fault.",
                         fixable=False))
    return sorted(out, key=lambda i: -i["count"])


def performance(store, days: int = 30) -> tuple[dict, list[dict]]:
    tasks = _tasks(store, days)
    by_agent: dict[str, list[float]] = defaultdict(list)
    status: dict[str, int] = defaultdict(int)
    tools: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "failed": 0, "secs": []})
    for t in tasks:
        status[t.get("status", "?")] += 1
        if t.get("finished") and t.get("created"):
            by_agent[t.get("agent", "?")].append(max(0.0, t["finished"] - t["created"]))
        for s in t.get("steps") or []:
            name = s.get("tool")
            if not name:
                continue
            d = tools[name]
            d["n"] += 1
            d["failed"] += s.get("status") == "failed"
            if s.get("started") and s.get("finished"):
                d["secs"].append(max(0.0, s["finished"] - s["started"]))
    metrics = {"tasks": len(tasks), "status": dict(status), "agents": {}, "tools": {}}
    for a, xs in by_agent.items():
        xs.sort()
        metrics["agents"][a] = {"n": len(xs), "median_s": round(statistics.median(xs), 1),
                                "p90_s": round(xs[int(0.9 * (len(xs) - 1))], 1)}
    out = []
    for name, d in tools.items():
        med = round(statistics.median(d["secs"]), 2) if d["secs"] else None
        rate = d["failed"] / d["n"] if d["n"] else 0.0
        metrics["tools"][name] = {"calls": d["n"], "failed": d["failed"], "median_s": med}
        if d["n"] >= 5 and rate >= 0.3:
            out.append(issue("performance", f"fail|{name}", "medium", f"Tool {name} fails often ({rate:.0%} of "
                             f"{d['n']} calls)", suggestion="Look at its error messages in the failed tasks.",
                             fixable=False, count=d["failed"]))
        if med is not None and d["n"] >= 3 and med > 60:
            out.append(issue("performance", f"slow|{name}", "low", f"Tool {name} is slow (median {med:.0f}s)",
                             suggestion="Check timeouts and whether the work can be cached.", fixable=False))
    done = sum(status.values())
    bad = status.get("failed", 0) + status.get("unverified", 0)
    if done >= 10 and bad / done > 0.25:
        out.append(issue("performance", "task-failure-rate", "medium", f"{bad} of {done} tasks failed or could not be "
                         f"verified in the last {days} days", fixable=False,
                         suggestion="Review the failed tasks; a stronger AI model (Claude key) usually helps most."))
    return metrics, out


# -- resources -------------------------------------------------------------------------------------

def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def resources(db_path: str, log_dir: Path, workspace: Path) -> tuple[dict, list[dict]]:
    import psutil

    proc = psutil.Process()
    m = {"process_rss_mb": round(proc.memory_info().rss / 2**20), "threads": proc.num_threads(),
         "db_mb": round(_size(Path(db_path)) / 2**20, 1) if db_path and db_path != ":memory:" else 0,
         "logs_mb": round(_size(log_dir) / 2**20, 1) if log_dir.exists() else 0,
         "workspace_mb": round(_size(workspace) / 2**20, 1) if workspace.exists() else 0}
    out = []
    if m["process_rss_mb"] > 3000:
        out.append(issue("performance", "rss", "medium", f"JARVIS uses {m['process_rss_mb']} MB of RAM",
                         suggestion="Restart JARVIS; if it grows again, look for a leak.", fixable=False))
    if m["db_mb"] > 1000:
        out.append(issue("performance", "db", "low", f"The database is {m['db_mb']:.0f} MB", fixable=False,
                         suggestion="Old tasks and activity could be archived."))
    return m, out


# -- dependencies ---------------------------------------------------------------------------------

def requirements(repo: Path) -> dict[str, str]:
    pins = {}
    f = repo / "requirements.txt"
    if f.exists():
        for ln in f.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*([A-Za-z0-9_.\-\[\]]+?)(?:\[[^\]]*\])?\s*==\s*([\w.\-+]+)", ln.split("#")[0].split(";")[0])
            if m:
                pins[m.group(1).lower()] = m.group(2)
    return pins


def _vtuple(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in re.findall(r"\d+", v)[:4])


def dependencies(repo: Path | None, python: str | None, online: bool, timeout: float = 15) -> tuple[dict, list[dict]]:
    import subprocess

    out: list[dict] = []
    m: dict[str, Any] = {"checked": False}
    if repo is None:
        return m, out
    pins = requirements(repo)
    m.update(checked=True, pinned=len(pins))
    if python:
        try:
            r = subprocess.run([python, "-m", "pip", "check"], capture_output=True, text=True, timeout=120,
                               creationflags=0x08000000)
            m["pip_check"] = (r.stdout or r.stderr).strip()[:500]
            if r.returncode != 0 and "No broken requirements" not in r.stdout:
                out.append(issue("dependency", "pip-check", "high", "Installed packages have conflicting requirements",
                                 r.stdout[:1500], fixable=False,
                                 suggestion="Reinstall from requirements.txt in a fresh environment."))
        except Exception as e:  # noqa: BLE001
            m["pip_check"] = f"not run: {e}"
    if not online or not pins:
        return m, out
    import httpx

    try:
        q = {"queries": [{"package": {"name": n, "ecosystem": "PyPI"}, "version": v} for n, v in pins.items()]}
        r = httpx.post("https://api.osv.dev/v1/querybatch", json=q, timeout=timeout)
        r.raise_for_status()
        vulns = {}
        for (name, ver), res in zip(pins.items(), r.json().get("results", [])):
            ids = [v["id"] for v in res.get("vulns", []) or []]
            if ids:
                vulns[name] = ids
                out.append(issue("dependency", f"vuln|{name}|{ver}", "high",
                                 f"{name} {ver} has {len(ids)} known vulnerability(ies)",
                                 "Advisories: " + ", ".join(ids[:10]) + f"\nhttps://osv.dev/list?q={name}",
                                 fixable=False, suggestion=f"Update the {name} pin in requirements.txt to a fixed "
                                                           "version and run the tests (dependency changes are yours)."))
        m["vulnerable"] = vulns
    except Exception as e:  # noqa: BLE001
        m["osv"] = f"not checked: {e}"
    outdated = {}
    for name, ver in pins.items():
        try:
            r = httpx.get(f"https://pypi.org/pypi/{name}/json", timeout=timeout)
            if r.status_code == 200:
                latest = r.json()["info"]["version"]
                if _vtuple(latest) > _vtuple(ver):
                    outdated[name] = (ver, latest)
        except Exception:  # noqa: BLE001
            continue
    m["outdated"] = {k: f"{a} -> {b}" for k, (a, b) in outdated.items()}
    major = {k: v for k, v in outdated.items() if _vtuple(v[1])[:1] > _vtuple(v[0])[:1]}
    if outdated:
        out.append(issue("dependency", "outdated|" + ",".join(sorted(outdated)), "low",
                         f"{len(outdated)} pinned package(s) have newer releases ({len(major)} major)",
                         "\n".join(f"{k}: {a} -> {b}" + (" (major)" if k in major else "")
                                   for k, (a, b) in sorted(outdated.items())), fixable=False,
                         suggestion="Update minor versions first and run the tests; read release notes for majors."))
    return m, out


# -- code quality -----------------------------------------------------------------------------------

class _Complexity(ast.NodeVisitor):
    def __init__(self):
        self.n = 1

    def generic_visit(self, node):
        if isinstance(node, (ast.If, ast.For, ast.While, ast.Try, ast.ExceptHandler, ast.With, ast.IfExp,
                             ast.comprehension, ast.AsyncFor, ast.AsyncWith, ast.Match)):
            self.n += 1
        elif isinstance(node, ast.BoolOp):
            self.n += len(node.values) - 1
        super().generic_visit(node)


def _unused_imports(tree: ast.Module, src: str) -> list[tuple[str, int]]:
    imported: dict[str, int] = {}
    lines = src.splitlines()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            if "noqa" in lines[node.lineno - 1]:
                continue
            for a in node.names:
                if a.name == "*":
                    continue
                imported[(a.asname or a.name).split(".")[0]] = node.lineno
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= {n.value.id for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}
    strings = " ".join(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str))
    return [(name, ln) for name, ln in imported.items()
            if name not in used and not re.search(rf"\b{re.escape(name)}\b", strings)]


def code_quality(repo: Path, max_issues: int = 40) -> tuple[dict, list[dict]]:
    out: list[dict] = []
    m = {"files": 0, "lines": 0, "functions": 0}
    for f in sorted((repo / "jarvis").rglob("*.py")):
        rel = f.relative_to(repo).as_posix()
        if "__pycache__" in rel:
            continue
        src = f.read_text(encoding="utf-8", errors="replace")
        m["files"] += 1
        m["lines"] += src.count("\n")
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            out.append(issue("code", f"syntax|{rel}", "high", f"Syntax error in {rel}: {e.msg}", file=rel,
                             line=e.lineno or 0, repo=repo))
            continue
        lines = src.splitlines()
        if not rel.endswith("__init__.py"):
            for name, ln in _unused_imports(tree, src):
                out.append(issue("code", f"unused|{rel}|{name}", "low", f"Unused import '{name}' in {rel}", file=rel,
                                 line=ln, repo=repo, suggestion="Remove the import."))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None and "noqa" not in lines[node.lineno - 1]:
                out.append(issue("code", f"bare|{rel}|{node.lineno}", "medium", f"Bare 'except:' in {rel}", file=rel,
                                 line=node.lineno, repo=repo, suggestion="Catch Exception (or narrower) so "
                                                                         "KeyboardInterrupt/SystemExit still work."))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                m["functions"] += 1
                length = (node.end_lineno or node.lineno) - node.lineno
                c = _Complexity()
                c.visit(node)
                if length > 180 or c.n > 40:
                    out.append(issue("code", f"big|{rel}|{node.name}", "low",
                                     f"{rel}:{node.name} is large ({length} lines, complexity {c.n})", file=rel,
                                     line=node.lineno, repo=repo, fixable=False,
                                     suggestion="Consider splitting it when it next needs changes."))
    order = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda i: (order[i["severity"]], i["file"], i["line"]))
    m["issues"] = len(out)
    return m, out[:max_issues]


# -- tests and skills -------------------------------------------------------------------------------

def test_issues(run, repo: Path) -> list[dict]:
    out = []
    if not run.ok:
        out.append(issue("test", "run", "high", "The test suite did not finish", run.output[-2000:], fixable=False,
                         suggestion="Run the tests by hand to see why."))
    for node in run.failing:
        file = node.split("::")[0]
        block = ""
        m = re.search(rf"_{{3,}} {re.escape(node.split('::')[-1])} _{{3,}}(.*?)(?=^_{{3,}} |^={{3,}}|\Z)", run.output,
                      re.S | re.M)
        if m:
            block = m.group(1)[-2500:]
        out.append(issue("test", node, "high", f"Failing test {node}", block, file=file, repo=repo,
                         suggestion="Find whether the code or the test expectation is wrong; never weaken the test."))
    return out


def skill_issues(store) -> list[dict]:
    try:
        from jarvis.learning.library import SkillLibrary

        skills = SkillLibrary(store).list()
    except Exception:  # noqa: BLE001
        return []
    out = []
    month = time.time() - 30 * 86400
    for s in skills:
        name = s["name"]
        if s.get("needs_review") and s.get("enabled"):
            out.append(issue("skill", f"review|{s['id']}", "medium", f"Skill '{name}' needs review: "
                             f"{s['needs_review'][:120]}", fixable=False,
                             suggestion="Re-verify it on the Skills page, or re-learn it from fresh sources."))
        elif s["kind"] == "code" and s.get("effective_stage") in ("implemented", "tested") and s.get("enabled"):
            out.append(issue("skill", f"unverified|{s['id']}", "low", f"Skill '{name}' stopped at "
                             f"'{s['effective_stage']}'", fixable=False,
                             suggestion="Re-learn it with a stronger AI model or better sources so its tests pass."))
        elif s.get("approved") and (s.get("last_verified") or 0) < month and s["kind"] == "code":
            out.append(issue("skill", f"stale|{s['id']}", "low", f"Approved skill '{name}' was not re-verified for "
                             "30 days", fixable=False, suggestion="Press Re-verify on the Skills page."))
    return out
