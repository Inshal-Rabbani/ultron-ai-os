"""Marshals EventBus events (any thread) onto the Qt GUI thread."""
from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from jarvis.core.events import Event, EventBus


class QtBridge(QObject):
    event = Signal(str, dict)  # queued automatically across threads

    def __init__(self, bus: EventBus):
        super().__init__()
        self._unsub = bus.subscribe("*", self._forward)

    def _forward(self, ev: Event) -> None:
        self.event.emit(ev.topic, ev.data)

    def close(self) -> None:
        self._unsub()
