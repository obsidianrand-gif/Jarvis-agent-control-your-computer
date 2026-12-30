"""In-process event history and subscriptions for device WebSocket clients."""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime
from typing import Any

from jarvis.core.models import AgentPhase


class EventBroker:
    """A bounded, thread-safe-by-event-loop event stream.

    Producers publish synchronously from the asyncio loop. Each subscriber receives
    an independent queue; a slow client can drop old events but cannot block tools.
    """

    def __init__(self, *, history_limit: int = 1000, queue_limit: int = 1000) -> None:
        self.history_limit = max(1, history_limit)
        self.queue_limit = max(1, queue_limit)
        self._history: list[dict[str, Any]] = []
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._sequence = 0

    def publish(
        self,
        *,
        session_id: str,
        phase: AgentPhase | str,
        event_type: str,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._sequence += 1
        event = {
            "seq": self._sequence,
            "ts": datetime.now(UTC).isoformat(),
            "session_id": session_id,
            "phase": str(phase),
            "type": event_type,
            "data": copy.deepcopy(data or {}),
        }
        self._history.append(event)
        if len(self._history) > self.history_limit:
            del self._history[: len(self._history) - self.history_limit]
        for queue in tuple(self._subscribers):
            while queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass
        return event

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self.queue_limit)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def list_events(
        self, *, session_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        events = self._history
        if session_id is not None:
            events = [event for event in events if event["session_id"] == session_id]
        return copy.deepcopy(events[-max(1, min(limit, self.history_limit)) :])

    @property
    def history(self) -> list[dict[str, Any]]:
        return self.list_events(limit=self.history_limit)

    def clear(self) -> None:
        self._history.clear()
