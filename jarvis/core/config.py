"""Configuration: non-secret settings in config/settings.json, secrets in .env only."""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN:
    # Packaged app: the install folder holds read-only program files; everything the app
    # writes (settings, .env, database, logs, models, workspace) lives in the user's profile.
    ROOT = Path(sys.executable).resolve().parent
    USER_DIR = Path(os.environ.get("JARVIS_HOME") or
                    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "JARVIS")
else:
    ROOT = Path(__file__).resolve().parents[2]
    USER_DIR = Path(os.environ["JARVIS_HOME"]) if os.environ.get("JARVIS_HOME") else ROOT
CONFIG_DIR = USER_DIR / "config"
DATA_DIR = USER_DIR / "data"
LOG_DIR = USER_DIR / "logs"
ENV_FILE = USER_DIR / ".env"
WORKSPACE_DIR = DATA_DIR / "workspace"
SANDBOX_DIR = DATA_DIR / "sandbox"
SCREENSHOT_DIR = DATA_DIR / "screenshots"
MODELS_DIR = DATA_DIR / "models"
SETTINGS_FILE = CONFIG_DIR / "settings.json"

DEFAULTS: dict[str, Any] = {
    "assistant_name": "ULTRON",
    "user_name": "",
    # How JARVIS addresses you in conversation ("sir", "boss", your name...). Empty = your name, else "sir".
    "persona": {"address": "sir"},
    # V2.5 semantic memory search: local embeddings through Ollama (falls back to keyword search)
    "memory": {"semantic": True, "embed_model": "nomic-embed-text"},
    # V2.6 research engine ("research X", "compare A vs B"): see jarvis/research/engine.py.
    # stale_days: pages older than this are flagged as possibly outdated.
    "research": {"max_sources": 6, "stale_days": 730, "chunks_per_source": 2, "web_search": True},
    # V2.7 self-improvement: repo = JARVIS source checkout (auto-detected); auto_check = daily quick self check
    # (read-only). Code changes are only developed when asked, and only deployed with your approval.
    "selfimprove": {"repo": "", "auto_check": True, "check_online": True, "max_repairs": 1},
    "business": {"daily_check": True},
    # V2.9 trading lab: research and PAPER trading only (no broker, no live orders). tick = bots, limits, alerts.
    "trading": {"tick_seconds": 300},
    # V2.10 proactive intelligence: a read-only scan every scan_minutes finds stalled projects, overdue to-dos,
    # failing jobs, operational problems, things awaiting your decision and skills worth learning. Notifications:
    # only insights at min_level or above (info < attention < warning), never in quiet_hours, at most max_per_day,
    # repeated after remind_days if still open, spoken only if speak is on. Suggested actions run only when you
    # accept them. Categories can be switched off one by one.
    "proactive": {"enabled": True, "scan_minutes": 60, "notify": True, "speak": False, "min_level": "attention",
                  "quiet_hours": "22:00-07:00", "max_per_day": 4, "remind_days": 3, "project_stale_days": 7,
                  "skill_min_mentions": 3,
                  "categories": {"projects": True, "todos": True, "workflows": True, "operations": True,
                                 "improvements": True, "skills": True, "memory": True, "business": True,
                                 "trading": True}},
    # Self-learning: skills (steps that worked), lessons (reflection after each task) and facts you state.
    # Learned text is advice only; approvals still apply. See jarvis/core/learning.py.
    "learning": {"enabled": True, "reflect": True,
                 # Learning engine ("learn X from <url>"): see jarvis/learning/engine.py
                 "research_gaps": True, "max_gap_research": 2, "max_chunks": 40, "max_repairs": 2,
                 "build_code": True, "auto_sources": 3},
    "llm": {
        # "auto" picks Anthropic if a key is configured, else Ollama if reachable.
        "provider": "auto",
        "anthropic_model_complex": "claude-opus-5-5",
        "anthropic_model_simple": "claude-haiku-5-5",
        "anthropic_effort": "medium",
        "anthropic_server_fallbacks": True,
        "ollama_host": "http://127.0.0.1:11434",
        # 7-8B q4 models fit the RTX 4060's 8 GB VRAM; must support tool calling.
        "ollama_model": "qwen2.5:7b-instruct",
        "max_tool_iterations": 30,
        "request_timeout_s": 120,
        # V2.12: the first enabled provider with a key is preferred; the others are fallbacks. A provider billed as
        # "paid" (Anthropic, OpenAI) is never a fallback unless allow_paid_fallback is on.
        "order": ["anthropic", "gemini", "openai", "groq", "ollama"],
        "allow_paid_fallback": False,
        "complex_provider": "",    # 2.14: provider for hard jobs (e.g. "openai"); simple ones keep the normal order
        "gemini_model_complex": "gemini-3.5-flash",
        "gemini_model_simple": "gemini-3.5-flash",
        "gemini_model_fallback": "gemini-3.5-flash-lite",
        "gemini_thinking_complex": "medium",
        "gemini_thinking_simple": "low",
        "openai_model_complex": "gpt-5",
        "openai_model_simple": "gpt-5-mini",
        "groq_model_complex": "openai/gpt-oss-120b",
        "groq_model_simple": "openai/gpt-oss-20b",
        # 2.19 responsiveness: send the orchestrator only the tool groups a request needs; background jobs on Gemini
        # use the light model; when Gemini's main model is rate-limited, try a strong backup (Groq) before flash-lite.
        "focused_tools": True,
        "background_light_model": True,
        "prefer_strong_backup": True,
    },
    # V2.12 providers: enabled, optional daily call limit and monthly budget (USD, needs usage.prices) per provider
    "providers": {name: {"enabled": True, "daily_limit": 0, "monthly_budget_usd": 0, "timeout_s": 0}
                  for name in ("anthropic", "gemini", "openai", "groq", "ollama", "tavily", "duckduckgo",
                               "elevenlabs", "piper")},
    # Optional prices for cost estimates: {"gemini/gemini-3.5-flash": [usd_per_1M_input, usd_per_1M_output],
    # "tavily": [usd_per_credit]}. Without a price the cost stays "not tracked"; nothing is guessed.
    "usage": {"prices": {}},
    "search": {"engine": "auto"},
    # V2.13 objectives: one runs at a time; its independent steps run in parallel. Each failed step is diagnosed and
    # re-run up to max_repairs times; a step running longer than item_timeout_min is stopped.
    "objectives": {"parallel": 2, "max_items": 8, "max_repairs": 2, "item_timeout_min": 30, "ask_questions": True},
    "backup": {"enabled": True, "keep": 7},   # daily consistent copies of jarvis.db in backups/db      # auto (Tavily if its key is set and it's enabled, else DuckDuckGo) | tavily | duckduckgo
    "voice": {
        "enabled": True,              # speech in and out
        "always_listen": True,        # wake word on from the start: say "Jarvis" and talk, no button
        "speak_replies": True,        # read every reply aloud (off: only answers to voice requests)
        "conversation": True,         # after answering, listen for a follow-up without the wake word
        "followup_seconds": 6,
        "wake_word": "hey_jarvis",
        "wake_threshold": 0.5,
        "wake_confirm_threshold": 0.002,  # faint hits ("Jarvis, open..." in one breath) confirmed by Whisper
        "stt_model": "auto",  # auto -> small.en on CUDA, base.en on CPU
        "stt_device": "auto",
        "tts_engine": "auto",  # auto -> piper if a voice model exists, else Windows SAPI
        "piper_voice": "en_GB-alan-medium",
        "effect": "ultron",    # 2.14: deeper, metallic local voice ("none" = the plain voice)
        "sapi_voice": "",
        "speech_rate": 0,
        "input_device": None,
        "silence_seconds": 0.9,
        "max_utterance_seconds": 15,
        # Clap twice to bring JARVIS up (mic audio is analysed in memory only, never stored).
        "clap_to_open": True,
        "clap_sensitivity": 0.5,
        "clap_greeting": True,
    },
    "security": {
        "approval_timeout_s": 120,
        # Folders file tools may write to without asking. Reads are allowed anywhere
        # under the user profile; writes elsewhere need approval.
        "write_roots": [str(WORKSPACE_DIR)],
        "emergency_hotkey": "ctrl+alt+shift+x",
        # Memory cap (MB) for commands and code JARVIS runs (Windows Job Object).
        "sandbox_memory_mb": 2048,
    },
    "ui": {"start_minimized": False, "theme_accent": "#2f9bff",
           # Closing the window keeps JARVIS running in the tray (needed for clap-to-open). Quit from the tray.
           "close_to_tray": True,
           "start_page": "command",        # V2.11: command | chat
           "command_refresh_s": 5},
}


def _merge(base: dict, override: dict) -> dict:
    out = deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Settings:
    """Thread-safe settings with dotted-key access, persisted to JSON."""

    def __init__(self, path: Path = SETTINGS_FILE):
        self.path = path
        self._lock = threading.RLock()
        self._data: dict[str, Any] = deepcopy(DEFAULTS)
        self.load()

    def load(self) -> None:
        with self._lock:
            if self.path.exists():
                try:
                    # utf-8-sig: Notepad and PowerShell may save the file with a byte-order mark
                    user = json.loads(self.path.read_text(encoding="utf-8-sig"))
                    self._data = _merge(DEFAULTS, user)
                    if str(self._data.get("assistant_name", "")).upper() == "JARVIS":
                        self._data["assistant_name"] = "ULTRON"     # 2.14: the old default name becomes Ultron
                except (OSError, ValueError) as e:
                    # Keep the user's broken file instead of silently overwriting it on the next save.
                    backup = self.path.with_suffix(".broken.json")
                    try:
                        backup.write_bytes(self.path.read_bytes())
                    except OSError:
                        pass
                    logging.getLogger(__name__).warning("settings.json unreadable (%s); using defaults, copy kept at %s", e, backup)
                    self._data = deepcopy(DEFAULTS)
            else:
                self.save()

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
            tmp.replace(self.path)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            node: Any = self._data
            for part in key.split("."):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return deepcopy(node)

    def set(self, key: str, value: Any, persist: bool = True) -> None:
        with self._lock:
            parts = key.split(".")
            node = self._data
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value
            if persist:
                self.save()

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy(self._data)


def load_secrets() -> None:
    """Load .env into the process environment. Keys never go into settings.json."""
    load_dotenv(ENV_FILE, override=False)


def secret(name: str) -> str | None:
    """An API key: the environment / .env first, then Windows Credential Manager. Never log or display it."""
    from jarvis.security import credentials

    return credentials.get(name)


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, DATA_DIR, LOG_DIR, WORKSPACE_DIR, SANDBOX_DIR, SCREENSHOT_DIR, MODELS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def install_bundled_models() -> list[str]:
    """Packaged app: copy the voice models shipped with the program into the user's (writable)
    models folder on first run. Existing files are never overwritten."""
    import shutil

    bundled = Path(getattr(sys, "_MEIPASS", ROOT)) / "models"
    if not FROZEN or not bundled.is_dir():
        return []
    copied = []
    for src in bundled.rglob("*"):
        if src.is_file():
            dst = MODELS_DIR / src.relative_to(bundled)
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied.append(str(dst))
    return copied
