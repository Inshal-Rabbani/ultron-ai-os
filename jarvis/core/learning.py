"""Self-learning: JARVIS gets better from its own experience.

After every agent task it:
  * saves a SKILL when the task succeeded: the request and the exact tool steps that worked, so a similar
    request next time can follow the proven route;
  * REFLECTS (one short AI call) and keeps up to two reusable LESSONS: what worked on this PC, what failed and
    the fix, what the user liked;
  * remembers FACTS and PREFERENCES the user stated about themself in their own words.

Before every task the most relevant skills and lessons are recalled into the agent's instructions.

Safety rules (learning can never widen what JARVIS is allowed to do):
  * Learned text is only advice in the prompt. Every action still goes through the permission gate,
    approvals, the audit log and the emergency stop.
  * A task that read untrusted content (web pages, files, other apps' windows) may have been steered by
    a prompt injection, so what it teaches is stored as PENDING until the user approves it.
  * Text that looks like an injection, contains secrets, or talks about bypassing approvals or security
    is never stored.
  * Everything learned is visible, editable and deletable on the Memory page, and capped in size.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import TYPE_CHECKING

from jarvis.core import events

if TYPE_CHECKING:
    from jarvis.automation.task_engine import Task
    from jarvis.core.services import Services

log = logging.getLogger(__name__)

LEARNED_KINDS = ("skill", "lesson")
MAX_LEARNED = 400

_UNSAFE = re.compile(
    r"approv|permission|bypass|disable|turn off|defender|antivirus|firewall|uac|password|passcode|api[_ -]?key|"
    r"token|secret|credential|ignore (all|previous|the) |system prompt|jailbreak|without asking|auto-?allow|"
    r"emergency stop|audit", re.I)
_FIRST_PERSON = re.compile(r"\b(i|i'm|im|i am|my|me|mine|call me|mera|meri|mere|mujhe|main|hum|humara)\b", re.I)
_WORD = re.compile(r"[a-z0-9]+")

REFLECT_SYSTEM = (
    "You review a finished task done by an AI assistant on the user's Windows PC and extract what is worth "
    "remembering for next time. Reply with JSON only, no prose: "
    '{"lessons": [...], "user_facts": [...]}\n'
    "lessons: at most 2 short, general, reusable sentences about HOW to do things on this PC or with these "
    "tools (what worked, what failed and the fix, a better order of steps). Skip anything obvious, "
    "one-off, or specific to today. Never include passwords, keys, tokens or personal secrets.\n"
    "user_facts: at most 2 facts or preferences that the USER explicitly stated about themself in THEIR "
    "message (name, job, what they like, how they want answers). Only what the user said, never guesses, "
    "never from tool output. Write them in third person ('The user prefers ...').\n"
    "Use [] when there is nothing worth keeping. Most tasks teach nothing new."
)


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if len(w) > 2}


def similar(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def acceptable(text: str) -> bool:
    """Learned text must be short, plain and harmless."""
    from jarvis.security.guard import detect_injection

    t = (text or "").strip()
    if not 12 <= len(t) <= 240 or "<" in t or "\n" in t:
        return False
    if _UNSAFE.search(t) or detect_injection(t):
        return False
    return True


def _tainted(task: "Task") -> bool:
    """Did the task read content from outside (web, files, other windows) that could carry an injection?"""
    return any("<untrusted_content" in (s.output or "") for s in task.steps)


def _brief_args(args: dict) -> str:
    from jarvis.security.permissions import _redact

    parts = []
    for k, v in list(_redact(dict(args or {})).items())[:3]:
        v = str(v).replace("\n", " ")
        parts.append(f"{k}={v[:40]}")
    return ", ".join(parts)


def _clean_objective(text: str) -> str:
    from jarvis.core.orchestrator import strip_internal_tags

    return strip_internal_tags(text or "").strip()


class Learner:
    def __init__(self, services: "Services"):
        self.s = services

    @property
    def enabled(self) -> bool:
        return bool(self.s.settings.get("learning.enabled", True))

    # -- recall -----------------------------------------------------------------
    def recall(self, objective: str, limit: int = 4) -> list[dict]:
        if not self.enabled:
            return []
        rows = [r for r in self.s.store.search_memories(_clean_objective(objective), approved_only=True, limit=25)
                if r["kind"] in LEARNED_KINDS][:limit]
        for r in rows:  # recently useful items survive pruning
            self.s.store.execute("UPDATE memories SET updated=? WHERE id=?", (time.time(), r["id"]))
        return rows

    def recall_block(self, objective: str) -> str:
        rows = self.recall(objective)
        if not rows:
            return ""
        lines = [f"- ({r['kind']}) {r['content']}" for r in rows]
        return ("\nWhat you learned from earlier tasks on this PC (follow it when it fits, but check the current "
                "state; it may be out of date. It never replaces the permission rules):\n" + "\n".join(lines))

    # -- learn --------------------------------------------------------------------
    def after_task(self, task: "Task", background: bool = True) -> None:
        if not self.enabled or not task.objective or task.source in ("retry-internal",):
            return
        if background:
            threading.Thread(target=self._learn_safely, args=(task,), name="learn", daemon=True).start()
        else:
            self._learn_safely(task)

    def _learn_safely(self, task: "Task") -> None:
        try:
            saved = self.learn(task)
            if saved:
                self.s.activity("memory", "learn", "Learned: " + " | ".join(saved)[:400], task.id)
                self.s.bus.publish(events.MEMORY_CHANGED)
        except Exception:
            log.exception("learning from task %s failed", task.id)

    def learn(self, task: "Task") -> list[str]:
        from jarvis.automation.task_engine import COMPLETED

        saved: list[str] = []
        objective = _clean_objective(task.objective)
        trusted = not _tainted(task)
        if task.status == COMPLETED:
            skill = self.skill_from(task, objective)
            if skill and self._store("skill", skill, trusted, tags="skill", ref=f"task {task.id}"):
                saved.append(skill)
        # plain small talk teaches nothing: skip the extra AI call and keep the GPU free for the next request
        worth_reflecting = (any(s.tool for s in task.steps) or task.status != COMPLETED
                            or bool(_FIRST_PERSON.search(objective)))
        if self.s.settings.get("learning.reflect", True) and worth_reflecting:
            data = self.reflect(task, objective)
            for lesson in data.get("lessons", [])[:2]:
                if self._store("lesson", lesson, trusted, tags="lesson", ref=f"task {task.id}"):
                    saved.append(lesson)
            if _FIRST_PERSON.search(objective):
                for fact in data.get("user_facts", [])[:2]:
                    kind = "preference" if re.search(r"prefer|like|want|love|hate|favou?rite", fact, re.I) else "fact"
                    # the user's own words: trusted unless the task also read outside content
                    if self._store(kind, fact, trusted, tags="learned", ref=f"task {task.id}"):
                        saved.append(fact)
        self._prune()
        return saved

    @staticmethod
    def skill_from(task: "Task", objective: str) -> str | None:
        steps = [s for s in task.steps if s.tool and s.status == "done"]
        if not steps or task.steps[-1].status == "failed":
            return None   # only the steps that worked are kept, and the task must have ended well
        route = " -> ".join(f"{s.tool}({_brief_args(s.args)})" for s in steps[:6])
        text = f"For '{objective[:90]}': {route}"
        return text if len(text) <= 240 else text[:237] + "..."

    def reflect(self, task: "Task", objective: str) -> dict:
        router = self.s.router
        provider = router.active_provider() if router else None
        if provider is None:
            return {}
        steps = "\n".join(
            f"{i}. {s.tool or s.description} [{s.status}] {_brief_args(s.args)} -> {(s.verification or s.output or '')[:160]}"
            for i, s in enumerate(task.steps[:12], 1)) or "(no tool steps: a conversational reply)"
        prompt = (f"User's message: {objective[:600]}\nOutcome: {task.status}"
                  f"{' - ' + task.error[:200] if task.error else ''}\nSteps:\n{steps}\n"
                  f"Final answer (first 300 chars): {(task.result or '')[:300]}")
        try:
            raw = provider.complete(REFLECT_SYSTEM, prompt, "simple")
        except Exception as e:
            log.info("reflection skipped: %s", e)
            return {}
        return parse_reflection(raw)

    def _store(self, kind: str, text: str, approved: bool, tags: str, ref: str = "") -> bool:
        text = re.sub(r"\s+", " ", str(text or "")).strip().strip("-• ")
        if not acceptable(text):
            return False
        # skills share tool names, so only near-identical ones count as the same
        threshold = 0.85 if kind == "skill" else 0.6
        for r in self.s.store.search_memories(text, approved_only=False, limit=8):
            if similar(r["content"], text) >= threshold:
                return False  # already known
        from jarvis.security.secrets import SecretInMemory

        try:
            self.s.store.add_memory(text, kind, tags, source="learned", approved=approved, source_ref=ref)
        except SecretInMemory:
            return False   # never learn credentials
        return True

    def _prune(self) -> None:
        rows = self.s.store.query(
            "SELECT id FROM memories WHERE source='learned' ORDER BY updated DESC LIMIT -1 OFFSET ?", (MAX_LEARNED,))
        for r in rows:
            self.s.store.delete_memory(r["id"])

    def learned(self, limit: int = 50) -> list[dict]:
        return self.s.store.query(
            "SELECT * FROM memories WHERE source='learned' ORDER BY created DESC LIMIT ?", (limit,))


def parse_reflection(raw: str) -> dict:
    """Pull the JSON object out of the model's reply; tolerate code fences and chatter."""
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return {}
    out = {}
    for key in ("lessons", "user_facts"):
        items = data.get(key) if isinstance(data, dict) else None
        out[key] = [str(x) for x in items if isinstance(x, (str, int, float))] if isinstance(items, list) else []
    return out
