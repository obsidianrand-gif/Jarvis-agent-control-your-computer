"""Notification Hub MCP server (stdio).

``notify_send`` retains the original durable-enqueue compatibility surface.
``notify`` is the unified ordered-fallback API; provider workers can be enabled
explicitly with ``JARVIS_NOTIFY_AUTO_SEND=1``.  No tool response contains message
bodies, recipients, credentials, or provider secrets.
"""

# ruff: noqa: E402 — this standalone script bootstraps the local source checkout.
import atexit
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.mcpserver import MCPServer

from jarvis.config import get_settings
from jarvis.core.scheduler import Scheduler
from jarvis.notify.channels import SUPPORTED_CHANNELS, normalize_channel_name
from jarvis.notify.hub import NotificationHub
from jarvis.notify.models import Notification, Priority
from jarvis.notify.service import NotificationService

settings = get_settings()
settings.ensure_dirs()
OUTBOX_PATH = Path(os.getenv("JARVIS_OUTBOX_DB_PATH", str(settings.outbox_db_path)))
SCHEDULER_PATH = Path(
    os.getenv("JARVIS_SCHEDULER_DB_PATH", str(settings.state_dir / "scheduler.sqlite"))
)
DEBUG_NOTIFICATIONS = os.getenv("JARVIS_NOTIFY_DEBUG", "0").lower() in {"1", "true", "yes"}
hub = NotificationHub(OUTBOX_PATH, debug=DEBUG_NOTIFICATIONS)
scheduler = Scheduler(SCHEDULER_PATH)
default_whatsapp_template = os.getenv("JARVIS_WHATSAPP_TEMPLATE")
service = NotificationService(
    hub=hub,
    debug=DEBUG_NOTIFICATIONS,
    auto_send=os.getenv("JARVIS_NOTIFY_AUTO_SEND", "0").lower() in {"1", "true", "yes"},
    default_channels=os.getenv("JARVIS_NOTIFY_DEFAULT_CHANNELS", "telegram"),
    templates={"whatsapp": default_whatsapp_template} if default_whatsapp_template else None,
)
atexit.register(hub.close)
atexit.register(scheduler.close)
atexit.register(service.close)

server = MCPServer(
    name="jarvis.notification_hub",
    version="0.0.1",
    instructions="Durable unified notifications; official provider adapters only.",
)
CHANNELS = SUPPORTED_CHANNELS


def _group_metadata(group: dict[str, Any]) -> dict[str, Any]:
    """Remove private group fields and decode the public fallback list."""
    try:
        channels = json.loads(group.get("channels", "[]"))
    except (TypeError, json.JSONDecodeError):
        channels = []
    return {
        "id": group.get("id"),
        "channels": channels,
        "priority": group.get("priority"),
        "escalation_due": group.get("escalation_due"),
        "current_channel_index": group.get("current_channel_index"),
        "status": group.get("status"),
        "created_at": group.get("created_at"),
        "updated_at": group.get("updated_at"),
        "acknowledged_at": group.get("acknowledged_at"),
    }


@server.tool()
def notify_send(
    channel: str,
    recipient: str,
    body: str,
    template: str | None = None,
    idempotency_key: str | None = None,
    priority: Priority | str = Priority.NORMAL,
    dedupe_key: str | None = None,
) -> dict[str, str | int]:
    """Persist a legacy targeted notification before any provider attempt."""
    normalized = normalize_channel_name(channel)
    notification = Notification(
        channel=normalized,
        recipient=recipient,
        body=body,
        template=template,
        idempotency_key=idempotency_key or uuid.uuid4().hex,
        priority=priority,
        dedupe_key=dedupe_key,
    )
    row_id = hub.enqueue(notification)
    stored = hub.get_outbox_row(row_id)
    return {
        "id": row_id,
        "status": stored["status"] if stored else "PENDING",
        "idempotency_key": stored["idempotency_key"] if stored else notification.idempotency_key,
    }


@server.tool()
async def notify(
    text: str,
    priority: Priority | str = Priority.NORMAL,
    channels: list[str] | str | None = None,
    escalate_after_sec: float = 300,
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    """Send through ordered fallback channels with durable acknowledgment escalation."""
    return await service.notify(
        text,
        priority,
        channels,
        escalate_after_sec,
        dedupe_key,
    )


@server.tool()
def notify_schedule(
    channel: str,
    recipient: str,
    body: str,
    fire_at: str,
    timezone: str = "UTC",
) -> dict[str, str]:
    """Schedule after vault encryption and fire-time policy dispatch exist."""
    raise NotImplementedError(
        "TODO(Phase 1): encrypt scheduled arguments in the vault and implement "
        "Scheduler fire-time PolicyGate/Orchestrator dispatch"
    )


@server.tool()
def notify_cancel(job_id: str) -> dict[str, str | bool]:
    """Cancel a pending scheduled job by ID."""
    cancelled = scheduler.cancel(job_id)
    return {
        "job_id": job_id,
        "cancelled": cancelled,
        "status": "CANCELLED" if cancelled else "NOT_FOUND",
    }


@server.tool()
def notify_status() -> dict[str, Any]:
    """Return outbox, escalation, and redacted inbox metadata."""
    return {
        "outbox": hub.list_status(),
        "jobs": scheduler.list_jobs(),
        "escalations": [_group_metadata(group) for group in hub.list_groups()],
        "inbox": hub.timeline(limit=50),
    }


@server.tool()
def notify_inbox(
    limit: int = 100, group_id: str | None = None, include_body: bool = False
) -> dict[str, Any]:
    """Return the unified timeline; bodies require explicit debug mode as well."""
    return {
        "messages": hub.timeline(
            limit=limit,
            group_id=group_id,
            include_body=include_body,
            debug=DEBUG_NOTIFICATIONS,
        )
    }


@server.tool()
def notify_acknowledge(
    group_id: str | None = None, dedupe_key: str | None = None
) -> dict[str, str]:
    """Acknowledge a notification group and stop future escalation."""
    if not group_id and not dedupe_key:
        raise ValueError("group_id or dedupe_key is required")
    group = service.acknowledge(group_id=group_id, dedupe_key=dedupe_key)
    return {
        "group_id": group["id"] if group else "",
        "status": group["status"] if group else "NOT_FOUND",
    }


@server.tool()
def channels_list() -> dict[str, list[str]]:
    """List supported official-provider channel names."""
    return {"channels": list(CHANNELS)}


@server.tool()
def templates_list() -> dict[str, list[str]]:
    """List operator-approved Meta template names without template contents."""
    whatsapp = service._get_channel("whatsapp")
    return {"templates": sorted(whatsapp.approved_templates)}


if __name__ == "__main__":
    server.run(transport="stdio")
