"""API keys in Windows Credential Manager (encrypted with the user's Windows login), with .env as a fallback.

Lookup order for a key NAME: the process environment (a developer's shell or .env, loaded at start), then the
credential "JARVIS/NAME". Values are only ever handed to the provider code that sends them to that provider: they
are never logged, printed, returned by a tool or stored in settings or memory. Only `has()` and `names()` are
meant for display.

Tests set JARVIS_CREDENTIAL_STORE=off so they never read or write the real store.
"""
from __future__ import annotations

import logging
import os
import re

log = logging.getLogger(__name__)

PREFIX = "JARVIS/"
_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")

# Every value handed out is remembered (in memory only) so the log filter can redact it.
_seen: set[str] = set()


_warned: set[str] = set()


def _warn_once(msg: str) -> None:
    if msg not in _warned:
        _warned.add(msg)
        logging.getLogger(__name__).warning(msg)


def store_enabled() -> bool:
    return os.environ.get("JARVIS_CREDENTIAL_STORE", "on").lower() not in ("off", "0", "false", "no")


def _check(name: str) -> str:
    if not _NAME.match(name or ""):
        raise ValueError("A key name is upper case letters, digits and underscores, e.g. GEMINI_API_KEY")
    return name


def _read_store(name: str) -> str | None:
    if not store_enabled():
        return None
    try:
        import pywintypes
        import win32cred
    except ImportError:
        return None
    try:
        blob = win32cred.CredRead(PREFIX + name, win32cred.CRED_TYPE_GENERIC, 0)["CredentialBlob"]
    except pywintypes.error:
        return None
    except Exception as e:  # noqa: BLE001  a broken store must never stop JARVIS; the key just counts as not set
        _warn_once(f"Windows Credential Manager could not be read ({type(e).__name__}); stored keys are unavailable.")
        return None
    value = blob.decode("utf-16-le") if isinstance(blob, bytes) else str(blob)
    return value.strip() or None


def get(name: str) -> str | None:
    """The key's value, for the provider that needs it. Environment first, then Credential Manager."""
    value = (os.environ.get(_check(name)) or "").strip() or _read_store(name)
    if value:
        _seen.add(value)
    return value


def source(name: str) -> str:
    """Where the key comes from: 'environment', 'credential manager' or '' (not set). Never the value."""
    if (os.environ.get(_check(name)) or "").strip():
        return "environment"
    return "credential manager" if _read_store(name) else ""


def has(name: str) -> bool:
    return bool(source(name))


def set(name: str, value: str) -> None:  # noqa: A001  (module-level API: credentials.set)
    value = (value or "").strip()
    if not value or any(c.isspace() for c in value):
        raise ValueError("The key looks empty or contains spaces")
    if not store_enabled():
        raise RuntimeError("The credential store is turned off (JARVIS_CREDENTIAL_STORE=off)")
    import win32cred

    win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC, "TargetName": PREFIX + _check(name),
                         "UserName": name, "CredentialBlob": value,
                         "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
                         "Comment": "JARVIS API key"}, 0)
    _seen.add(value)


def delete(name: str) -> bool:
    if not store_enabled():
        return False
    import pywintypes
    import win32cred

    try:
        win32cred.CredDelete(PREFIX + _check(name), win32cred.CRED_TYPE_GENERIC, 0)
        return True
    except pywintypes.error:
        return False


def names() -> list[str]:
    """Names of the keys JARVIS holds in Credential Manager (not their values)."""
    if not store_enabled():
        return []
    try:
        import pywintypes
        import win32cred
    except ImportError:
        return []
    try:
        creds = win32cred.CredEnumerate(PREFIX + "*", 0) or []
    except pywintypes.error:
        return []
    except Exception as e:  # noqa: BLE001
        _warn_once(f"Windows Credential Manager could not be listed ({type(e).__name__}).")
        return []
    return sorted(c["TargetName"][len(PREFIX):] for c in creds)


def migrate_env(env_file, wanted: list[str]) -> list[str]:
    """Move the named keys from a .env file into Credential Manager and remove them from the file (the user
    asks for this). Returns the names moved. Lines that aren't those keys are kept as they are."""
    from pathlib import Path

    path = Path(env_file)
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    keep, moved = [], []
    for line in lines:
        m = re.match(r"^\s*([A-Z][A-Z0-9_]+)\s*=\s*(.*?)\s*$", line)
        if m and m.group(1) in wanted and m.group(2).strip("'\""):
            set(m.group(1), m.group(2).strip("'\""))
            os.environ.pop(m.group(1), None)
            moved.append(m.group(1))
            continue
        keep.append(line)
    if moved:
        path.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
    return moved


def known_values() -> set[str]:
    """Values handed out in this process, for the log redaction filter only."""
    return {v for v in _seen if len(v) >= 8}


class RedactFilter(logging.Filter):
    """Removes API keys from every log record: known values, and anything shaped like a provider key."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        clean = redact(msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            text = str(exc)
            if redact(text) != text:     # don't let a traceback carry a key either
                record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
        return True


def redact(text: str) -> str:
    from jarvis.security.secrets import redact_secrets

    for v in known_values():
        if v in text:
            text = text.replace(v, "[REDACTED]")
    return redact_secrets(text)
