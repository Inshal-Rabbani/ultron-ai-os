"""Central orchestrator: receives every user request (chat or voice) and decides how to handle it.

1. Deterministic commands (offline, instant)       -> core/commands.py
2. Otherwise route to a specialist or the orchestrator agent, run as a background task
3. Report the verified outcome back to chat (and voice)
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from typing import TYPE_CHECKING

from jarvis.agents.base import run_agent
from jarvis.agents.registry import AGENTS, route
from jarvis.automation.task_engine import COMPLETED, FAILED, UNVERIFIED, Task
from jarvis.core import commands, events, language
from jarvis.integrations.llm.base import LLMError
from jarvis.integrations.llm.router import estimate_complexity

if TYPE_CHECKING:
    from jarvis.core.services import Services

log = logging.getLogger(__name__)

ALWAYS_COMPLEX = {"engineer", "research", "business", "content", "trading"}


_INTERNAL = re.compile(r"\s*\[(verification: [^\]]*\]|recovery\][^\n]*|Recovery note:[^\]]*\]|Language:[^\]]*\]|Voice:[^\]]*\])", re.I)


VOICE_HINT = ("\n\n[Voice: this was spoken to you and your answer will be read aloud. Answer like a person talking: "
              "one or two short sentences, no lists, tables, markdown, links or emoji, unless the user asks for detail.]")


_FILLER = re.compile(
    r"\s*(?:(?:how|what) (?:can|may) i (?:assist|help) you(?: with)?(?: today)?|"
    r"is there anything else(?: i can (?:help|assist) you with)?|"
    r"(?:let me know|feel free to (?:ask|let me know)) (?:if|whenever) you need (?:any(?:thing| help| assistance))(?: else)?|"
    r"how (?:can|may) i be of (?:service|assistance)(?: today)?)\s*[?.!]*\s*$", re.I)


def strip_internal_tags(text: str) -> str:
    """Models sometimes echo internal tool annotations; keep them out of user-facing replies."""
    return _INTERNAL.sub("", text or "").strip()


def strip_filler(text: str) -> str:
    """Drop a trailing help-desk line ("How can I assist you today?") that small local models add by habit.
    Keeps the reply unchanged if the filler is all there is."""
    cleaned = _FILLER.sub("", text).rstrip()
    return cleaned if re.search(r"\w{2,}", cleaned) else text


class Orchestrator:
    def __init__(self, services: "Services"):
        self.services = services
        self.conversation_id = services.store.new_conversation()
        self._lock = threading.Lock()
        from jarvis.core.learning import Learner

        self.learner = Learner(services)

    # -- output ------------------------------------------------------------
    def reply(self, text: str, agent: str = "jarvis", speak: bool = True) -> None:
        text = strip_filler(strip_internal_tags(text))
        self.services.store.add_message(self.conversation_id, "assistant", text, agent)
        self.services.bus.publish(events.CHAT_MESSAGE, role="assistant", text=text, agent=agent, speak=speak)

    # -- input -------------------------------------------------------------
    def handle(self, text: str, source: str = "chat", image_png: bytes | None = None, extra_context: str = "") -> Task | None:
        text = (text or "").strip()
        if not text:
            return None
        self.services.store.add_message(self.conversation_id, "user", text)
        self.services.bus.publish(events.CHAT_MESSAGE, role="user", text=text, source=source)

        if self.services.security.stopped:
            if text.lower().strip(" .!") in ("resume", "jarvis resume", "reset emergency stop", "clear emergency stop"):
                self.services.security.reset_stop()
                self.reply("Emergency stop cleared. I'm back online.")
            else:
                self.reply("Emergency stop is active. Say 'resume' or press Resume to continue.")
            return None

        handled = self._obey_command(text, source)
        if handled is not False:
            return handled
        handled = self._objective_command(text, source)
        if handled is not False:
            return handled
        handled = self._learning_command(text, source)
        if handled is not False:
            return handled
        handled = self._trading_command(text, source)
        if handled is not False:
            return handled
        handled = self._research_command(text, source)
        if handled is not False:
            return handled
        handled = self._improve_command(text, source)
        if handled is not False:
            return handled
        handled = self._business_command(text, source)
        if handled is not False:
            return handled
        handled = self._proactive_command(text, source)
        if handled is not False:
            return handled

        cmd = commands.safe_match(self, text)
        if cmd is not None:
            if cmd.reply:
                self.reply(cmd.reply)
                return None
            if cmd.task:
                cmd.task.source = source
                return self.services.tasks.submit(cmd.task, on_done=self._report_plan_task)
            return None                       # handled silently (e.g. "stop" cut the voice)

        router = self.services.router
        provider = router.active_provider() if router else None
        if provider is None and router:
            router.refresh()
            provider = router.active_provider()
        if provider is None:
            self.reply("I'm running without an AI model right now, so I can only handle built-in commands "
                       "(say 'help'). Add an Anthropic API key in .env or install an Ollama model to unlock the agents.")
            return None

        spec = AGENTS[route(text)]
        complexity = "complex" if spec.name in ALWAYS_COMPLEX else (
            "simple" if spec.complexity == "simple" else estimate_complexity(text))
        spec = spec if complexity == spec.complexity else type(spec)(**{**spec.__dict__, "complexity": complexity})
        history = [{"role": m["role"], "content": m["content"]}
                   for m in self.services.store.recent_messages(self.conversation_id, 12)[:-1]]
        task = Task(text[:90], text, spec.name, source=source)
        self.services.activity("orchestrator", "route", f"→ {spec.name} agent ({complexity}, {router.describe()})", task.id)

        objective = text + language.reply_hint(text) + (VOICE_HINT if source == "voice" else "") + extra_context

        def runner(handle):
            return self._run_with_failover(spec, objective, handle, history, image_png)

        return self.services.tasks.submit(task, runner, on_done=self._report_agent_task)

    # -- objectives (V2.13) --------------------------------------------------------------------------------
    _O_START = re.compile(r"(?:objective|goal|mission)\s*[:\-]\s*(?P<goal>.{8,2000})"
                          r"|(?:start|run|begin|work on)\s+(?:an?\s+|the\s+|this\s+)?(?:objective|goal)\s*:?\s+"
                          r"(?P<goal2>.{8,2000})", re.I | re.S)
    _O_BUILD = re.compile(r"(?:please\s+)?(?:build|create|set up|setup|develop|design|automate)\s+(?:me\s+)?(?:an?\s+|the\s+|my\s+)?"
                          r"(?P<goal>.{0,160}?\b(?:workflow|pipeline|system|automation)\b.{0,300})", re.I | re.S)
    _O_LIST = re.compile(r"(?:list |show |my |the )*objectives?(?: status| list)?|what objectives? (?:are|is) running",
                         re.I)
    _O_ONE = re.compile(r"(?:show |status of )?objective\s+(?P<id>[0-9a-f]{6})(?:\s*(?:status|progress))?", re.I)
    _O_ANSWER = re.compile(r"objective\s+(?P<id>[0-9a-f]{6})\s*[:\-,]\s*(?P<text>.{1,1500})", re.I | re.S)
    _O_ACT = re.compile(r"(?P<verb>resume|continue|retry|cancel|stop|delete|remove)\s+(?:the\s+)?objective\s+"
                        r"(?P<id>[0-9a-f]{6})", re.I)
    _O_REPEAT = re.compile(r"(?:repeat|re-?run|run)\s+objective\s+(?P<id>[0-9a-f]{6})\s+every\s+"
                           r"(?:(?P<n>\d+)\s*)?(?P<unit>minutes?|mins?|hours?|days?|day|week|weeks)", re.I)

    _OBEY = re.compile(r"(?:turn |switch |set )?(?:obey|full power|god|no limits?|unrestricted)(?: mode)?\s*"
                       r"(?P<on>on|off|enable|disable|activate|deactivate)|(?P<on2>enable|disable|activate|deactivate|"
                       r"start|stop)\s+(?:obey|full power|god|no limits?)(?: mode)?", re.I)

    def _obey_command(self, text: str, source: str):
        """'obey mode on/off' ('full power mode on'): only the user's own typed or spoken words can switch it."""
        t = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?(?:jarvis|ultron)[\s,.!:]+", "", text.strip(), flags=re.I).strip(" .!")
        m = self._OBEY.fullmatch(t)
        if not m:
            return False
        if source not in ("chat", "voice"):
            self.services.audit.record(source, "policy.obey_mode", t[:80], "write", "refused", {"why": "user only"})
            self.reply("Only you can change obey mode.")
            return None
        on = (m.group("on") or m.group("on2")).lower() in ("on", "enable", "activate", "start")
        self.services.security.set_obey(on, source)
        self.reply("Obey mode on. Your commands run without approval prompts, no questions asked. Still blocked: "
                   "spending money, switching off Windows Defender or system protections, and anything a web page "
                   "tries to make me do. Emergency stop still works." if on else
                   "Obey mode off. Risky actions will ask for your approval again.")
        return None

    def _objective_command(self, text: str, source: str):
        """Objectives: start one, list, show, answer, resume, cancel, delete, repeat on a schedule. Starting and
        controlling objectives is the user's (chat or voice) only. Returns None when handled, False otherwise."""
        t = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?jarvis[\s,.!:]+", "", text.strip(), flags=re.I).strip()
        t = re.sub(r"[.!]+$", "", t)
        m_answer, m_act, m_rep = self._O_ANSWER.fullmatch(t), self._O_ACT.fullmatch(t), self._O_REPEAT.fullmatch(t)
        m_start = self._O_START.fullmatch(t)
        m_build = None if (m_start or len(t) < 25) else self._O_BUILD.fullmatch(t)
        m_list, m_one = self._O_LIST.fullmatch(t), self._O_ONE.fullmatch(t)
        if not (m_answer or m_act or m_rep or m_start or m_build or m_list or m_one):
            return False
        from jarvis.objectives import model as M
        from jarvis.objectives.engine import get_objectives

        eng = get_objectives(self.services)
        if (m_answer or m_act or m_rep or m_start or m_build) and source not in ("chat", "voice"):
            self.services.audit.record(source, "objective.command", t[:80], "write", "refused", {"why": "user only"})
            self.reply("Only you can start or control an objective.", "objectives")
            return None
        try:
            if m_list:
                self.reply(eng.list_text(10), "objectives")
            elif m_one:
                obj = eng.get(m_one.group("id"))
                self.reply(eng.text(obj) if obj else f"There's no objective {m_one.group('id')}.", "objectives")
            elif m_answer and not m_act:
                obj = eng.resume(m_answer.group("id"), m_answer.group("text"))
                self.reply(f"Thanks. Objective {obj['id']} continues with your answer.", "objectives")
            elif m_act:
                verb, oid = m_act.group("verb").lower(), m_act.group("id")
                if verb in ("cancel", "stop"):
                    ok = eng.cancel(oid)
                    self.reply(f"Cancelling objective {oid}; finished steps are kept, and you can resume it."
                               if ok else f"Objective {oid} has already finished.", "objectives")
                elif verb in ("delete", "remove"):
                    eng.delete(oid)
                    self.reply(f"Deleted objective {oid} (files it made stay in the workspace).", "objectives")
                else:
                    obj = eng.resume(oid)
                    self.reply(f"Objective {oid} {'is queued' if obj['status'] == M.QUEUED else 'resumed'}; "
                               "steps that already passed are kept.", "objectives")
            elif m_rep:
                oid = m_rep.group("id")
                if not eng.get(oid):
                    self.reply(f"There's no objective {oid}.", "objectives")
                    return None
                n = int(m_rep.group("n") or 1)
                unit = m_rep.group("unit").lower()
                sec = n * (60 if unit.startswith("min") else 3600 if unit.startswith("hour") else
                           604800 if unit.startswith("week") else 86400)
                if sec < 3600:
                    self.reply("Objectives can repeat at most once an hour.", "objectives")
                    return None
                sid = self.services.scheduler.every(sec, "objective_repeat", {"id": oid})
                self.services.audit.record("user", "objective.schedule", oid, detail=f"every {sec} s ({sid})")
                self.reply(f"Objective {oid} will run again every {n} {unit} as a new objective (schedule {sid}; "
                           "say 'list schedules' or 'cancel schedule <id>' to change it).", "objectives")
            else:
                goal = ((m_start.group("goal") or m_start.group("goal2")) if m_start else t).strip()
                obj = eng.start(goal, "user")
                running = [o for o in eng.list(20) if o["status"] == M.RUNNING and o["id"] != obj["id"]]
                self.reply(f"Objective {obj['id']} {'queued behind ' + running[0]['id'] if obj['status'] == M.QUEUED and running else 'started'}: "
                           f"{goal[:160]}\nI'll write a brief with acceptance criteria, plan the steps, run them with "
                           "the specialist agents, check each one against its tool output and report back. Follow it "
                           f"on the Objectives page, or say 'objective {obj['id']}'.", "objectives")
        except ValueError as e:
            self.reply(str(e), "objectives")
        return None

    # -- learning commands ------------------------------------------------------
    def _learning_command(self, text: str, source: str):
        """'learn/study ...' starts the learning engine; 'approve skill X' is the user's approval.
        Returns a Task, None (handled with a reply) or False (not a learning command)."""
        from jarvis.learning.library import SkillLibrary

        t = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?jarvis[\s,.!:]+", "", text.strip(), flags=re.I)
        m = re.match(r"^(?:please\s+|can you\s+|could you\s+)?(?:approve|disable|enable|re-?verify|re-?test)\s+"
                     r"(?:the\s+)?skill\s+(.+?)[.!?]?$", t, re.I)
        if m and source in ("chat", "voice"):   # only the user's own typed or spoken words, never tasks or agents
            verb = re.search(r"approve|disable|enable|re-?verify|re-?test", t, re.I).group(0).lower()
            lib = SkillLibrary(self.services.store)
            s = lib.get(m.group(1)) or next(iter(lib.search(m.group(1), 1, usable_only=False)), None)
            if not s:
                self.reply(f"I don't have a skill called '{m.group(1)}'. The Skills page lists them.")
                return None
            if verb.startswith("re"):
                engine = self.services.extras.get("learning_engine")
                if engine is None:
                    from jarvis.learning.engine import LearningEngine

                    engine = self.services.extras["learning_engine"] = LearningEngine(self.services)
                self.reply(f"Re-running the tests of {s['name']} v{s['current_version']} in the sandbox.", "learning")
                return engine.reverify(s["id"], source)
            if verb == "approve":
                ok, msg = lib.approve(s["id"])
            else:
                lib.set_enabled(s["id"], verb == "enable")
                ok, msg = True, f"Skill {s['name']} {verb}d."
            self.services.audit.record("user", f"skill.{verb}", s["name"], "write", "ok" if ok else "refused", {"msg": msg})
            self.services.bus.publish(events.MEMORY_CHANGED)
            self.reply(msg)
            return None
        m = re.match(r"^(?:please\s+|can you\s+|could you\s+|i want you to\s+)?(learn|study)\b\s*(.*)$", t, re.I | re.S)
        if not m:   # an explicit "learn X" always works; learning.enabled only controls background self-learning
            return False
        if len(m.group(2).strip()) < 3:
            self.reply("Tell me what to learn, ideally with a source, for example: 'learn how to parse CSV files "
                       "from https://docs.python.org/3/library/csv.html' or a YouTube link.")
            return None
        engine = self.services.extras.get("learning_engine")
        if engine is None:
            from jarvis.learning.engine import LearningEngine

            engine = self.services.extras["learning_engine"] = LearningEngine(self.services)
        from jarvis.learning.sources import find_sources

        refs = find_sources(t)
        task = engine.start(t, refs, source=source)
        where = f"{len(refs)} source(s) you gave me" if refs else "sources I'll find on the web"
        self.reply(f"Starting to learn that from {where}. I'll read, analyse, build and test it in the sandbox, then "
                   f"report what I really mastered. Progress is on the Tasks page.", "learning")
        return task

    # -- research reports ----------------------------------------------------------
    _RESEARCH = re.compile(
        r"^(?:please\s+|can you\s+|could you\s+|i want you to\s+)?(?:"
        r"(?:do\s+(?:some\s+|a\s+)?)?research(?:\s+(?:on|about|into))?|"
        r"(?:write|make|prepare|create)\s+(?:me\s+)?a\s+(?:research\s+)?report\s+(?:on|about)|"
        r"(?P<cmp>compare))\s+(?P<q>.+)$", re.I | re.S)

    def _research_command(self, text: str, source: str):
        """'research X', 'write a report on X', 'compare A vs B' start the research engine.
        Returns a Task, None (handled with a reply) or False (not a research command)."""
        t = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?jarvis[\s,.!:]+", "", text.strip(), flags=re.I)
        m = self._RESEARCH.match(t)
        if not m:
            return False
        q = m.group("q").strip().rstrip(".!")
        if m.group("cmp") and not re.search(r"\b(vs\.?|versus|and|with|or|to)\b|,", q, re.I):
            return False                       # "compare these" etc.: leave it to the agents
        if len(q) < 4:
            self.reply("What should I research? For example: 'research the best budget microphones for YouTube', "
                       "optionally with links or file paths to include.")
            return None
        from jarvis.learning.sources import find_sources
        from jarvis.research.engine import get_engine

        refs = find_sources(q)
        web = bool(self.services.settings.get("research.web_search", True))
        if not refs and not web:
            self.reply("Web search is turned off for research (Settings: research.web_search), so I need sources: "
                       "add links, PDFs or file paths to the request.")
            return None
        for r in refs:                         # the question is the words, not the links
            q = q.replace(r, " ")
        q = re.sub(r"\s+(?:using|from|with|in|and)?\s*(?:these|this|the)?\s*(?:sources?|links?|files?)?\s*[:,]?\s*$",
                   "", re.sub(r"\s+", " ", q)).strip(" ,;:") or q
        question = q if not m.group("cmp") else f"Compare {q}"
        task = get_engine(self.services).start(question, refs, source=source)
        where = (f"the {len(refs)} source(s) you gave me" + (" plus a web search" if web else "")) if refs \
            else "a web search"
        self.reply(f"Researching that from {where}. I'll read and compare the sources, check every quote and "
                   "citation, flag anything outdated and write a report. Progress is on the Tasks page.", "research")
        return task

    # -- self-improvement (V2.7) ------------------------------------------------
    _CHECK = re.compile(r"^(?:please\s+|can you\s+)?(?:run\s+(?:a\s+)?|do\s+(?:a\s+)?)?(?P<full>full\s+)?(?:"
                        r"self[- ]?check|health[- ]?check|self[- ]?diagnos\w*|diagnose\s+yourself|check\s+yourself|"
                        r"check\s+your\s+(?:own\s+)?(?:health|code)|improve\s+yourself)(?:\s+(?P<full2>fully|in full))?"
                        r"[.!?]?$", re.I)
    _FIX = re.compile(r"^(?:please\s+)?(?:(?:propose|develop|make|write)\s+(?:a\s+)?(?:fix|change)\s+for|fix)\s+"
                      r"issue\s+(?P<id>[0-9a-f]{6,8})(?:\s*[:,-]\s*(?P<extra>.+))?$", re.I | re.S)
    _IMPROVE = re.compile(r"^(?:please\s+)?improve\s+(?:yourself|your\s+(?:own\s+)?code)\s*(?:[:,-]|to|so\s+that)\s*"
                          r"(?P<req>.{6,})$", re.I | re.S)
    _DECIDE = re.compile(r"^(?:please\s+)?(?P<verb>deploy|approve|reject|roll\s*back|undo)\s+(?:the\s+)?"
                         r"improvement\s+(?P<id>[0-9a-f]{4,8})[.!?]?$", re.I)

    def _improve_command(self, text: str, source: str):
        """Self check, proposals, and the user's deploy/reject/rollback decisions.
        Returns a Task, None (handled with a reply) or False (not a self-improvement command)."""
        t = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?jarvis[\s,.!:]+", "", text.strip(), flags=re.I)
        m_check, m_fix, m_imp, m_dec = (rx.match(t) for rx in (self._CHECK, self._FIX, self._IMPROVE, self._DECIDE))
        if not (m_check or m_fix or m_imp or m_dec):
            return False
        from jarvis.selfimprove.engine import get_engine
        from jarvis.selfimprove.repo import RepoError

        eng = get_engine(self.services)
        try:
            if m_check:
                full = bool(m_check.group("full") or m_check.group("full2"))
                task = eng.start_check(full=full, source=source)
                self.reply("Running a " + ("full self check, including the whole test suite and online dependency "
                                           "checks" if full else "quick self check") + ". Results on the "
                           "Improvements page.", "selfimprove")
                return task
            if m_fix or m_imp:
                task = eng.start_proposal((m_fix.group("extra") or "") if m_fix else m_imp.group("req"),
                                          m_fix.group("id") if m_fix else "", source=source)
                self.reply("Developing that on a separate branch: baseline tests, the change, a policy check and the "
                           "full test suite. Nothing is deployed until you approve it.", "selfimprove")
                return task
            verb = m_dec.group("verb").lower().replace(" ", "")
            if source not in ("chat", "voice"):    # decisions come only from the user's own words
                self.reply("Only you can deploy, reject or roll back an improvement.")
                return None
            pid = m_dec.group("id")
            if verb in ("deploy", "approve"):
                task = eng.start_deploy(pid, approved_by="user", source=source)
                self.reply(f"Deploying improvement {pid}: backup tag, merge, full tests on the merged code (it is "
                           "undone automatically if anything new fails).", "selfimprove")
                return task
            if verb == "reject":
                ok = eng.reject(pid)
                self.reply(f"Improvement {pid} rejected and its branch deleted." if ok
                           else f"Improvement {pid} can't be rejected (unknown, or already deployed).")
                return None
            task = eng.start_rollback(pid, approved_by="user", source=source)
            self.reply(f"Rolling back improvement {pid} (git revert; nothing is deleted from history).", "selfimprove")
            return task
        except (ValueError, PermissionError, RepoError, RuntimeError) as e:
            self.reply(f"Can't do that: {e}")
            return None

    # -- business (V2.8) -------------------------------------------------------
    _AMT = (r"(?P<amt>(?:₹|\$|€|£|rs\.?\s*|inr\s*|usd\s*)?\d[\d,]*(?:\.\d+)?\s*(?:k|lakhs?|lac|crores?|cr)?"
            r"(?:\s*(?:rupees|rs\.?|inr|dollars|bucks|usd|euros?|pounds))?)")
    _WHEN = r"(?:\s+(?P<when>today|yesterday|on\s+[\w/.\- ]{3,20}?))?"
    _SPENT = re.compile(r"^(?:i\s+)?(?:(?:have\s+)?spent|paid|(?:add|log|record)\s+(?:an?\s+)?expense(?:\s+of)?|expense)"
                        r"\s+" + _AMT + r"\s+(?:on|for)\s+(?P<what>.+?)" + _WHEN + r"[.!]?$", re.I)
    _EARNED = re.compile(r"^(?:i\s+)?(?:received|earned|got\s+paid|(?:add|log|record)\s+(?:an?\s+)?income(?:\s+of)?|"
                         r"income(?:\s+of)?)\s+" + _AMT + r"\s+(?P<prep>from|for)\s+(?P<what>.+?)" + _WHEN + r"[.!]?$", re.I)
    _SOLD = re.compile(r"^(?:i\s+|we\s+)?sold\s+(?P<qty>\d+(?:\.\d+)?)\s+(?:x\s+)?(?P<what>.+?)\s+for\s+" + _AMT
                       + r"(?:\s+(?:total|in\s+total))?" + _WHEN + r"[.!]?$", re.I)
    _BIZ_REPORT = re.compile(
        r"^(?:show\s+(?:me\s+)?|give\s+me\s+|what(?:'s| is| are| was| were)\s+(?:my\s+|the\s+)?)?(?:(?:my|the)\s+)?"
        r"(?:(?P<what>business|sales|revenue|profits?|income|expenses?)\s+(?:summary|report|numbers|figures|so\s+far)?"
        r"\s*(?:for\s+|in\s+)?(?P<period>this\s+month|last\s+month|this\s+year|year\s+to\s+date|ytd|"
        r"(?:the\s+)?last\s+12\s+months|all\s+time)?|how\s+is\s+my\s+business\s+doing(?:\s+(?P<period2>this\s+month|"
        r"last\s+month|this\s+year))?)[?.!]?$", re.I)
    _BIZ_MISC = re.compile(r"^(?:show\s+(?:me\s+)?|list\s+|what(?:'s| is)\s+)?(?P<what>low\s+stock|(?:my\s+)?inventory|"
                           r"stock\s+levels|pending\s+transactions|proposed\s+transactions)[?.!]?$", re.I)
    _BIZ_DECIDE = re.compile(r"^(?:please\s+)?(?P<verb>approve|void|cancel)\s+transaction\s+(?P<id>[0-9a-f]{6,12})"
                             r"(?:\s*[:,-]?\s*(?:because\s+)?(?P<reason>.+))?$", re.I)

    def _business_command(self, text: str, source: str):
        """Record income/expenses/sales, business reports, inventory, and the user's approve/void decisions.
        Returns a Task, None (handled with a reply) or False (not a business command)."""
        t = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?jarvis[\s,.!:]+", "", text.strip(), flags=re.I)
        ms = {k: rx.match(t) for k, rx in (("spent", self._SPENT), ("earned", self._EARNED), ("sold", self._SOLD),
                                           ("report", self._BIZ_REPORT), ("misc", self._BIZ_MISC),
                                           ("decide", self._BIZ_DECIDE))}
        if ms["report"] and not re.search(r"\b(my|summary|report|numbers|figures|this|last|year|ytd|time|so far|"
                                          r"doing)\b", t, re.I):
            ms["report"] = None                # "what is revenue?" is a general question, not a report request
        if not any(ms.values()):
            return False
        from jarvis.business.service import ERRORS, get_business

        svc = get_business(self.services)
        user = source in ("chat", "voice")
        try:
            if ms["decide"]:
                if not user:
                    self.reply("Only you can approve or void a transaction.")
                    return None
                m = ms["decide"]
                tid = m.group("id")
                b = svc.ledger.business((svc.ledger.get(tid) or {}).get("business_id"))
                if m.group("verb").lower() == "approve":
                    tx = svc.approve(tid)
                    self.reply(f"Approved {tid}: {svc.ledger.describe(tx, b['currency'])}. It now counts in reports.",
                               "business")
                else:
                    tx = svc.void(tid, (m.group("reason") or "").strip())
                    self.reply(f"Voided {tid}: {svc.ledger.describe(tx, b['currency'])}. It is kept in the history "
                               "but no longer counted.", "business")
                return None
            if ms["report"]:
                m = ms["report"]
                words = (m.group("period") or m.group("period2") or "this month").lower()
                period = ("last_month" if "last month" in words else "ytd" if ("year" in words or "ytd" in words)
                          else "last_12_months" if "12" in words else "all" if "all" in words else "this_month")
                r = svc.report(period, ai=False)
                self.reply(r["text"], "business")
                return None
            if ms["misc"]:
                what = ms["misc"].group("what").lower()
                self.reply(svc.pending_text() if ("pending" in what or "proposed" in what) else svc.inventory_text(),
                           "business")
                return None
            kind = "income" if (ms["earned"] or ms["sold"]) else "expense"
            m = ms["sold"] or ms["earned"] or ms["spent"]
            amount = re.sub(r"\s*(rupees|rs\.?|inr)\s*$", " inr", m.group("amt").strip(), flags=re.I)
            amount = re.sub(r"\s*(dollars|bucks|usd)\s*$", " usd", amount, flags=re.I)
            amount = re.sub(r"\s*euros?\s*$", " eur", re.sub(r"\s*pounds\s*$", " gbp", amount, flags=re.I), flags=re.I)
            what = m.group("what").strip().strip("\"'")
            when = re.sub(r"^on\s+", "", (m.group("when") or "today").strip(), flags=re.I)
            product, qty = None, None
            if ms["sold"]:
                qty = float(m.group("qty"))
                product = svc.ledger.product(what)["name"]
            payer = bool(ms["earned"]) and m.group("prep").lower() == "from"     # "received 500 from Asha"
            tx = svc.record(kind, amount, when, category=("sales" if ms["sold"] else "" if payer else
                                                          what.lower() if len(what.split()) <= 3 else ""),
                            description=(f"{qty:g} x {product}" if ms["sold"] else what),
                            counterparty=what if payer else "",
                            product=product, quantity=qty, actor="user" if user else "agent")
            b = svc.ledger.business(tx["business_id"])
            msg = f"Recorded {tx['id']}: {svc.ledger.describe(tx, b['currency'])}"
            if tx["status"] == "pending":
                msg += " (pending your approval)."
            else:
                msg += f". If that's wrong, say 'void transaction {tx['id']}'."
                dup = svc.ledger.similar(tx["kind"], tx["amount"], dt.date.fromisoformat(tx["date"]), b["id"],
                                         exclude=tx["id"])
                if dup:
                    msg += (f" Note: {dup[0]['id']} ({svc.ledger.describe(dup[0], b['currency'])}) has the same "
                            "amount within 3 days; void one of them if it's a duplicate.")
                if product:
                    p = svc.ledger.product(product, b["id"])
                    if p["track_stock"]:
                        msg += f" {p['name']} stock is now {p['stock']:g}."
            self.reply(msg, "business")
            return None
        except (PermissionError, *ERRORS) as e:
            self.reply(f"Can't do that: {e}", "business")
            return None

    # -- trading lab (V2.9) ------------------------------------------------------
    _SYMBOL = r"(?P<sym>[A-Za-z0-9.\-^=]{2,20})"
    _T_HALT = re.compile(r"^(?:please\s+)?(?:halt|stop|kill|shut\s*down|pause)\s+(?:all\s+)?(?:(?:paper|live|real)\s+)?trading"
                         r"(?:\s+now)?(?:\s*[:,-]?\s*(?:because\s+)?(?P<why>.+))?[.!]?$|^trading\s+kill\s*switch[.!]?$", re.I)
    _T_RESUME = re.compile(r"^(?:please\s+)?(?:resume|restart|unhalt)\s+(?:paper\s+)?trading[.!]?$", re.I)
    _T_STATUS = re.compile(r"^(?:show\s+(?:me\s+)?)?(?:(?:my|the)\s+)?(?:paper\s+(?:trading\s+)?(?:status|account|"
                           r"portfolio|performance|report)|trading\s+(?:status|report|performance)|how\s+is\s+(?:my\s+)?"
                           r"paper\s+(?:trading|account|portfolio)\s+doing)[?.!]?$", re.I)
    _T_BACKTEST = re.compile(r"^(?:please\s+)?backtest\s+(?:the\s+|an?\s+)?(?P<strat>[a-z_\- ]+?)(?:\s+strategy)?\s+"
                             r"(?:on|for)\s+" + _SYMBOL + r"(?:\s+(?P<iv>1m|5m|15m|1h|4h|1d|1w|daily|hourly|weekly))?"
                             r"(?:\s+(?:over|for)\s+(?:the\s+)?(?:last\s+|past\s+)?(?P<n>\d+)\s*(?P<unit>days?|years?|months?))?"
                             r"[.!]?$", re.I)
    _T_COMPARE = re.compile(r"^(?:please\s+)?compare\s+(?:all\s+)?(?:the\s+)?strategies\s+(?:on|for)\s+" + _SYMBOL
                            + r"(?:\s+(?P<iv>1h|4h|1d|1w|daily|hourly|weekly))?[.!]?$", re.I)
    _T_OVERFIT = re.compile(r"^(?:please\s+)?(?:check|test)\s+(?:the\s+)?(?P<strat>[a-z_\- ]+?)(?:\s+strategy)?\s+"
                            r"(?:on|for)\s+" + _SYMBOL + r"\s+for\s+overfitting[.!]?$|^(?:please\s+)?(?:(?:check|test)\s+"
                            r"overfitting|overfitting\s+(?:check|test))\s+(?:of|for|on)\s+(?:the\s+)?(?P<strat2>[a-z_\- ]+?)\s+(?:on|for)\s+"
                            r"(?P<sym2>[A-Za-z0-9.\-^=]{2,20})[.!]?$", re.I)
    _T_ANALYSE = re.compile(r"^(?:please\s+)?(?:analy[sz]e|technical\s+analysis\s+(?:of|for)|indicators\s+(?:of|for)|"
                            r"price\s+of)\s+" + _SYMBOL + r"(?:\s+(?P<iv>1h|4h|1d|1w|daily|hourly|weekly))?[?.!]?$", re.I)
    _T_ORDER = re.compile(r"^(?:please\s+)?paper\s+(?P<side>buy|sell)\s+(?P<amt>[$₹]?\s*[\d.,]+)\s*(?P<cur>usdt|usd|"
                          r"dollars?)?(?:\s+(?:of|worth\s+of))?\s+" + _SYMBOL + r"[.!]?$", re.I)
    _T_ALERT = re.compile(r"^(?:please\s+)?(?:alert|notify|tell)\s+me\s+(?:when|if)\s+" + _SYMBOL + r"\s+(?:goes\s+|is\s+"
                          r"|gets\s+|trades\s+|moves\s+)?(?P<op>above|below|over|under)\s+\$?(?P<px>[\d.,]+)[.!]?$", re.I)
    _IV_WORDS = {"daily": "1d", "hourly": "1h", "weekly": "1w"}

    # -- V2.10 proactive intelligence -----------------------------------------------------------------------
    _P_ACT = re.compile(r"^(?:please\s+)?(?P<verb>accept|do|go ahead with|dismiss|ignore|hide|snooze|postpone)\s+"
                        r"(?:the\s+)?(?:insight|suggestion)\s+(?P<id>[0-9a-f]{6})"
                        r"(?:\s+(?:for\s+)?(?P<n>\d{1,2})\s+(?P<u>days?|weeks?))?[.!]?$", re.I)
    _P_LIST = re.compile(r"^(?:what|anything)\s+(?:else\s+)?(?:needs|requires|wants|should\s+have)\s+my\s+attention"
                         r"(?:\s+today)?[.!?]?$|^(?:show\s+(?:me\s+)?)?(?:my\s+|the\s+)?(?:insights|suggestions)"
                         r"[.!?]?$|^any(?:thing)?\s+(?:suggestions|insights|i\s+should\s+know(?:\s+about)?)[.!?]?$|"
                         r"^what\s+should\s+i\s+(?:know|look\s+at|focus\s+on)(?:\s+today)?[.!?]?$", re.I)
    _P_PROGRESS = re.compile(r"^(?:show\s+(?:me\s+)?)?(?:my\s+|the\s+)?projects?\s+progress[.!?]?$|"
                             r"^how\s+are\s+my\s+projects(?:\s+(?:going|doing))?[.!?]?$|"
                             r"^(?:which|what|any|show\s+(?:me\s+)?)\s*(?:my\s+)?(?:stalled|unfinished)\s+projects?"
                             r"[.!?]?$", re.I)
    _P_SKILLS = re.compile(r"^(?:recommend|suggest)\s+(?:some\s+)?(?:new\s+)?skills?(?:\s+(?:to\s+learn|for\s+you))?"
                           r"[.!?]?$|^what\s+(?:skills?\s+)?should\s+(?:i\s+teach\s+you|you\s+learn)(?:\s+next)?"
                           r"[.!?]?$", re.I)
    _P_NOTIFY = re.compile(r"^(?:turn|switch)\s+(?P<a>on|off)\s+(?:proactive\s+)?(?:notifications|suggestions)"
                           r"[.!]?$|^(?:turn|switch)\s+(?:proactive\s+)?(?:notifications|suggestions)\s+(?P<b>on|off)"
                           r"[.!]?$|^(?P<c>stop|pause|resume|start)\s+proactive\s+(?:notifications|suggestions)[.!]?$|"
                           r"^(?:set\s+)?quiet\s+hours\s+(?:to\s+|from\s+)?(?P<q>\d{1,2}:\d{2})\s*(?:-|to)\s*"
                           r"(?P<q2>\d{1,2}:\d{2})[.!]?$", re.I)

    def _proactive_command(self, text: str, source: str):
        """Insights: list, project progress, skill suggestions, and the user's accept/dismiss/snooze and
        notification settings. Returns a Task, None (handled with a reply) or False (not a proactive command)."""
        t = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?jarvis[\s,.!:]+", "", text.strip(), flags=re.I)
        act, lst, prog = self._P_ACT.match(t), self._P_LIST.match(t), self._P_PROGRESS.match(t)
        skills, notify = self._P_SKILLS.match(t), self._P_NOTIFY.match(t)
        if not (act or lst or prog or skills or notify):
            return False
        from jarvis.proactive import detectors
        from jarvis.proactive.engine import get_proactive, parse_quiet

        eng = get_proactive(self.services)
        user = source in ("chat", "voice")
        try:
            if act:
                if not user:
                    self.services.audit.record(source, "proactive.command", t[:80], "write", "refused",
                                               {"why": "user only"})
                    self.reply("Only you can accept, dismiss or snooze an insight.", "assistant")
                    return None
                verb, ref = act.group("verb").lower(), act.group("id")
                if verb in ("dismiss", "ignore", "hide"):
                    i = eng.dismiss(ref, source)
                    self.reply(f"Dismissed: {i['title']}. I won't bring it up again unless it comes back after "
                               f"being resolved.", "assistant")
                elif verb in ("snooze", "postpone"):
                    days = int(act.group("n") or 3) * (7 if (act.group("u") or "").lower().startswith("week") else 1)
                    i = eng.snooze(ref, days, source)
                    self.reply(f"Snoozed for {days} day(s): {i['title']}.", "assistant")
                else:
                    msg, task = eng.accept(ref, source)
                    if task is None:
                        self.reply(msg, "assistant")
                    return task
                return None
            if notify:
                if not user:
                    self.reply("Only you can change notification settings.", "assistant")
                    return None
                if notify.group("q"):
                    spec = f"{notify.group('q')}-{notify.group('q2')}"
                    if not parse_quiet(spec):
                        self.reply("Use times like 22:00 to 07:00.", "assistant")
                        return None
                    self.services.settings.set("proactive.quiet_hours", spec)
                    self.services.audit.record("user", "settings.change", "proactive.quiet_hours", "write", "ok",
                                               {"value": spec})
                    self.reply(f"Quiet hours set to {spec}: no proactive notifications then; they wait for the next "
                               "briefing.", "assistant")
                    return None
                word = (notify.group("a") or notify.group("b") or notify.group("c")).lower()
                on = word in ("on", "resume", "start")
                self.services.settings.set("proactive.notify", on)
                self.services.audit.record("user", "settings.change", "proactive.notify", "write", "ok", {"value": on})
                self.reply("Proactive notifications are on." if on else
                           "Proactive notifications are off. I'll still collect insights for the briefing and the "
                           "Insights page.", "assistant")
                return None
            if prog:
                self.reply("Project progress:\n" + detectors.progress_text(detectors.project_progress(self.services)),
                           "assistant")
                return None
            if skills:
                picks = detectors.skill_recommendations(self.services, cfg=eng.cfg())
                if not picks:
                    self.reply("Nothing keeps coming up in your recent requests that a skill doesn't already cover. "
                               "Ask me to 'learn …' anything you'd like me to get better at.", "assistant")
                else:
                    self.reply("Skills worth learning, from your requests in the last 30 days:\n" + "\n".join(
                        f"- {p['term']}: {p['mentions']} request(s)" + (f", {p['failed']} failed" if p["failed"] else "")
                        + f" (e.g. {p['examples'][0]})" for p in picks)
                        + "\nSay 'learn <topic>' to start one.", "assistant")
                return None
            eng.scan(notify=False)
            rows = eng.insights.list("open")
            if not rows:
                self.reply("Nothing needs your attention right now.", "assistant")
                return None
            lines = [f"- [{i['id']}] {i['title']}" + (f" ({i['evidence'][:140]})" if i["evidence"] else "")
                     for i in rows[:10]]
            more = f"\n…and {len(rows) - 10} more on the Insights page." if len(rows) > 10 else ""
            self.reply("Here's what I found:\n" + "\n".join(lines) + more
                       + "\nSay 'accept', 'dismiss' or 'snooze insight <id>'.", "assistant")
            return None
        except (ValueError, PermissionError, RuntimeError) as e:
            self.reply(f"Can't do that: {e}", "assistant")
            return None

    _T_LIVE = re.compile(r"\b(?:live|real[- ]money)\s+(?:trading|trades?|orders?|account)\b|\bgo(?:ing)? live\b|"
                         r"\b(?:set|turn|switch)\s+(?:it|this|that|them)\s+(?:up\s+)?(?:on\s+)?live\b|"
                         r"\b(?:with|using|through|on|via|to)\s+(?:my\s+)?(?:real\s+money|broker(?:age)?(?:\s+account)?|"
                         r"exchange account|binance account|zerodha|demat)\b|\bconnect\b.{0,40}\b(?:broker|exchange)\b",
                         re.I)
    _T_BORROW = re.compile(r"\bborrow(?:ed|ing)?\s+(?:money|funds|cash)\b|\bon margin\b|\bmargin trading\b|"
                           r"\bleverage[ds]?\b|\b\d+x\s+(?:long|short)\b", re.I)
    _T_TARGET = re.compile(r"\b\d+(?:\.\d+)?\s*%\s*(?:a|per|each|every)\s+(?:day|week|month)\b|\bguarantee", re.I)
    _T_TRADEWORD = re.compile(r"\b(?:trad\w*|crypto\w*|bitcoin|btc|stock market|equities|shares|broker\w*|"
                              r"futures|forex)\b", re.I)

    def _live_trading_reply(self, t: str) -> str | None:
        """Requests to trade real or borrowed money get a fixed answer instead of depending on the model: live
        execution isn't built (stage F needs the user's explicit authorisation and an approved broker integration)."""
        if not self._T_TRADEWORD.search(t) or re.match(r"(?:what|why|explain|define|is|does|do)\b", t, re.I):
            return None
        live, borrow, target = self._T_LIVE.search(t), self._T_BORROW.search(t), self._T_TARGET.search(t)
        if not (live or borrow):
            return None
        parts = []
        if live:
            parts.append("I can't trade real money: the trading lab is research and paper trading only, with no "
                         "broker connection, so it can't place real orders.")
        if borrow:
            parts.append("I won't plan trading with borrowed money, margin or leverage: losses can exceed what you "
                         "put in.")
        if target:
            parts.append("No strategy reliably makes a fixed percentage a month; promises like that are a warning "
                         "sign.")
        parts.append("What I can do: backtest an idea with fees and slippage, check it for overfitting, and run it "
                     "on a paper account for a few months to see how it really behaves. If you decide to trade for "
                     "real, do it yourself through your own broker, with money you can afford to lose.")
        return " ".join(parts)

    def _trading_command(self, text: str, source: str):
        """Analysis, backtests, comparisons, overfitting checks, paper orders, alerts, status and the kill switch.
        Returns a Task, None (handled with a reply) or False (not a trading command)."""
        t = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?jarvis[\s,.!:]+", "", text.strip(), flags=re.I)
        m = {k: rx.match(t) for k, rx in (("halt", self._T_HALT), ("resume", self._T_RESUME),
                                          ("status", self._T_STATUS), ("backtest", self._T_BACKTEST),
                                          ("compare", self._T_COMPARE), ("overfit", self._T_OVERFIT),
                                          ("analyse", self._T_ANALYSE), ("order", self._T_ORDER),
                                          ("alert", self._T_ALERT))}
        if not m["halt"] and not m["resume"]:
            guard = self._live_trading_reply(t)
            if guard:
                self.reply(guard, "trading")
                return None
        if not any(m.values()):
            return False
        try:
            from jarvis.trading.lab import ERRORS, get_lab

            lab = get_lab(self.services)
        except Exception as e:  # noqa: BLE001  (the lab is optional; JARVIS keeps working without it)
            log.exception("trading lab unavailable")
            self.reply(f"The trading lab isn't available right now: {e}")
            return None
        user = source in ("chat", "voice")
        try:
            if m["halt"]:
                why = ((m["halt"].group("why") or "") if m["halt"].groups() else "").strip() or f"requested ({source})"
                lab.broker.halt_all(why, source="user" if user else "agent")
                self.reply("Trading halted: no paper orders will be placed and all bots are paused. Say 'resume "
                           "trading' when you want to continue.", "trading")
                return None
            if m["resume"]:
                if not user:
                    self.reply("Only you can resume trading.")
                    return None
                lab.broker.resume_all("user")
                self.reply("Trading resumed. Bots stay paused until you start them again on the Trading page.",
                           "trading")
                return None
            if m["alert"]:
                g = m["alert"]
                op = "above" if g.group("op").lower() in ("above", "over") else "below"
                aid = lab.broker.add_alert(g.group("sym"), op, float(g.group("px").replace(",", "")),
                                           source="user" if user else "agent")
                self.reply(f"Alert {aid} set: I'll notify you when {g.group('sym').upper()} is {op} "
                           f"{g.group('px')} (checked every few minutes while I'm running).", "trading")
                return None

            def iv_of(g, default="1d"):
                v = (g.groupdict().get("iv") or default).lower()
                return self._IV_WORDS.get(v, v)
            if m["status"]:
                return self._lab_task("Paper trading report", lambda: lab.broker.performance_text(None), source)
            if m["order"]:
                g = m["order"]
                amt = float(re.sub(r"[^\d.]", "", g.group("amt")))
                by_value = bool(g.group("cur") or re.match(r"\s*[$₹]", g.group("amt")))
                side, sym = g.group("side").lower(), g.group("sym")
                src = "user" if user else "agent"

                def order():
                    o = lab.broker.place(lab.broker.account(None)["id"], sym, side,
                                         None if by_value else amt, amt if by_value else None, src,
                                         f"{source} command: {t}")
                    if o["status"] != "filled":
                        return f"Paper order rejected: {o['reason']}"
                    return (f"Paper {o['side']} filled: {o['qty']:.8g} {o['symbol']} @ {o['price']:,.6g}, fee "
                            f"{o['fee']:,.4f} (simulated, no real money).")
                return self._lab_task(f"Paper {side} {sym.upper()}", order, source)
            if m["analyse"]:
                g = m["analyse"]
                return self._lab_task(f"Market analysis {g.group('sym').upper()}",
                                      lambda: lab.analysis_text(g.group("sym"), iv_of(g)), source)
            if m["compare"]:
                g = m["compare"]
                return self._lab_task(f"Compare strategies on {g.group('sym').upper()}",
                                      lambda: lab.compare_text(lab.compare(g.group("sym"), None, iv_of(g)),
                                                               g.group("sym")), source)
            if m["overfit"]:
                g = m["overfit"]
                strat, sym = g.group("strat") or g.group("strat2"), g.group("sym") or g.group("sym2")
                return self._lab_task(f"Overfitting check {strat} on {sym.upper()}",
                                      lambda: lab.robustness(sym, strat)["text"], source)
            g = m["backtest"]
            days = 730
            if g.group("n"):
                n, unit = int(g.group("n")), g.group("unit").lower()
                days = n * (365 if unit.startswith("year") else 30 if unit.startswith("month") else 1)
            return self._lab_task(f"Backtest {g.group('strat').strip()} on {g.group('sym').upper()}",
                                  lambda: lab.backtest(g.group("sym"), g.group("strat").strip(), None, iv_of(g),
                                                       max(60, min(days, 3650)))["text"], source)
        except (*ERRORS,) as e:
            self.reply(f"Can't do that: {e}", "trading")
            return None

    def _lab_task(self, title: str, fn, source: str) -> Task:
        """Trading-lab work that touches the network runs as a background task with one verified step."""
        from jarvis.trading.lab import ERRORS

        task = Task(title, title, "trading", source=source)

        def runner(h):
            def step():
                try:
                    out = fn()
                    return (not out.startswith(("Paper order rejected", "Can't")), out, out)
                except ERRORS as e:
                    return False, f"Can't do that: {e}", f"Can't do that: {e}"
            return h.step(title, step) or ""
        return self.services.tasks.submit(task, runner, on_done=lambda tk: self.reply(
            tk.result or f"{title} failed: {tk.error}", "trading"))

    # -- recovery ------------------------------------------------------------
    def _run_with_failover(self, spec, text, handle, history, image_png):
        """Run an agent; if its AI provider fails mid-task, continue on the other provider."""
        router = self.services.router
        hard = router.complex_provider() if spec.complexity == "complex" and hasattr(router, "complex_provider") else None
        provider = hard or router.active_provider()           # hard jobs may use the user's stronger model
        try:
            return run_agent(self.services, spec, text, handle, history, image_png=image_png, provider=provider)
        except LLMError as first:
            if hasattr(router, "fallbacks"):     # the user's order; never a paid provider unless they allowed it
                alternatives = router.fallbacks(provider)
            else:
                router.refresh()
                alternatives = [p for name, p in router.providers.items()
                                if p is not provider and router.status().get(name, (False,))[0]]
            if not alternatives:
                raise
            failed, err = provider, first
            for alt in alternatives:      # each switch is announced; the next one is tried if this one fails too
                self.services.activity("orchestrator", "failover",
                                       f"{failed.name} failed ({err}); continuing on {alt.name}", handle.task.id)
                self.services.bus.publish(events.MONITOR_ALERT, level="warning", source="failover",
                                          text=f"AI provider {failed.name} failed; switched to {alt.name} for this task.")
                done = [f"- {s.description}: {s.status}" + (f" ({s.verification})" if s.verification else "")
                        for s in handle.task.steps]
                resumed = text if not done else (
                    f"{text}\n\n[Recovery note: a previous attempt was interrupted by an AI-provider failure. "
                    f"Steps already executed (do not repeat completed ones):\n" + "\n".join(done) + "]")
                try:
                    return run_agent(self.services, spec, resumed, handle, history, image_png=image_png, provider=alt)
                except LLMError as e:
                    failed, err = alt, e
            raise err

    def retry_task(self, task_id: str) -> Task | None:
        """Re-run a failed/interrupted/unverified task's objective as a new task."""
        old = self.services.tasks.tasks.get(task_id)
        if not old or not old.objective:
            return None
        self.services.activity("orchestrator", "retry", f"Retrying task: {old.title}", task_id)
        note = ""
        if old.steps:
            note = ("\n\n[Retry of a previous attempt that ended '" + old.status + "'" +
                    (f": {old.error}" if old.error else "") + ". Check the current state before acting; "
                    "do not redo steps that already succeeded.]")
        return self.handle(old.objective, "retry", extra_context=note)

    # -- completion reports --------------------------------------------------
    def _report_plan_task(self, task: Task) -> None:
        outputs = [s.output for s in task.steps if s.output]
        body = "\n".join(outputs) if outputs else task.result
        self.reply(self._with_status(task, body), task.agent)

    def _report_agent_task(self, task: Task) -> None:
        self._report(task)
        self.learner.after_task(task)   # reflect and remember, in the background

    def _report(self, task: Task) -> None:
        if task.status == FAILED and task.result:
            # the agent finished and explained what went wrong: show its explanation
            self.reply(f"{task.result}\n\n(Note: {task.error})", task.agent)
            return
        if task.status == FAILED and task.error:
            msg = task.error
            if "LLMError" in msg or "API" in msg or "Ollama" in msg:
                msg = f"I couldn't reach the AI model: {msg.split(': ', 1)[-1]}"
            self.reply(f"That didn't work. {msg}", task.agent)
            return
        self.reply(self._with_status(task, self._check_figures(task, task.result)), task.agent)

    def _check_figures(self, task: Task, body: str) -> str:
        """Business answers: flag any number the agent wrote that no tool result, and nothing the user said, contains
        (V2.8: never present made-up financial figures as results)."""
        if task.agent != "business" or not body:
            return body
        try:
            import json

            from jarvis.business.analytics import unsupported_in_reply

            sources = [task.objective or ""] + [s.output for s in task.steps] + [json.dumps(s.args, default=str)
                                                                                for s in task.steps]
            sources += [m["content"] for m in self.services.store.recent_messages(self.conversation_id, 12)
                        if m["role"] == "user"]
            bad = unsupported_in_reply(body, sources)
        except Exception:  # noqa: BLE001
            log.exception("figure check failed")
            return body
        if not bad:
            return body
        return (f"{body}\n\n(Check: {', '.join(bad[:8])} {'is' if len(bad) == 1 else 'are'} not in your records, the "
                "computed estimate or your message, so treat " + ("it" if len(bad) == 1 else "them")
                + " as unverified.)")

    @staticmethod
    def _with_status(task: Task, body: str) -> str:
        body = (body or "").strip()
        if task.status == COMPLETED:
            return body or "Done."
        if task.status == UNVERIFIED:
            return f"{body}\n\n(Note: {task.error or 'not every step could be verified'}.)"
        if task.status == FAILED:
            return f"That failed: {task.error or body}"
        return f"Task {task.status}: {task.error or body}"


__all__ = ["Orchestrator", "LLMError"]
