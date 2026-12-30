"""Value objects for notifications, delivery state, and the unified inbox.

The outbox stores message bodies so an offline host can retry after restarting.  Public
inbox/status serializations redact those bodies unless the operator explicitly enables
both debug mode and body inclusion.  Credentials are never part of these objects.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class Priority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    # MEDIUM is a compatibility alias for callers that use policy-style names.
    MEDIUM = "normal"
    HIGH = "high"
    URGENT = "urgent"


NotificationPriority = Priority


class DeliveryStatus(StrEnum):
    PENDING = "PENDING"
    SENT = "SENT"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    ESCALATED = "ESCALATED"
    EXHAUSTED = "EXHAUSTED"
    CANCELLED = "CANCELLED"


_PRIORITY_ALIASES = {
    "default": "normal",
    "medium": "normal",
    "moderate": "normal",
    "critical": "urgent",
    "emergency": "urgent",
    "p0": "urgent",
    "p1": "high",
    "p2": "normal",
    "p3": "low",
}


def normalize_priority(value: Priority | str | int) -> str:
    """Return a stable priority value, rejecting ambiguous arbitrary values."""
    if isinstance(value, bool):
        raise ValueError("priority must be low, normal, high, or urgent")
    if isinstance(value, int):
        value = {0: "low", 1: "normal", 2: "high", 3: "urgent", 4: "urgent"}.get(value, value)
    if isinstance(value, Priority):
        return value.value
    normalized = str(value).strip().lower()
    normalized = _PRIORITY_ALIASES.get(normalized, normalized)
    if normalized not in {item.value for item in Priority}:
        raise ValueError("priority must be low, normal, high, or urgent")
    return normalized


def _redact_metadata(value: Any, key: str = "") -> Any:
    """Recursively remove common credential/body fields from public metadata."""
    sensitive = any(
        part in key.lower()
        for part in (
            "token",
            "secret",
            "password",
            "passwd",
            "api_key",
            "apikey",
            "authkey",
            "credential",
            "authorization",
            "cookie",
            "body",
        )
    )
    if sensitive:
        return "[redacted]"
    if isinstance(value, dict):
        return {
            str(item_key): _redact_metadata(item, str(item_key)) for item_key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_metadata(item, key) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def redact_metadata(value: Any) -> Any:
    """Public metadata sanitizer used before persistence and serialization."""
    return _redact_metadata(value)


@dataclass(frozen=True)
class Notification:
    """A provider-independent delivery request.

    The first five fields retain the original Phase 1 constructor shape.  The
    additional fields are optional so existing outbox callers remain compatible.
    """

    channel: str
    recipient: str
    body: str = ""
    idempotency_key: str = field(default_factory=lambda: uuid.uuid4().hex)
    template: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    priority: str = Priority.NORMAL.value
    dedupe_key: str | None = None
    group_id: str | None = None
    channel_index: int = 0
    # ``text`` is an optional constructor alias for the unified API.  It is
    # normalized to ``body`` so all persisted/provider contracts stay unchanged.
    text: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "priority", normalize_priority(self.priority))
        if not self.channel or not isinstance(self.channel, str):
            raise ValueError("channel is required")
        if self.text is not None:
            if not isinstance(self.text, str):
                raise ValueError("notification text must be text")
            if self.body and self.body != self.text:
                raise ValueError("body and text must match when both are supplied")
            body = self.text
        else:
            body = self.body
        if not isinstance(body, str):
            raise ValueError("notification body must be text")
        object.__setattr__(self, "body", body)
        object.__setattr__(self, "text", body)
        if self.channel_index < 0:
            raise ValueError("channel_index cannot be negative")

    def to_dict(self, *, include_body: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "channel": self.channel,
            "recipient": self.recipient,
            "idempotency_key": self.idempotency_key,
            "template": self.template,
            "metadata": _redact_metadata(self.metadata),
            "priority": self.priority,
            "dedupe_key": self.dedupe_key,
            "group_id": self.group_id,
            "channel_index": self.channel_index,
        }
        result["body"] = self.body if include_body else "[redacted]"
        return result


@dataclass(frozen=True)
class InboxMessage:
    """One inbound, outbound, or alert event in the unified timeline."""

    id: int = 0
    direction: str = "outbound"
    channel: str = "unknown"
    source: str = "unknown"
    status: str = "PENDING"
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    group_id: str | None = None
    outbox_id: int | None = None
    provider_message_id: str | None = None
    recipient: str | None = None
    body: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def timestamp(self) -> str:
        return self.created_at

    @property
    def kind(self) -> str:
        return self.direction

    def to_dict(self, *, include_body: bool = False, debug: bool = False) -> dict[str, Any]:
        """Serialize without private fields unless explicitly requested.

        Debug mode alone does not reveal a body; callers must also pass
        ``include_body=True``.  Recipients are considered private and require debug
        mode.  This is deliberately stricter than the old status endpoint.
        """
        result: dict[str, Any] = {
            "id": self.id,
            "direction": self.direction,
            "channel": self.channel,
            "source": self.source,
            "status": self.status,
            "created_at": self.created_at,
            "timestamp": self.created_at,
            "group_id": self.group_id,
            "outbox_id": self.outbox_id,
            "provider_message_id": self.provider_message_id,
            "metadata": _redact_metadata(self.metadata),
        }
        if debug:
            result["recipient"] = self.recipient
        result["body"] = self.body if debug and include_body else "[redacted]"
        return result


# Descriptive aliases kept for integrations that use inbox-oriented names.
InboxEntry = InboxMessage
UnifiedInboxMessage = InboxMessage


__all__ = [
    "DeliveryStatus",
    "InboxEntry",
    "InboxMessage",
    "Notification",
    "NotificationPriority",
    "Priority",
    "UnifiedInboxMessage",
    "normalize_priority",
    "redact_metadata",
]
