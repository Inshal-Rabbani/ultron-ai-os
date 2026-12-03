"""Detect which language/script the user wrote in, so small local models get an explicit instruction.

Large models match the user's language unprompted; 7B local models often slip (answering Roman-script
Hinglish in Devanagari, or in English). A one-line hint appended to the request fixes most of that.
"""
from __future__ import annotations

import re

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_ARABIC = re.compile(r"[؀-ۿ]")

# Common Hindi/Urdu words as typed in English letters. Short, unambiguous ones only.
_HINGLISH = {
    "kaise", "kaisa", "kaisi", "kya", "kyu", "kyun", "kyon", "hai", "hain", "ho", "hoon", "hu", "haal", "kar", "karo",
    "karna", "rahe", "raha", "rahi", "aap", "tum", "tu", "mera", "meri", "mujhe", "bhai", "nahi", "nahin", "haan",
    "batao", "bataiye", "accha", "acha", "theek", "thik", "kab", "kahan", "kaun", "kitna", "kitne", "abhi", "aaj",
    "kal", "chalo", "khol", "kholo", "band", "bolo", "suno", "yaar", "matlab", "samjha", "dekho", "mein", "hum",
    "humko", "tumhara", "aapka", "kuch", "sab", "bahut", "zara", "jaldi", "shukriya", "dhanyavad", "namaste",
}


def detect(text: str) -> str:
    """Return 'devanagari', 'urdu', 'hinglish' or 'english'."""
    if _DEVANAGARI.search(text or ""):
        return "devanagari"
    if _ARABIC.search(text or ""):
        return "urdu"
    words = re.findall(r"[a-z]+", (text or "").lower())
    if words:
        hits = sum(w in _HINGLISH for w in words)
        if hits >= 2 or (hits == 1 and len(words) <= 3):
            return "hinglish"
    return "english"


HINTS = {
    "devanagari": "Reply in Hindi written in Devanagari script.",
    "urdu": "Reply in Urdu written in Urdu (Arabic) script.",
    "hinglish": "Reply in Hinglish written ONLY in English/Roman letters (like 'Main theek hoon'), never in Devanagari.",
}


def reply_hint(text: str) -> str:
    """Instruction to append to the request, or '' for English."""
    lang = HINTS.get(detect(text))
    return f"\n\n[Language: {lang}]" if lang else ""
