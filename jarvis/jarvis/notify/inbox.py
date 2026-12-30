"""Unified inbound/outbound/alert timeline facade."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jarvis.notify.hub import NotificationHub
from jarvis.notify.models import InboxMessage


class UnifiedInbox:
    """Query the hub's single chronological notification timeline.

    Bodies and recipients are redacted by default.  Use ``include_body=True`` and
    ``debug=True`` only for an explicitly authorized operator view.
    """

    def __init__(self, hub: NotificationHub | Path | str | None = None) -> None:
        self._owns_hub = not isinstance(hub, NotificationHub)
        self.hub = hub if isinstance(hub, NotificationHub) else NotificationHub(hub)

    def add(self, event: InboxMessage | None = None, **values: Any) -> int:
        return self.hub.record_inbox(event, **values)

    record = add
    add_message = add

    def inbound(self, channel: str, body: str, **values: Any) -> int:
        return self.hub.record_inbox(
            direction="inbound",
            channel=channel,
            source=values.pop("source", "inbound"),
            status=values.pop("status", "RECEIVED"),
            body=body,
            **values,
        )

    def timeline(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.hub.timeline(**kwargs)

    list = timeline
    list_messages = timeline
    get_timeline = timeline

    def for_group(self, group_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self.hub.timeline(group_id=group_id, **kwargs)

    def close(self) -> None:
        if self._owns_hub:
            self.hub.close()


Inbox = UnifiedInbox


__all__ = ["Inbox", "UnifiedInbox"]
