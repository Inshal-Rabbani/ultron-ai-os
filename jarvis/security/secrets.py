"""Detect credentials and sensitive identifiers in text, so they never land in ordinary memory.

Spec (V2, module 7/10): do not save passwords, API keys, tokens or private credentials in ordinary memory.
`find_secret` names what was found (never the value). `redact_secrets` replaces only the value.
Errs on the safe side: "my password is in the drawer" is refused too; the user can rephrase.
"""
from __future__ import annotations

import math
import re
from collections import Counter

REDACTED = "[REDACTED]"

# value-shaped tokens of well-known providers
_TOKENS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)")),
    ("Anthropic/OpenAI API key", re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_\-]{20,}")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("Google API key", re.compile(r"\bAQ\.[A-Za-z0-9_\-]{30,}")),
    ("Tavily API key", re.compile(r"\btvly-[A-Za-z0-9_\-]{20,}")),
    ("Groq API key", re.compile(r"\bgsk_[A-Za-z0-9]{30,}")),
    ("ElevenLabs API key", re.compile(r"\bsk_[a-f0-9]{40,}\b")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}")),
    ("Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("Stripe key", re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("JSON web token", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("connection string with password", re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:[^\s@/]{3,}@[^\s]+", re.I)),
]

# "<secret word> is/:/= <value>" in English and romanised Hindi ("mera password abc123 hai")
_LABELLED = re.compile(
    r"\b(?P<label>pass ?words?|passwd|pass ?code|pass ?phrase|pin(?: code| number)?|otp|cvv|cvc|"
    r"api[ _\-]?key|secret(?: key)?|access[ _\-]?token|auth[ _\-]?token|bearer token|token|private key|"
    r"seed phrase|recovery phrase|mnemonic|wallet key|upi pin|login code|verification code)\b"
    r"(?:\s+(?:for|of|to)\s+[\w.@\-]+(?:\s+[\w.@\-]+)?)?"      # "password for gmail"
    r"\s*(?:(?:is|was|hai|h)\b\s*[:=\-]?|[:=]|->)\s*[\"']?(?P<value>[^\s\"',;]{3,})", re.I)
_LABELLED_HI = re.compile(
    r"\b(?P<label>password|pin|otp|api key)\s+(?P<value>[^\s\"',;]{3,})\s+(?:hai|he|h)\b", re.I)

_NOT_A_VALUE = set("""in on at the a an my your his her their our not no stored saved kept same changed safe strong weak
expired required needed wrong correct sent sms emailed shared set reset long short unknown lost forgotten missing ok
okay fine here there below above attached empty blank written secure encrypted hidden private valid invalid
case-sensitive sensitive mandatory optional new old different updated important secret confidential""".split())
_CARD = re.compile(r"\b(?:\d[ \-]?){13,19}\b")
_AADHAAR = re.compile(r"\b[2-9]\d{3}[ \-]?\d{4}[ \-]?\d{4}\b")
_PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_LONG_TOKEN = re.compile(r"[A-Za-z0-9+/_\-=]{32,}")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for d in reversed(digits):
        n = int(d)
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def _entropy(s: str) -> float:
    counts = Counter(s)
    return -sum(c / len(s) * math.log2(c / len(s)) for c in counts.values())


def _random_token(tok: str) -> bool:
    """Mixed-case + digits + high entropy: looks like a generated key, not a word, path or hex hash."""
    if "/" in tok and tok.count("/") > 2:          # a path or URL piece
        return False
    return (any(c.islower() for c in tok) and any(c.isupper() for c in tok) and any(c.isdigit() for c in tok)
            and _entropy(tok) > 4.0)


def _matches(text: str) -> list[tuple[str, int, int]]:
    """(what, start, end) of every secret value found."""
    found: list[tuple[str, int, int]] = []
    for what, rx in _TOKENS:
        found += [(what, m.start(), m.end()) for m in rx.finditer(text)]
    for rx in (_LABELLED, _LABELLED_HI):
        for m in rx.finditer(text):
            value = m.group("value")
            if value.lower().strip(".!?") in _NOT_A_VALUE:
                continue                        # "my password is in the drawer" names no value; allow it
            found.append((m.group("label").lower() + " value", m.start("value"), m.end("value")))
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits) and len(set(digits)) > 1:
            found.append(("payment card number", m.start(), m.end()))
    found += [("Aadhaar number", m.start(), m.end()) for m in _AADHAAR.finditer(text)
              if not any(s <= m.start() < e for _, s, e in found)]
    found += [("PAN number", m.start(), m.end()) for m in _PAN.finditer(text)]
    for m in _LONG_TOKEN.finditer(text):
        if _random_token(m.group(0)) and not any(s <= m.start() < e for _, s, e in found):
            found.append(("key or token", m.start(), m.end()))
    return found


def find_secret(text: str) -> str:
    """'' if clean, else a short description of what was found (never the value itself)."""
    hits = _matches(text or "")
    return ", ".join(sorted({w for w, _, _ in hits}))


def redact_secrets(text: str) -> str:
    """Replace secret values with [REDACTED], keeping the rest of the text."""
    hits = sorted(_matches(text or ""), key=lambda h: h[1])
    if not hits:
        return text
    out, pos = [], 0
    for _, start, end in hits:
        if start < pos:
            continue
        out += [text[pos:start], REDACTED]
        pos = end
    out.append(text[pos:])
    return "".join(out)


class SecretInMemory(ValueError):
    """Raised when something tries to store a credential in ordinary memory."""

    def __init__(self, what: str):
        super().__init__(f"Refused: that looks like a credential ({what}). Passwords, keys, tokens and card or ID "
                         "numbers are never stored in JARVIS's memory.")
        self.what = what
