"""Durable scheduler metadata and device telemetry history in SQLite.

Plaintext action payloads are never persisted. Due-job fire-time dispatch remains TODO;
telemetry history is observational and never enters the executable action-job queue.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvis.core.audit import arguments_digest


def _valid_percentage(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number) and 0 <= number <= 100


class Scheduler:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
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
                attempts INTEGER NOT NULL DEFAULT 0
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
            """
        )
        self._conn.commit()

    def publish_telemetry(
        self,
        *,
        device_id: str,
        metrics: dict[str, Any],
        sequence: int = 0,
    ) -> int:
        """Store device telemetry history, never an executable scheduled job.

        Telemetry is observational data. In particular, this method does not call
        :meth:`schedule` and does not enable due-job dispatch or vault decryption.
        """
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
        observed_at = values.get("observed_at") or datetime.now(UTC).isoformat()
        if not isinstance(observed_at, str) or len(observed_at) > 100:
            raise ValueError("invalid telemetry timestamp")
        try:
            datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("invalid telemetry timestamp") from exc
        values["observed_at"] = observed_at
        online = values.get("online", True)
        if not isinstance(online, bool):
            raise ValueError("online must be boolean")
        values["online"] = online
        try:
            encoded = json.dumps(values, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValueError("telemetry must be JSON serializable") from exc
        if len(encoded.encode("utf-8")) > 100_000:
            raise ValueError("telemetry payload is too large")
        cursor = self._conn.execute(
            """
            INSERT INTO telemetry (device_id, sequence, observed_at, online, metrics)
            VALUES (?, ?, ?, ?, ?)
            """,
            (device_id, sequence, observed_at, int(online), encoded),
        )
        # Bound local history without touching the append-only audit database.
        self._conn.execute(
            "DELETE FROM telemetry WHERE id NOT IN "
            "(SELECT id FROM telemetry ORDER BY id DESC LIMIT 5000)"
        )
        self._conn.commit()
        return int(cursor.lastrowid)

    def list_telemetry(
        self, *, device_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Return recent telemetry history without exposing any action payload."""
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
            {
                **dict(row),
                "online": bool(row["online"]),
                "metrics": json.loads(row["metrics"]),
            }
            for row in rows
        ]

    def schedule(
        self,
        *,
        job_id: str,
        fire_at: datetime,
        tool_ref: str,
        arguments: dict[str, Any],
        tz: str = "UTC",
        encrypted_payload: str | None = None,
    ) -> None:
        """Store a job only when its arguments are already vault-encrypted.

        Plaintext arguments are never persisted. The Phase 1 vault integration must
        supply ``encrypted_payload``; until then the operation fails explicitly.
        """
        if not encrypted_payload:
            raise NotImplementedError(
                "TODO(Phase 1): supply a vault-encrypted payload before scheduling; "
                "plaintext tool arguments are never persisted"
            )
        digest = arguments_digest(arguments)
        self._conn.execute(
            """
            INSERT OR IGNORE INTO jobs (id, fire_at, tool_ref, arguments, arguments_hash, timezone)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                fire_at.astimezone(UTC).isoformat(),
                tool_ref,
                encrypted_payload,
                digest,
                tz,
            ),
        )
        self._conn.commit()

    def due_jobs(self, now: datetime | None = None) -> list[dict[str, Any]]:
        current = (now or datetime.now(UTC)).isoformat()
        rows = self._conn.execute(
            "SELECT * FROM jobs WHERE status='PENDING' AND fire_at <= ? ORDER BY fire_at",
            (current,),
        ).fetchall()
        return [dict(r) for r in rows]

    def cancel(self, job_id: str) -> bool:
        """Cancel a pending job; cancellation is audited by the caller."""
        cursor = self._conn.execute(
            "UPDATE jobs SET status='CANCELLED' WHERE id=? AND status='PENDING'",
            (job_id,),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def list_jobs(self) -> list[dict[str, Any]]:
        """Return scheduling metadata without the argument payload."""
        rows = self._conn.execute(
            "SELECT id, fire_at, tool_ref, arguments_hash, timezone, status, attempts "
            "FROM jobs ORDER BY fire_at"
        ).fetchall()
        return [dict(row) for row in rows]

    # TODO(Phase 1): asyncio loop that dispatches due jobs through Orchestrator.execute_plan()
    # so the Policy & Consent Gate and audit log run for every scheduled fire. Ciphertext
    # must be decrypted through the vault immediately before that gate is evaluated.
    def close(self) -> None:
        self._conn.close()
