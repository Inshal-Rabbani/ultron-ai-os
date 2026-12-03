"""Memory domains (V2 module 7): what kind of knowledge a memory is, kept separate for search and deletion."""
from __future__ import annotations

import re

# key -> label shown to the user. Order is the display order.
DOMAINS: dict[str, str] = {
    "preferences": "Personal preferences & facts",
    "objectives": "Long-term objectives",
    "projects": "Project knowledge",
    "skills": "Learned skills",
    "business": "Business knowledge",
    "task_history": "Task history",
    "trading": "Trading research",
    "technical": "Technical documentation",
}

_OBJECTIVE = re.compile(r"\b(my (long[- ]term )?(goal|objective|aim|ambition|dream|target|mission)s?|i (want|plan|hope|aim|intend) "
                        r"to (become|build|grow|reach|launch|start|achieve|earn|learn|get|make|create|have)|by (the end of )?"
                        r"(20\d\d|next year)|mera (goal|sapna|lakshya))\b", re.I)
_TRADING = re.compile(r"\b(trad(e|es|ing|er)|stock|shares?|nifty|sensex|forex|crypto|bitcoin|btc|eth|options?|futures|"
                      r"candlestick|rsi|macd|moving average|backtest\w*|portfolio|broker|stop[- ]loss|equity curve)\b", re.I)
_BUSINESS = re.compile(r"\b(business|customers?|clients?|revenue|profit|margin|pricing|price list|invoice|sales?|"
                       r"marketing|supplier|vendor|startup|brand|product launch|competitors?|market research|"
                       r"income|expenses?|ledger|gst|sponsor\w*|monetiz\w*)\b", re.I)
_TECHNICAL = re.compile(r"\b(python|javascript|typescript|api|sdk|library|framework|function|class|module|docs?|"
                        r"documentation|install|command|config\w*|database|sql|server|endpoint|error|exception|"
                        r"windows|powershell|git|docker|regex|json|csv|http|version \d)\b", re.I)
_PROJECT = re.compile(r"\b(project|repo|repository|codebase|milestone|sprint|deadline|release)\b", re.I)


def infer_domain(kind: str = "fact", content: str = "", tags: str = "") -> str:
    """Best guess at a domain for a memory; the user can change it on the Memory page."""
    kind = (kind or "fact").lower()
    text = f"{content} {tags}"
    if kind in ("skill", "lesson"):
        return "skills"
    if kind == "project":
        return "projects"
    if kind == "objective" or _OBJECTIVE.search(text):
        return "objectives"
    if kind == "preference":
        return "preferences"
    if _TRADING.search(text):
        return "trading"
    if _BUSINESS.search(text):
        return "business"
    if kind == "knowledge" or _TECHNICAL.search(text):
        if _PROJECT.search(text) and kind != "knowledge":
            return "projects"
        return "technical"
    if _PROJECT.search(text):
        return "projects"
    return "preferences"   # a plain fact the user told JARVIS about themself


def label(domain: str) -> str:
    return DOMAINS.get(domain, domain or "unsorted")


def normalise(domain: str | None) -> str | None:
    """Accept a key or a label, case-insensitive; None for unknown/empty."""
    if not domain:
        return None
    d = domain.strip().lower().replace(" ", "_").replace("-", "_")
    if d in DOMAINS:
        return d
    for key, lab in DOMAINS.items():
        if domain.strip().lower() == lab.lower() or d in (key.rstrip("s"), key + "s"):
            return key
    return None
