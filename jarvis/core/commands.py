"""Deterministic command layer: fast, offline handling of common requests.

Each command becomes a recorded, verified task (or an immediate answer). Anything not
matched here goes to the LLM agents.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from jarvis.automation.task_engine import Step, Task

if TYPE_CHECKING:
    from jarvis.core.orchestrator import Orchestrator


@dataclass
class CommandResult:
    reply: str | None = None    # immediate answer
    task: Task | None = None    # or a task to run (reply comes when it finishes)


Handler = Callable[["Orchestrator", re.Match], CommandResult]
COMMANDS: list[tuple[re.Pattern, Handler]] = []


def command(pattern: str):
    def deco(fn: Handler) -> Handler:
        COMMANDS.append((re.compile(pattern, re.I), fn))
        return fn
    return deco


def match(orch: "Orchestrator", text: str) -> CommandResult | None:
    t = text.strip().rstrip(".!?")
    t = re.sub(r"^(hey |ok |okay )?(jarvis|ultron|altron)[,\s]*", "", t, flags=re.I).strip()
    t = re.sub(r"^(please |can you |could you |would you )", "", t, flags=re.I).strip()
    # Multi-part requests ("do X, then Y") belong to the AI planner, except emergency commands.
    compound = bool(re.search(r"\b(then|and also|after that|afterwards)\b|[.;]\s+\w", t, re.I))
    for rx, fn in COMMANDS:
        if compound and fn not in (_estop, _cancel):
            continue
        m = rx.fullmatch(t)
        if m:
            return fn(orch, m)
    return None


def _tool_task(title: str, tool: str, args: dict, agent: str = "computer") -> CommandResult:
    return CommandResult(task=Task(title, title, agent, steps=[Step(title, tool, args)]))


@command(r"(emergency stop|stop everything|abort|halt|stop all tasks)")
def _estop(orch, m):
    orch.services.security.emergency_stop("voice/chat")
    n = orch.services.tasks.cancel_all()
    return CommandResult(f"Emergency stop engaged. {n} task(s) cancelled. Press Resume when you're ready.")


@command(r"(cancel|stop) (all )?(the )?(tasks?|that|it)")
def _cancel(orch, m):
    n = orch.services.tasks.cancel_all()
    return CommandResult(f"Cancelling {n} running task(s)." if n else "Nothing is running.")


_YT = r"(?:youtube|you tube|youtub|utube|yutube|yt)"
_PLEASE = r"(?:\s+(?:please|plz|pls|now|for me|jarvis|ultron|na|yaar))*"


@command(r"(?:(?:hey\s+)?(?:ultron|jarvis)\W+)?(?:stop(?: talking| speaking| it)?|shut up|be quiet|quiet|silence|enough|"
         r"bas(?: karo)?|chup(?: karo| ho jao)?)\W*")
def _stop_speaking(orch, m):
    from jarvis.core import events

    orch.services.bus.publish(events.STOP_SPEAKING)
    return CommandResult()


# ---- system controls (2.14): volume, music, brightness, lock, windows; English and Hinglish ----------------------
_VOL = r"(?:volume|vol|sound|awaz|awaaz|aawaz)"


@command(r"(?:set\s+)?(?:the\s+)?" + _VOL + r"\s+(?:to\s+|at\s+)?(?P<n>\d{1,3})\s*(?:%|percent)?" + _PLEASE)
def _volume_set(orch, m):
    return _tool_task(f"Volume {m.group('n')}%", "volume", {"action": "set", "level": int(m.group("n"))})


@command(r"(?:turn\s+)?(?:the\s+)?" + _VOL + r"\s+(?P<dir>up|down|louder|lower|badhao|badha do|kam karo|kam kar do|"
         r"increase|decrease)(?:\s+by\s+(?P<n>\d{1,2}))?" + _PLEASE
         + r"|(?P<dir2>increase|decrease|raise|lower|turn up|turn down)\s+(?:the\s+)?" + _VOL + _PLEASE)
def _volume_step(orch, m):
    d = (m.group("dir") or m.group("dir2")).lower()
    up = d in ("up", "louder", "badhao", "badha do", "increase", "raise", "turn up")
    args = {"action": "up" if up else "down"}
    if m.group("n"):
        args["level"] = int(m.group("n"))
    return _tool_task(f"Volume {args['action']}", "volume", args)


@command(r"(?P<un>un)?mute(?:\s+(?:the\s+)?(?:sound|volume|audio|speakers?|pc|laptop))?" + _PLEASE)
def _mute(orch, m):
    return _tool_task("Unmute" if m.group("un") else "Mute", "volume", {"action": "unmute" if m.group("un") else "mute"})


@command(r"(?P<a>pause|play|resume|stop|next|skip|previous|prev|last)(?:\s+(?:the\s+)?(?:music|song|track|video|"
         r"gaana|gana|playback|it))?" + _PLEASE + r"|(?P<a2>next|previous|agla|pichla)\s+(?:song|track|gaana|gana)"
         + _PLEASE)
def _media(orch, m):
    a = (m.group("a") or m.group("a2")).lower()
    action = {"pause": "play_pause", "play": "play_pause", "resume": "play_pause", "stop": "stop", "next": "next",
              "skip": "next", "agla": "next", "previous": "previous", "prev": "previous", "last": "previous",
              "pichla": "previous"}[a]
    if m.group(0).strip().lower() in ("stop", "play", "resume", "next", "last", "previous", "skip"):
        raise _NoMatch                     # one bare word is too vague (the task? a song?): the AI decides
    return _tool_task(f"Media: {action}", "media_control", {"action": action})


@command(r"(?:set\s+)?(?:the\s+)?(?:screen\s+)?brightness\s+(?:to\s+)?(?P<n>\d{1,3})\s*(?:%|percent)?" + _PLEASE
         + r"|(?:screen\s+)?brightness\s+(?P<dir>up|down|badhao|kam karo|increase|decrease)" + _PLEASE)
def _brightness(orch, m):
    if m.group("n"):
        return _tool_task(f"Brightness {m.group('n')}%", "brightness", {"action": "set", "level": int(m.group("n"))})
    up = m.group("dir").lower() in ("up", "badhao", "increase")
    return _tool_task(f"Brightness {'up' if up else 'down'}", "brightness", {"action": "up" if up else "down"})


@command(r"lock(?:\s+(?:the|my))?\s+(?:computer|pc|laptop|screen|system)" + _PLEASE)
def _lock(orch, m):
    return _tool_task("Lock the computer", "power", {"action": "lock"})


@command(r"cancel(?:\s+the)?\s+(?:shutdown|shut down|restart)" + _PLEASE)
def _cancel_shutdown(orch, m):
    return _tool_task("Cancel the shutdown", "power", {"action": "cancel"})


@command(r"(?:what(?:'s| is) (?:using|eating|taking) (?:my |all (?:my |the )?)?(?:ram|memory|cpu)|"
         r"(?:show |list )?(?:top |running )?(?:processes|apps using (?:ram|memory|cpu))|task manager)" + _PLEASE)
def _processes(orch, m):
    sort = "cpu" if "cpu" in m.group(0).lower() else "memory"
    return _tool_task(f"Top processes by {sort}", "list_processes", {"sort": sort})


@command(r"(?:is (?:the |my )?internet (?:working|on|down)|(?:check |show )?(?:my )?(?:internet|network|wi-?fi)"
         r"(?: status| connection| speed)?|am i (?:online|connected))\??" + _PLEASE)
def _network(orch, m):
    return _tool_task("Network status", "network_status", {})


@command(r"(?:what(?:'s| is) the )?(?:weather|mausam|temperature)(?:\s+(?:like\s+)?(?:today|now|tomorrow))?"
         r"(?:\s+(?:in|at|for)\s+(?P<city>[a-z][a-z .'-]{1,40}?))?(?:\s+(?:today|now|tomorrow))?\??" + _PLEASE
         + r"|will it rain(?:\s+(?:today|tomorrow))?(?:\s+in\s+(?P<city2>[a-z][a-z .'-]{1,40}?))?\??" + _PLEASE)
def _weather(orch, m):
    city = (m.group("city") or m.group("city2") or "").strip()
    return _tool_task(f"Weather {city}".strip(), "weather", {"city": city} if city else {}, agent="assistant")


@command(r"(?:(?:what(?:'s| is) (?:on )?(?:my|the|this) screen)|what am i looking at|look at (?:my|the|this) screen|"
         r"describe (?:my|the|this) screen|screen (?:pe|par|mein) kya hai|ye kya hai|what is this|"
         r"help me with (?:this|that|what'?s on (?:my|the) screen)(?: screen)?)\??" + _PLEASE)
def _look_at_screen(orch, m):
    q = ("Help me with what's on the screen: explain it briefly and tell me the next step."
         if m.group(0).lower().startswith("help") else "")
    return _tool_task("Looking at your screen", "look_at_screen", {"question": q} if q else {}, agent="computer")


@command(r"(?:read|explain|what does|what is) (?:this|the|that|my) (?:error|message|popup|pop-up|dialog|warning)"
         r"(?: box)?(?: say| mean| on (?:the|my) screen)?\??" + _PLEASE)
def _explain_error(orch, m):
    q = ("Read the error/message on the screen word for word, then explain in plain words what it means and how to "
         "fix it.")
    return _tool_task("Reading the message on screen", "look_at_screen", {"question": q}, agent="computer")


@command(r"read (?:my|the|this) screen(?: text)?(?: for me)?|(?:copy|get) (?:the )?text (?:from|on) (?:my|the) screen"
         + _PLEASE)
def _read_screen(orch, m):
    return _tool_task("Reading the text on screen", "read_screen_text", {}, agent="computer")


@command(r"(?:(?:check|read|show) )?(?:my )?(?:e-?mails?|inbox|mails?)(?: check karo| dekho| batao)?|"
         r"(?:check|read|show) (?:my )?gmail|"
         r"(?:do i have|any|are there) (?:new |unread )?(?:e-?mails?|mails?|messages in my inbox)\??|"
         r"(?:check|read) (?:my )?(?:new |unread )(?:e-?mails?|mails?)|unread (?:e-?mails?|mails?)|"
         r"(?:mail|email) (?:check karo|dekho)" + _PLEASE)
def _check_email(orch, m):
    return _tool_task("Checking your email", "list_emails", {"query": "is:unread in:inbox", "max_results": 10},
                      agent="assistant")


@command(r"(?:what(?:'s| is) (?:on )?my (?:calendar|schedule|agenda)|my (?:calendar|schedule|agenda)|"
         r"what (?:meetings|events|appointments) do i have|(?:show|check|open) my (?:calendar|schedule|agenda)|"
         r"(?:aaj|kal) ka schedule|do i have (?:any )?(?:meetings|events|appointments))"
         r"(?: for)?(?:\s+(?P<when>today|tomorrow|this week|aaj|kal))?\??" + _PLEASE)
def _calendar(orch, m):
    said = m.group(0).lower()
    when = (m.group("when") or ("tomorrow" if said.startswith("kal") else "")).lower()
    if when in ("tomorrow", "kal"):
        args = {"start": "tomorrow", "days": 1}
    elif when == "this week":
        args = {"start": "today", "days": 7}
    else:
        args = {}
    return _tool_task("Checking your calendar", "list_events", args, agent="assistant")


@command(r"(?:connect|link|set ?up|reconnect) (?:my )?(?:google|gmail|google calendar|email and calendar|"
         r"gmail and calendar|calendar)(?: account)?" + _PLEASE)
def _connect_google(orch, m):
    return _tool_task("Connecting Gmail and Calendar", "connect_google", {}, agent="assistant")


# ---- 2.20 utilities: maths and unit conversion answer instantly (offline); the rest are quick tool tasks -------------
_NUM_EXPR = r"[\d(][\d\s.,+\-*/x×÷^%()]*(?:\s*(?:of|plus|minus|times|multiplied by|divided by|mod)\s*[\d(][\d\s.,+\-*/x×÷^%()]*)*"


@command(r"(?:what(?:'s| is)\s+|calculate\s+|calc\s+|compute\s+|solve\s+)?(?P<e>(?:square root of\s+)?" + _NUM_EXPR
         + r"|(?:sqrt|factorial|log|sin|cos|tan)\s*\(.{1,60}\))\s*(?:=|kitna hai|kitna hota hai)?")
def _calc(orch, m):
    from jarvis.computer.utilities import calculate, fmt_number

    e = m.group("e").strip()
    if not re.search(r"[+\-*/x×÷^%]|of|plus|minus|times|divided|mod|sqrt|square root|factorial|log|sin|cos|tan", e) \
            or re.fullmatch(r"[\d\s.,]+", e) or re.fullmatch(r"\d{1,4}[/-]\d{1,2}[/-]\d{1,4}", e):
        return None                                     # a bare number isn't a sum: let the AI handle it
    try:
        v = calculate(e)
    except Exception:  # noqa: BLE001 - anything odd goes to the AI
        return None
    return CommandResult(reply=f"{e} = {fmt_number(v)}")


_CUR_WORDS = (r"usd|inr|eur|gbp|jpy|aed|cny|sar|cad|aud|sgd|chf|bdt|pkr|npr|lkr|rub|krw|hkd|thb|myr|idr|zar|"
              r"dollars?|rupees?|rs|euros?|pounds?|yen|dirhams?|yuan|riyals?|[$₹€£¥]")


@command(r"(?:convert\s+|what(?:'s| is)\s+)?(?P<v>[\d.,]+)\s*(?P<a>" + _CUR_WORDS + r")\s+(?:to|in|into|=)\s+(?P<b>"
         + _CUR_WORDS + r")" + _PLEASE)
def _currency(orch, m):
    from jarvis.computer.utilities import currency_code

    try:
        args = {"amount": float(m.group("v").replace(",", "")), "from_currency": currency_code(m.group("a")),
                "to_currency": currency_code(m.group("b"))}
    except ValueError:
        return None
    return _tool_task(f"Convert {m.group('v')} {args['from_currency']} to {args['to_currency']}", "convert_currency",
                      args, agent="assistant")


@command(r"(?:convert\s+|what(?:'s| is)\s+|how many\s+(?P<b2>[a-z°/ ]{1,20}?)\s+(?:is|are|in)\s+)?(?P<v>-?[\d.,]+)\s*"
         r"(?P<a>[a-z°²³/ ]{1,22}?)\s*(?:(?:to|in|into|=)\s+(?P<b>[a-z°²³/ ]{1,22}?))?" + _PLEASE)
def _units(orch, m):
    from jarvis.computer.utilities import convert_units, fmt_number

    b = m.group("b") or m.group("b2")
    if not b:
        return None
    try:
        v = float(m.group("v").replace(",", ""))
        out = convert_units(v, m.group("a"), b)
    except ValueError:
        return None
    return CommandResult(reply=f"{fmt_number(v)} {m.group('a').strip()} = {fmt_number(round(out, 6))} {b.strip()}")


@command(r"(?:what(?:'s| is) the )?(?:current )?time (?:in|at) (?P<p>[a-z][a-z .'/_-]{1,40}?)(?: (?:right )?now)?"
         + _PLEASE + r"|what time is it (?:in|at) (?P<p3>[a-z][a-z .'/_-]{1,40}?)(?: (?:right )?now)?" + _PLEASE
         + r"|(?P<p2>[a-z][a-z .'-]{1,30}?) (?:mein|me) (?:kitne baje hai|time kya hai|kya time hai)")
def _world_time(orch, m):
    place = (m.group("p") or m.group("p2") or m.group("p3")).strip()
    return _tool_task(f"Time in {place}", "world_time", {"place": place}, agent="assistant")


@command(r"(?:define|definition of|meaning of|what(?:'s| is| does) the meaning of|what does (?P<w2>[a-z'-]{2,30}) mean"
         r"|(?P<w3>[a-z'-]{2,30}) (?:ka|ki) (?:matlab|meaning)(?: kya hai)?)\s*(?P<w>[a-z'-]{2,30})?" + _PLEASE)
def _define(orch, m):
    word = m.group("w") or m.group("w2") or m.group("w3")
    if not word:
        return None
    return _tool_task(f"Define {word}", "define_word", {"word": word}, agent="research")


@command(r"(?:(?:what(?:'s| is) the |give me the |tell me the |show me the |read me the |any )?(?:latest |today's |top )?"
         r"(?:news|headlines)(?: today| now| please)?(?: (?:about|on|for) (?P<t>.{2,60}?))?|(?:latest|aaj ki) (?:news|khabar))"
         + _PLEASE)
def _news(orch, m):
    topic = (m.group("t") or "").strip()
    return _tool_task(f"News {topic}".strip(), "news_headlines", {"topic": topic} if topic else {}, agent="research")


@command(r"my (?:city|location|home town|hometown) is (?P<city>[a-z][a-z .'-]{1,40}?)" + _PLEASE)
def _my_city(orch, m):
    city = m.group("city").strip().title()
    orch.services.settings.set("weather.city", city)
    return CommandResult(reply=f"Noted: {city}. Say 'weather' any time.")


@command(r"(?:install|download and install)\s+(?P<app>[\w .+\-]{2,50}?)(?:\s+(?:app|application|program|software))?"
         + _PLEASE)
def _install(orch, m):
    app = m.group("app").strip()
    if re.search(r"\b(and|then|from|it|this|that)\b", app, re.I):
        raise _NoMatch
    return _tool_task(f"Install {app}", "install_app", {"name": app})


@command(r"(?:update|upgrade)\s+(?:all\s+)?(?:my\s+)?(?:apps|programs|software)(?:\s+on\s+my\s+(?:pc|laptop))?"
         + _PLEASE)
def _update_all(orch, m):
    return _tool_task("Update all apps", "update_apps", {"action": "all"})


@command(r"(?:check for|any|list|show)\s+(?:app\s+)?updates" + _PLEASE)
def _list_updates(orch, m):
    return _tool_task("List app updates", "update_apps", {"action": "list"})


@command(r"(?:minimi[sz]e (?:all|everything)(?: windows)?|show (?:the |me the )?desktop)" + _PLEASE)
def _minimize_all(orch, m):
    return _tool_task("Minimise all windows", "window_state", {"action": "minimize_all"})



def _search_task(site: str, q: str) -> CommandResult:
    from urllib.parse import quote_plus

    q = q.strip().strip("\"'")
    url = (f"https://www.youtube.com/results?search_query={quote_plus(q)}" if site == "youtube"
           else f"https://www.google.com/search?q={quote_plus(q)}")
    return _tool_task(f"{'YouTube' if site == 'youtube' else 'Google'} search: {q}", "open_application", {"name": url})


@command(r"(?:(?:open|opne|opn|go to|goto|launch)\s+)?" + _YT + r"\s+(?:and\s+)?(?:search|serch|seach|look up|find|play)"
         r"(?:\s+for)?\s+(?P<q>.{2,150}?)" + _PLEASE)
def _yt_search(orch, m):
    return _search_task("youtube", m.group("q"))


@command(r"(?:search|serch|seach|look up|find|play)\s+(?:for\s+)?(?P<q>.{2,150}?)\s+(?:on|in)\s+" + _YT + _PLEASE
         + r"|search\s+" + _YT + r"\s+for\s+(?P<q2>.{2,150}?)" + _PLEASE)
def _yt_search2(orch, m):
    return _search_task("youtube", m.group("q") or m.group("q2"))


@command(r"(?:search|serch|seach|look up)\s+(?:for\s+)?(?P<q>.{2,150}?)\s+(?:on|in)\s+(?:google|gogle)" + _PLEASE
         + r"|(?:search\s+)?(?:google|gogle)\s+(?:search\s+)?(?:for\s+)?(?P<q2>.{2,150}?)" + _PLEASE)
def _google_search(orch, m):
    q = m.group("q") or m.group("q2")
    if re.fullmatch(r"(?:chrome|drive|docs|sheets|maps|calendar|gemini|meet|photos)", q.strip(), re.I):
        raise _NoMatch                     # "google chrome", "google drive": an app or site, not a search
    return _search_task("google", q)


# Opening apps and websites. Typed and spoken mistakes are expected: misspelled verbs ("opne", "oepn", "lunch"),
# Hinglish ("youtube kholo", "chrome chalao"); names are corrected by the launcher ("chat gbt" -> ChatGPT).
_OPEN_VERB = (r"(?:open|opne|opn|oepn|oen|ope|oprn|opem|oppen|oopen|launch|lauch|lunch|start|strat|run|go to|goto|"
              r"show me|bring up|pull up|kholo|khol do)")


@command(_OPEN_VERB + r"\s+(?:the\s+|my\s+|up\s+)?(?P<app>[\w .+\-/:]{2,60}?)"
         r"(?:\s+(?:app|application|website|site|web ?site|in (?:the |my )?browser))?" + _PLEASE)
def _open(orch, m):
    return _open_app(m.group("app"))


@command(r"(?P<app>[\w .+\-]{2,40}?)\s+(?:kholo|khol do|khol|open karo|open kar do|open kr do|chalao|chala do|"
         r"start karo|start kar do)" + _PLEASE)
def _open_hinglish(orch, m):
    return _open_app(m.group("app"))


def _open_app(app: str) -> CommandResult:
    app = app.strip().strip("\"'")
    if (re.search(r"\b(and|then|to|with|page|file|folder)\b", app, re.I) or not re.search(r"[a-z]", app, re.I)
            or re.fullmatch(r"(?:it|this|that|them|these|those|one|something|anything)", app, re.I)):
        raise _NoMatch                     # multi-part or vague requests go to the AI, which has the context
    return _tool_task(f"Open {app}", "open_application", {"name": app})


@command(r"(take a |take |grab a )?screenshot( please)?")
def _shot(orch, m):
    return _tool_task("Take a screenshot", "take_screenshot", {})


@command(r"(system status|status report|how is (the|my) (system|computer|pc)( doing)?|diagnostics)")
def _status(orch, m):
    return _tool_task("System status", "system_status", {}, "assistant")


@command(r"(test|check) (the |all |my )*(api |ai )?(providers?|connections?|api keys?)")
def _test_providers(orch, m):
    return _tool_task("Test providers", "test_providers", {}, "assistant")


@command(r"(test|check) (the )?(?P<name>anthropic|claude|gemini|openai|groq|ollama|tavily|duckduckgo|elevenlabs|piper)"
         r"( api| provider| connection| key)?")
def _test_provider(orch, m):
    name = {"claude": "anthropic"}.get(m.group("name").lower(), m.group("name").lower())
    return _tool_task(f"Test {name}", "test_providers", {"provider": name}, "assistant")


@command(r"((show |what'?s |what is )?(the |my )?(provider|providers|api) (status|usage|costs?)|api usage|"
         r"which (ai|model|provider) are you using)")
def _provider_status(orch, m):
    return _tool_task("Provider status", "provider_status", {}, "assistant")


@command(r"((give me |show me |show )?(an? |the )?(overview|command center|command centre|sitrep|situation report)"
         r"|status of everything|what'?s (the status|going on) (with|across) everything)")
def _overview(orch, m):
    return _tool_task("Command-center overview", "system_overview", {}, "assistant")


@command(r"((give me |what'?s )?(my |the )?(daily |morning )?briefing|good morning)")
def _brief(orch, m):
    return _tool_task("Daily briefing", "daily_briefing", {}, "assistant")


@command(r"remember( that)? (?P<fact>.{3,500})")
def _remember(orch, m):
    from jarvis.core import events
    from jarvis.memory.domains import label
    from jarvis.security.secrets import SecretInMemory, redact_secrets

    fact = m.group("fact").strip()
    kind = "preference" if re.search(r"\b(i (like|prefer|love|hate|want|don't)|my favou?rite|call me)\b", fact, re.I) else "fact"
    try:   # explicit user instruction, so approved straight away
        mid = orch.services.store.add_memory(fact, kind, source="user", approved=True, source_ref="you (chat/voice)")
    except SecretInMemory as e:
        orch.services.audit.record("user", "memory.refused_secret", e.what, "write", "refused",
                                   {"text": redact_secrets(fact)})
        return CommandResult(f"I won't store that: it looks like a credential ({e.what}). Passwords, keys, tokens "
                             "and card or ID numbers never go into my memory. Keep them in a password manager.")
    orch.services.bus.publish(events.MEMORY_CHANGED)
    orch.services.audit.record("user", "memory.add", mid, decision="approved", detail=fact)
    domain = orch.services.store.get_memory(mid)["domain"]
    return CommandResult(f"Got it. I'll remember that {fact}. (Filed under {label(domain)}.)")


@command(r"(?:forget|delete|remove)\s+(?:the\s+)?memory\s+(?P<id>[0-9a-f]{12})")
def _forget_id(orch, m):
    return _forget_rows(orch, [orch.services.store.get_memory(m.group("id"))])


@command(r"forget(?:\s+(?:that|about|what i said about))?\s+(?P<what>.{3,300})")
def _forget(orch, m):
    """User-controlled deletion by description. Deletes only a clear single match; otherwise lists candidates."""
    from jarvis.core.learning import similar
    from jarvis.memory.semantic import get_index

    what = m.group("what").strip()
    if re.fullmatch(r"(it|that|this|everything|all|all memories|my memories)", what, re.I):
        return CommandResult("Tell me which memory to forget, for example 'forget that I like tea', or delete "
                             "memories (or a whole domain) on the Memory page.")
    hits, _ = get_index(orch.services).search(what, approved_only=False, limit=4, include=("memory",), timeout=10)
    if not hits:
        return CommandResult(f"I couldn't find a memory about '{what}'. The Memory page lists everything I remember.")

    def strength(h) -> float:
        return max(h.similarity, similar(h.text, what) + 0.2)

    best = hits[0]
    second = strength(hits[1]) if len(hits) > 1 else 0.0
    if strength(best) >= 0.72 and strength(best) - second >= 0.08:
        return _forget_rows(orch, [orch.services.store.get_memory(best.id)])
    lines = "\n".join(f"- {h.id}: {h.text[:120]}" for h in hits[:3])
    return CommandResult(f"I'm not sure which one you mean, so I haven't deleted anything:\n{lines}\n"
                         "Say 'forget memory <id>' to delete one.")


def _forget_rows(orch, rows) -> CommandResult:
    from jarvis.core import events

    rows = [r for r in rows if r]
    if not rows:
        return CommandResult("There's no memory with that id.")
    for r in rows:
        orch.services.store.delete_memory(r["id"])
        orch.services.audit.record("user", "memory.delete", r["id"], "destructive", "user command",
                                   {"content": r["content"][:200]})
    orch.services.bus.publish(events.MEMORY_CHANGED)
    return CommandResult("Forgotten: " + "; ".join(f"'{r['content'][:100]}'" for r in rows))


@command(r"remind me (?P<when>in \d+\s*\w+|at [\d:]+\s*(am|pm)?|tomorrow( at)? [\d:]+\s*(am|pm)?) (to |that |about )?(?P<what>.+)")
def _remind(orch, m):
    return _tool_task(f"Reminder: {m.group('what')}", "set_reminder", {"text": m.group("what"), "when": m.group("when")}, "assistant")


@command(r"remind me (to |that |about )?(?P<what>.+?) (?P<when>in \d+\s*\w+|at [\d:]+\s*(am|pm)?|tomorrow( at)? [\d:]+\s*(am|pm)?)")
def _remind2(orch, m):
    return _remind(orch, m)


@command(r"add (a )?(todo|to-do|task)( item)?:? (?P<what>.+)")
def _todo(orch, m):
    return _tool_task(f"Add to-do: {m.group('what')}", "add_todo", {"title": m.group("what")}, "assistant")


@command(r"(list|show|what are) (my )?(todos|to-dos|to do list|todo list)")
def _todos(orch, m):
    return _tool_task("List to-dos", "list_todos", {}, "assistant")


@command(r"(list|show) (the )?(open )?windows")
def _windows(orch, m):
    return _tool_task("List windows", "list_windows", {})


@command(r"(what can you do|help|commands)")
def _help(orch, m):
    return CommandResult(
        "I can work offline on: opening apps ('open notepad'), volume ('volume 50', 'mute'), music ('next song', 'pause the music'), brightness ('brightness 60'), 'lock the computer', 'show desktop', screenshots, reading the screen ('read my screen', 'what's on my screen', 'explain this error'), Gmail and Google Calendar once connected ('connect google', 'check my email', 'what's on my calendar tomorrow'; sending always asks you), instant maths and conversions ('15% of 480', '5 km to miles', '100 usd to inr'), 'time in Tokyo', 'define serendipity', 'news about cricket', system status, an overview of everything ('overview'), 'test providers' and "
        "'provider status' (AI, search and voice services, usage), daily briefing, "
        "reminders ('remind me in 10 minutes to stretch'), to-dos, 'remember that ...', listing windows, "
        "bookkeeping ('spent 500 on ads', 'received 2000 from Asha', 'sold 3 mugs for 900', 'business summary', "
        "'low stock'; the Business page has the dashboard, CSV import, inventory and opportunity estimates), the "
        "insights ('what needs my attention?', 'how are my projects going', 'recommend skills', 'accept/dismiss/snooze "
        "insight <id>', 'quiet hours 23:00 to 06:30', 'turn off notifications'), the "
        "trading lab, which is simulation only ('analyse BTCUSDT', 'backtest sma cross on BTCUSDT', 'compare "
        "strategies on ETHUSDT', 'paper buy $500 of BTCUSDT', 'paper status', 'halt trading'; no real orders), and "
        "'emergency stop'. Larger goals become objectives ('objective: build a script that sorts my Downloads, with tests', 'objectives', 'objective <id>', 'resume/cancel objective <id>'): I plan the steps, run them with the specialist agents in parallel where possible, check each against its tool output, repair failures and report what is and isn't done. With an AI provider connected (Claude API key or a local Ollama model) I can also "
        "write cited research reports ('research …', 'compare A vs B', with optional links or files), learn skills "
        "('learn … from <link>'), check and improve my own code ('self check', 'propose a fix for issue <id>'; "
        "you approve every deployment), write, fix and test code in the sandbox or your project folders, read and make PDFs, Word and Excel files, click things on screen by their text, operate apps and the browser, research markets and "
        "competitors, draft customer replies, plan YouTube content, and coordinate specialist agents.")


class _NoMatch(Exception):
    pass


def safe_match(orch: "Orchestrator", text: str) -> CommandResult | None:
    try:
        return match(orch, text)
    except _NoMatch:
        return None
