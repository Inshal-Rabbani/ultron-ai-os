"""Service container wiring all subsystems together (one instance per running app)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jarvis.core import events
from jarvis.core.config import Settings
from jarvis.core.events import EventBus
from jarvis.core.tools import ToolRegistry
from jarvis.memory.store import Store
from jarvis.security.audit import AuditLog
from jarvis.security.permissions import SecurityManager

if TYPE_CHECKING:
    from jarvis.automation.monitor import Monitor
    from jarvis.automation.scheduler import Scheduler
    from jarvis.automation.task_engine import TaskEngine
    from jarvis.integrations.llm.router import ModelRouter

log = logging.getLogger(__name__)


@dataclass
class Services:
    settings: Settings
    bus: EventBus
    store: Store
    audit: AuditLog
    security: SecurityManager
    tools: ToolRegistry
    router: "ModelRouter | None" = None
    tasks: "TaskEngine | None" = None
    scheduler: "Scheduler | None" = None
    monitor: "Monitor | None" = None
    extras: dict[str, Any] = field(default_factory=dict)

    def activity(self, agent: str, kind: str, text: str, task_id: str | None = None) -> None:
        try:
            self.store.log_activity(agent, kind, text, task_id)
        except Exception:
            log.exception("activity log failed")
        self.bus.publish(events.AGENT_ACTIVITY, agent=agent, kind=kind, text=text, task_id=task_id)

    def notify(self, title: str, text: str) -> None:
        self.bus.publish(events.NOTIFICATION, title=title, text=text)
