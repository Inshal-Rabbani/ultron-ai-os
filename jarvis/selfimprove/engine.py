"""Self-improvement engine (V2.7, spec module 2).

  health check  ->  issues (errors, failed tasks, performance, dependencies, code quality, tests, skills)
  proposal      ->  a git worktree on branch improve/<id>; baseline tests; the AI writes exact search/replace edits;
                    policy check (protected files, banned code, weakened tests); full test suite; one repair;
                    commit on the branch -> status 'ready' (waits for the user)
  deploy        ->  only by the user: policy re-check on the real diff, clean working copy, backup tag, merge,
                    full tests on the merged code, automatic revert if anything new fails
  rollback      ->  git revert of the merge (history is kept; nothing is force-deleted)

Nothing here runs on its own except the read-only health check. Every action is written to the audit log.
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.selfimprove import health, policy
from jarvis.selfimprove.repo import Repo, RepoError, TestRun, find_repo

if TYPE_CHECKING:
    from jarvis.automation.task_engine import Task, TaskHandle
    from jarvis.core.services import Services

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS health_reports (
    id TEXT PRIMARY KEY, mode TEXT NOT NULL, summary TEXT NOT NULL, issues TEXT NOT NULL, metrics TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS improvements (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, request TEXT NOT NULL DEFAULT '', issue TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,          -- developing | ready | failed | refused | deploying | deployed | reverted |
                                   -- rejected | rolled_back
    branch TEXT NOT NULL DEFAULT '', base TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
    merge_sha TEXT NOT NULL DEFAULT '', backup_tag TEXT NOT NULL DEFAULT '', files TEXT NOT NULL DEFAULT '[]',
    diff TEXT NOT NULL DEFAULT '', explanation TEXT NOT NULL DEFAULT '', tests_before TEXT NOT NULL DEFAULT '{}',
    tests_after TEXT NOT NULL DEFAULT '{}', review TEXT NOT NULL DEFAULT '[]', notes TEXT NOT NULL DEFAULT '',
    task_id TEXT, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS test_baselines (sha TEXT PRIMARY KEY, data TEXT NOT NULL, created REAL NOT NULL);
"""

CHANGE_SYSTEM = (
    "You are JARVIS's software engineer, improving JARVIS's own Python code (Windows desktop assistant, Python 3.11). "
    "Make the smallest correct change that fixes the problem. Reply in exactly this format:\n"
    "EXPLANATION: <2-4 sentences: the cause and the fix>\n"
    "FILE: <path, e.g. jarvis/core/commands.py>\n<<<<<<< SEARCH\n<2-15 consecutive lines copied EXACTLY from the "
    "file, with their indentation>\n=======\n<the replacement lines>\n>>>>>>> REPLACE\n"
    "Use one block per place you change. To create a new test file, give its FILE and an empty SEARCH part. When "
    "practical, add a regression test under tests/ that would have caught the problem. Never delete, skip or weaken "
    "tests. Never change security, permission, approval, audit or sandbox code (those files are protected and the "
    "change would be refused). No synthetic keyboard input, no eval/exec, no shell=True.")

PICK_SYSTEM = ("You choose which JARVIS source files must change for a request. Reply with ONE JSON object only: "
               "{\"files\": [1 or 2 paths from the list]}.")

_BLOCK = re.compile(r"FILE:\s*`?([\w./\\-]+\.(?:py|md))`?\s*\n+(?:```\w*\n)?<<<<<<< SEARCH\n(.*?)\n?=======\n(.*?)\n?"
                    r">>>>>>> REPLACE", re.S)


def parse_edits(raw: str) -> tuple[str, list[dict]]:
    expl = re.search(r"EXPLANATION:\s*(.+?)(?=\n\s*FILE:|\Z)", raw or "", re.S)
    edits = [{"file": re.sub(r"^(?:\./)+", "", m.group(1).replace("\\", "/")), "search": m.group(2),
              "replace": m.group(3)}
             for m in _BLOCK.finditer(raw or "")]
    return (expl.group(1).strip()[:1500] if expl else ""), edits


def apply_edits(root: Path, edits: list[dict]) -> tuple[list[str], list[str]]:
    """Apply search/replace edits under root. Returns (changed files, problems). Nothing outside root is written."""
    changed, problems = [], []
    root = root.resolve()
    for e in edits:
        rel = e["file"]
        target = (root / rel).resolve()
        if root not in target.parents:
            problems.append(f"{rel}: outside the repository")
            continue
        why = policy.check_paths([("A" if not target.exists() else "M", rel)])
        if why:
            problems += why
            continue
        if not e["search"].strip():
            if target.exists():
                problems.append(f"{rel}: already exists; to change it, give SEARCH lines from it")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(e["replace"].rstrip() + "\n", encoding="utf-8")
            changed.append(rel)
            continue
        if not target.exists():
            problems.append(f"{rel}: no such file")
            continue
        text = target.read_text(encoding="utf-8")
        n = text.count(e["search"])
        if n == 1:
            text = text.replace(e["search"], e["replace"], 1)
        else:   # tolerate trailing-whitespace differences only
            lines = text.split("\n")
            want = [ln.rstrip() for ln in e["search"].split("\n")]
            hits = [i for i in range(len(lines) - len(want) + 1)
                    if [ln.rstrip() for ln in lines[i:i + len(want)]] == want]
            if len(hits) != 1:
                problems.append(f"{rel}: the SEARCH lines were " + ("not found" if not hits and not n else
                                                                    "found more than once") + ":\n"
                                + e["search"][:300])
                continue
            i = hits[0]
            lines[i:i + len(want)] = e["replace"].split("\n")
            text = "\n".join(lines)
        target.write_text(text, encoding="utf-8")
        if rel not in changed:
            changed.append(rel)
    return changed, problems


def _excerpt(path: Path, line: int = 0, words: list[str] | None = None, limit: int = 9000) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    if len("\n".join(lines)) <= limit:
        return "\n".join(lines)
    centres = [line] if line else []
    if words:
        score = [(sum(w in ln.lower() for w in words), i + 1) for i, ln in enumerate(lines)]
        centres += [i for s, i in sorted(score, reverse=True)[:2] if s]
    centres = centres or [1]
    keep: set[int] = set()
    for c in centres[:3]:
        keep |= set(range(max(0, c - 70), min(len(lines), c + 50)))
    out, prev = [], -2
    for i in sorted(keep):
        if i != prev + 1:
            out.append(f"# ... (lines {prev + 2}-{i} not shown) ...")
        out.append(lines[i])
        prev = i
    return "\n".join(out)[:limit]


class ImprovementEngine:
    def __init__(self, services: "Services"):
        self.s = services
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                services.store.execute(stmt)
        self._repo: Repo | None = None

    # -- basics ---------------------------------------------------------------------------------
    def repo(self) -> Repo:
        if self._repo is None:
            path = find_repo(self.s.settings.get("selfimprove.repo", "") or "")
            if path is None:
                raise RepoError("no JARVIS source repository found (set selfimprove.repo in Settings to the source "
                                "folder, e.g. C:\\Projects\\ultron-ai-os)")
            self._repo = Repo(path)
        return self._repo

    def status(self) -> dict:
        try:
            r = self.repo()
            return {"repo": str(r.path), "version": r.describe(), "branch": r.branch(), "dirty": r.dirty(),
                    "backups": r.tags()[:20]}
        except RepoError as e:
            return {"error": str(e)}

    def _llm(self, system: str, prompt: str) -> str:
        provider = self.s.router.active_provider() if self.s.router else None
        if provider is None:
            raise RuntimeError("no AI model available")
        return provider.complete(system, prompt, "complex")

    def _audit(self, actor: str, action: str, target: str, decision: str = "ok", detail: Any = "") -> None:
        self.s.audit.record(actor, f"selfimprove.{action}", target, "write", decision, detail)

    # -- reports ----------------------------------------------------------------------------------
    def latest_report(self) -> dict | None:
        rows = self.s.store.query("SELECT * FROM health_reports ORDER BY created DESC LIMIT 1")
        if not rows:
            return None
        r = rows[0]
        r["issues"], r["metrics"] = json.loads(r["issues"]), json.loads(r["metrics"])
        return r

    def find_issue(self, iid: str) -> dict | None:
        rep = self.latest_report()
        return next((i for i in (rep or {}).get("issues", []) if i["id"] == iid), None)

    def start_check(self, full: bool = False, source: str = "chat") -> "Task":
        from jarvis.automation.task_engine import Task

        task = Task("Self check" + (" (full)" if full else ""), "check JARVIS's own health", "selfimprove",
                    source=source)
        return self.s.tasks.submit(task, lambda h: self._check(h, full), on_done=self._reply_done)

    def _reply_done(self, task: "Task") -> None:
        orch = self.s.extras.get("orchestrator")
        if orch is not None and task.source in ("chat", "voice", "agent"):
            orch.reply(task.result or f"{task.title} failed: {task.error}", "selfimprove")

    def _check(self, h: "TaskHandle", full: bool) -> str:
        from jarvis.core.config import LOG_DIR, WORKSPACE_DIR

        issues: list[dict] = []
        metrics: dict[str, Any] = {"mode": "full" if full else "quick"}
        try:
            repo = self.repo()
        except RepoError as e:
            repo = None
            metrics["repo"] = str(e)
        root = repo.path if repo else None

        def add(found):
            issues.extend(found)
            return found

        h.step("Errors in the log", lambda: (True, f"{len(add(health.log_errors(LOG_DIR, repo=root)))} error "
                                                   "group(s) in the last 14 days", None))
        h.step("Failed tasks", lambda: (True, f"{len(add(health.task_failures(self.s.store, repo=root)))} "
                                              "recurring failure(s)", None))

        def perf():
            m, found = health.performance(self.s.store)
            r, found2 = health.resources(self.s.store.path, LOG_DIR, WORKSPACE_DIR)
            metrics["performance"], metrics["resources"] = m, r
            add(found + found2)
            return True, (f"{m['tasks']} task(s) in 30 days; RAM {r['process_rss_mb']} MB, database "
                          f"{r['db_mb']} MB"), None
        h.step("Performance and resources", perf)
        if root is not None:
            def quality():
                m, found = health.code_quality(root)
                metrics["code"] = m
                add(found)
                return True, f"{m['files']} files, {m['lines']} lines: {m['issues']} finding(s)", None
            h.step("Code quality", quality)

            def deps():
                online = full and bool(self.s.settings.get("selfimprove.check_online", True))
                m, found = health.dependencies(root, repo.python(), online)
                metrics["dependencies"] = m
                add(found)
                vul = len(m.get("vulnerable", {}) or {})
                return True, (f"{m.get('pinned', 0)} pinned packages; " + (
                    f"{vul} with known vulnerabilities, {len(m.get('outdated', {}) or {})} outdated"
                    if online else "online checks skipped (quick check)")), None
            h.step("Dependencies", deps)
            if full:
                def tests():
                    run = repo.run_tests(repo.path, stop=lambda: h.cancelled)
                    metrics["tests"] = {"passed": run.passed, "failed": run.failed, "errors": run.errors,
                                        "seconds": round(run.seconds), "commit": repo.head()[:10]}
                    if run.ok and not repo.dirty():
                        self._save_baseline(repo.head(), run)
                    add(health.test_issues(run, root))
                    return run.ok, run.summary(), run
                h.step("Run the test suite", tests)
        h.step("Skills", lambda: (True, f"{len(add(health.skill_issues(self.s.store)))} suggestion(s)", None))

        order = {"high": 0, "medium": 1, "low": 2}
        seen: set[str] = set()
        issues = [i for i in sorted(issues, key=lambda i: (order[i["severity"]], -i["count"]))
                  if not (i["id"] in seen or seen.add(i["id"]))]
        counts = {s: sum(1 for i in issues if i["severity"] == s) for s in ("high", "medium", "low")}
        summary = (f"{len(issues)} issue(s): {counts['high']} high, {counts['medium']} medium, {counts['low']} low"
                   + (f"; tests {metrics['tests']['passed']} passed, {metrics['tests']['failed']} failed"
                      if "tests" in metrics else ""))
        prev = self.latest_report()
        rid = uuid.uuid4().hex[:10]
        self.s.store.execute("INSERT INTO health_reports(id, mode, summary, issues, metrics, created) VALUES "
                             "(?,?,?,?,?,?)", (rid, metrics["mode"], summary, json.dumps(issues),
                                               json.dumps(metrics, default=str), time.time()))
        new_high = [i for i in issues if i["severity"] == "high"
                    and i["id"] not in {x["id"] for x in (prev or {}).get("issues", [])}]
        if new_high and h.task.source == "schedule":
            self.s.notify("JARVIS self check", f"{len(new_high)} new problem(s): {new_high[0]['title'][:120]}")
        from jarvis.core import events

        self.s.bus.publish(events.MEMORY_CHANGED)
        lines = [f"Self check done: {summary}."]
        for i in issues[:6]:
            lines.append(f"- [{i['id']}] {i['severity']}: {i['title']}" + (" (fixable)" if i["fixable"] else ""))
        if any(i["fixable"] for i in issues):
            lines.append("Say 'propose a fix for issue <id>' and I'll develop and test a change on a separate branch. "
                         "Nothing is deployed without your approval.")
        return "\n".join(lines)

    # -- proposals --------------------------------------------------------------------------------
    def get(self, pid: str) -> dict | None:
        rows = self.s.store.query("SELECT * FROM improvements WHERE id=? OR id LIKE ?", (pid, f"{pid}%"))
        if len(rows) != 1:
            return None
        r = rows[0]
        for k in ("issue", "files", "tests_before", "tests_after", "review"):
            try:
                r[k] = json.loads(r[k])
            except (ValueError, TypeError):
                pass
        return r

    def list(self, limit: int = 100) -> list[dict]:
        ids = [r["id"] for r in self.s.store.query("SELECT id FROM improvements ORDER BY created DESC LIMIT ?",
                                                   (limit,))]
        return [self.get(i) for i in ids]

    def _update(self, pid: str, **fields) -> None:
        cols, vals = [], []
        for k, v in fields.items():
            cols.append(f"{k}=?")
            vals.append(json.dumps(v, default=str) if isinstance(v, (list, dict)) else v)
        self.s.store.execute(f"UPDATE improvements SET {', '.join(cols)}, updated=? WHERE id=?",
                             (*vals, time.time(), pid))
        from jarvis.core import events

        self.s.bus.publish(events.MEMORY_CHANGED)

    def start_proposal(self, request: str = "", issue_id: str = "", source: str = "chat") -> "Task":
        from jarvis.automation.task_engine import Task

        iss = self.find_issue(issue_id) if issue_id else None
        if issue_id and iss is None:
            raise ValueError(f"no issue '{issue_id}' in the latest self check")
        if iss and not iss["fixable"]:
            raise ValueError(f"issue {issue_id} is not something a code change can fix here: {iss['suggestion']}")
        request = (request or "").strip()
        title = (iss["title"] if iss else request)[:120]
        if not title:
            raise ValueError("say what should be improved")
        pid = uuid.uuid4().hex[:8]
        now = time.time()
        self.s.store.execute("INSERT INTO improvements(id, title, request, issue, status, created, updated) VALUES "
                             "(?,?,?,?,?,?,?)", (pid, title, request, json.dumps(iss or {}), "developing", now, now))
        task = Task(f"Improve: {title[:60]}", title, "selfimprove", source=source)
        task.plan = ["Prepare a branch", "Baseline tests", "Write the change", "Check the change", "Run all tests",
                     "Commit on the branch"]
        self._update(pid, task_id=task.id)
        self._audit("agent:selfimprove" if source == "agent" else "user", "propose", pid, "started",
                    {"title": title, "issue": issue_id})
        return self.s.tasks.submit(task, lambda h: self._develop(h, pid, request, iss or {}), on_done=self._reply_done)

    def _baseline(self, sha: str) -> TestRun | None:
        rows = self.s.store.query("SELECT data FROM test_baselines WHERE sha=?", (sha,))
        if not rows:
            return None
        d = json.loads(rows[0]["data"])
        return TestRun(True, d["passed"], d["failed"], d["errors"], d["failing"], "", d.get("seconds", 0))

    def _save_baseline(self, sha: str, run: TestRun) -> None:
        self.s.store.execute("INSERT OR REPLACE INTO test_baselines(sha, data, created) VALUES (?,?,?)",
                             (sha, json.dumps({"passed": run.passed, "failed": run.failed, "errors": run.errors,
                                               "failing": run.failing, "seconds": run.seconds}), time.time()))

    @staticmethod
    def _tests_dict(run: TestRun) -> dict:
        return {"ok": run.ok, "passed": run.passed, "failed": run.failed, "errors": run.errors,
                "failing": run.failing, "seconds": round(run.seconds), "summary": run.summary()}

    def _context(self, wt: Path, request: str, iss: dict) -> tuple[str, list[str]]:
        """The problem description and the source excerpts the model needs."""
        words = [w for w in re.findall(r"[a-z_]{4,}", (request + " " + iss.get("title", "")).lower())][:12]
        files: list[tuple[str, int]] = []
        if iss.get("file"):
            files.append((iss["file"], iss.get("line", 0)))
            if iss["file"].startswith("tests/"):       # a failing test: also show the code it exercises
                detail = iss.get("detail", "")
                frames = health._FRAME.findall(detail) + re.findall(r"^(jarvis[\\/][\w\\/]+\.py):(\d+):", detail, re.M)
                test_src = (wt / iss["file"]).read_text(encoding="utf-8", errors="replace") \
                    if (wt / iss["file"]).exists() else ""
                frames += [(m.replace(".", "/") + ".py", "0")
                           for m in re.findall(r"^\s*(?:from|import)\s+(jarvis(?:\.\w+)+)", test_src, re.M)]
                for f, ln in frames:
                    f = f.replace("\\", "/")
                    if (not f.startswith("tests/") and not policy.protected(f) and (wt / f).exists()
                            and f not in [x for x, _ in files]):
                        files.append((f, int(ln)))
                        break
        if not files:
            listing = []
            for f in sorted((wt / "jarvis").rglob("*.py")):
                rel = f.relative_to(wt).as_posix()
                if "__pycache__" in rel or policy.protected(rel):
                    continue
                head = f.read_text(encoding="utf-8", errors="replace")[:400]
                doc = re.search(r'"""(.*?)(?:"""|\n)', head, re.S)
                listing.append(f"{rel}: {doc.group(1).strip()[:100] if doc else ''}")
            from jarvis.research.engine import _json

            picked = _json(self._llm(PICK_SYSTEM, f"Request: {request}\n\nFiles:\n" + "\n".join(listing)))
            for p in picked.get("files", [])[:2]:
                p = str(p).replace("\\", "/").strip()
                if (wt / p).exists() and not policy.protected(p):
                    files.append((p, 0))
            if not files:
                raise RuntimeError("could not tell which file to change; name the file or feature more precisely")
        parts, budget = [], 14000
        for f, ln in files[:2]:
            ex = _excerpt(wt / f, ln, words, limit=budget // len(files[:2]))
            parts.append(f"FILE {f}" + (f" (the problem is at line {ln}: "
                                         f"`{(wt / f).read_text(encoding='utf-8').splitlines()[ln - 1].strip()[:160]}`)"
                                         if ln and (wt / f).exists() else "") + f":\n<<<\n{ex}\n>>>")
        problem = (f"Problem: {iss['title']}\n{iss.get('detail', '')[:2500]}" if iss else f"Request: {request}")
        if iss and request:
            problem += f"\nThe user adds: {request}"
        return problem + "\n\n" + "\n\n".join(parts), [f for f, _ in files]

    def _develop(self, h: "TaskHandle", pid: str, request: str, iss: dict) -> str:
        repo = self.repo()
        main = repo.main_branch()
        base = repo.head(main)
        branch = f"improve/{pid}"
        st: dict[str, Any] = {}

        def prepare():
            st["wt"] = repo.add_worktree(branch, base)
            self._update(pid, branch=branch, base=base)
            return True, f"branch {branch} from {main} {base[:8]} in {st['wt']}", st["wt"]
        wt = h.step("Prepare a branch", prepare)
        if wt is None:
            self._update(pid, status="failed", notes="could not create the branch")
            raise RuntimeError("could not create a worktree for the change")
        try:
            return self._develop_in(h, repo, pid, wt, branch, base, request, iss)
        finally:
            repo.remove_worktree(wt)         # the branch keeps the work; the folder is not needed any more

    def _develop_in(self, h, repo: Repo, pid: str, wt: Path, branch: str, base: str, request: str, iss: dict) -> str:
        def baseline():
            run = self._baseline(base)
            if run is None:
                run = repo.run_tests(wt, stop=lambda: h.cancelled)
                if run.ok:
                    self._save_baseline(base, run)
                    return True, run.summary(), run
                return False, run.summary(), None
            return True, run.summary() + " (cached for this commit)", run
        before = h.step("Baseline tests", baseline)
        if before is None:
            self._update(pid, status="failed", notes="the test suite does not run on the current code")
            raise RuntimeError("the test suite did not finish on the current code, so a change could not be judged")
        self._update(pid, tests_before=self._tests_dict(before))

        problem, files = self._context(wt, request, iss)
        prompt = problem
        repairs = int(self.s.settings.get("selfimprove.max_repairs", 1))
        after = None
        expl = ""
        for attempt in range(repairs + 1):
            label = "Write the change" if not attempt else f"Repair attempt {attempt}"

            def write(prompt=prompt):
                expl_, edits = parse_edits(self._llm(CHANGE_SYSTEM, prompt))
                if not edits:
                    return False, "the reply had no valid FILE/SEARCH/REPLACE blocks", (expl_, [], ["no edit blocks"])
                changed, problems = apply_edits(wt, edits)
                return not problems, (f"{len(edits)} edit(s) to {', '.join(changed) or 'no files'}"
                                      + (f"; problems: {'; '.join(problems)[:600]}" if problems else "")), \
                    (expl_, changed, problems)
            res = h.step(label, write)
            expl, changed, problems = res if res else ("", [], ["the step failed"])

            def check():
                repo.git("add", "-A", cwd=wt)
                diff = repo.git("diff", "--cached", cwd=wt)
                names = repo.git("diff", "--cached", "--name-status", "--no-renames", cwd=wt)
                rows = [(ln.split("\t")[0][0], ln.split("\t")[-1]) for ln in names.splitlines() if "\t" in ln]
                if not rows:
                    return False, "nothing changed", ([], "")
                why = policy.review(rows, diff)
                for status, path in rows:
                    if path.endswith(".py") and status != "D":
                        import py_compile

                        try:
                            py_compile.compile(str(wt / path), doraise=True, cfile=str(wt / ".pyc_check"))
                        except py_compile.PyCompileError as e:
                            why.append(f"{path} does not compile: {str(e)[-300:]}")
                (wt / ".pyc_check").unlink(missing_ok=True)
                return not why, ("allowed: " + ", ".join(p for _, p in rows)) if not why else "; ".join(why)[:800], \
                    (why, diff)
            chk = h.step("Check the change", check) if not problems else None
            why, diff = chk if chk else (problems, "")
            if any("protected" in w or "adds " in w or "removes" in w or "skips" in w or "always-true" in w
                   for w in why):
                self._update(pid, status="refused", review=why, explanation=expl, diff=diff[:200_000])
                self._audit("system", "refuse", pid, "refused", {"why": why})
                raise RuntimeError("the change was refused by the self-modification policy: " + "; ".join(why)[:400])
            if not why:
                run = h.step("Run all tests", lambda: (lambda r: (r.ok, r.summary(), r))(
                    repo.run_tests(wt, stop=lambda: h.cancelled)))
                if run is not None:
                    new_fail = sorted(set(run.failing) - set(before.failing))
                    still = iss.get("kind") == "test" and iss.get("title", "").split()[-1] in run.failing
                    if not new_fail and not still and run.total >= before.total:
                        after = run
                        self._update(pid, tests_after=self._tests_dict(run), diff=diff[:200_000], explanation=expl,
                                     files=sorted({p for p in re.findall(r"^\+\+\+ b/(\S+)", diff, re.M)}))
                        break
                    why = ([f"new failing tests: {', '.join(new_fail[:5])}"] if new_fail else []) + \
                          (["the failing test still fails"] if still else []) + \
                          ([f"fewer tests ran ({run.total} < {before.total})"] if run.total < before.total else [])
                    fail_text = run.output
                else:
                    fail_text = "the test run did not finish"
                    why = ["the test run did not finish"]
            else:
                fail_text = ""
            # repair: start again from the base and tell the model what went wrong
            repo.git("reset", "-q", "--hard", base, cwd=wt)
            repo.git("clean", "-q", "-fd", cwd=wt)
            from jarvis.learning.engine import failure_summary

            prompt = (problem + "\n\nYour previous attempt did not work: " + "; ".join(why)[:800]
                      + (f"\nTest failures:\n{failure_summary(fail_text, 1500)}" if fail_text else "")
                      + "\nThe files are back to their original state. Reply with a corrected change in the same "
                        "format.")
        if after is None:
            self._update(pid, status="failed", notes="no attempt passed the checks and tests", explanation=expl)
            raise RuntimeError("no version of the change passed the policy checks and the full test suite; nothing "
                               "was kept except the record")

        sha = h.step("Commit on the branch", lambda: (True, "committed", repo.commit_all(
            wt, f"Improve: {iss.get('title') or request}"[:72] + f"\n\n{expl}\n\nProposal {pid}, developed and tested "
                                                                  "by JARVIS; deployed only with the user's approval.")))
        if not sha:
            self._update(pid, status="failed", notes="commit failed")
            raise RuntimeError("could not commit the change on its branch")
        new_tests = after.total - before.total
        fixed_test = iss.get("kind") == "test"          # the failing test now passes: the fix is shown by a test
        note = "" if new_tests > 0 or fixed_test else (
            "No test reproduces the original problem: all tests pass, but none shows that the problem is gone. "
            "Review the change yourself before deploying it.")
        self._update(pid, status="ready", commit_sha=sha, notes=note)
        self._audit("system", "ready", pid, "ok", {"branch": branch, "commit": sha, "tests": after.summary()})
        return (f"Improvement {pid} is ready for your review: {iss.get('title') or request}\n{expl}\n"
                f"Branch {branch}; tests: {after.summary()}"
                + (f" ({new_tests} new test(s))" if new_tests > 0 else "") + (f". Note: {note}" if note else "")
                + f". Review the diff on the Improvements page, then approve with 'deploy improvement {pid}' or "
                  "reject it.")

    # -- user decisions ---------------------------------------------------------------------------
    def reject(self, pid: str, actor: str = "user") -> bool:
        p = self.get(pid)
        if not p or p["status"] not in ("ready", "failed", "refused"):
            return False
        try:
            self.repo().delete_branch(p["branch"]) if p["branch"] else None
        except RepoError:
            pass
        self._update(p["id"], status="rejected")
        self._audit(actor, "reject", p["id"])
        return True

    def start_deploy(self, pid: str, approved_by: str, source: str = "chat") -> "Task":
        """Merge a ready proposal. Only the user approves (UI button or the user's own chat/voice command)."""
        from jarvis.automation.task_engine import Task

        if approved_by != "user":
            raise PermissionError("only the user can approve deploying a change to JARVIS's own code")
        p = self.get(pid)
        if not p:
            raise ValueError(f"no improvement '{pid}'")
        if p["status"] != "ready":
            raise ValueError(f"improvement {p['id']} is '{p['status']}', not ready to deploy")
        self._update(p["id"], status="deploying")
        self._audit("user", "approve", p["id"], "approved", {"title": p["title"]})
        task = Task(f"Deploy improvement {p['id']}", p["title"], "selfimprove", source=source)
        return self.s.tasks.submit(task, lambda h: self._deploy(h, p), on_done=self._reply_done)

    def _deploy(self, h: "TaskHandle", p: dict) -> str:
        repo = self.repo()
        main = repo.main_branch()

        def precheck():
            why = []
            if repo.branch() != main:
                why.append(f"the working copy is on '{repo.branch()}', not '{main}'")
            dirty = repo.dirty()
            if dirty:
                why.append("the working copy has uncommitted changes (" + ", ".join(dirty[:5]) + "); commit or "
                           "stash them first")
            why += policy.review(repo.changed_files(main, p["branch"]), repo.diff(main, p["branch"]))
            return not why, "allowed" if not why else "; ".join(why)[:800], why
        why = h.step("Check the change again", precheck)
        if why is None or why:
            self._update(p["id"], status="ready" if why is None or not any("protected" in w for w in why) else "refused")
            raise RuntimeError("not deployed: " + ("; ".join(why) if why else "the check failed"))
        tag = h.step("Back up the current version", lambda: (lambda t: (True, f"tag {t}", t))(repo.backup_tag()))
        merged = h.step("Merge", lambda: (True, "merged", repo.merge(
            p["branch"], f"Deploy improvement {p['id']}: {p['title']}"[:100] + "\n\nApproved by the user.")))
        if not merged:
            self._update(p["id"], status="ready", backup_tag=tag or "")
            raise RuntimeError("the merge failed; nothing changed")
        self._update(p["id"], merge_sha=merged, backup_tag=tag or "")
        run = h.step("Run all tests on the merged code",
                     lambda: (lambda r: (r.ok, r.summary(), r))(repo.run_tests(repo.path, stop=lambda: h.cancelled)))
        before = set((p["tests_before"] or {}).get("failing", []))
        new_fail = sorted(set(run.failing) - before) if run else ["(the test run did not finish)"]
        if run is None or new_fail or not run.ok:
            h.step("Undo the merge", lambda: (True, "reverted", repo.revert_merge(merged)))
            self._update(p["id"], status="reverted", notes="tests failed after merging: " + ", ".join(new_fail[:5]))
            self._audit("system", "auto_revert", p["id"], "reverted", {"new_failures": new_fail[:10]})
            raise RuntimeError("tests failed on the merged code, so the merge was undone: " + ", ".join(new_fail[:5]))
        self._save_baseline(repo.head(), run)
        self._update(p["id"], status="deployed")
        self._audit("user", "deploy", p["id"], "ok", {"merge": merged, "backup": tag, "tests": run.summary()})
        from jarvis.core.config import FROZEN

        how = ("Use 'Build & install update' on the Improvements page to put it into the installed app."
               if FROZEN else "Restart JARVIS to use it.")
        return f"Deployed improvement {p['id']} ({p['title']}). Tests on the merged code: {run.summary()}. " \
               f"Backup: {tag}. {how}"

    def start_rollback(self, pid: str, approved_by: str, source: str = "chat") -> "Task":
        from jarvis.automation.task_engine import Task

        if approved_by != "user":
            raise PermissionError("only the user can roll back a deployed change")
        p = self.get(pid)
        if not p or p["status"] != "deployed" or not p["merge_sha"]:
            raise ValueError(f"improvement '{pid}' is not deployed")
        task = Task(f"Roll back improvement {p['id']}", p["title"], "selfimprove", source=source)
        return self.s.tasks.submit(task, lambda h: self._rollback(h, p), on_done=self._reply_done)

    def _rollback(self, h: "TaskHandle", p: dict) -> str:
        repo = self.repo()
        dirty = repo.dirty()
        if dirty:
            raise RuntimeError("the working copy has uncommitted changes (" + ", ".join(dirty[:5]) + ")")
        tag = h.step("Back up the current version", lambda: (lambda t: (True, f"tag {t}", t))(repo.backup_tag()))
        sha = h.step("Revert the change", lambda: (True, "reverted", repo.revert_merge(p["merge_sha"])))
        if not sha:
            raise RuntimeError("git could not revert the change (later changes may depend on it)")
        run = h.step("Run all tests", lambda: (lambda r: (r.ok and not r.failed, r.summary(), r))(
            repo.run_tests(repo.path, stop=lambda: h.cancelled)))
        self._update(p["id"], status="rolled_back", notes=f"reverted in {sha[:10]}; backup {tag}")
        self._audit("user", "rollback", p["id"], "ok", {"revert": sha, "backup": tag})
        return f"Rolled back improvement {p['id']}. Tests: {run.summary() if run else 'did not finish'}."

    # -- installed app update ---------------------------------------------------------------------
    def update_script(self, pid: int, src: Path, dest: Path) -> str:
        """PowerShell that replaces the installed app once JARVIS has exited, keeping the old copy as
        JARVIS.previous and restoring it if anything fails."""
        prev = dest.parent / (dest.name + ".previous")
        return f"""$ErrorActionPreference = "Stop"
$src = '{src}'; $dest = '{dest}'; $prev = '{prev}'
for ($i = 0; $i -lt 120 -and (Get-Process -Id {pid} -ErrorAction SilentlyContinue); $i++) {{ Start-Sleep -Milliseconds 500 }}
if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{ exit 1 }}
try {{
    if (Test-Path $prev) {{ Remove-Item $prev -Recurse -Force }}
    if (Test-Path $dest) {{ Rename-Item $dest $prev }}
    New-Item -ItemType Directory -Force $dest | Out-Null
    Copy-Item (Join-Path $src '*') $dest -Recurse -Force
    if (-not (Test-Path (Join-Path $dest 'JARVIS.exe'))) {{ throw 'copy incomplete' }}
}} catch {{
    if (Test-Path $dest) {{ Remove-Item $dest -Recurse -Force -ErrorAction SilentlyContinue }}
    if (Test-Path $prev) {{ Rename-Item $prev $dest }}
}}
Start-Process (Join-Path $dest 'JARVIS.exe') -ArgumentList '--tray'
"""

    def start_build(self, source: str = "chat") -> "Task":
        from jarvis.automation.task_engine import Task

        task = Task("Build JARVIS update", "build the installable app from the current source", "selfimprove",
                    source=source)
        return self.s.tasks.submit(task, self._build, on_done=self._reply_done)

    def _build(self, h: "TaskHandle") -> str:
        import subprocess

        repo = self.repo()
        script = repo.path / "packaging" / "build.ps1"

        def build():
            r = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                               cwd=str(repo.path), capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=1800, creationflags=0x08000000)
            out = (r.stdout + r.stderr)[-3000:]
            exe = repo.path / "dist" / "JARVIS" / "JARVIS.exe"
            ok = r.returncode == 0 and exe.exists()
            return ok, ("built " + str(exe) if ok else "build failed:\n" + out), exe if ok else None
        exe = h.step("Run tests and build (packaging/build.ps1)", build)
        if exe is None:
            raise RuntimeError("the build failed (see the step output); the installed app is unchanged")
        self._audit("user", "build", repo.describe(), "ok")
        return (f"Built JARVIS {repo.describe()}. Press 'Install update & restart' on the Improvements page to "
                "install it (the current version is kept as a backup).")

    def apply_update(self, approved_by: str) -> Path:
        """Write and start the updater, which waits for JARVIS to exit. The caller then quits the app."""
        import os
        import subprocess

        from jarvis.core.config import DATA_DIR, FROZEN, ROOT

        if approved_by != "user":
            raise PermissionError("only the user can install an update")
        if not FROZEN:
            raise RuntimeError("JARVIS is running from source; restart it to use the new code")
        src = self.repo().path / "dist" / "JARVIS"
        if not (src / "JARVIS.exe").exists():
            raise RuntimeError("no built update; press 'Build update' first")
        folder = DATA_DIR / "updates"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "apply_update.ps1"
        path.write_text(self.update_script(os.getpid(), src, ROOT), encoding="utf-8")
        self._audit("user", "install_update", str(src), "ok")
        subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                          "-File", str(path)], creationflags=0x00000008 | 0x00000200 | 0x08000000, close_fds=True)
        return path


def get_engine(services: "Services") -> ImprovementEngine:
    eng = services.extras.get("improvement_engine")
    if eng is None:
        eng = services.extras["improvement_engine"] = ImprovementEngine(services)
    return eng
