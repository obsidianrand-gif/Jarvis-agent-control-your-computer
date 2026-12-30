"""Unified notification API with durable fallback and acknowledgment handling."""

from __future__ import annotations

import asyncio
import inspect
import math
import os
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvis.notify.channels import SUPPORTED_CHANNELS, create_channel, normalize_channel_name
from jarvis.notify.channels.base import BaseChannel
from jarvis.notify.hub import NotificationHub
from jarvis.notify.models import Notification, Priority, normalize_priority


class NotificationService:
    """Coordinate ordered channels, durable outbox delivery, and escalation.

    ``channels`` is an ordered fallback list, not a broadcast list: the first
    channel is attempted immediately (when ``auto_send`` is enabled), and the next
    is queued only after ``escalate_after_sec`` without acknowledgment.
    """

    def __init__(
        self,
        hub: NotificationHub | Path | str | None = None,
        channels: Mapping[str, BaseChannel] | Iterable[Any] | None = None,
        *,
        db_path: Path | str | None = None,
        recipients: Mapping[str, str] | str | None = None,
        templates: Mapping[str, str | None] | None = None,
        default_channels: Sequence[str] | str | None = None,
        auto_send: bool = True,
        send_immediately: bool | None = None,
        debug: bool = False,
        clock: Any = time.time,
        channel_factory: Any = None,
        vault: Any = None,
    ) -> None:
        if send_immediately is not None:
            auto_send = send_immediately
        if hub is None:
            hub = NotificationHub(db_path, debug=debug)
            self._owns_hub = True
        elif isinstance(hub, (str, Path)):
            hub = NotificationHub(hub, debug=debug)
            self._owns_hub = True
        else:
            self._owns_hub = False
        self.hub = hub
        self.debug = debug
        self.clock = clock
        self.auto_send = auto_send
        self.channel_factory = channel_factory
        if vault is None:
            from jarvis.core.vault import default_vault

            vault = default_vault(
                os.getenv(
                    "JARVIS_VAULT_PATH",
                    str(Path.home() / ".local" / "share" / "jarvis" / "vault.age"),
                ),
                os.getenv("JARVIS_VAULT_ENCRYPTION_KEY"),
            )
        self.vault = vault
        self._channels: dict[str, BaseChannel] = {}
        self._recipient_map: dict[str, str] = {}
        if isinstance(recipients, str):
            self._recipient_map = {name: recipients for name in SUPPORTED_CHANNELS}
        else:
            self._recipient_map = {
                normalize_channel_name(str(name), allow_custom=True): str(value)
                for name, value in (recipients or {}).items()
                if value is not None
            }

        self._templates: dict[str, str] = {}
        for name, value in (templates or {}).items():
            if value is not None and not isinstance(value, str):
                raise TypeError("template configuration must be a template name")
            if value:
                self._templates[normalize_channel_name(str(name), allow_custom=True)] = value
        configured_defaults: Sequence[str] | str | None = default_channels
        if isinstance(channels, Mapping):
            for name, channel in channels.items():
                self.register_channel(str(name), channel)
        elif channels is not None:
            items = list(channels)
            if all(isinstance(item, str) for item in items):
                if configured_defaults is None:
                    configured_defaults = items
            else:
                for item in items:
                    if not hasattr(item, "send") or not hasattr(item, "name"):
                        raise TypeError("channel iterables must contain names or channel adapters")
                    self.register_channel(item.name, item)
                if configured_defaults is None:
                    configured_defaults = [item.name for item in items]
        if configured_defaults is None and self._channels:
            configured_defaults = list(self._channels)
        self.default_channels = self._normalize_channels(
            configured_defaults if configured_defaults is not None else ("telegram",)
        )
        self._background_task: asyncio.Task[None] | None = None

    def register_channel(
        self, name: str | BaseChannel, channel: BaseChannel | None = None
    ) -> BaseChannel:
        """Register an adapter, preserving the caller's ordered fallback names."""
        if not isinstance(name, str) and channel is None:
            channel = name
            name = channel.name
        if channel is None:
            raise ValueError("a channel adapter is required")
        normalized = normalize_channel_name(str(name), allow_custom=True)
        if not hasattr(channel, "send"):
            raise TypeError("channel must provide an async send method")
        self._channels[normalized] = channel
        return channel

    def _make_channel(self, name: str) -> BaseChannel:
        if self.channel_factory is not None:
            factory = self.channel_factory
            try:
                signature = inspect.signature(factory)
                parameters = signature.parameters
                kwargs: dict[str, Any] = {}
                if "hub" in parameters:
                    kwargs["hub"] = self.hub
                if "debug" in parameters:
                    kwargs["debug"] = self.debug
                if "vault" in parameters:
                    kwargs["vault"] = self.vault
                channel = factory(name, **kwargs)
            except (TypeError, ValueError):
                channel = factory(name)
            if not hasattr(channel, "send"):
                raise TypeError("channel_factory must return a channel adapter")
            return channel
        return create_channel(name, hub=self.hub, debug=self.debug, vault=self.vault)

    def _get_channel(self, name: str) -> BaseChannel:
        raw_name = str(name).strip().lower()
        if raw_name in self._channels:
            return self._channels[raw_name]
        normalized = normalize_channel_name(raw_name, allow_custom=self.channel_factory is not None)
        if normalized not in self._channels:
            self._channels[normalized] = self._make_channel(normalized)
        return self._channels[normalized]

    def _normalize_channels(
        self, channels: Sequence[str] | str | Iterable[Any] | None
    ) -> list[str]:
        if channels is None:
            channels = ("telegram",)
        if isinstance(channels, str):
            values: list[Any] = [item.strip() for item in channels.split(",") if item.strip()]
        elif isinstance(channels, Mapping):
            values = list(channels)
        elif hasattr(channels, "send"):
            values = [channels]
        elif isinstance(channels, Sequence) and not isinstance(channels, (bytes, bytearray)):
            values = list(channels)
        else:
            values = list(channels)  # type: ignore[arg-type]
        if not values:
            raise ValueError("at least one notification channel is required")
        normalized: list[str] = []
        for value in values:
            if not isinstance(value, (str, bytes)) and hasattr(value, "send"):
                self.register_channel(value.name, value)
                value = value.name
            raw_name = str(value).strip().lower()
            name = (
                raw_name
                if raw_name in self._channels
                else normalize_channel_name(raw_name, allow_custom=self.channel_factory is not None)
            )
            if name not in normalized:
                normalized.append(name)
        return normalized

    def _recipient_for(self, channel: str) -> str:
        configured = self._recipient_map.get(channel)
        if configured:
            return configured
        environment_names = {
            "telegram": ("JARVIS_TELEGRAM_CHAT_ID", "JARVIS_TELEGRAM_RECIPIENT"),
            "whatsapp": ("JARVIS_WHATSAPP_TO", "JARVIS_WHATSAPP_RECIPIENT"),
            "email": ("JARVIS_SMTP_TO",),
            "sms": ("JARVIS_SMS_TO",),
            "ntfy": ("JARVIS_NTFY_TOPIC",),
            "discord": ("JARVIS_DISCORD_WEBHOOK_URL", "JARVIS_DISCORD_WEBHOOK"),
            "fcm": ("JARVIS_FCM_TOKEN", "JARVIS_FCM_DEVICE_TOKEN"),
        }
        for variable in environment_names.get(channel, ()):
            value = os.getenv(variable)
            if value:
                return value
        return "self"

    @staticmethod
    def _idempotency_key(group_id: str, channel: str, index: int) -> str:
        return f"{group_id}:{channel}:{index}"

    def _result(
        self, group: dict[str, Any] | None, *, row_id: int | None = None, duplicate: bool = False
    ) -> dict[str, Any]:
        if group is None:
            return {"status": "NOT_FOUND", "duplicate": duplicate}
        group_id = str(group["id"])
        rows = self.hub.rows_for_group(group_id)
        current_index = int(group["current_channel_index"])
        current_row = next(
            (row for row in rows if int(row["channel_index"]) == current_index),
            rows[-1] if rows else None,
        )
        if row_id is not None:
            requested_row = next((row for row in rows if int(row["id"]) == row_id), None)
            if requested_row is not None and int(requested_row["channel_index"]) == current_index:
                current_row = requested_row
        due = group.get("escalation_due")
        escalate_at = (
            datetime.fromtimestamp(float(due), UTC).isoformat() if due is not None else None
        )
        channels = self.hub._json_load(group["channels"], [])
        return {
            "id": group_id,
            "group_id": group_id,
            "dedupe_key": group.get("dedupe_key"),
            "status": group["status"],
            "duplicate": duplicate,
            "channel": channels[current_index] if current_index < len(channels) else None,
            "channels": channels,
            "channel_index": current_index,
            "outbox_id": int(current_row["id"]) if current_row is not None else row_id,
            "notification_id": int(current_row["id"]) if current_row is not None else row_id,
            "delivery_status": current_row["status"] if current_row is not None else "PENDING",
            "escalation_due": due,
            "escalate_at": escalate_at,
            "deliveries": self.hub.list_status(group_id=group_id),
        }

    def _duplicate_row_result(self, row: dict[str, Any]) -> dict[str, Any]:
        deliveries = [item for item in self.hub.list_status(limit=1000) if item["id"] == row["id"]]
        return {
            "id": str(row["id"]),
            "group_id": row["group_id"],
            "dedupe_key": row["dedupe_key"],
            "status": row["status"],
            "duplicate": True,
            "channel": row["channel"],
            "channels": [row["channel"]],
            "channel_index": int(row["channel_index"] or 0),
            "outbox_id": int(row["id"]),
            "notification_id": int(row["id"]),
            "delivery_status": row["status"],
            "escalation_due": None,
            "escalate_at": None,
            "deliveries": deliveries,
        }

    async def notify(
        self,
        text: str,
        priority: Priority | str | int = Priority.NORMAL,
        channels: Sequence[str] | str | Iterable[Any] | None = None,
        escalate_after_sec: float = 300,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        """Enqueue one durable notification and optionally attempt its first channel.

        The signature intentionally has one unified entry point.  Recipients and
        provider credentials are operator configuration, not message text or model
        supplied values.  A duplicate dedupe key returns the existing group.
        """
        if not isinstance(text, str) or not text.strip():
            raise ValueError("notification text must be non-empty")
        normalized_priority = normalize_priority(priority)
        timeout = float(escalate_after_sec)
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("escalate_after_sec must be a finite non-negative number")
        if dedupe_key is not None:
            dedupe_key = str(dedupe_key).strip()
            if not dedupe_key:
                raise ValueError("dedupe_key cannot be empty")
        if isinstance(channels, Mapping):
            for name, value in channels.items():
                normalized = normalize_channel_name(str(name), allow_custom=True)
                if hasattr(value, "send"):
                    self.register_channel(normalized, value)
                elif value is not None:
                    self._recipient_map[normalized] = str(value)
        names = self._normalize_channels(self.default_channels if channels is None else channels)
        now = float(self.clock())
        if dedupe_key is not None:
            existing = self.hub.get_group(dedupe_key=dedupe_key)
            if existing is not None:
                return self._result(existing, duplicate=True)
            existing_row = self.hub.find_dedupe_row(dedupe_key)
            if existing_row is not None:
                if existing_row["group_id"]:
                    group = self.hub.get_group(group_id=existing_row["group_id"])
                    if group is not None:
                        return self._result(group, duplicate=True)
                return self._duplicate_row_result(existing_row)
        recipients = {name: self._recipient_for(name) for name in names}
        group_id = uuid.uuid4().hex
        group, created = self.hub.create_group(
            group_id=group_id,
            dedupe_key=dedupe_key,
            channels=names,
            recipients=recipients,
            priority=normalized_priority,
            escalate_after_sec=timeout,
            escalation_due=now + timeout,
            now=now,
        )
        if not created:
            return self._result(group, duplicate=True)
        first = names[0]
        notification = Notification(
            channel=first,
            recipient=recipients[first],
            body=text,
            idempotency_key=self._idempotency_key(group_id, first, 0),
            template=self._templates.get(first),
            priority=normalized_priority,
            dedupe_key=dedupe_key,
            group_id=group_id,
            channel_index=0,
        )
        row_id = self.hub.enqueue(notification)
        if self.auto_send:
            await self.hub.drain(self._get_channel(first), now=now, row_ids=[row_id])
        # A zero-second deadline is explicitly an immediate escalation request,
        # even when the caller chose durable-enqueue-only delivery.
        if timeout == 0:
            await self.process_escalations(now=now)
        return self._result(self.hub.get_group(group_id=group_id), row_id=row_id)

    async def process_escalations(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Advance every due, unacknowledged group by one fallback channel."""
        current = float(self.clock()) if now is None else float(now)
        results: list[dict[str, Any]] = []
        for before in self.hub.due_escalations(now=current):
            group_id = str(before["id"])
            previous_index = int(before["current_channel_index"])
            advanced = self.hub.advance_group(group_id, now=current)
            if advanced is None:
                continue
            if advanced["status"] == "EXHAUSTED":
                results.append(self._result(advanced))
                continue
            next_index = int(advanced["current_channel_index"])
            if next_index == previous_index:
                continue
            names = self.hub._json_load(advanced["channels"], [])
            if next_index >= len(names):
                continue
            source_rows = self.hub.rows_for_group(group_id)
            if not source_rows:
                continue
            source = source_rows[0]
            name = names[next_index]
            recipients = self.hub._json_load(advanced["recipients"], {})
            recipient = recipients.get(name) or self._recipient_for(name)
            notification = Notification(
                channel=name,
                recipient=recipient,
                body=source["body"],
                idempotency_key=self._idempotency_key(group_id, name, next_index),
                template=self._templates.get(name),
                priority=advanced["priority"],
                dedupe_key=advanced["dedupe_key"],
                group_id=group_id,
                channel_index=next_index,
            )
            row_id = self.hub.enqueue(notification)
            self.hub.record_inbox(
                direction="alert",
                channel=name,
                source="escalation",
                status="ESCALATED",
                group_id=group_id,
                outbox_id=row_id,
                metadata={
                    "from_channel_index": previous_index,
                    "to_channel_index": next_index,
                },
            )
            if self.auto_send:
                await self.hub.drain(self._get_channel(name), now=current, row_ids=[row_id])
            results.append(self._result(self.hub.get_group(group_id=group_id), row_id=row_id))
        return results

    escalate_due = process_escalations

    def acknowledge(
        self, group_id: str | None = None, dedupe_key: str | None = None
    ) -> dict[str, Any] | None:
        """Acknowledge a group and cancel all future fallback escalations."""
        return self.hub.acknowledge_group(group_id=group_id, dedupe_key=dedupe_key)

    ack = acknowledge

    async def acknowledge_async(
        self, group_id: str | None = None, dedupe_key: str | None = None
    ) -> dict[str, Any] | None:
        return self.acknowledge(group_id=group_id, dedupe_key=dedupe_key)

    def receive_inbound(
        self,
        channel: str,
        body: str,
        *,
        recipient: str | None = None,
        group_id: str | None = None,
        dedupe_key: str | None = None,
        source: str = "inbound",
        metadata: dict[str, Any] | None = None,
        acknowledge: bool = True,
    ) -> dict[str, Any]:
        """Add an inbound message to the timeline and optionally acknowledge its group."""
        raw_channel = str(channel).strip().lower()
        normalized = (
            raw_channel if raw_channel in self._channels else normalize_channel_name(raw_channel)
        )
        if group_id is None:
            group_id = self.hub.acknowledgment_group(normalized, recipient, dedupe_key=dedupe_key)
        row_id = self.hub.record_inbox(
            direction="inbound",
            channel=normalized,
            source=source,
            status="RECEIVED",
            group_id=group_id,
            recipient=recipient,
            body=body,
            metadata=metadata or {},
        )
        if acknowledge and group_id:
            self.hub.acknowledge_group(group_id=group_id)
        events = self.hub.timeline(limit=1, debug=True, include_body=True)
        event = next((item for item in events if item["id"] == row_id), {"id": row_id})
        return event

    async def receive(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Async compatibility wrapper for inbound event integrations."""
        return self.receive_inbound(*args, **kwargs)

    async def run_once(self, *, now: float | None = None) -> dict[str, int]:
        """Run one durable worker pass over due rows and escalation deadlines."""
        current = float(self.clock()) if now is None else float(now)
        delivered = failed = 0
        # Include configured adapters and any channel with persisted work.  This
        # allows a restarted process to drain rows without first calling notify().
        names = set(self._channels).union(SUPPORTED_CHANNELS)
        for name in sorted(names):
            channel = self._get_channel(name)
            sent, errors = await self.hub.drain(channel, now=current)
            delivered += sent
            failed += errors
        escalations = await self.process_escalations(now=current)
        return {
            "delivered": delivered,
            "failed": failed,
            "escalations": len(escalations),
        }

    drain = run_once

    async def start_background(self, interval: float = 1.0) -> asyncio.Task[None]:
        """Start a cancellable worker; durable rows remain usable without it."""
        if self._background_task is not None and not self._background_task.done():
            return self._background_task
        if interval <= 0:
            raise ValueError("worker interval must be positive")

        async def worker() -> None:
            while True:
                await self.run_once()
                await asyncio.sleep(interval)

        self._background_task = asyncio.create_task(worker())
        return self._background_task

    start = start_background

    async def stop_background(self) -> None:
        if self._background_task is not None:
            self._background_task.cancel()
            try:
                await self._background_task
            except asyncio.CancelledError:
                pass
            self._background_task = None

    def close(self) -> None:
        if self._background_task is not None:
            self._background_task.cancel()
            self._background_task = None
        if self._owns_hub:
            self.hub.close()


UnifiedNotificationService = NotificationService
NotificationManager = NotificationService

_default_service: NotificationService | None = None


def get_default_service() -> NotificationService:
    global _default_service
    if _default_service is None:
        auto_send = os.getenv("JARVIS_NOTIFY_AUTO_SEND", "1").lower() not in {"0", "false", "no"}
        _default_service = NotificationService(auto_send=auto_send)
    return _default_service


def configure_default_service(service: NotificationService | None) -> None:
    global _default_service
    _default_service = service


async def notify(
    text: str,
    priority: Priority | str | int = Priority.NORMAL,
    channels: Sequence[str] | str | Iterable[Any] | None = None,
    escalate_after_sec: float = 300,
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    """Module-level convenience wrapper around the unified service."""
    return await get_default_service().notify(
        text,
        priority,
        channels,
        escalate_after_sec,
        dedupe_key,
    )


def acknowledge(
    group_id: str | None = None, dedupe_key: str | None = None
) -> dict[str, Any] | None:
    """Module-level acknowledgment helper using the configured default service."""
    return get_default_service().acknowledge(group_id=group_id, dedupe_key=dedupe_key)


def receive_inbound(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Module-level inbound timeline helper using the default service."""
    return get_default_service().receive_inbound(*args, **kwargs)


__all__ = [
    "NotificationManager",
    "NotificationService",
    "UnifiedNotificationService",
    "configure_default_service",
    "get_default_service",
    "notify",
    "acknowledge",
    "receive_inbound",
]
