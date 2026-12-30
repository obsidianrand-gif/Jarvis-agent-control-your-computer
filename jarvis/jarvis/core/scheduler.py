"""Durable reminders, cron jobs, event rules, and device telemetry history.

Jobs and rules are persisted in SQLite so a restart can catch up missed work.  A
scheduler can dispatch through an :class:`Orchestrator` (re-evaluating policy at fire
time) or through an explicitly injected notification adapter.  Notification delivery
and acknowledgment escalation remain owned by ``NotificationHub``/``NotificationService``.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import inspect
import json
import logging
import math
import os
import re
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from datetime import time as datetime_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jarvis.core.audit import arguments_digest, redact
from jarvis.core.models import ActionPlan, ActionStep

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_NOTIFICATION_TOOLS = {
    "jarvis.notification_hub.notify",
    "jarvis.notification_hub.notify_send",
    "notify",
    "notify_send",
}
_LOGGER = logging.getLogger(__name__)
_RULE_ALIASES = {
    "battery": "battery_low",
    "battery_low": "battery_low",
    "low_battery": "battery_low",
    "phone_offline": "phone_offline",
    "offline": "phone_offline",
    "file": "file_appeared",
    "file_appeared": "file_appeared",
    "file_created": "file_appeared",
    "geofence": "geofence",
    "zone": "geofence",
    "sensor": "sensor_state_change",
    "sensor_state": "sensor_state_change",
    "sensor_state_change": "sensor_state_change",
    "calendar": "calendar",
    "calendar_event": "calendar",
}


def _utc(value: Any = None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("invalid ISO timestamp") from exc
        return _utc(parsed)
    raise ValueError("expected a datetime, timestamp, or ISO timestamp")


def _iso(value: Any = None) -> str:
    return _utc(value).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _load_json(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _identifier(value: Any, label: str = "id") -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def _cron_field(
    field: str, minimum: int, maximum: int, names: Mapping[str, int] | None = None
) -> set[int]:
    names = names or {}
    values: set[int] = set()
    for raw_part in field.split(","):
        part = raw_part.strip().lower()
        if not part:
            raise ValueError("empty cron field")
        base, separator, step_text = part.partition("/")
        try:
            step = int(step_text) if separator else 1
        except ValueError as exc:
            raise ValueError("invalid cron step") from exc
        if step <= 0:
            raise ValueError("cron step must be positive")

        def number(item: str) -> int:
            return names.get(item, int(item) if item.lstrip("-").isdigit() else -999)

        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            left, right = base.split("-", 1)
            start, end = number(left), number(right)
        else:
            start = end = number(base)
        if start < minimum or end > maximum or start > end:
            raise ValueError(f"cron value outside {minimum}..{maximum}: {part}")
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError("cron field cannot be empty")
    return values


def parse_cron(expression: str) -> tuple[set[int], ...]:
    """Parse a conventional five-field cron expression."""
    if not isinstance(expression, str):
        raise ValueError("cron expression must be a string")
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("cron expression must have five fields")
    minutes = _cron_field(fields[0], 0, 59)
    hours = _cron_field(fields[1], 0, 23)
    days = _cron_field(fields[2], 1, 31)
    months = _cron_field(
        fields[3],
        1,
        12,
        {
            "jan": 1,
            "feb": 2,
            "mar": 3,
            "apr": 4,
            "may": 5,
            "jun": 6,
            "jul": 7,
            "aug": 8,
            "sep": 9,
            "oct": 10,
            "nov": 11,
            "dec": 12,
        },
    )
    weekdays = _cron_field(
        fields[4],
        0,
        7,
        {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6},
    )
    return minutes, hours, days, months, {0 if item == 7 else item for item in weekdays}


def next_cron(expression: str, after: Any = None, tz: str = "UTC") -> datetime:
    """Return the first matching cron instant strictly after ``after``."""
    minutes, hours, days, months, weekdays = parse_cron(expression)
    fields = expression.split()
    day_any = fields[2] == "*"
    weekday_any = fields[4] == "*"
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, TypeError) as exc:
        raise ValueError(f"unknown timezone: {tz}") from exc
    current = _utc(after)
    local = current.astimezone(zone)
    # Day-oriented iteration avoids a minute-by-minute search and handles normal
    # cron expressions, including monthly and yearly schedules.
    for day_offset in range(0, 366 * 8):
        date = local.date() + timedelta(days=day_offset)
        cron_weekday = (date.weekday() + 1) % 7
        day_matches = date.day in days
        weekday_matches = cron_weekday in weekdays
        if not day_any and not weekday_any:
            # Standard cron uses OR when both day fields are restricted.
            day_matches = day_matches or weekday_matches
        else:
            day_matches = day_matches and weekday_matches
        if date.month not in months or not day_matches:
            continue
        for hour in sorted(hours):
            for minute in sorted(minutes):
                candidate = datetime.combine(date, datetime_time(hour, minute), tzinfo=zone)
                candidate_utc = candidate.astimezone(UTC)
                if candidate_utc > current:
                    return candidate_utc
    raise ValueError("cron expression has no occurrence in the next eight years")


def _valid_percentage(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number) and 0 <= number <= 100


def _result_status(result: Any) -> str:
    if isinstance(result, Mapping):
        return str(result.get("status", "")).upper()
    return str(getattr(result, "status", "")).upper()


def _result_ok(result: Any) -> bool:
    if isinstance(result, Mapping):
        if result.get("ok") is False:
            return False
        status = _result_status(result)
    else:
        if hasattr(result, "ok") and not bool(result.ok):
            return False
        status = _result_status(result)
    if not status:
        return True
    # A durable queued notification is a successful scheduler handoff; its provider
    # retries and escalation remain in Notification Hub.  Other non-terminal states
    # must not be mistaken for completed agent work.
    return status in {
        "OK",
        "COMPLETED",
        "NO_ACTIONS",
        "ACKNOWLEDGED",
        "SENT",
        "DELIVERED",
        "PENDING",
        "QUEUED",
    }


def _pending_confirmation(result: Any) -> str | None:
    if isinstance(result, Mapping):
        value = result.get("pending_confirmation") or result.get("confirmation_id")
        outcome = result.get("outcome")
        if value is None and outcome is not None:
            value = getattr(outcome, "pending_confirmation", None)
            if value is None and isinstance(outcome, Mapping):
                value = outcome.get("pending_confirmation")
        return str(value) if value else None
    value = getattr(result, "pending_confirmation", None)
    return str(value) if value else None


def ensure_scheduler_encryption_key(key_path: str | Path, explicit_key: str | None = None) -> str:
    """Return an explicit key or create an owner-only local key for durable jobs.

    The key is never stored in the scheduler database or logged.  Existing key files
    are reused so encrypted jobs remain decryptable after a restart.
    """
    if explicit_key:
        return explicit_key
    path = Path(key_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        key = path.read_text(encoding="ascii").strip()
        if not key:
            raise ValueError("scheduler encryption key file is empty")
        os.chmod(path, 0o600)
        return key
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise NotImplementedError("cryptography is required for scheduler encryption") from exc
    key = Fernet.generate_key().decode("ascii")
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_text(encoding="ascii").strip()
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(key)
        handle.flush()
        os.fsync(handle.fileno())
    return key


class SchedulerPayloadCodec:
    """Encrypt job payloads with an injected vault or an explicit Fernet key.

    Vaults implementing ``set``/``get`` are used as encrypted secret storage and
    the database contains only a ``vault://`` reference.  Vaults implementing
    ``encrypt``/``decrypt`` and explicit Fernet keys are supported as well.  No
    plaintext action payload is written to the scheduler database.
    """

    def __init__(self, vault: Any = None, encryption_key: str | None = None) -> None:
        self.vault = vault
        self._fernet = None
        if encryption_key:
            try:
                from cryptography.fernet import Fernet

                self._fernet = Fernet(encryption_key.encode("ascii"))
            except (ValueError, TypeError) as exc:
                raise ValueError("invalid scheduler encryption key") from exc

    def encrypt(self, plaintext: str, job_id: str) -> str:
        vault = self.vault
        if vault is not None:
            encrypt = getattr(vault, "encrypt", None)
            if callable(encrypt):
                try:
                    encrypted = encrypt(plaintext.encode())
                except TypeError:
                    encrypted = encrypt(plaintext)
                if isinstance(encrypted, bytes):
                    import base64

                    return "base64:" + base64.b64encode(encrypted).decode("ascii")
                if isinstance(encrypted, str):
                    return encrypted
                raise ValueError("vault encrypt() must return text or bytes")
            set_value = getattr(vault, "set", None)
            get_value = getattr(vault, "get", None)
            if callable(set_value) and callable(get_value):
                key = f"scheduler.payload.{job_id}.{uuid.uuid4().hex}"
                set_value(key, plaintext)
                return f"vault://{key}"
        if self._fernet is not None:
            return "fernet:" + self._fernet.encrypt(plaintext.encode()).decode("ascii")
        raise NotImplementedError(
            "TODO: supply a vault-encrypted payload or scheduler encryption key; "
            "plaintext tool arguments are never persisted"
        )

    def decrypt(self, stored: str) -> str:
        vault = self.vault
        if stored.startswith("vault://"):
            if vault is None or not callable(getattr(vault, "get", None)):
                raise NotImplementedError("vault decryption is not configured")
            value = vault.get(stored.removeprefix("vault://"))
            if value is None:
                raise ValueError("scheduled payload vault key is missing")
            return str(value)
        if stored.startswith("fernet:"):
            if self._fernet is None:
                raise NotImplementedError("scheduler Fernet key is not configured")
            return self._fernet.decrypt(stored.removeprefix("fernet:").encode("ascii")).decode()
        decrypt = getattr(vault, "decrypt", None) if vault is not None else None
        if not callable(decrypt):
            raise NotImplementedError("vault decryption is not configured")
        if stored.startswith("base64:"):
            import base64

            stored = base64.b64decode(stored.removeprefix("base64:"))
        return str(decrypt(stored))


class Scheduler:
    def __init__(
        self,
        db_path: Path,
        *,
        notifier: Any = None,
        notification_service: Any = None,
        orchestrator: Any = None,
        vault: Any = None,
        encryption_key: str | None = None,
        clock: Any = None,
    ) -> None:
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.notifier = notifier or notification_service
        self.notification_service = notification_service
        self.orchestrator = orchestrator
        self.vault = vault
        self.payload_codec = SchedulerPayloadCodec(vault, encryption_key)
        self.clock = clock or (lambda: datetime.now(UTC))
        self._background_task: asyncio.Task[Any] | None = None
        self._closed = False
        self._create_schema()

    def _create_schema(self) -> None:
        self._conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                fire_at TEXT NOT NULL,
                tool_ref TEXT NOT NULL,
                arguments TEXT NOT NULL,
                arguments_hash TEXT NOT NULL,
                timezone TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0,
                job_type TEXT NOT NULL DEFAULT 'one_shot',
                cron_expression TEXT,
                next_fire_at TEXT,
                last_run_at TEXT,
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                dedupe_key TEXT,
                confirmation_id TEXT,
                last_error TEXT,
                payload_kind TEXT NOT NULL DEFAULT 'encrypted',
                last_result TEXT
            );
            CREATE TABLE IF NOT EXISTS rules (
                id TEXT PRIMARY KEY,
                rule_type TEXT NOT NULL,
                config TEXT NOT NULL,
                notification TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                state TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_triggered_at TEXT,
                payload_kind TEXT NOT NULL DEFAULT 'plaintext'
            );
            CREATE TABLE IF NOT EXISTS telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                sequence INTEGER NOT NULL DEFAULT 0,
                observed_at TEXT NOT NULL,
                online INTEGER NOT NULL,
                metrics TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS telemetry_device_time
                ON telemetry(device_id, observed_at);
            CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, fire_at);
            CREATE INDEX IF NOT EXISTS idx_rules_enabled ON rules(enabled, rule_type);
            """
        )
        job_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(jobs)")}
        additions = {
            "job_type": "TEXT NOT NULL DEFAULT 'one_shot'",
            "cron_expression": "TEXT",
            "next_fire_at": "TEXT",
            "last_run_at": "TEXT",
            "created_at": "TEXT NOT NULL DEFAULT ''",
            "updated_at": "TEXT NOT NULL DEFAULT ''",
            "dedupe_key": "TEXT",
            "confirmation_id": "TEXT",
            "last_error": "TEXT",
            "payload_kind": "TEXT NOT NULL DEFAULT 'encrypted'",
            "last_result": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in job_columns:
                self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {declaration}")
        rule_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(rules)")}
        if "payload_kind" not in rule_columns:
            self._conn.execute(
                "ALTER TABLE rules ADD COLUMN payload_kind TEXT NOT NULL DEFAULT 'plaintext'"
            )
        self._conn.commit()

    # ---- Durable job creation -------------------------------------------------

    def schedule(
        self,
        *,
        job_id: str | None = None,
        fire_at: Any = None,
        tool_ref: str,
        arguments: dict[str, Any],
        tz: str = "UTC",
        encrypted_payload: str | None = None,
        job_type: str = "one_shot",
        cron_expression: str | None = None,
        dedupe_key: str | None = None,
    ) -> str:
        """Persist a one-shot or cron tool job and return its stable job ID.

        Typed JSON arguments are encrypted before insertion.  ``encrypted_payload``
        remains accepted for legacy vault-backed jobs; dispatch requires the matching
        vault or Fernet key and decrypts only immediately before policy evaluation.
        """
        job_id = _identifier(job_id or uuid.uuid4().hex, "job_id")
        if (
            not isinstance(tool_ref, str)
            or not tool_ref.strip()
            or any(c.isspace() for c in tool_ref)
        ):
            raise ValueError("tool_ref must be a non-empty canonical reference")
        if not isinstance(arguments, dict):
            raise TypeError("arguments must be an object")
        if job_type not in {"one_shot", "cron", "calendar", "reminder", "event"}:
            raise ValueError("unsupported job type")
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, TypeError) as exc:
            raise ValueError(f"unknown timezone: {tz}") from exc
        digest = arguments_digest(arguments)
        if encrypted_payload is not None:
            if not isinstance(encrypted_payload, str) or not encrypted_payload:
                raise ValueError("encrypted_payload must be non-empty text")
            stored_arguments = encrypted_payload
            payload_kind = "encrypted"
        else:
            stored_arguments = self.payload_codec.encrypt(_json(arguments), job_id)
            payload_kind = "encrypted"
        if job_type == "cron" or cron_expression is not None:
            if not cron_expression:
                raise ValueError("cron_expression is required for a cron job")
            parse_cron(cron_expression)
            first = (
                _utc(fire_at)
                if fire_at is not None
                else next_cron(cron_expression, self.clock(), tz)
            )
            job_type = "cron"
        else:
            if fire_at is None:
                raise ValueError("fire_at is required for a one-shot job")
            first = _utc(fire_at)
        now = _iso(self.clock())
        first_iso = _iso(first)
        key = dedupe_key or (f"cron:{job_id}" if job_type == "cron" else f"{job_id}:{first_iso}")
        existing = self._conn.execute(
            """
            SELECT fire_at, tool_ref, arguments_hash, timezone, job_type,
                   cron_expression, dedupe_key
            FROM jobs WHERE id=?
            """,
            (job_id,),
        ).fetchone()
        if existing is not None:
            same_definition = (
                existing["fire_at"] == first_iso
                and existing["tool_ref"] == tool_ref
                and existing["arguments_hash"] == digest
                and existing["timezone"] == tz
                and existing["job_type"] == job_type
                and existing["cron_expression"] == (cron_expression if job_type == "cron" else None)
                and (existing["dedupe_key"] is None or existing["dedupe_key"] == key)
            )
            if not same_definition:
                raise ValueError("job ID already exists with a different definition")
            return job_id
        self._conn.execute(
            """
            INSERT OR IGNORE INTO jobs(
                id, fire_at, tool_ref, arguments, arguments_hash, timezone, status, attempts,
                job_type, cron_expression, next_fire_at, created_at, updated_at, dedupe_key,
                payload_kind
            ) VALUES(?,?,?,?,?,?, 'PENDING', 0, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                first_iso,
                tool_ref,
                stored_arguments,
                digest,
                tz,
                job_type,
                cron_expression if job_type == "cron" else None,
                first_iso if job_type == "cron" else None,
                now,
                now,
                key,
                payload_kind,
            ),
        )
        self._conn.commit()
        return job_id

    def schedule_cron(
        self,
        job_id: str,
        cron_expression: str,
        tool_ref: str,
        arguments: dict[str, Any],
        *,
        tz: str = "UTC",
        fire_at: Any = None,
        dedupe_key: str | None = None,
    ) -> str:
        return self.schedule(
            job_id=job_id,
            fire_at=fire_at,
            tool_ref=tool_ref,
            arguments=arguments,
            tz=tz,
            job_type="cron",
            cron_expression=cron_expression,
            dedupe_key=dedupe_key,
        )

    cron = schedule_cron

    def remind(
        self,
        text: str,
        fire_at: Any,
        *,
        job_id: str | None = None,
        priority: Any = "normal",
        channels: Any = None,
        escalate_after_sec: float = 300,
        dedupe_key: str | None = None,
        tz: str = "UTC",
    ) -> str:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("reminder text must be non-empty")
        if len(text.encode("utf-8")) > 100_000:
            raise ValueError("reminder text exceeds 100 KiB")
        try:
            escalation_timeout = float(escalate_after_sec)
        except (TypeError, ValueError) as exc:
            raise ValueError("escalate_after_sec must be numeric") from exc
        if not math.isfinite(escalation_timeout) or escalation_timeout < 0:
            raise ValueError("escalate_after_sec must be finite and non-negative")
        job_id = job_id or uuid.uuid4().hex
        arguments: dict[str, Any] = {
            "text": text,
            "priority": priority,
            "escalate_after_sec": escalation_timeout,
        }
        if channels is not None:
            arguments["channels"] = channels
        return self.schedule(
            job_id=job_id,
            fire_at=fire_at,
            tool_ref="jarvis.notification_hub.notify",
            arguments=arguments,
            tz=tz,
            job_type="reminder",
            dedupe_key=dedupe_key or f"reminder:{job_id}",
        )

    def schedule_reminder(self, job_id: str, fire_at: Any, text: str, **kwargs: Any) -> str:
        return self.remind(text, fire_at, job_id=job_id, **kwargs)

    add_reminder = schedule_reminder
    schedule_once = schedule
    schedule_one_shot = schedule

    def schedule_calendar(
        self,
        event: Mapping[str, Any] | Any,
        *,
        job_id: str | None = None,
        text: str | None = None,
        tz: str = "UTC",
        **kwargs: Any,
    ) -> str:
        if isinstance(event, Mapping):
            values = dict(event)
            start = (
                values.get("start")
                or values.get("start_time")
                or values.get("dtstart")
                or values.get("fire_at")
            )
            if start is None:
                raise ValueError("calendar event requires a start time")
            event_id = str(values.get("id") or values.get("event_id") or uuid.uuid4().hex)
            summary = text or str(
                values.get("summary") or values.get("title") or "Calendar reminder"
            )
            job_id = job_id or "calendar-" + hashlib.sha256(event_id.encode()).hexdigest()[:20]
            dedupe_key = kwargs.pop("dedupe_key", f"calendar:{event_id}")
        else:
            start = event
            summary = text or "Calendar reminder"
            job_id = job_id or uuid.uuid4().hex
            dedupe_key = kwargs.pop("dedupe_key", f"calendar:{job_id}")
        return self.remind(
            summary,
            start,
            job_id=job_id,
            tz=tz,
            dedupe_key=dedupe_key,
            **kwargs,
        )

    calendar_event = schedule_calendar

    # ---- Persistent event rules ----------------------------------------------

    @staticmethod
    def _rule_type(value: Any) -> str:
        normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
        normalized = _RULE_ALIASES.get(normalized, normalized)
        allowed = {
            "battery_low",
            "phone_offline",
            "file_appeared",
            "geofence",
            "sensor_state_change",
            "calendar",
        }
        if normalized not in allowed:
            raise ValueError(f"unsupported event rule type: {value}")
        return normalized

    @staticmethod
    def _notification(value: Any, fallback: str) -> dict[str, Any]:
        if value is None:
            result: dict[str, Any] = {"text": fallback}
        elif isinstance(value, str):
            result = {"text": value}
        elif isinstance(value, Mapping):
            result = dict(value)
        else:
            raise TypeError("notification must be a mapping or text")
        if "text" not in result and "body" in result:
            result["text"] = result["body"]
        if not isinstance(result.get("text"), str) or not result["text"].strip():
            raise ValueError("rule notification requires text")
        return result

    def add_rule(
        self,
        rule_id: str | Mapping[str, Any],
        rule_type: Any = None,
        config: Mapping[str, Any] | None = None,
        notification: Any = None,
        **kwargs: Any,
    ) -> str:
        """Register a persistent event rule.

        A mapping may be supplied as the first argument with ``id``, ``type``,
        ``config``/``conditions``, and ``notification`` fields.
        """
        if isinstance(rule_id, Mapping):
            data = dict(rule_id)
            rule_id = data.get("id") or data.get("rule_id")
            rule_type = data.get("type") or data.get("rule_type") or rule_type
            config = data.get("config") or data.get("conditions") or config
            notification = data.get("notification") or data.get("notify") or notification
        elif isinstance(rule_type, Mapping):
            data = dict(rule_type)
            rule_type = data.get("type") or data.get("rule_type")
            config = data.get("config") or data.get("conditions") or config
            notification = data.get("notification") or data.get("notify") or notification
        if rule_type is None and isinstance(rule_id, str):
            try:
                selected_type = self._rule_type(rule_id)
            except ValueError:
                selected_type = None
            if selected_type is not None:
                rule_type = rule_id
                rule_id = uuid.uuid4().hex
        rule_id = _identifier(rule_id, "rule_id")
        selected_type = self._rule_type(rule_type)
        if config is not None and not isinstance(config, Mapping):
            raise TypeError("rule config must be an object")
        values = dict(config or {})
        conditions = kwargs.pop("conditions", {}) or {}
        if not isinstance(conditions, Mapping):
            raise TypeError("rule conditions must be an object")
        values.update(conditions)
        fallback = f"JARVIS {selected_type} alert"
        notice = self._notification(
            notification or kwargs.pop("text", None) or kwargs.pop("body", None), fallback
        )
        now = _iso(self.clock())
        encoded_config = self.payload_codec.encrypt(_json(values), f"rule-{rule_id}-config")
        encoded_notice = self.payload_codec.encrypt(_json(notice), f"rule-{rule_id}-notice")
        encoded_state = self.payload_codec.encrypt("{}", f"rule-{rule_id}-state")
        self._conn.execute(
            """
            INSERT OR IGNORE INTO rules(
                id, rule_type, config, notification, enabled, state, created_at, updated_at,
                payload_kind
            ) VALUES(?,?,?,?,1,?,?,?,'encrypted')
            """,
            (rule_id, selected_type, encoded_config, encoded_notice, encoded_state, now, now),
        )
        self._conn.commit()
        return rule_id

    register_rule = add_rule

    def list_rules(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM rules ORDER BY created_at, id").fetchall()
        result = []
        for row in rows:
            item = self._decode_rule(row)
            item["config"] = _load_json(item["config"], {})
            item["notification"] = _load_json(item["notification"], {})
            item["state"] = _load_json(item["state"], {})
            item["enabled"] = bool(item["enabled"])
            result.append(item)
        return result

    def cancel_rule(self, rule_id: str) -> bool:
        rule_id = _identifier(rule_id, "rule_id")
        cursor = self._conn.execute(
            "UPDATE rules SET enabled=0, updated_at=? WHERE id=?", (_iso(self.clock()), rule_id)
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def _decode_rule(self, row: Mapping[str, Any]) -> dict[str, Any]:
        rule = dict(row)
        if rule.get("payload_kind") == "encrypted":
            for field in ("config", "notification", "state"):
                rule[field] = self.payload_codec.decrypt(str(rule[field]))
        return rule

    def _encode_rule_state(self, rule: Mapping[str, Any], state: Mapping[str, Any]) -> str:
        encoded = _json(state)
        if rule.get("payload_kind") == "encrypted":
            return self.payload_codec.encrypt(encoded, f"rule-{rule['id']}-state")
        return encoded

    def _enqueue_rule_job(
        self, rule: Mapping[str, Any], event_key: str, now: datetime
    ) -> str | None:
        notice = _load_json(rule["notification"], {})
        tool_ref = str(notice.pop("tool_ref", "jarvis.notification_hub.notify"))
        arguments = notice.pop("arguments", None) or notice
        if not isinstance(arguments, dict):
            raise ValueError("rule notification arguments must be an object")
        arguments.setdefault("dedupe_key", f"rule:{rule['id']}:{event_key}")
        digest = hashlib.sha256(f"{rule['id']}:{event_key}".encode()).hexdigest()[:20]
        job_id = f"rule-{rule['id']}-{digest}"
        if self._conn.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
            return None
        self.schedule(
            job_id=job_id,
            fire_at=now,
            tool_ref=tool_ref,
            arguments=arguments,
            job_type="event",
            dedupe_key=f"rule:{rule['id']}:{event_key}",
        )
        return job_id

    def _evaluate_rule(
        self, rule: Mapping[str, Any], event_type: str, payload: Mapping[str, Any], now: datetime
    ) -> tuple[bool, dict[str, Any], str]:
        config = _load_json(rule["config"], {})
        state = _load_json(rule["state"], {})
        kind = rule["rule_type"]
        current = _iso(now)
        # Use a stable event identity when an integration supplies one.  Otherwise
        # include the observation time so a later low-battery/cooldown alert is not
        # permanently suppressed by an identical payload.
        event_key = str(
            payload.get("id")
            or payload.get("event_id")
            or payload.get("observed_at")
            or f"{_json(payload)}:{current}"
        )
        matched = False
        if kind == "battery_low":
            metrics = (
                payload.get("metrics") if isinstance(payload.get("metrics"), Mapping) else payload
            )
            battery = metrics.get("battery_percent")
            if _valid_percentage(battery):
                threshold = float(
                    config.get(
                        "threshold",
                        config.get("threshold_percent", config.get("battery_percent", 15)),
                    )
                )
                cooldown = float(config.get("cooldown_seconds", 3600))
                previous = state.get("last_triggered_at")
                eligible = (
                    previous is None
                    or _utc(now).timestamp() - _utc(previous).timestamp() >= cooldown
                )
                matched = float(battery) < threshold and eligible
                state["battery_percent"] = battery
        elif kind == "phone_offline":
            online = payload.get("online")
            if online is None and event_type in {"phone_offline", "offline"}:
                online = False
            if isinstance(online, bool):
                if online:
                    state.pop("offline_since", None)
                else:
                    reported_duration = payload.get(
                        "offline_seconds", payload.get("duration_seconds")
                    )
                    since = payload.get("offline_since") or state.get("offline_since") or current
                    if reported_duration is not None:
                        try:
                            reported_duration = float(reported_duration)
                        except (TypeError, ValueError):
                            reported_duration = None
                        if reported_duration is not None and not math.isfinite(reported_duration):
                            reported_duration = None
                    if reported_duration is not None:
                        since = _iso(_utc(now) - timedelta(seconds=max(0.0, reported_duration)))
                    state["offline_since"] = since
                    duration = float(
                        config.get("offline_after_seconds", config.get("duration_seconds", 600))
                    )
                    matched = (_utc(now) - _utc(since)).total_seconds() >= duration
                    event_key = f"offline:{since}"
            elif online is None and event_type == "scheduler_tick" and state.get("offline_since"):
                since = state["offline_since"]
                duration = float(
                    config.get("offline_after_seconds", config.get("duration_seconds", 600))
                )
                matched = (_utc(now) - _utc(since)).total_seconds() >= duration
                event_key = f"offline:{since}"
        elif kind == "file_appeared":
            if event_type in {"file_appeared", "file_created", "file"}:
                path = str(
                    payload.get("path") or payload.get("file_path") or payload.get("file") or ""
                )
                pattern = config.get("path") or config.get("glob")
                if path and (not pattern or fnmatch.fnmatch(path, str(pattern))):
                    matched = True
        elif kind == "geofence":
            if event_type in {"geofence", "zone", "location"}:
                zone = str(
                    payload.get("zone") or payload.get("geofence") or payload.get("location") or ""
                )
                expected_zone = config.get("zone") or config.get("geofence")
                action = str(payload.get("action") or payload.get("event") or "").lower()
                inside = payload.get("inside")
                center_lat = config.get("center_lat", config.get("latitude"))
                center_lon = config.get("center_lon", config.get("longitude"))
                radius = config.get("radius_m", config.get("radius"))
                latitude = payload.get("latitude", payload.get("lat"))
                longitude = payload.get("longitude", payload.get("lon"))
                if inside is None and None not in (
                    center_lat,
                    center_lon,
                    radius,
                    latitude,
                    longitude,
                ):
                    try:
                        lat1, lon1, lat2, lon2 = map(
                            float, (center_lat, center_lon, latitude, longitude)
                        )
                        radius_float = float(radius)
                        if not all(
                            math.isfinite(v) for v in (lat1, lon1, lat2, lon2, radius_float)
                        ):
                            raise ValueError("non-finite geofence coordinate")
                        phi1, phi2 = math.radians(lat1), math.radians(lat2)
                        delta_phi = math.radians(lat2 - lat1)
                        delta_lambda = math.radians(lon2 - lon1)
                        haversine = (
                            math.sin(delta_phi / 2) ** 2
                            + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
                        )
                        distance = (
                            6_371_000
                            * 2
                            * math.atan2(math.sqrt(haversine), math.sqrt(max(0.0, 1 - haversine)))
                        )
                        inside = distance <= radius_float
                    except (TypeError, ValueError):
                        inside = None
                if inside is None:
                    inside = action in {"enter", "entered", "inside"}
                expected_inside = bool(config.get("inside", config.get("on_enter", True)))
                if (not expected_zone or zone == str(expected_zone)) and bool(
                    inside
                ) == expected_inside:
                    matched = True
        elif kind == "sensor_state_change":
            if event_type in {"sensor_state_change", "sensor", "state_changed"}:
                sensor = str(
                    payload.get("sensor") or payload.get("sensor_id") or payload.get("name") or ""
                )
                expected_sensor = (
                    config.get("sensor") or config.get("sensor_id") or config.get("name")
                )
                if sensor and (not expected_sensor or sensor == str(expected_sensor)):
                    value = payload.get(
                        "state",
                        payload.get("sensor_state", payload.get("new_state", payload.get("value"))),
                    )
                    states = state.setdefault("states", {})
                    previous = states.get(sensor)
                    states[sensor] = value
                    matched = previous is not None and previous != value
        elif kind == "calendar":
            if event_type in {"calendar", "calendar_event"}:
                event_id = str(payload.get("id") or payload.get("event_id") or "")
                expected = config.get("event_id")
                if (not expected or event_id == str(expected)) and payload.get("start") is not None:
                    matched = True
        else:
            conditions = config.get("conditions", {})
            matched = all(payload.get(key) == value for key, value in conditions.items())
        if matched:
            cooldown = float(config.get("cooldown_seconds", 0))
            previous = state.get("last_triggered_at")
            if previous is not None and cooldown > 0:
                if (_utc(now) - _utc(previous)).total_seconds() < cooldown:
                    matched = False
            if matched:
                state["last_triggered_at"] = current
                state["last_event_key"] = event_key
        return matched, state, event_key

    def record_event(
        self, event_type: str, payload: Mapping[str, Any] | None = None, *, now: Any = None
    ) -> list[str]:
        """Evaluate rules and persist any resulting notification jobs.

        This synchronous method only records work; :meth:`handle_event` or
        :meth:`run_once` performs dispatch.
        """
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be non-empty")
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise TypeError("event payload must be an object")
        current = _utc(now)
        triggered: list[str] = []
        rows = self._conn.execute("SELECT * FROM rules WHERE enabled=1").fetchall()
        for row in rows:
            rule = self._decode_rule(row)
            matched, state, event_key = self._evaluate_rule(rule, event_type, payload, current)
            if matched:
                job_id = self._enqueue_rule_job(rule, event_key, current)
                if job_id:
                    triggered.append(job_id)
            self._conn.execute(
                "UPDATE rules SET state=?, updated_at=?, last_triggered_at=? WHERE id=?",
                (
                    self._encode_rule_state(rule, state),
                    _iso(current),
                    state.get("last_triggered_at", rule.get("last_triggered_at")),
                    rule["id"],
                ),
            )
        self._conn.commit()
        return triggered

    async def handle_event(
        self, event_type: str, payload: Mapping[str, Any] | None = None, *, now: Any = None
    ) -> list[dict[str, Any]]:
        """Record an event and dispatch its due notification jobs."""
        current = _utc(now)
        triggered = self.record_event(event_type, payload, now=current)
        if not triggered:
            return []
        return await self.process_due(current, job_ids=triggered)

    process_event = handle_event
    on_event = handle_event

    # ---- Dispatch and catch-up -------------------------------------------------

    def attach_orchestrator(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def attach_notifier(self, notifier: Any) -> None:
        self.notifier = notifier
        if hasattr(notifier, "notify"):
            self.notification_service = notifier

    def due_jobs(self, now: Any = None) -> list[dict[str, Any]]:
        current = _iso(now)
        rows = self._conn.execute(
            "SELECT * FROM jobs WHERE status='PENDING' AND fire_at<=? ORDER BY fire_at, id",
            (current,),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            # Never decode or expose action arguments through a metadata listing.
            # Dispatch is the only path that decrypts a payload, and it fails closed
            # for legacy/non-encrypted rows.
            item["arguments_data"] = None
            result.append(item)
        return result

    async def _call_notifier(
        self, tool_ref: str, arguments: Mapping[str, Any], dedupe_key: str
    ) -> Any:
        target = self.notifier or self.notification_service
        if target is None:
            raise RuntimeError(
                "scheduled notification requires a policy-gated orchestrator "
                "or an explicit notification adapter"
            )
        method = target if callable(target) else getattr(target, "notify", None)
        if not callable(method):
            raise RuntimeError("notification adapter does not expose notify()")
        values = dict(arguments)
        if tool_ref.endswith("notify_send") and values.get("template"):
            targeted = getattr(target, "notify_send", None)
            if not callable(targeted):
                raise RuntimeError("template delivery requires the policy-gated MCP tool")
            targeted_values = {
                key: values[key]
                for key in (
                    "channel",
                    "recipient",
                    "body",
                    "template",
                    "idempotency_key",
                    "priority",
                    "dedupe_key",
                )
                if key in values and values[key] is not None
            }
            return await _await_value(targeted(**targeted_values))
        if "text" not in values and "body" in values:
            values["text"] = values["body"]
        if "text" not in values and "message" in values:
            values["text"] = values["message"]
        recipient = values.pop("recipient", None)
        if "channels" not in values and "channel" in values:
            values["channels"] = (
                {values["channel"]: recipient} if recipient else [values["channel"]]
            )
        elif (
            recipient and isinstance(values.get("channels"), list) and len(values["channels"]) == 1
        ):
            values["channels"] = {values["channels"][0]: recipient}
        if values.get("dedupe_key") is None and values.get("idempotency_key"):
            values["dedupe_key"] = values["idempotency_key"]
        values.setdefault("priority", "normal")
        values.setdefault("escalate_after_sec", 300)
        values["dedupe_key"] = values.get("dedupe_key") or dedupe_key
        allowed = {"text", "priority", "channels", "escalate_after_sec", "dedupe_key", "recipient"}
        kwargs = {
            key: value for key, value in values.items() if key in allowed and value is not None
        }
        if not kwargs.get("text"):
            raise ValueError("notification arguments require text or body")
        try:
            signature = inspect.signature(method)
            accepts_kwargs = any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in signature.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_kwargs = True
        if accepts_kwargs or "recipient" not in signature.parameters:
            result = method(**kwargs)
        else:
            # Preserve compatibility with small test/operator adapters that expose
            # only the original five positional arguments.
            kwargs.pop("recipient", None)
            result = method(
                kwargs["text"],
                kwargs.get("priority", "normal"),
                kwargs.get("channels"),
                kwargs.get("escalate_after_sec", 300),
                kwargs.get("dedupe_key"),
            )
        return await _await_value(result)

    async def _dispatch_job(self, row: Mapping[str, Any]) -> Any:
        if row.get("payload_kind") != "encrypted":
            raise NotImplementedError("scheduled action payload is not encrypted")
        decrypted = self.payload_codec.decrypt(row["arguments"])
        arguments = _load_json(decrypted, None)
        if not isinstance(arguments, dict):
            raise ValueError("decrypted job payload must be an object")
        dedupe_key = row.get("dedupe_key") or row["id"]
        if row["job_type"] == "cron":
            # A cron row represents many occurrences.  Each occurrence must have a
            # distinct notification/idempotency identity, including catch-up runs.
            dedupe_key = f"{dedupe_key}:{row['fire_at']}"
        if row["tool_ref"] in _NOTIFICATION_TOOLS:
            arguments = dict(arguments)
            arguments["dedupe_key"] = dedupe_key
            if row["tool_ref"].endswith("notify_send"):
                arguments["idempotency_key"] = dedupe_key
        if self.orchestrator is not None:
            plan = ActionPlan(
                utterance=f"scheduled {row['job_type']} job {row['id']}",
                session_id=f"scheduler-{row['id']}",
                steps=(
                    ActionStep(
                        tool_ref=row["tool_ref"],
                        arguments=arguments,
                        idempotency_key=dedupe_key,
                    ),
                ),
            )
            return await self.orchestrator.execute_plan(plan)
        if row["tool_ref"] not in _NOTIFICATION_TOOLS:
            raise RuntimeError("non-notification jobs require an orchestrator")
        return await self._call_notifier(row["tool_ref"], arguments, dedupe_key)

    def _complete_job(self, row: Mapping[str, Any], result: Any, now: datetime) -> None:
        current = _iso(now)
        last_result = _json(redact(result)) if result is not None else None
        if row["job_type"] == "cron" and row.get("cron_expression"):
            try:
                following = next_cron(row["cron_expression"], row["fire_at"], row["timezone"])
            except ValueError:
                following = None
            if following is None:
                self._conn.execute(
                    """
                    UPDATE jobs SET status='COMPLETED', last_run_at=?, last_result=?,
                           last_error=NULL WHERE id=?
                    """,
                    (current, last_result, row["id"]),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE jobs SET status='PENDING', fire_at=?, next_fire_at=?, last_run_at=?,
                           last_result=?, last_error=NULL, confirmation_id=NULL WHERE id=?
                    """,
                    (_iso(following), _iso(following), current, last_result, row["id"]),
                )
        else:
            self._conn.execute(
                """
                UPDATE jobs SET status='COMPLETED', last_run_at=?, last_result=?,
                       last_error=NULL, confirmation_id=NULL WHERE id=?
                """,
                (current, last_result, row["id"]),
            )
        self._conn.commit()

    def _fail_job(self, row: Mapping[str, Any], error: Any, now: datetime) -> None:
        current = _iso(now)
        error_type = type(error).__name__ if isinstance(error, BaseException) else str(error)
        if row["job_type"] == "cron" and row.get("cron_expression"):
            try:
                following = next_cron(row["cron_expression"], row["fire_at"], row["timezone"])
                self._conn.execute(
                    """
                    UPDATE jobs SET status='PENDING', fire_at=?, next_fire_at=?, last_run_at=?,
                           last_error=? WHERE id=?
                    """,
                    (_iso(following), _iso(following), current, error_type[:200], row["id"]),
                )
            except ValueError:
                self._conn.execute(
                    "UPDATE jobs SET status='FAILED', last_run_at=?, last_error=? WHERE id=?",
                    (current, error_type[:200], row["id"]),
                )
        else:
            self._conn.execute(
                "UPDATE jobs SET status='FAILED', last_run_at=?, last_error=? WHERE id=?",
                (current, error_type[:200], row["id"]),
            )
        self._conn.commit()

    async def _process_job(self, row: Mapping[str, Any], now: datetime) -> dict[str, Any] | None:
        claimed = self._conn.execute(
            """
            UPDATE jobs SET status='RUNNING', attempts=attempts+1, updated_at=?
            WHERE id=? AND status='PENDING'
            """,
            (_iso(now), row["id"]),
        )
        self._conn.commit()
        if claimed.rowcount != 1:
            return None
        try:
            result = await self._dispatch_job(row)
            confirmation_id = _pending_confirmation(result)
            if confirmation_id:
                self._conn.execute(
                    """
                    UPDATE jobs SET status='AWAITING_CONFIRMATION', confirmation_id=?,
                           last_result=?, updated_at=? WHERE id=?
                    """,
                    (confirmation_id, _json(redact(result)), _iso(now), row["id"]),
                )
                self._conn.commit()
                return {
                    "job_id": row["id"],
                    "status": "AWAITING_CONFIRMATION",
                    "confirmation_id": confirmation_id,
                }
            if _result_ok(result):
                self._complete_job(row, result, now)
                return {"job_id": row["id"], "status": "COMPLETED", "result": redact(result)}
            self._fail_job(row, RuntimeError(_result_status(result) or "notification failed"), now)
            return {"job_id": row["id"], "status": "FAILED"}
        except Exception as exc:
            self._fail_job(row, exc, now)
            return {"job_id": row["id"], "status": "FAILED", "error_type": type(exc).__name__}

    async def process_due(
        self, now: Any = None, *, job_ids: set[str] | list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Dispatch due jobs, including bounded cron catch-up after downtime."""
        current = _utc(now)
        selected = set(job_ids) if job_ids is not None else None
        results: list[dict[str, Any]] = []
        # A cron row advances to its next occurrence after each successful fire;
        # looping therefore catches up every missed occurrence without duplicates.
        for _ in range(100):
            rows = self.due_jobs(current)
            if selected is not None:
                rows = [row for row in rows if row["id"] in selected]
            if not rows:
                break
            row = rows[0]
            result = await self._process_job(row, current)
            if result is not None:
                results.append(result)
            if selected is not None and len(results) >= len(selected):
                break
        return results

    def _evaluate_time_rules(self, now: datetime) -> None:
        # Offline duration rules can cross their threshold while the process is
        # asleep; evaluate them even without a new telemetry frame.
        self.record_event("scheduler_tick", {"online": None}, now=now)

    async def run_once(self, now: Any = None) -> dict[str, Any]:
        current = _utc(now)
        self._evaluate_time_rules(current)
        results = await self.process_due(current)
        escalations: list[Any] = []
        service = self.notification_service
        if service is not None and hasattr(service, "process_escalations"):
            escalations = await _await_value(service.process_escalations(now=current.timestamp()))
        return {
            "dispatched": len(results),
            "results": results,
            "escalations": len(escalations),
        }

    catch_up = run_once
    catch_up_missed_jobs = run_once
    process_due_jobs = process_due
    add_event_rule = add_rule
    register_event_rule = add_rule

    async def resume_confirmation(self, confirmation_id: str, **kwargs: Any) -> Any:
        if self.orchestrator is None:
            raise RuntimeError("confirmation resumption requires an orchestrator")
        outcome = await self.orchestrator.resume_confirmation(confirmation_id, **kwargs)
        if outcome is None:
            return None
        row = self._conn.execute(
            "SELECT * FROM jobs WHERE confirmation_id=?", (confirmation_id,)
        ).fetchone()
        if row is not None:
            item = dict(row)
            next_confirmation = _pending_confirmation(outcome)
            if next_confirmation:
                self._conn.execute(
                    "UPDATE jobs SET confirmation_id=?, last_result=? WHERE id=?",
                    (next_confirmation, _json(redact(outcome)), row["id"]),
                )
            elif _result_ok(outcome):
                self._complete_job(item, outcome, _utc(self.clock()))
            else:
                self._fail_job(
                    item, RuntimeError(_result_status(outcome) or "denied"), _utc(self.clock())
                )
            self._conn.commit()
        return outcome

    async def start_background(self, interval: float = 1.0) -> asyncio.Task[Any]:
        if self._background_task is not None and not self._background_task.done():
            return self._background_task
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("scheduler interval must be positive")

        async def worker() -> None:
            while True:
                try:
                    await self.run_once()
                except Exception as exc:
                    # A malformed legacy row or provider failure must not permanently
                    # kill durable catch-up for every later job.
                    _LOGGER.error("scheduler pass failed (%s)", type(exc).__name__)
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

    # ---- Telemetry history -----------------------------------------------------

    def publish_telemetry(
        self,
        *,
        device_id: str,
        metrics: dict[str, Any],
        sequence: int = 0,
    ) -> int:
        if not isinstance(device_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", device_id
        ):
            raise ValueError("invalid telemetry device ID")
        if not isinstance(metrics, dict):
            raise ValueError("telemetry metrics must be an object")
        allowed = {
            "battery_percent",
            "cpu_percent",
            "disk_percent",
            "disk_free_bytes",
            "online",
            "observed_at",
            "offline_reason",
        }
        if set(metrics) - allowed:
            raise ValueError("unknown telemetry metric")
        for key in ("battery_percent", "cpu_percent", "disk_percent"):
            value = metrics.get(key)
            if value is not None and not _valid_percentage(value):
                raise ValueError(f"invalid telemetry metric: {key}")
        disk_free = metrics.get("disk_free_bytes")
        if disk_free is not None and (
            isinstance(disk_free, bool) or not isinstance(disk_free, int) or disk_free < 0
        ):
            raise ValueError("invalid disk_free_bytes metric")
        reason = metrics.get("offline_reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 100):
            raise ValueError("invalid offline_reason metric")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise ValueError("invalid telemetry sequence")
        values = dict(metrics)
        observed_at = values.get("observed_at") or _iso(self.clock())
        if not isinstance(observed_at, str) or len(observed_at) > 100:
            raise ValueError("invalid telemetry timestamp")
        try:
            observed = _utc(observed_at)
        except ValueError as exc:
            raise ValueError("invalid telemetry timestamp") from exc
        values["observed_at"] = observed_at
        online = values.get("online", True)
        if not isinstance(online, bool):
            raise ValueError("online must be boolean")
        values["online"] = online
        encoded = _json(values)
        if len(encoded.encode("utf-8")) > 100_000:
            raise ValueError("telemetry payload is too large")
        cursor = self._conn.execute(
            """
            INSERT INTO telemetry(device_id, sequence, observed_at, online, metrics)
            VALUES(?,?,?,?,?)
            """,
            (device_id, sequence, observed_at, int(online), encoded),
        )
        self._conn.execute(
            "DELETE FROM telemetry WHERE id NOT IN "
            "(SELECT id FROM telemetry ORDER BY id DESC LIMIT 5000)"
        )
        self._conn.commit()
        self.record_event("telemetry", values, now=observed)
        return int(cursor.lastrowid)

    def list_telemetry(
        self, *, device_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        if device_id is None:
            rows = self._conn.execute(
                "SELECT * FROM telemetry ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM telemetry WHERE device_id=? ORDER BY id DESC LIMIT ?",
                (device_id, limit),
            ).fetchall()
        return [
            {**dict(row), "online": bool(row["online"]), "metrics": _load_json(row["metrics"], {})}
            for row in rows
        ]

    record_telemetry = publish_telemetry

    def cancel(self, job_id: str) -> bool:
        job_id = _identifier(job_id, "job_id")
        cursor = self._conn.execute(
            """
            UPDATE jobs SET status='CANCELLED', updated_at=?
            WHERE id=? AND status IN ('PENDING','AWAITING_CONFIRMATION')
            """,
            (_iso(self.clock()), job_id),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def list_jobs(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT id, fire_at, tool_ref, arguments_hash, timezone, status, attempts,
                   job_type, cron_expression, next_fire_at, last_run_at, created_at,
                   updated_at, dedupe_key, confirmation_id, last_error, payload_kind
            FROM jobs ORDER BY fire_at
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        if self._background_task is not None:
            self._background_task.cancel()
            self._background_task = None
        if not self._closed:
            self._conn.close()
            self._closed = True


async def _await_value(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


__all__ = [
    "Scheduler",
    "SchedulerPayloadCodec",
    "ensure_scheduler_encryption_key",
    "next_cron",
    "parse_cron",
]
