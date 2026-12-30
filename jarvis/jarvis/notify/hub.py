"""Durable SQLite notification outbox, escalation state, and unified inbox.

Every notification is committed before a provider call.  Delivery is at-least-once
with idempotency keys; offline hosts retain queued rows and retry with bounded
exponential backoff.  Escalation and acknowledgment state is durable as well, so a
restart does not silently cancel a fallback sequence.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvis.core.audit import arguments_digest
from jarvis.notify.channels.base import BaseChannel, ChannelError, safe_error_message
from jarvis.notify.models import InboxMessage, Notification, normalize_priority, redact_metadata


class NotificationHub:
    """Transactionally persist notifications and their delivery timeline."""

    def __init__(self, db_path: Path | str | None = None, *, debug: bool = False) -> None:
        configured = db_path or os.getenv("JARVIS_OUTBOX_DB_PATH")
        if configured is None:
            configured = Path.home() / ".local" / "share" / "jarvis" / "state" / "outbox.sqlite"
        self.db_path = str(configured)
        self.debug = debug
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(Path(self.db_path).expanduser())
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._closed = False
        self._create_schema()

    @staticmethod
    def _iso_now() -> str:
        return datetime.now(UTC).isoformat()

    def _create_schema(self) -> None:
        self._conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT NOT NULL UNIQUE,
                channel TEXT NOT NULL,
                recipient TEXT NOT NULL,
                body TEXT NOT NULL,
                template TEXT,
                metadata TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL DEFAULT 0,
                provider_message_id TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'normal',
                dedupe_key TEXT,
                group_id TEXT,
                channel_index INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS notification_groups (
                id TEXT PRIMARY KEY,
                dedupe_key TEXT UNIQUE,
                channels TEXT NOT NULL,
                recipients TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'normal',
                escalate_after_sec REAL NOT NULL DEFAULT 300,
                escalation_due REAL,
                current_channel_index INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                acknowledged_at TEXT,
                last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                direction TEXT NOT NULL,
                channel TEXT NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                group_id TEXT,
                outbox_id INTEGER,
                provider_message_id TEXT,
                recipient TEXT,
                body TEXT,
                metadata TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS webhook_events (
                provider TEXT NOT NULL,
                event_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (provider, event_id)
            );
            CREATE TABLE IF NOT EXISTS opt_ins (
                channel TEXT NOT NULL,
                recipient TEXT NOT NULL,
                granted_at TEXT NOT NULL,
                revoked_at TEXT,
                PRIMARY KEY (channel, recipient)
            );
            CREATE TABLE IF NOT EXISTS channel_rate_limits (
                channel TEXT NOT NULL,
                recipient TEXT NOT NULL,
                last_sent_at REAL NOT NULL,
                PRIMARY KEY (channel, recipient)
            );
            """
        )
        # Additive migrations for databases created by the earlier Phase 1 hub.
        existing = {row["name"] for row in self._conn.execute("PRAGMA table_info(outbox)")}
        additions = {
            "priority": "TEXT NOT NULL DEFAULT 'normal'",
            "dedupe_key": "TEXT",
            "group_id": "TEXT",
            "channel_index": "INTEGER NOT NULL DEFAULT 0",
        }
        for name, declaration in additions.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE outbox ADD COLUMN {name} {declaration}")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_outbox_group ON outbox(group_id, channel_index)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_outbox_dedupe_channel ON outbox(dedupe_key, channel)"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_inbox_group ON inbox(group_id, id)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_groups_due "
            "ON notification_groups(status, escalation_due)"
        )
        self._conn.commit()

    @staticmethod
    def _json_load(value: str | None, default: Any) -> Any:
        if not value:
            return default
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _json_dump(value: Any) -> str:
        return json.dumps(value, sort_keys=True, default=str)

    def _notification_from_row(self, row: sqlite3.Row | dict[str, Any]) -> Notification:
        return Notification(
            channel=row["channel"],
            recipient=row["recipient"],
            body=row["body"],
            idempotency_key=row["idempotency_key"],
            template=row["template"],
            metadata=self._json_load(row["metadata"], {}),
            priority=normalize_priority(row["priority"] or "normal"),
            dedupe_key=row["dedupe_key"],
            group_id=row["group_id"],
            channel_index=int(row["channel_index"] or 0),
        )

    def enqueue(self, notification: Notification) -> int:
        """Persist a notification; duplicate idempotency/dedupe keys are idempotent."""
        now = self._iso_now()
        with self._lock:
            if notification.dedupe_key:
                if notification.group_id is None:
                    existing = self._conn.execute(
                        "SELECT id FROM outbox WHERE dedupe_key=? ORDER BY id LIMIT 1",
                        (notification.dedupe_key,),
                    ).fetchone()
                else:
                    existing = self._conn.execute(
                        "SELECT id FROM outbox WHERE dedupe_key=? AND channel=? AND group_id=? "
                        "ORDER BY id LIMIT 1",
                        (
                            notification.dedupe_key,
                            notification.channel,
                            notification.group_id,
                        ),
                    ).fetchone()
                if existing is not None:
                    return int(existing["id"])
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO outbox (
                    idempotency_key, channel, recipient, body, template, metadata,
                    status, created_at, updated_at, priority, dedupe_key, group_id,
                    channel_index
                ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)
                """,
                (
                    notification.idempotency_key,
                    notification.channel,
                    notification.recipient,
                    notification.body,
                    notification.template,
                    self._json_dump(redact_metadata(notification.metadata)),
                    now,
                    now,
                    notification.priority,
                    notification.dedupe_key,
                    notification.group_id,
                    notification.channel_index,
                ),
            )
            row = self._conn.execute(
                "SELECT id FROM outbox WHERE idempotency_key=?",
                (notification.idempotency_key,),
            ).fetchone()
            if row is None and notification.dedupe_key:
                if notification.group_id is None:
                    row = self._conn.execute(
                        "SELECT id FROM outbox WHERE dedupe_key=? ORDER BY id LIMIT 1",
                        (notification.dedupe_key,),
                    ).fetchone()
                else:
                    row = self._conn.execute(
                        "SELECT id FROM outbox WHERE dedupe_key=? AND channel=? AND group_id=? "
                        "ORDER BY id LIMIT 1",
                        (
                            notification.dedupe_key,
                            notification.channel,
                            notification.group_id,
                        ),
                    ).fetchone()
            if row is None:
                self._conn.rollback()
                raise RuntimeError("outbox insert did not produce a row")
            row_id = int(row["id"])
            if cursor.rowcount == 0:
                # The key already exists.  Return it without adding an event for
                # a potentially different payload that reused the key.
                self._conn.commit()
                return row_id
            # A conflicting idempotency key must not create a second timeline event.
            existing_event = self._conn.execute(
                "SELECT id FROM inbox WHERE outbox_id=? AND direction='outbound' "
                "AND status='PENDING' LIMIT 1",
                (row_id,),
            ).fetchone()
            if existing_event is None:
                self._record_inbox_locked(
                    direction="outbound",
                    channel=notification.channel,
                    source="outbox",
                    status="PENDING",
                    group_id=notification.group_id,
                    outbox_id=row_id,
                    recipient=notification.recipient,
                    body=notification.body,
                    metadata={
                        "priority": notification.priority,
                        "channel_index": notification.channel_index,
                    },
                )
            self._conn.commit()
            return row_id

    def get_outbox_row(self, row_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()
        return dict(row) if row is not None else None

    def find_dedupe_row(
        self, dedupe_key: str, *, channel: str | None = None
    ) -> dict[str, Any] | None:
        query = "SELECT * FROM outbox WHERE dedupe_key=?"
        parameters: list[Any] = [dedupe_key]
        if channel is not None:
            query += " AND channel=?"
            parameters.append(channel)
        query += " ORDER BY id LIMIT 1"
        row = self._conn.execute(query, parameters).fetchone()
        return dict(row) if row is not None else None

    def rows_for_group(self, group_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM outbox WHERE group_id=? ORDER BY channel_index, id", (group_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def list_status(self, *, limit: int = 100, group_id: str | None = None) -> list[dict[str, Any]]:
        """Return delivery metadata without bodies, recipients, or error details."""
        query = """
            SELECT id, channel, status, attempts, provider_message_id, created_at,
                   updated_at, priority, group_id, channel_index
            FROM outbox
        """
        parameters: list[Any] = []
        if group_id is not None:
            query += " WHERE group_id=?"
            parameters.append(group_id)
        query += " ORDER BY id DESC LIMIT ?"
        parameters.append(max(1, min(int(limit), 1000)))
        rows = self._conn.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def pending(
        self,
        *,
        now: float | None = None,
        channel: str | None = None,
        row_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        current = time.time() if now is None else now
        query = "SELECT * FROM outbox WHERE status='PENDING' AND next_attempt_at <= ?"
        parameters: list[Any] = [current]
        if channel is not None:
            query += " AND channel=?"
            parameters.append(channel)
        if row_ids is not None:
            if not row_ids:
                return []
            query += f" AND id IN ({','.join('?' for _ in row_ids)})"
            parameters.extend(row_ids)
        query += " ORDER BY id LIMIT 100"
        rows = self._conn.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    def mark_delivered(
        self, row_id: int, provider_message_id: str, *, now: float | None = None
    ) -> None:
        del now  # retained for API symmetry with mark_failed; timestamps use UTC.
        with self._lock:
            row = self._conn.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()
            if row is None:
                return
            self._conn.execute(
                """
                UPDATE outbox SET status='DELIVERED', provider_message_id=?, last_error=NULL,
                    next_attempt_at=0, updated_at=? WHERE id=?
                """,
                (str(provider_message_id), self._iso_now(), row_id),
            )
            self._record_inbox_locked(
                direction="outbound",
                channel=row["channel"],
                source="provider",
                status="DELIVERED",
                group_id=row["group_id"],
                outbox_id=row_id,
                provider_message_id=str(provider_message_id),
                recipient=row["recipient"],
                metadata={"attempt": int(row["attempts"]) + 1},
            )
            self._conn.commit()

    def mark_failed(
        self,
        row_id: int,
        error: BaseException | str,
        *,
        now: float | None = None,
        retry_after: float | None = None,
    ) -> float:
        """Schedule exponential backoff with deterministic jitter and return delay."""
        current = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()
            attempts = int(row["attempts"]) + 1 if row is not None else 1
            backoff = min(2 ** min(attempts, 12), 3600) + (attempts % 7)
            if retry_after is not None:
                backoff = max(backoff, float(retry_after))
            if isinstance(error, BaseException):
                safe_error = safe_error_message(error, debug=self.debug)
            else:
                # Do not persist arbitrary exception text: it may contain a body or
                # a provider URL with credentials.
                safe_error = "delivery failed"
            self._conn.execute(
                """
                UPDATE outbox SET attempts=?, next_attempt_at=?, last_error=?, updated_at=?
                WHERE id=?
                """,
                (attempts, current + backoff, safe_error[:1000], self._iso_now(), row_id),
            )
            if row is not None:
                self._record_inbox_locked(
                    direction="alert",
                    channel=row["channel"],
                    source="outbox",
                    status="RETRY_SCHEDULED",
                    group_id=row["group_id"],
                    outbox_id=row_id,
                    metadata={"attempt": attempts, "retry_after": backoff},
                )
            self._conn.commit()
            return backoff

    async def deliver_row(
        self, row_id: int, channel: BaseChannel, *, now: float | None = None
    ) -> str:
        """Attempt one due row and return delivered, failed, or skipped."""
        current = time.time() if now is None else now
        row = self.get_outbox_row(row_id)
        if row is None or row["status"] != "PENDING" or float(row["next_attempt_at"]) > current:
            return "skipped"
        if row["channel"] != channel.name:
            return "skipped"
        notification = self._notification_from_row(row)
        try:
            provider_id = await channel.send(notification)
            if isinstance(provider_id, dict):
                provider_id = str(
                    provider_id.get("id")
                    or provider_id.get("message_id")
                    or provider_id.get("sid")
                    or provider_id.get("name")
                    or row["idempotency_key"]
                )
            self.mark_delivered(row_id, str(provider_id or row["idempotency_key"]))
            return "delivered"
        except NotImplementedError:
            # Never silently turn an unimplemented critical path into a delivery.
            raise
        except Exception as exc:
            retry_after = exc.retry_after if isinstance(exc, ChannelError) else None
            self.mark_failed(row_id, exc, now=now, retry_after=retry_after)
            return "failed"

    async def drain(
        self,
        channel: BaseChannel,
        *,
        now: float | None = None,
        row_ids: list[int] | None = None,
    ) -> tuple[int, int]:
        """Attempt due rows for one channel; return ``(delivered, failed)``."""
        delivered = failed = 0
        for row in self.pending(now=now, channel=channel.name, row_ids=row_ids):
            result = await self.deliver_row(int(row["id"]), channel, now=now)
            delivered += int(result == "delivered")
            failed += int(result == "failed")
        return delivered, failed

    def create_group(
        self,
        *,
        group_id: str | None = None,
        dedupe_key: str | None = None,
        channels: list[str],
        recipients: dict[str, str],
        priority: str = "normal",
        escalate_after_sec: float = 300,
        escalation_due: float | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Create a durable fallback sequence, returning ``(group, created)``."""
        if not channels:
            raise ValueError("at least one channel is required")
        current = time.time() if now is None else now
        if escalation_due is None:
            escalation_due = current + float(escalate_after_sec)
        group_id = group_id or uuid.uuid4().hex
        timestamp = self._iso_now()
        with self._lock:
            if dedupe_key:
                existing = self._conn.execute(
                    "SELECT * FROM notification_groups WHERE dedupe_key=?", (dedupe_key,)
                ).fetchone()
                if existing is not None:
                    return dict(existing), False
            existing = self._conn.execute(
                "SELECT * FROM notification_groups WHERE id=?", (group_id,)
            ).fetchone()
            if existing is not None:
                return dict(existing), False
            self._conn.execute(
                """
                INSERT OR IGNORE INTO notification_groups (
                    id, dedupe_key, channels, recipients, priority, escalate_after_sec,
                    escalation_due, current_channel_index, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'PENDING', ?, ?)
                """,
                (
                    group_id,
                    dedupe_key,
                    self._json_dump(channels),
                    self._json_dump(recipients),
                    normalize_priority(priority),
                    float(escalate_after_sec),
                    escalation_due,
                    timestamp,
                    timestamp,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM notification_groups WHERE id=?", (group_id,)
            ).fetchone()
            if row is None and dedupe_key:
                row = self._conn.execute(
                    "SELECT * FROM notification_groups WHERE dedupe_key=?", (dedupe_key,)
                ).fetchone()
            if row is None:
                self._conn.rollback()
                raise RuntimeError("notification group insert did not produce a row")
            created = int(row["current_channel_index"]) == 0 and row["status"] == "PENDING"
            # If a concurrent creator won, report the existing group as a duplicate.
            if row["id"] != group_id:
                created = False
            self._conn.commit()
            return dict(row), created

    def get_group(
        self, group_id: str | None = None, *, dedupe_key: str | None = None
    ) -> dict[str, Any] | None:
        if group_id is not None:
            row = self._conn.execute(
                "SELECT * FROM notification_groups WHERE id=?", (group_id,)
            ).fetchone()
        elif dedupe_key is not None:
            row = self._conn.execute(
                "SELECT * FROM notification_groups WHERE dedupe_key=?", (dedupe_key,)
            ).fetchone()
        else:
            raise ValueError("group_id or dedupe_key is required")
        return dict(row) if row is not None else None

    def list_groups(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, dedupe_key, channels, priority, escalation_due, "
            "current_channel_index, status, created_at, updated_at, acknowledged_at "
            "FROM notification_groups ORDER BY created_at DESC LIMIT ?",
            (max(1, min(int(limit), 1000)),),
        ).fetchall()
        return [dict(row) for row in rows]

    def due_escalations(self, *, now: float | None = None) -> list[dict[str, Any]]:
        current = time.time() if now is None else now
        rows = self._conn.execute(
            """
            SELECT * FROM notification_groups
            WHERE escalation_due IS NOT NULL AND escalation_due<=?
              AND status NOT IN ('ACKNOWLEDGED', 'CANCELLED', 'EXHAUSTED')
            ORDER BY escalation_due, created_at LIMIT 100
            """,
            (current,),
        ).fetchall()
        return [dict(row) for row in rows]

    def advance_group(self, group_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        """Atomically move to the next channel when the acknowledgment deadline passes."""
        current = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM notification_groups WHERE id=?", (group_id,)
            ).fetchone()
            if row is None or row["status"] in {"ACKNOWLEDGED", "CANCELLED", "EXHAUSTED"}:
                return None
            if row["escalation_due"] is None or float(row["escalation_due"]) > current:
                return None
            channels = self._json_load(row["channels"], [])
            next_index = int(row["current_channel_index"]) + 1
            timestamp = self._iso_now()
            if next_index >= len(channels):
                self._conn.execute(
                    "UPDATE notification_groups SET status='EXHAUSTED', escalation_due=NULL, "
                    "updated_at=? WHERE id=?",
                    (timestamp, group_id),
                )
                self._record_inbox_locked(
                    direction="alert",
                    channel=str(channels[int(row["current_channel_index"])]),
                    source="escalation",
                    status="EXHAUSTED",
                    group_id=group_id,
                    metadata={"channel_index": int(row["current_channel_index"])},
                )
                self._conn.commit()
                return self.get_group(group_id=group_id)
            self._conn.execute(
                """
                UPDATE notification_groups SET current_channel_index=?, status='ESCALATED',
                    escalation_due=?, updated_at=? WHERE id=?
                """,
                (next_index, current + float(row["escalate_after_sec"]), timestamp, group_id),
            )
            self._conn.commit()
            return self.get_group(group_id=group_id)

    def acknowledge_group(
        self, group_id: str | None = None, *, dedupe_key: str | None = None
    ) -> dict[str, Any] | None:
        """Stop future escalations after an explicit or verified inbound acknowledgment."""
        group = self.get_group(group_id=group_id, dedupe_key=dedupe_key)
        if group is None:
            return None
        with self._lock:
            self._conn.execute(
                """
                UPDATE notification_groups SET status='ACKNOWLEDGED', escalation_due=NULL,
                    acknowledged_at=?, updated_at=? WHERE id=?
                """,
                (self._iso_now(), self._iso_now(), group["id"]),
            )
            channels = self._json_load(group["channels"], [])
            index = min(int(group["current_channel_index"]), max(0, len(channels) - 1))
            self._record_inbox_locked(
                direction="alert",
                channel=channels[index] if channels else "unknown",
                source="acknowledgment",
                status="ACKNOWLEDGED",
                group_id=group["id"],
            )
            self._conn.commit()
            return self.get_group(group_id=group["id"])

    def cancel_group(self, group_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE notification_groups SET status='CANCELLED', escalation_due=NULL, "
                "updated_at=? WHERE id=? AND status NOT IN ('ACKNOWLEDGED', 'CANCELLED')",
                (self._iso_now(), group_id),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def _record_inbox_locked(
        self,
        *,
        direction: str,
        channel: str,
        source: str,
        status: str,
        group_id: str | None = None,
        outbox_id: int | None = None,
        provider_message_id: str | None = None,
        recipient: str | None = None,
        body: str | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> int:
        cursor = self._conn.execute(
            """
            INSERT INTO inbox (
                direction, channel, source, status, created_at, group_id, outbox_id,
                provider_message_id, recipient, body, metadata
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                direction,
                channel,
                source,
                status,
                created_at or self._iso_now(),
                group_id,
                outbox_id,
                provider_message_id,
                recipient,
                body,
                self._json_dump(redact_metadata(metadata or {})),
            ),
        )
        return int(cursor.lastrowid)

    def record_inbox(self, event: InboxMessage | None = None, **values: Any) -> int:
        """Record an inbound/outbound/alert event and return its timeline ID."""
        if event is not None:
            values = {
                "direction": event.direction,
                "channel": event.channel,
                "source": event.source,
                "status": event.status,
                "group_id": event.group_id,
                "outbox_id": event.outbox_id,
                "provider_message_id": event.provider_message_id,
                "recipient": event.recipient,
                "body": event.body,
                "metadata": event.metadata,
                "created_at": event.created_at,
            }
        required = {"direction", "channel", "source", "status"}
        missing = required.difference(values)
        if missing:
            raise ValueError(f"missing inbox fields: {', '.join(sorted(missing))}")
        with self._lock:
            row_id = self._record_inbox_locked(**values)
            self._conn.commit()
            return row_id

    add_inbox = record_inbox
    add_inbox_event = record_inbox

    def inbox_message(self, row: sqlite3.Row | dict[str, Any]) -> InboxMessage:
        return InboxMessage(
            id=int(row["id"]),
            direction=row["direction"],
            channel=row["channel"],
            source=row["source"],
            status=row["status"],
            created_at=row["created_at"],
            group_id=row["group_id"],
            outbox_id=row["outbox_id"],
            provider_message_id=row["provider_message_id"],
            recipient=row["recipient"],
            body=row["body"],
            metadata=self._json_load(row["metadata"], {}),
        )

    def timeline(
        self,
        *,
        limit: int = 100,
        group_id: str | None = None,
        channel: str | None = None,
        before_id: int | None = None,
        include_body: bool = False,
        debug: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Return a chronological unified timeline with private fields redacted."""
        query = "SELECT * FROM inbox WHERE 1=1"
        parameters: list[Any] = []
        if group_id is not None:
            query += " AND group_id=?"
            parameters.append(group_id)
        if channel is not None:
            query += " AND channel=?"
            parameters.append(channel)
        if before_id is not None:
            query += " AND id<?"
            parameters.append(before_id)
        query += " ORDER BY id DESC LIMIT ?"
        parameters.append(max(1, min(int(limit), 1000)))
        rows = self._conn.execute(query, parameters).fetchall()
        debug_enabled = self.debug if debug is None else debug
        # Reverse the latest page to present the timeline oldest-to-newest.
        return [
            self.inbox_message(row).to_dict(include_body=include_body, debug=debug_enabled)
            for row in reversed(rows)
        ]

    list_inbox = timeline
    inbox_timeline = timeline

    def update_provider_status(self, provider_message_id: str, status: str) -> int:
        """Apply a verified provider delivery callback to matching outbox rows.

        HTTP acceptance remains durable while callbacks add their more specific
        delivery state.  Failed callbacks are terminal for that provider attempt;
        transport failures still use the normal exponential-backoff path.
        """
        normalized = str(status).upper()
        updated = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM outbox WHERE provider_message_id=?", (provider_message_id,)
            ).fetchall()
            for row in rows:
                if normalized in {"DELIVERED", "READ", "ACKNOWLEDGED"}:
                    self.mark_delivered(int(row["id"]), provider_message_id)
                elif normalized == "SENT":
                    self._conn.execute(
                        "UPDATE outbox SET status='SENT', provider_message_id=?, last_error=NULL, "
                        "next_attempt_at=0, updated_at=? WHERE id=?",
                        (provider_message_id, self._iso_now(), row["id"]),
                    )
                elif normalized in {"FAILED", "UNDELIVERED", "BOUNCED"}:
                    self._conn.execute(
                        "UPDATE outbox SET status='FAILED', last_error=?, updated_at=? WHERE id=?",
                        ("provider delivery failed", self._iso_now(), row["id"]),
                    )
                    self._record_inbox_locked(
                        direction="alert",
                        channel=row["channel"],
                        source="provider_webhook",
                        status=normalized,
                        group_id=row["group_id"],
                        outbox_id=int(row["id"]),
                        provider_message_id=provider_message_id,
                    )
                updated += 1
            self._conn.commit()
        return updated

    def latest_group_for_recipient(self, channel: str, recipient: str) -> str | None:
        """Find an active group for an inbound reply that omitted a group ID."""
        rows = self._conn.execute(
            """
            SELECT o.group_id FROM outbox o
            JOIN notification_groups g ON g.id=o.group_id
            WHERE o.channel=? AND o.recipient=?
              AND g.status NOT IN ('ACKNOWLEDGED', 'CANCELLED', 'EXHAUSTED')
            ORDER BY o.id DESC LIMIT 1
            """,
            (channel, recipient),
        ).fetchone()
        return str(rows["group_id"]) if rows is not None and rows["group_id"] else None

    def acknowledgment_group(
        self,
        channel: str,
        recipient: str | None = None,
        *,
        group_id: str | None = None,
        dedupe_key: str | None = None,
    ) -> str | None:
        """Resolve an inbound acknowledgment without guessing between users.

        Explicit group/dedupe IDs and unique recipient matches win.  If the provider
        omitted all identifiers, a single active group on the channel is unambiguous
        for a personal assistant; multiple active groups require an explicit identifier.
        """

        def on_channel(candidate: str) -> str | None:
            row = self._conn.execute(
                """
                SELECT g.id FROM notification_groups g
                WHERE g.id=? AND EXISTS (
                    SELECT 1 FROM outbox o WHERE o.group_id=g.id AND o.channel=?
                )
                """,
                (candidate, channel),
            ).fetchone()
            return str(row["id"]) if row is not None else None

        if group_id:
            return on_channel(str(group_id))
        if dedupe_key:
            group = self.get_group(dedupe_key=dedupe_key)
            if group:
                return on_channel(str(group["id"]))
        if recipient:
            exact_rows = self._conn.execute(
                """
                SELECT o.group_id FROM outbox o
                JOIN notification_groups g ON g.id=o.group_id
                WHERE o.channel=? AND o.recipient=? AND o.group_id IS NOT NULL
                  AND g.status NOT IN ('ACKNOWLEDGED', 'CANCELLED', 'EXHAUSTED')
                GROUP BY o.group_id ORDER BY MAX(o.id) DESC LIMIT 2
                """,
                (channel, recipient),
            ).fetchall()
            if len(exact_rows) == 1:
                return str(exact_rows[0]["group_id"])
            # A supplied but unknown/ambiguous recipient must never fall through
            # to another user's group on the same channel.
            return None
        rows = self._conn.execute(
            """
            SELECT o.group_id FROM outbox o
            JOIN notification_groups g ON g.id=o.group_id
            WHERE o.channel=? AND o.group_id IS NOT NULL
              AND g.status NOT IN ('ACKNOWLEDGED', 'CANCELLED', 'EXHAUSTED')
            GROUP BY o.group_id ORDER BY MAX(o.id) DESC LIMIT 2
            """,
            (channel,),
        ).fetchall()
        if len(rows) == 1:
            return str(rows[0]["group_id"])
        return None

    def record_webhook_event(self, provider: str, event_id: str) -> bool:
        """Return true only for the first occurrence of a provider event ID."""
        if not provider or not event_id:
            raise ValueError("provider and event_id are required")
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO webhook_events(provider, event_id, created_at) "
                "VALUES (?, ?, ?)",
                (provider, event_id, self._iso_now()),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def grant_opt_in(self, channel: str, recipient: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO opt_ins(channel, recipient, granted_at, revoked_at)
                VALUES (?, ?, ?, NULL)
                ON CONFLICT(channel, recipient) DO UPDATE SET
                    granted_at=excluded.granted_at, revoked_at=NULL
                """,
                (channel, recipient, self._iso_now()),
            )
            self._conn.commit()

    def revoke_opt_in(self, channel: str, recipient: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE opt_ins SET revoked_at=? WHERE channel=? AND recipient=?",
                (self._iso_now(), channel, recipient),
            )
            self._conn.commit()

    def is_opted_in(self, channel: str, recipient: str) -> bool:
        row = self._conn.execute(
            "SELECT revoked_at FROM opt_ins WHERE channel=? AND recipient=?",
            (channel, recipient),
        ).fetchone()
        return row is not None and row["revoked_at"] is None

    check_opt_in = is_opted_in

    def rate_limit_retry_after(
        self, channel: str, recipient: str, *, interval: float = 6.0, now: float | None = None
    ) -> float:
        current = time.time() if now is None else now
        row = self._conn.execute(
            "SELECT last_sent_at FROM channel_rate_limits WHERE channel=? AND recipient=?",
            (channel, recipient),
        ).fetchone()
        if row is None:
            return 0.0
        return max(0.0, float(interval) - (current - float(row["last_sent_at"])))

    def record_rate_limit(self, channel: str, recipient: str, *, now: float | None = None) -> None:
        current = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO channel_rate_limits(channel, recipient, last_sent_at)
                VALUES (?, ?, ?)
                ON CONFLICT(channel, recipient) DO UPDATE SET last_sent_at=excluded.last_sent_at
                """,
                (channel, recipient, current),
            )
            self._conn.commit()

    @staticmethod
    def digest(notification: Notification) -> str:
        return arguments_digest(notification.__dict__)

    async def notify(
        self,
        text: str,
        priority: Any = "normal",
        channels: Any = None,
        escalate_after_sec: float = 300,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        """Convenience facade for callers that already own a ``NotificationHub``."""
        from jarvis.notify.service import NotificationService

        service = NotificationService(hub=self)
        return await service.notify(text, priority, channels, escalate_after_sec, dedupe_key)

    def inbox(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.timeline(**kwargs)

    def acknowledge(
        self, group_id: str | None = None, *, dedupe_key: str | None = None
    ) -> dict[str, Any] | None:
        return self.acknowledge_group(group_id=group_id, dedupe_key=dedupe_key)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> NotificationHub:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


UnifiedNotificationHub = NotificationHub


__all__ = ["NotificationHub", "UnifiedNotificationHub"]
