"""Thread-safe publish/subscribe event bus shared by all subsystems.

The UI subscribes through a Qt bridge (interface/bridge.py) so handlers that touch
widgets always run on the GUI thread.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger(__name__)


@dataclass
class Event:
    topic: str
    data: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)


Handler = Callable[[Event], None]


class EventBus:
    def __init__(self) -> None:
        self._subs: dict[str, list[Handler]] = defaultdict(list)
        self._lock = threading.RLock()

    def subscribe(self, topic: str, handler: Handler) -> Callable[[], None]:
        """Subscribe to a topic ('*' for all). Returns an unsubscribe function."""
        with self._lock:
            self._subs[topic].append(handler)

        def unsubscribe() -> None:
            with self._lock:
                if handler in self._subs[topic]:
                    self._subs[topic].remove(handler)

        return unsubscribe

    def publish(self, topic: str, **data: Any) -> None:
        event = Event(topic, data)
        with self._lock:
            handlers = list(self._subs.get(topic, [])) + list(self._subs.get("*", []))
        for h in handlers:
            try:
                h(event)
            except Exception:  # a broken subscriber must never break the publisher
                log.exception("Event handler failed for %s", topic)


# Topics (kept here so producers and consumers agree on names)
CHAT_MESSAGE = "chat.message"            # role, text, agent
AGENT_ACTIVITY = "agent.activity"        # agent, kind, text
TASK_UPDATED = "task.updated"            # task (dict)
APPROVAL_REQUEST = "security.approval_request"  # request (dict)
APPROVAL_RESOLVED = "security.approval_resolved"  # id, approved
SECURITY_ALERT = "security.alert"        # level, text
EMERGENCY_STOP = "security.emergency_stop"  # active
VOICE_STATE = "voice.state"              # state
VOICE_LEVEL = "voice.level"              # level (0..1)
VOICE_TRANSCRIPT = "voice.transcript"    # text
CLAP_DETECTED = "voice.clap"             # (double clap heard)
SHOW_WINDOW = "ui.show"                  # reason
MEMORY_CHANGED = "memory.changed"
PROVIDER_STATUS = "llm.status"           # provider, model, available, detail
NOTIFICATION = "notify"                  # title, text
MONITOR_ALERT = "monitor.alert"          # level, text, source
INSIGHTS_UPDATED = "proactive.insights"  # found, new, resolved (V2.10 proactive scan finished)
OBJECTIVE_UPDATED = "objective.updated"  # id, status, phase (V2.13 objectives)
STOP_SPEAKING = "voice.stop_speaking"   # the user said or typed "stop": cut the current speech (2.14)
