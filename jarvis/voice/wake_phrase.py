"""Find the wake word ("Jarvis", "Hey Jarvis", ...) in a transcript and split off the command after it.

Whisper spells the name a few ways (Jarvis, Jarvis's, Jervis, Javis), so matching is loose. Used to confirm a
faint wake-word hit and to strip the wake word from "Jarvis, what time is it?" before it goes to the AI.
"""
from __future__ import annotations

import re

_NAME = r"(?:ultron|ultrón|altron|ultran|ultraun|al-?tron|all tron|jarvis|jarviss|jervis|jarvus|javis|jarv[iy]s|j\.a\.r\.v\.i\.s\.?)(?:'s)?"
_WAKE = re.compile(r"\b(?:(?:hey|hi|hello|ok|okay|yo|oi)[\s,.!]+)?" + _NAME + r"\b[\s,.!?:;-]*", re.I)

# Things people say to end a voice conversation; JARVIS just goes back to waiting for its name.
_DISMISS = re.compile(r"^(?:no|nope|nothing|stop|cancel|never ?mind|that'?s (?:all|it)|no,? thanks?(?: you)?|"
                      r"thanks?(?: you)?(?:,? (?:jarvis|sir))?|ok(?:ay)?,? thanks?|bas|kuch nahi|theek hai|shukriya|"
                      r"dhanyavaad)[\s.!]*$", re.I)


_STOP_WORDS = (r"(?:stop(?: it| talking| speaking| now)?|shut up|be quiet|quiet|silence|enough|that'?s enough|"
               r"bas(?: karo| kar| kar do)?|chup(?: karo| kar| ho jao| raho)?|ruko|ruk jao|band karo|wait|hold on)")
_STOP_ALONE = re.compile(r"^\W*(?:(?:hey|ok|okay)\W+)?(?:" + _NAME + r"\W+)?" + _STOP_WORDS + r"\W*$", re.I)
_STOP_NAMED = re.compile(r"\b" + _NAME + r"\W+" + _STOP_WORDS + r"\b", re.I)


def is_stop(text: str, speaking: str = "") -> bool:
    """The user wants the voice to stop: 'stop', 'Ultron stop', 'shut up', 'bas karo'. While JARVIS speaks the
    microphone also hears JARVIS itself, so a stop word that JARVIS is saying right now only counts with the name."""
    text = (text or "").strip()
    if not text:
        return False
    if _STOP_NAMED.search(text):
        return not _STOP_NAMED.search(speaking or "")
    if _STOP_ALONE.match(text):
        said = re.sub(r"\W+", " ", text.lower()).strip()
        return said not in re.sub(r"\W+", " ", (speaking or "").lower())
    return False


def wake_at_start(text: str) -> bool:
    """The name opens the sentence ("Ultron, open YouTube", "hey Ultron"), not just appears in it ("I watched the
    Ultron movie"). Used for speech checked for the name without a wake-word model hit."""
    m = _WAKE.search((text or "").strip())
    return bool(m) and m.start() <= 3


def split_wake(text: str) -> tuple[bool, str]:
    """(wake word present, the rest after it). Without a wake word the rest is the whole text."""
    text = (text or "").strip()
    m = _WAKE.search(text)
    if not m:
        return False, text
    return True, text[m.end():].strip()


def is_dismissal(text: str) -> bool:
    return bool(_DISMISS.match((text or "").strip()))


def is_empty_command(text: str) -> bool:
    return not re.sub(r"[\W_]+", "", text or "")
